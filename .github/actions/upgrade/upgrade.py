#!/usr/bin/env python3
"""Upgrade: bring the operating system of each opted-in host in one target
up to date and, when the host needs a reboot afterwards, schedule it for
that host's `reboot_at` time. Sibling to deploy.py and
renovate.py, but it never touches apps, releases, or vaults.

A host opts in by being an object with `os` and `reboot_at` in the target
manifest's `hosts` list; a plain `user@host` string (or an object without
`os`) is skipped. `os` is `ubuntu` or `routeros`. `reboot_at` is `HH:MM`
on the host's own clock, or `HH:MM Area/City` in that IANA time zone,
whatever the host's own zone is. An optional `via` names
an SSH jump host for devices the runner cannot reach directly.

Installing and rebooting are deliberately separate: GitHub does not
guarantee when a scheduled workflow starts, so packages are installed
(or, on RouterOS, downloaded) whenever this run happens, and the host's
own clock takes care of the reboot: `shutdown -r HH:MM` on Ubuntu, a
one-shot `/system scheduler` entry on RouterOS, where the reboot is what
installs the downloaded version.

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
Writes `updated`/`updated_items`/`failed_hosts`/`target_name` to
$GITHUB_OUTPUT.
`updated_items` lists, per host, the packages that changed and the
scheduled reboot time, if any. A reboot that is still pending from an
earlier run is scheduled and reported again, so it is never forgotten.
Every opted-in host is attempted, whatever goes wrong on one of them; the
script lists the failed ones in `failed_hosts` and exits non-zero
afterwards, so the caller can report them.
"""
import io
import json
import os
import shlex
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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

ROUTEROS_SCHEDULER = "flightdeck-upgrade"
# The entry removes itself before it reboots: a router may boot with its
# clock behind (many have no battery-backed clock), and a one-shot entry
# still in place could then fire again. Verified on RouterOS 7.25.3 that
# the script keeps running after its own entry is removed.
ROUTEROS_SELF_REMOVE = f"/system scheduler remove [find name={ROUTEROS_SCHEDULER}]"
ROUTEROS_REBOOT = f"{ROUTEROS_SELF_REMOVE}; /system reboot"
ROUTEROS_FIRMWARE_REBOOT = f"{ROUTEROS_SELF_REMOVE}; /system routerboard upgrade; :delay 10s; /system reboot"
ROUTEROS_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

SCHEDULED_USEC = "sed -n 's/^USEC=//p' /run/systemd/shutdown/scheduled"
SCHEDULED_REBOOT = f"usec=$({SCHEDULED_USEC}) && date -d \"@$((usec / 1000000))\" '+%Y-%m-%d %H:%M %Z'"


class UpgradeError(Exception):
    pass


def utc_now():
    return datetime.now(UTC)


def parse_reboot_at(reboot_at):
    """`HH:MM` on the host's own clock, or `HH:MM Area/City` in that IANA
    time zone. Returns the time of day and the zone, or None for host
    time. load-targets-matrix already validated the format and zone."""
    clock, _, zone = reboot_at.partition(" ")
    return clock_time.fromisoformat(clock), ZoneInfo(zone) if zone else None


def next_reboot(now, at):
    """The next `at` after `now`, in `now`'s zone (or naive, on a host's own
    clock). With a zone, a time that a daylight saving change skips moves
    forward by the gap, and a repeated one takes its first occurrence."""
    day = now.date()
    while True:
        when = datetime.combine(day, at, tzinfo=now.tzinfo)
        if when.tzinfo is None:
            if when > now:
                return when
        else:
            when = when.astimezone(UTC).astimezone(now.tzinfo)
            if when.astimezone(UTC) > now.astimezone(UTC):
                return when
        day += timedelta(days=1)


def format_reboot(when, zone):
    return f"{when:%Y-%m-%d %H:%M} {zone.key}"


def host_address(host):
    return host["address"] if isinstance(host, dict) else host


def upgradable_hosts(hosts):
    """Hosts that opted in: objects with `os` set. load-targets-matrix
    already validated that such an object also has a valid `reboot_at`."""
    return [host for host in hosts if isinstance(host, dict) and host.get("os")]


