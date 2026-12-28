"""Owners of an app's data paths, declared in its docker-compose.yml:

    x-flightdeck:
      data_dir:
        chown:
          config: "1000:1000"

Keys are paths relative to the app's DATA_DIR, values are numeric uid:gid.
DATA_DIR is the boundary because the deploy creates it; nothing outside it
is ever changed (see AGENTS.md's "Data Path Owners").
"""
import json
import posixpath
import re
import shlex

SECTION = "x-flightdeck"
OWNER_PATTERN = re.compile(r"(0|[1-9][0-9]*):(0|[1-9][0-9]*)")
# 4294967295 is (uid_t)-1, which chown reserves for "leave unchanged".
MAX_ID = 4294967294


class OwnersError(Exception):
    pass


def parse_owners(compose_config, app):
    """Return [(path, owner)] from a resolved compose config, parents before
    nested paths, so that the more specific path is applied last and wins."""
    declared = compose_config
    name = ""
    for key, allowed in ((SECTION, {"data_dir"}), ("data_dir", {"chown"}), ("chown", None)):
        declared = declared.get(key, {})
        name = f"{name}.{key}".lstrip(".")
        if not isinstance(declared, dict):
            raise OwnersError(f"{app}: {name} must be a mapping")
        unknown = sorted(set(declared) - allowed) if allowed else []
        if unknown:
            raise OwnersError(f"{app}: unknown keys in {name}: {', '.join(unknown)}")

    owners = {}
    for raw_path, owner in declared.items():
        path = posixpath.normpath(raw_path)
        if not raw_path or path == "." or posixpath.isabs(raw_path) or ".." in raw_path.split("/"):
            raise OwnersError(f"{app}: chown path {raw_path!r} must be a relative path below DATA_DIR")
        if path in owners:
            raise OwnersError(f"{app}: chown path {path!r} is declared more than once")
        if not isinstance(owner, str) or not OWNER_PATTERN.fullmatch(owner):
            raise OwnersError(f"{app}: owner of {raw_path!r} must be a numeric uid:gid, got {owner!r}")
        if any(int(number) > MAX_ID for number in owner.split(":")):
            raise OwnersError(f"{app}: owner of {raw_path!r} must not exceed {MAX_ID}, got {owner!r}")
        owners[path] = owner
    return sorted(owners.items(), key=lambda item: item[0].split("/"))


def check_path(connection, app, data_dir, path):
    """Refuse a path that goes through a symbolic link: a container can
    replace a directory it owns with a link, and a chown run as root would
    then reach any file on the host. DATA_DIR itself may be a link.

    Also refuse a path below something that is not a directory, which could
    not be created. The path itself may be a file."""
    result = connection.run(f"realpath -m -- {shlex.quote(data_dir)} {shlex.quote(f'{data_dir}/{path}')}", hide=True)
    real_data_dir, real_path = result.stdout.splitlines()
    if real_path != f"{real_data_dir}/{path}":
        raise OwnersError(f"{app}: chown path {path!r} goes through a symbolic link to {real_path}")
    parts = path.split("/")
    parents = [f"{data_dir}/{'/'.join(parts[:depth])}" for depth in range(1, len(parts))]
    if parents:
        result = connection.run(
            f"for parent in {shlex.join(parents)}; do "
            'if [ -e "$parent" ] && [ ! -d "$parent" ]; then echo "$parent"; fi; done',
            hide=True,
        )
        if result.stdout.strip():
            raise OwnersError(f"{app}: chown path {path!r} is below {result.stdout.splitlines()[0]}, not a directory")


def load_owners(connection, app, compose_dir, data_dir):
    """Read and validate an app's owners without changing anything. The
    resolved config holds secrets, so its output must stay hidden."""
    result = connection.run(f"cd {shlex.quote(compose_dir)} && docker compose config --format json", hide=True)
    compose_config = json.loads(result.stdout)
    owners = parse_owners(compose_config, app)
    for path, _ in owners:
        check_path(connection, app, data_dir, path)
    return compose_config.get("name", app), owners


def apply_owners(connection, app, project, data_dir, owners):
    """Create missing paths and correct wrong owners. The app is stopped
    before the first change. Each owner is checked right before its own
    change, because changing a parent also changes the paths nested in it.

    The path itself is changed last, and only after all of its contents
    were, so an interrupted or failed run still shows a mismatch and is
    repeated by the next deploy. `chown -R` does not guarantee that: it
    goes on after an error and changes the top directory anyway."""
    stopped = False
    for path, owner in owners:
        target = shlex.quote(f"{data_dir}/{path}")
        current = connection.run(f"if [ -e {target} ]; then stat -c %u:%g -- {target}; fi", hide=True).stdout.strip()
        if current == owner:
            continue
        if not stopped:
            # By project label rather than from the compose directory, so
            # that services the new release no longer has are stopped too.
            connection.run(f"cd / && docker compose -p {shlex.quote(project)} stop", hide=True)
            stopped = True
        check_path(connection, app, data_dir, path)
        print(f"{app}: changing owner of {path} from {current or 'missing'} to {owner}")
        if not current:
            connection.run(f"mkdir -p -- {target}", hide=True)
        connection.run(
            f"find {target} -mindepth 1 -exec chown -h {owner} -- {{}} + && chown -h {owner} -- {target}", hide=True
        )
