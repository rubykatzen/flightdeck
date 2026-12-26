#!/usr/bin/env python3
"""Upgrade: bring the operating system of each opted-in host in one target
up to date and, when the host needs a reboot afterwards, schedule it for
that host's own `reboot_at` local time. Sibling to deploy.py and
renovate.py, but it never touches apps, releases, or vaults.

A host opts in by being an object with `os` and `reboot_at` in the target
manifest's `hosts` list; a plain `user@host` string (or an object without
`os`) is skipped. Only `os: ubuntu` is supported so far.

Installing and rebooting are deliberately separate: GitHub does not
guarantee when a scheduled workflow starts, so packages are installed
whenever this run happens, and the host's own clock (`shutdown -r HH:MM`)
takes care of the reboot.

The apt run must survive a dropped SSH connection, because it may
upgrade Tailscale (which carries that connection) or OpenSSH itself. It
is therefore started as a transient systemd unit, outside the SSH
session, and this script polls a status file it writes when done,
reconnecting as needed. apt waits for the dpkg lock, which
unattended-upgrades may hold, instead of failing on it.

Policy is rolling release: every available upgrade from every configured
repository (`full-upgrade`), no holds or exceptions. A configuration file
the administrator changed keeps the installed version (`--force-confold`);
one they never touched takes the maintainer's new version
(`--force-confdef`).

Reads a JSON config from stdin: {"target_manifest": "targets/heimdall.yml"}.
Writes `updated`/`updated_items`/`target_name` to $GITHUB_OUTPUT.
`updated_items` lists, per host, the packages that changed and the
scheduled reboot time, if any. A reboot that is still pending from an
earlier run is scheduled and reported again, so it is never forgotten.
Every opted-in host is attempted; the script exits non-zero afterwards if
any of them failed, so the caller can report it.
"""
import io
import json
import os
import shlex
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import paramiko
import yaml
from fabric import Connection
from invoke.exceptions import UnexpectedExit

STATE_DIR = "/var/lib/flightdeck-upgrade"
CONNECT_TIMEOUT = 30
POLL_INTERVAL = 15
UPGRADE_TIMEOUT = 90 * 60
CONNECTION_ERRORS = (OSError, EOFError, paramiko.SSHException)

UBUNTU_UPGRADE_SCRIPT = """\
set -eu
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
attempt=0
until apt-get -o DPkg::Lock::Timeout=1800 update; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 30 ]; then
    exit 1
  fi
  sleep 60
done
apt-get -o DPkg::Lock::Timeout=1800 \\
  -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \\
  -y full-upgrade
"""

INSTALLED_PACKAGES = "dpkg-query -W -f='${db:Status-Abbrev}\\t${binary:Package}\\t${Version}\\n'"

SCHEDULED_REBOOT = (
    "usec=$(sed -n 's/^USEC=//p' /run/systemd/shutdown/scheduled) && "
    "date -d \"@$((usec / 1000000))\" '+%Y-%m-%d %H:%M %Z'"
)


class UpgradeError(Exception):
    pass


def host_address(host):
    return host["address"] if isinstance(host, dict) else host


def upgradable_hosts(hosts):
    """Hosts that opted in: objects with `os` set. load-targets-matrix
    already validated that such an object also has a valid `reboot_at`."""
    return [host for host in hosts if isinstance(host, dict) and host.get("os")]


def connect(address):
    connection = Connection(address, connect_timeout=CONNECT_TIMEOUT)
    connection.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return connection


def installed_packages(connection):
    output = connection.run(INSTALLED_PACKAGES, hide=True).stdout
    packages = {}
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) == 3 and fields[0].strip() == "ii":
            packages[fields[1]] = fields[2]
    return packages


def package_changes(before, after):
    changes = []
    for name in sorted(set(before) | set(after)):
        if before.get(name) != after.get(name):
            changes.append({"name": name, "before": before.get(name), "after": after.get(name)})
    return changes


def check_host(connection, address, os_name):
    if connection.run("id -u", hide=True).stdout.strip() != "0":
        raise UpgradeError(f"{address}: upgrade needs to connect as root")
    os_id = connection.run(". /etc/os-release && echo \"$ID\"", hide=True).stdout.strip()
    if os_id != os_name:
        raise UpgradeError(f"{address}: manifest says os {os_name!r}, host reports {os_id!r}")