def connect(host):
    """Open a connection to a `hosts` entry, through its `via` jump host
    when it sets one."""
    gateway = None
    if isinstance(host, dict) and host.get("via"):
        gateway = Connection(host["via"], connect_timeout=CONNECT_TIMEOUT)
        gateway.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    connection = Connection(host_address(host), connect_timeout=CONNECT_TIMEOUT, gateway=gateway)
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


def wait_for_status(host, status, timeout=UPGRADE_TIMEOUT, interval=POLL_INTERVAL):
    """Poll for the unit's exit status, opening a fresh connection each
    time, since the upgrade may restart the network path or sshd."""
    address = host_address(host)
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection = connect(host)
            output = connection.run(f"cat {shlex.quote(status)} 2>/dev/null || true", hide=True).stdout.strip()
            if output:
                return connection, int(output)
        except CONNECTION_ERRORS as error:
            print(f"{address}: waiting to reconnect ({error})")
        if time.monotonic() >= deadline:
            raise UpgradeError(f"{address}: upgrade did not finish within {timeout // 60} minutes")
        time.sleep(interval)


def schedule_reboot(connection, reboot_at):
    """Schedule a reboot at the next `reboot_at`, if the host needs one.
    Re-scheduling replaces an earlier pending reboot rather than adding a
    second one. Returns the scheduled time as text, or None when no reboot
    is needed.

    `shutdown -r HH:MM` only takes the host's own clock, which is ambiguous
    while the host's clock is changing for daylight saving time. A
    `reboot_at` with a zone is therefore turned into an absolute moment
    and passed to `systemctl reboot --when=@<epoch>` (systemd 254 or
    later), which `shutdown -c` still cancels."""
    needed = connection.run("test -e /var/run/reboot-required && echo yes || true", hide=True).stdout.strip()
    if needed != "yes":
        return None
    at, zone = parse_reboot_at(reboot_at)
    if zone is None:
        connection.run(f"shutdown -r {at:%H:%M} 'flightdeck upgrade'", hide=True)
        scheduled = connection.run(SCHEDULED_REBOOT, hide=True, warn=True).stdout.strip()
        return scheduled or f"{at:%H:%M} host time"

    when = next_reboot(utc_now().astimezone(zone), at)
    result = connection.run(
        f"systemctl reboot --when=@{int(when.timestamp())} --message='flightdeck upgrade'", hide=True, warn=True
    )
    if result.exited != 0:
        raise UpgradeError(
            f"could not schedule the reboot for {format_reboot(when, zone)}; a reboot_at with a time zone needs "
            f"systemd 254 or later (Ubuntu 24.04): {result.stderr.strip()}"
        )
    usec = connection.run(SCHEDULED_USEC, hide=True, warn=True).stdout.strip()
    if usec.isdigit():
        when = datetime.fromtimestamp(int(usec) / 1_000_000, zone)
    return format_reboot(when, zone)


def cancel_reboot(connection):
    """Cancel a reboot still pending from an earlier run, so it cannot fire
    in the middle of this run's dpkg when the run starts late. It is
    scheduled again once apt has finished, if the host still needs it."""
    connection.run("shutdown -c", hide=True, warn=True)


def upgrade_ubuntu(host, unit):
    address = host_address(host)
    connection = connect(host)
    check_host(connection, address, host["os"])
    before = installed_packages(connection)
    cancel_reboot(connection)
    log, status = start_upgrade(connection, unit)
    connection.close()

    connection, exit_code = wait_for_status(host, status)
    if exit_code != 0:
        tail = connection.run(f"tail -n 40 {shlex.quote(log)}", hide=True, warn=True).stdout
        message = f"{address}: upgrade failed with exit code {exit_code}, log in {log}:\n{tail}"
        try:
            reboot_at = schedule_reboot(connection, host["reboot_at"])
        except (UnexpectedExit, *CONNECTION_ERRORS) as error:
            message += f"\ncould not schedule the pending reboot again: {error}"
        else:
            if reboot_at:
                message += f"\nthe pending reboot is scheduled again for {reboot_at}"
        raise UpgradeError(message)
    after = installed_packages(connection)
    reboot_at = schedule_reboot(connection, host["reboot_at"])
    connection.run(f"rm -f {STATE_DIR}/{shlex.quote(unit)}.*", hide=True)
    return {"host": address, "packages": package_changes(before, after), "reboot_at": reboot_at}


