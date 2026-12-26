#!/usr/bin/env python3
"""Renovate: re-pull and recreate one-or-more apps' containers on one
target, read directly from that target's own targets/*.yml manifest,
without touching versions - no new app bundle, no new vault-sourced env,
no rebuilt release tree. Just `docker compose pull && docker compose
up -d` per requested app, against its already-current release, on each
of the target's hosts. After every app is processed on a host, prunes
that host's now-unused images (`docker image prune -a -f`, same as
deploy.py's own post-deploy cleanup) - repeated renovate runs otherwise
leave the superseded image behind every time, and those dangling layers
accumulate across weeks of runs until the disk fills (see #219).

Like deploy.py, this takes a manifest *path* and parses it itself - the
same shape encrypt-env's render-env.py already uses for vault manifests,
rather than flattening a target's hosts/apps/path into separate inputs
the caller has to build. Finding every target and resolving its secrets
happens in the calling workflow's own matrix (see README's "renovate"
section), not here - this script never reads a directory or touches
GitHub Secrets itself.

Reads a JSON config from stdin: {"apps": ["traefik", "rybbit"],
"target_manifest": "targets/heimdall.yml"}. Any requested app that isn't
a key in that manifest's own `apps` mapping is skipped, not an error - a
target-matrix fan-out dispatches to every target regardless of which of
the requested apps it actually runs; skipping all of them there is a
clean no-op. An empty `apps` list means "every app this target runs" -
the scheduled nightly run has no specific apps to name, so it renovates
everything.

Writes `updated`/`updated_hosts`/`updated_items`/`target_name` to $GITHUB_OUTPUT so the
calling workflow can notify only when a host's image actually changed,
rather than on every run. `updated_hosts` lists `app@host` pairs, since
more than one app may have been renovated in the same run. `updated_items`
contains the same data plus per-service image-version transitions as
structured JSON for downstream formatting.
"""
import io
import json
import os
import shlex
import sys
from pathlib import Path

import paramiko
import yaml
from fabric import Connection


def host_address(host):
    """A target's `hosts` entry is either a plain `user@host` string or an
    object whose `address` holds that string (the object form adds
    `upgrade`-only fields such as `os` and `reboot_at`, and `via`)."""
    return host["address"] if isinstance(host, dict) else host


def connect(host):
    """Open a connection to a `hosts` entry, through its `via` jump host
    when it sets one."""
    gateway = None
    if isinstance(host, dict) and host.get("via"):
        gateway = Connection(host["via"])
        gateway.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    connection = Connection(host_address(host), gateway=gateway)
    connection.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return connection


def expand_home(path, home):
    return home + path[1:] if path.startswith("~") else path


def login_registry(connection):
    """Log into ghcr.io using the Actions-run GITHUB_TOKEN, so `docker
    compose pull` can reach private GHCR images - same rationale as
    deploy.py's own login_registry, including the throwaway
    DOCKER_CONFIG directory instead of the host's default
    ~/.docker/config.json. Returns the directory to export as
    DOCKER_CONFIG for the pull that follows (the caller removes it once
    done), or None when no token is available."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        return None
    docker_config = connection.run("mktemp -d", hide=True).stdout.strip()
    actor = os.environ.get("GITHUB_ACTOR", "flightdeck")
    connection.run(
        f"DOCKER_CONFIG={shlex.quote(docker_config)} "
        f"docker login ghcr.io -u {shlex.quote(actor)} --password-stdin",
        hide=True,
        in_stream=io.StringIO(token),
    )
    return docker_config


def image_version(connection, image_id):
    command = f"docker image inspect {shlex.quote(image_id)} --format '{{{{json .Config.Labels}}}}'"
    labels = json.loads(connection.run(command, hide=True).stdout.strip() or "null") or {}
    return labels.get("org.opencontainers.image.version") or labels.get("org.label-schema.version")


def container_snapshot(connection, compose_dir):
    result = connection.run(f"cd {compose_dir} && docker compose ps --all -q", hide=True)
    snapshot = {}
    versions = {}
    for container_id in result.stdout.splitlines():
        inspect = connection.run(f"docker inspect {shlex.quote(container_id)}", hide=True)
        container = json.loads(inspect.stdout)[0]
        config = container["Config"]
        service = config["Labels"]["com.docker.compose.service"]
        image_id = container["Image"]
        if image_id not in versions:
            versions[image_id] = image_version(connection, image_id)
        snapshot[service] = {
            "id": image_id,
            "image": config["Image"],
            "version": versions[image_id],
        }
    return snapshot


def image_transitions(before, after):
    transitions = []
    for service in sorted(after):
        current = after[service]
        previous = before.get(service)
        if previous and previous["id"] == current["id"]:
            continue
        transitions.append(
            {
                "service": service,
                "image": current["image"],
                "before": {
                    "id": previous["id"] if previous else "none",
                    "version": previous["version"] if previous else None,
                },
                "after": {"id": current["id"], "version": current["version"]},
            }
        )
    return transitions


def renovate_host(host, base_path, app):
    connection = connect(host)
    home = connection.run("echo $HOME", hide=True).stdout.strip()
    compose_dir = shlex.quote(f"{expand_home(base_path, home)}/current/apps/{app}")
    before = container_snapshot(connection, compose_dir)
    docker_config = login_registry(connection)
    try:
        pull_env = f"DOCKER_CONFIG={shlex.quote(docker_config)} " if docker_config else ""
        connection.run(f"cd {compose_dir} && {pull_env}docker compose pull")
        connection.run(f"cd {compose_dir} && docker compose up -d --remove-orphans")
    finally:
        if docker_config:
            connection.run(f"rm -rf {shlex.quote(docker_config)}", hide=True)
    after = container_snapshot(connection, compose_dir)
    return image_transitions(before, after)


def prune_host(host):
    connection = connect(host)
    connection.run("docker container prune -f && docker image prune -a -f")


def write_github_output(name, value):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main():
    config = json.load(sys.stdin)
    requested_apps = config["apps"]
    manifest_path = Path(config["target_manifest"])
    target_name = manifest_path.stem
    write_github_output("target_name", target_name)

    target = yaml.safe_load(manifest_path.read_text())
    target_apps = target.get("apps") or {}
    matching_apps = [app for app in requested_apps if app in target_apps] if requested_apps else list(target_apps)
    if not matching_apps:
        if requested_apps:
            print(f"none of {requested_apps} are deployed on target {target_name!r}, skipping")
        else:
            print(f"target {target_name!r} has no apps deployed, skipping")
        write_github_output("updated", "false")
        write_github_output("updated_hosts", "")
        write_github_output("updated_items", "[]")
        return

    base_path = target.get("path", "~/flightdeck")
    updated = []
    for host in target["hosts"]:
        address = host_address(host)
        for app in matching_apps:
            print(f"Renovating {app} on {address}")
            changes = renovate_host(host, base_path, app)
            if changes:
                updated.append({"app": app, "host": address, "changes": changes})
        prune_host(host)

    write_github_output("updated", "true" if updated else "false")
    write_github_output("updated_hosts", ",".join(f"{item['app']}@{item['host']}" for item in updated))
    write_github_output("updated_items", json.dumps(updated, separators=(",", ":")))


if __name__ == "__main__":
    main()