def start_upgrade(connection, unit):
    """Write the upgrade script and start it as a transient systemd unit,
    so it keeps running if this SSH connection drops. Returns the paths of
    its log and status files."""
    script = f"{STATE_DIR}/{unit}.sh"
    log = f"{STATE_DIR}/{unit}.log"
    status = f"{STATE_DIR}/{unit}.status"
    connection.run(f"mkdir -p {STATE_DIR}", hide=True)
    connection.run(f"cat > {shlex.quote(script)}", hide=True, in_stream=io.StringIO(UBUNTU_UPGRADE_SCRIPT))
    wrapper = (
        f"sh {shlex.quote(script)} > {shlex.quote(log)} 2>&1; "
        f"echo $? > {shlex.quote(status)}.tmp && mv {shlex.quote(status)}.tmp {shlex.quote(status)}"
    )
    connection.run(
        f"systemd-run --unit={shlex.quote(unit)} --collect --quiet /bin/sh -c {shlex.quote(wrapper)}",
        hide=True,
    )
    return log, status


def wait_for_status(address, status, timeout=UPGRADE_TIMEOUT, interval=POLL_INTERVAL):
    """Poll for the unit's exit status, opening a fresh connection each
    time, since the upgrade may restart the network path or sshd."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection = connect(address)
            output = connection.run(f"cat {shlex.quote(status)} 2>/dev/null || true", hide=True).stdout.strip()
            if output:
                return connection, int(output)
        except CONNECTION_ERRORS as error:
            print(f"{address}: waiting to reconnect ({error})")
        if time.monotonic() >= deadline:
            raise UpgradeError(f"{address}: upgrade did not finish within {timeout // 60} minutes")
        time.sleep(interval)


def schedule_reboot(connection, reboot_at):
    """Schedule a reboot at the next `reboot_at` on the host's own clock,
    if the host needs one. Re-scheduling replaces an earlier pending
    reboot rather than adding a second one. Returns the scheduled local
    time as text, or None when no reboot is needed."""
    needed = connection.run("test -e /var/run/reboot-required && echo yes || true", hide=True).stdout.strip()
    if needed != "yes":
        return None
    connection.run(f"shutdown -r {shlex.quote(reboot_at)} 'flightdeck upgrade'", hide=True)
    return connection.run(SCHEDULED_REBOOT, hide=True).stdout.strip()


def upgrade_host(host, unit):
    address = host_address(host)
    connection = connect(address)
    check_host(connection, address, host["os"])
    before = installed_packages(connection)
    log, status = start_upgrade(connection, unit)
    connection.close()

    connection, exit_code = wait_for_status(address, status)
    if exit_code != 0:
        tail = connection.run(f"tail -n 40 {shlex.quote(log)}", hide=True, warn=True).stdout
        raise UpgradeError(f"{address}: upgrade failed with exit code {exit_code}, log in {log}:\n{tail}")
    after = installed_packages(connection)
    reboot_at = schedule_reboot(connection, host["reboot_at"])
    connection.run(f"rm -f {STATE_DIR}/{shlex.quote(unit)}.*", hide=True)
    return {"host": address, "packages": package_changes(before, after), "reboot_at": reboot_at}


def write_github_output(name, value):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main():
    config = json.load(sys.stdin)
    manifest_path = Path(config["target_manifest"])
    target_name = manifest_path.stem
    write_github_output("target_name", target_name)

    target = yaml.safe_load(manifest_path.read_text())
    hosts = upgradable_hosts(target.get("hosts") or [])
    unit = f"flightdeck-upgrade-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    updated = []
    failures = []
    if not hosts:
        print(f"target {target_name!r} has no hosts with os set, skipping")
    for host in hosts:
        address = host_address(host)
        print(f"Upgrading {address}")
        try:
            result = upgrade_host(host, unit)
        except (UpgradeError, UnexpectedExit, *CONNECTION_ERRORS) as error:
            print(f"error: {error}", file=sys.stderr)
            failures.append(address)
            continue
        if result["packages"] or result["reboot_at"]:
            updated.append(result)

    write_github_output("updated", "true" if updated else "false")
    write_github_output("updated_items", json.dumps(updated, separators=(",", ":")))
    if failures:
        print(f"error: upgrade failed on {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