def routeros_get(connection, expression):
    return connection.run(f":put [{expression}]", hide=True).stdout.strip()


def check_routeros(connection, address):
    platform = routeros_get(connection, "/system resource get platform")
    if platform != "MikroTik":
        raise UpgradeError(f"{address}: manifest says os 'routeros', host reports platform {platform!r}")


def wait_for_routeros_status(connection, address, done, timeout=UPGRADE_TIMEOUT, interval=POLL_INTERVAL):
    """Poll `/system package update`'s status until `done(status)` holds.
    RouterOS reports a failed check or download as a status starting with
    ERROR rather than as a failed command."""
    deadline = time.monotonic() + timeout
    while True:
        status = routeros_get(connection, "/system package update get status")
        if status.upper().startswith("ERROR"):
            raise UpgradeError(f"{address}: {status}")
        if done(status):
            return status
        if time.monotonic() >= deadline:
            raise UpgradeError(f"{address}: RouterOS update still {status!r} after {timeout // 60} minutes")
        time.sleep(interval)


def parse_routeros_clock(date_text, time_text):
    """RouterOS 7.10 and later print the date as 2026-12-26, older versions
    as dec/26/2026. Returns the local datetime and whether it was ISO, so
    the scheduler's start-date can be written back in the same style."""
    if "-" in date_text:
        day = datetime.strptime(date_text, "%Y-%m-%d").date()
        iso = True
    else:
        month, day_of_month, year = date_text.split("/")
        day = datetime(int(year), ROUTEROS_MONTHS.index(month.lower()) + 1, int(day_of_month)).date()
        iso = False
    return datetime.combine(day, clock_time.fromisoformat(time_text)), iso


def format_routeros_date(day, iso):
    if iso:
        return day.isoformat()
    return f"{ROUTEROS_MONTHS[day.month - 1]}/{day.day:02d}/{day.year}"


def remove_routeros_scheduler(connection):
    connection.run(f'/system scheduler remove [find name="{ROUTEROS_SCHEDULER}"]', hide=True)


def routerboard_firmware(connection):
    """The (current, upgrade) RouterBOOT firmware versions, or None on a
    device without RouterBOARD firmware, such as a CHR virtual machine."""
    result = connection.run(":put [/system routerboard get routerboard]", hide=True, warn=True)
    if result.stdout.strip() != "true":
        return None
    return (
        routeros_get(connection, "/system routerboard get current-firmware"),
        routeros_get(connection, "/system routerboard get upgrade-firmware"),
    )


def is_ambiguous(local):
    """Whether this wall-clock time occurs twice in its zone, as during the
    hour repeated when daylight saving time ends."""
    return local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()


def routeros_zone(connection, time_zone):
    """The router's own time zone: its IANA `time-zone-name`, or, when that
    is `manual`, the fixed `gmt-offset`, which RouterOS reports in seconds."""
    try:
        return ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        offset = int(routeros_get(connection, "/system clock get gmt-offset"))
        return timezone(timedelta(seconds=offset))


def schedule_routeros_reboot(connection, reboot_at, on_event=ROUTEROS_REBOOT):
    """Replace any earlier flightdeck reboot with a one-shot scheduler entry
    at the next `reboot_at` that runs `on_event`. The entry is written in
    the router's own date and time, so a `reboot_at` with a zone is
    converted into the router's zone first, date included. Returns the
    scheduled time as text."""
    at, zone = parse_reboot_at(reboot_at)
    now, iso = parse_routeros_clock(
        routeros_get(connection, "/system clock get date"),
        routeros_get(connection, "/system clock get time"),
    )
    time_zone = routeros_get(connection, "/system clock get time-zone-name")
    if zone is None:
        when = next_reboot(now, at)
        scheduled = f"{when:%Y-%m-%d %H:%M} {time_zone}"
    else:
        target = next_reboot(utc_now().astimezone(zone), at)
        local = target.astimezone(routeros_zone(connection, time_zone))
        if is_ambiguous(local):
            raise UpgradeError(
                f"the reboot at {format_reboot(target, zone)} falls on {local:%Y-%m-%d %H:%M}, which the router's clock "
                f"shows twice that night ({time_zone}); its scheduler cannot tell them apart, so no reboot was scheduled"
            )
        when = local.replace(tzinfo=None)
        scheduled = format_reboot(target, zone)
    start_date = format_routeros_date(when.date(), iso)
    remove_routeros_scheduler(connection)
    output = connection.run(
        f"/system scheduler add name={ROUTEROS_SCHEDULER} start-date={start_date} "
        f'start-time={when:%H:%M}:00 interval=0 on-event="{on_event}" comment="flightdeck upgrade"',
        hide=True,
    ).stdout.strip()
    verify_routeros_scheduler(connection, start_date, on_event, output)
    return scheduled


def verify_routeros_scheduler(connection, start_date, on_event, add_output):
    """RouterOS exits 0 over SSH even when a command fails, printing the
    error instead, so read the entry back rather than trusting the exit
    code. Its policy, inherited from the connecting user, must include
    reboot, or the scheduled reboot would fail silently."""
    found = {
        field: routeros_get(connection, f'/system scheduler get [find name="{ROUTEROS_SCHEDULER}"] {field}')
        for field in ("start-date", "on-event", "policy")
    }
    if found["start-date"] != start_date or found["on-event"] != on_event:
        raise UpgradeError(f"could not schedule the reboot: {add_output or found}")
    if "reboot" not in found["policy"].split(";"):
        raise UpgradeError(f"scheduled reboot lacks the reboot policy ({found['policy']}); connect as a full-group user")


def upgrade_routeros(host):
    """Download the newest RouterOS version from the router's configured
    update channel and schedule the reboot that installs it. Once RouterOS
    is current, a RouterBOOT firmware that lags behind it is written by the
    same kind of scheduled entry right before its reboot, so every router
    reboots at most once per night, always at `reboot_at`. Running the
    firmware upgrade from the scheduler also avoids the confirmation
    prompt it shows in an interactive session. Anything scheduled but not
    yet applied is scheduled and reported again on the next run."""
    address = host_address(host)
    connection = connect(host)
    check_routeros(connection, address)
    connection.run("/system package update check-for-updates once", hide=True)
    status = wait_for_routeros_status(connection, address, lambda status: "finding out" not in status.lower())
    installed = routeros_get(connection, "/system package update get installed-version")
    latest = routeros_get(connection, "/system package update get latest-version")
    if not latest:
        raise UpgradeError(f"{address}: RouterOS reported no latest version (status {status!r})")
    if latest == installed:
        firmware = routerboard_firmware(connection)
        if firmware and firmware[0] != firmware[1]:
            reboot_at = schedule_routeros_reboot(connection, host["reboot_at"], ROUTEROS_FIRMWARE_REBOOT)
            return {
                "host": address,
                "packages": [{"name": "routerboot", "before": firmware[0], "after": firmware[1]}],
                "reboot_at": reboot_at,
            }
        remove_routeros_scheduler(connection)
        return {"host": address, "packages": [], "reboot_at": None}

    connection.run("/system package update download", hide=True)
    wait_for_routeros_status(connection, address, lambda status: status.lower().startswith("downloaded"))
    reboot_at = schedule_routeros_reboot(connection, host["reboot_at"])
    return {
        "host": address,
        "packages": [{"name": "routeros", "before": installed, "after": latest}],
        "reboot_at": reboot_at,
    }


def upgrade_host(host, unit):
    """The result also carries the host's `os`, so the notification can
    summarize a long apt package list but keep a router's version line."""
    result = upgrade_routeros(host) if host["os"] == "routeros" else upgrade_ubuntu(host, unit)
    return {**result, "os": host["os"]}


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
        except Exception as error:  # one host must not stop the others
            print(f"error: {address}: {type(error).__name__}: {error}", file=sys.stderr)
            failures.append(address)
            continue
        if result["packages"] or result["reboot_at"]:
            updated.append(result)

    write_github_output("updated", "true" if updated else "false")
    write_github_output("updated_items", json.dumps(updated, separators=(",", ":")))
    write_github_output("failed_hosts", json.dumps(failures, separators=(",", ":")))
    if failures:
        print(f"error: upgrade failed on {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
