import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

ACTION_DIR = Path(__file__).resolve().parents[1]
MODULE_PATH = ACTION_DIR / "upgrade.py"
SPEC = importlib.util.spec_from_file_location("upgrade_entrypoint", MODULE_PATH)
upgrade = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(upgrade)

BERLIN = ZoneInfo("Europe/Berlin")


def clock(hour, minute):
    return upgrade.clock_time(hour, minute)


def utc(*fields):
    return upgrade.datetime(*fields, tzinfo=upgrade.UTC)


UNIT = "flightdeck-upgrade-20261226T000000Z"
STATUS = f"{upgrade.STATE_DIR}/{UNIT}.status"
HOST = {"address": "root@app1.example.com", "os": "ubuntu", "reboot_at": "03:30"}


def dpkg_output(packages):
    return "".join(f"ii \t{name}\t{version}\n" for name, version in packages.items())


class FakeConnection:
    """Stand-in for fabric.Connection. Answers the commands upgrade.py
    sends from a small table instead of opening a real SSH session."""

    def __init__(self, uid="0", os_id="ubuntu", packages=None, status=None, reboot_required=False):
        self.client = SimpleNamespace(set_missing_host_key_policy=lambda policy: None)
        self.commands = []
        self.stdins = []
        self.uid = uid
        self.os_id = os_id
        self.packages = list(packages or [{}])
        self.status = status
        self.reboot_required = reboot_required
        self.scheduled = "2026-12-27 03:30 CET\n"
        self.usec = ""
        self.systemctl_error = None

    def run(self, command, hide=False, in_stream=None, warn=False):
        self.commands.append(command)
        if in_stream is not None:
            self.stdins.append(in_stream.read())
        if command == "id -u":
            return SimpleNamespace(stdout=f"{self.uid}\n")
        if command.startswith(". /etc/os-release"):
            return SimpleNamespace(stdout=f"{self.os_id}\n")
        if command == upgrade.INSTALLED_PACKAGES:
            return SimpleNamespace(stdout=dpkg_output(self.packages.pop(0)))
        if command.startswith("cat ") and command.endswith("2>/dev/null || true"):
            return SimpleNamespace(stdout="" if self.status is None else f"{self.status}\n")
        if command.startswith("test -e /var/run/reboot-required"):
            return SimpleNamespace(stdout="yes\n" if self.reboot_required else "")
        if command.startswith("systemctl reboot --when="):
            if self.systemctl_error:
                return SimpleNamespace(stdout="", stderr=self.systemctl_error, exited=1)
            return SimpleNamespace(stdout="", stderr="", exited=0)
        if command == upgrade.SCHEDULED_USEC:
            return SimpleNamespace(stdout=self.usec)
        if command == upgrade.SCHEDULED_REBOOT:
            return SimpleNamespace(stdout=self.scheduled)
        if command.startswith("tail "):
            return SimpleNamespace(stdout="E: Unable to fetch some archives\n")
        return SimpleNamespace(stdout="")

    def close(self):
        pass


class HostSelectionTest(unittest.TestCase):
    def test_returns_the_address_of_a_string_or_object_host(self):
        self.assertEqual(upgrade.host_address("deploy@host"), "deploy@host")
        self.assertEqual(upgrade.host_address(HOST), "root@app1.example.com")

    def test_only_objects_with_os_opt_in(self):
        hosts = [HOST, {"address": "root@app2.example.com"}, "deploy@app3.example.com"]
        self.assertEqual(upgrade.upgradable_hosts(hosts), [HOST])


class PackageChangesTest(unittest.TestCase):
    def test_parses_only_installed_packages(self):
        fake = FakeConnection()
        fake.packages = [{}]
        output = "ii \topenssl\t3.0.2-1\nrc \told-package\t1.0\nii \tlibc6:amd64\t2.39-0\n"
        with patch.object(fake, "run", return_value=SimpleNamespace(stdout=output)):
            packages = upgrade.installed_packages(fake)
        self.assertEqual(packages, {"openssl": "3.0.2-1", "libc6:amd64": "2.39-0"})

    def test_reports_upgraded_installed_and_removed_packages(self):
        before = {"openssl": "3.0.2-1", "old": "1.0", "same": "2.0"}
        after = {"openssl": "3.0.2-2", "linux-image-6.8.0-52": "6.8.0-52.53", "same": "2.0"}
        self.assertEqual(
            upgrade.package_changes(before, after),
            [
                {"name": "linux-image-6.8.0-52", "before": None, "after": "6.8.0-52.53"},
                {"name": "old", "before": "1.0", "after": None},
                {"name": "openssl", "before": "3.0.2-1", "after": "3.0.2-2"},
            ],
        )


class CheckHostTest(unittest.TestCase):
    def test_rejects_a_non_root_connection(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "needs to connect as root"):
            upgrade.check_host(FakeConnection(uid="1000"), "deploy@host", "ubuntu")

    def test_rejects_an_os_mismatch(self):
        with self.assertRaisesRegex(upgrade.UpgradeError, "host reports 'debian'"):
            upgrade.check_host(FakeConnection(os_id="debian"), "root@host", "ubuntu")


class StartUpgradeTest(unittest.TestCase):
    def test_runs_the_script_in_a_transient_systemd_unit(self):
        fake = FakeConnection()
        log, status = upgrade.start_upgrade(fake, UNIT)

        self.assertEqual(log, f"{upgrade.STATE_DIR}/{UNIT}.log")
        self.assertEqual(status, STATUS)
        self.assertEqual(fake.stdins, [upgrade.UBUNTU_UPGRADE_SCRIPT])
        systemd_run = next(command for command in fake.commands if command.startswith("systemd-run"))
        self.assertIn(f"--unit={UNIT}", systemd_run)
        self.assertIn("--collect", systemd_run)
        self.assertIn(f"{UNIT}.status", systemd_run)

    def test_script_waits_for_the_apt_lock_and_keeps_changed_config_files(self):
        script = upgrade.UBUNTU_UPGRADE_SCRIPT
        self.assertIn("DEBIAN_FRONTEND=noninteractive", script)
        self.assertIn("DPkg::Lock::Timeout=", script)
        self.assertIn("--force-confdef", script)
        self.assertIn("--force-confold", script)
        self.assertIn("full-upgrade", script)


class WaitForStatusTest(unittest.TestCase):
    def test_reconnects_after_a_dropped_connection(self):
        finished = FakeConnection(status=0)
        attempts = [OSError("connection reset"), FakeConnection(status=None), finished]

        def fake_connect(address):
            attempt = attempts.pop(0)
            if isinstance(attempt, Exception):
                raise attempt
            return attempt

        with (
            patch.object(upgrade, "connect", side_effect=fake_connect),
            patch.object(upgrade.time, "sleep") as fake_sleep,
        ):
            connection, exit_code = upgrade.wait_for_status("root@host", STATUS)

        self.assertIs(connection, finished)
        self.assertEqual(exit_code, 0)
        self.assertEqual(fake_sleep.call_count, 2)

    def test_gives_up_after_the_timeout(self):
        with (
            patch.object(upgrade, "connect", return_value=FakeConnection(status=None)),
            patch.object(upgrade.time, "sleep"),
            patch.object(upgrade.time, "monotonic", side_effect=[0, 10, 100]),
            self.assertRaisesRegex(upgrade.UpgradeError, "did not finish"),
        ):
            upgrade.wait_for_status("root@host", STATUS, timeout=60, interval=1)


class ScheduleRebootTest(unittest.TestCase):
    def test_does_nothing_when_no_reboot_is_needed(self):
        fake = FakeConnection(reboot_required=False)
        self.assertIsNone(upgrade.schedule_reboot(fake, "03:30"))
        self.assertFalse(any(command.startswith("shutdown") for command in fake.commands))

    def test_schedules_the_reboot_on_the_host_clock(self):
        fake = FakeConnection(reboot_required=True)
        self.assertEqual(upgrade.schedule_reboot(fake, "03:30"), "2026-12-27 03:30 CET")
        self.assertIn("shutdown -r 03:30 'flightdeck upgrade'", fake.commands)

    def test_schedules_a_zoned_reboot_at_as_an_absolute_moment(self):
        fake = FakeConnection(reboot_required=True)
        fake.usec = f"{int(utc(2026, 12, 28, 4, 0).timestamp()) * 1_000_000}\n"
        with patch.object(upgrade, "utc_now", return_value=utc(2026, 12, 27, 20, 0)):
            scheduled = upgrade.schedule_reboot(fake, "05:00 Europe/Berlin")

        epoch = int(utc(2026, 12, 28, 4, 0).timestamp())
        self.assertIn(f"systemctl reboot --when=@{epoch} --message='flightdeck upgrade'", fake.commands)
        self.assertFalse(any(command.startswith("shutdown -r") for command in fake.commands))
        self.assertEqual(scheduled, "2026-12-28 05:00 Europe/Berlin")

    def test_keeps_the_moment_while_the_hosts_clock_falls_back(self):
        # 00:45 UTC on 2027-10-31 is 02:45 CEST in Berlin; 01:30 UTC is 45 minutes
        # later but reads 02:30 CET, which a host-clock `shutdown -r 02:30` would
        # take for tomorrow.
        fake = FakeConnection(reboot_required=True)
        with patch.object(upgrade, "utc_now", return_value=utc(2027, 10, 31, 0, 45)):
            scheduled = upgrade.schedule_reboot(fake, "01:30 UTC")

        epoch = int(utc(2027, 10, 31, 1, 30).timestamp())
        self.assertIn(f"systemctl reboot --when=@{epoch} --message='flightdeck upgrade'", fake.commands)
        self.assertEqual(scheduled, "2027-10-31 01:30 UTC")

    def test_explains_that_a_zoned_reboot_at_needs_a_recent_systemd(self):
        fake = FakeConnection(reboot_required=True)
        fake.systemctl_error = "systemctl: unrecognized option '--when=@1798430400'"
        with (
            patch.object(upgrade, "utc_now", return_value=utc(2026, 12, 27, 20, 0)),
            self.assertRaisesRegex(upgrade.UpgradeError, "needs systemd 254 or later(.|\n)*unrecognized option"),
        ):
            upgrade.schedule_reboot(fake, "05:00 Europe/Berlin")

    def test_falls_back_to_reboot_at_when_the_scheduled_time_cannot_be_read(self):
        fake = FakeConnection(reboot_required=True)
        fake.scheduled = ""
        self.assertEqual(upgrade.schedule_reboot(fake, "03:30"), "03:30 host time")


class UpgradeHostTest(unittest.TestCase):
    def test_reports_changed_packages_and_the_scheduled_reboot(self):
        before = FakeConnection(packages=[{"openssl": "3.0.2-1"}])
        after = FakeConnection(packages=[{"openssl": "3.0.2-2"}], status=0, reboot_required=True)
        with (
            patch.object(upgrade, "connect", return_value=before),
            patch.object(upgrade, "wait_for_status", return_value=(after, 0)),
        ):
            result = upgrade.upgrade_host(HOST, UNIT)

        self.assertEqual(
            result,
            {
                "host": "root@app1.example.com",
                "packages": [{"name": "openssl", "before": "3.0.2-1", "after": "3.0.2-2"}],
                "reboot_at": "2026-12-27 03:30 CET",
                "os": "ubuntu",
            },
        )
        self.assertIn(f"rm -f {upgrade.STATE_DIR}/{UNIT}.*", after.commands)

    def test_cancels_a_pending_reboot_before_starting_apt(self):
        before = FakeConnection()
        after = FakeConnection(status=0)
        with (
            patch.object(upgrade, "connect", return_value=before),
            patch.object(upgrade, "wait_for_status", return_value=(after, 0)),
        ):
            upgrade.upgrade_host(HOST, UNIT)

        cancel = before.commands.index("shutdown -c")
        start = next(index for index, command in enumerate(before.commands) if command.startswith("systemd-run"))
        self.assertLess(cancel, start)

    def test_fails_with_the_log_tail_when_apt_fails(self):
        before = FakeConnection()
        after = FakeConnection(status=100)
        with (
            patch.object(upgrade, "connect", return_value=before),
            patch.object(upgrade, "wait_for_status", return_value=(after, 100)),
            self.assertRaisesRegex(upgrade.UpgradeError, "exit code 100(.|\n)*Unable to fetch"),
        ):
            upgrade.upgrade_host(HOST, UNIT)
        self.assertFalse(any(command.startswith("rm -f") for command in after.commands))

    def test_schedules_a_pending_reboot_again_when_apt_fails(self):
        before = FakeConnection()
        after = FakeConnection(status=100, reboot_required=True)
        with (
            patch.object(upgrade, "connect", return_value=before),
            patch.object(upgrade, "wait_for_status", return_value=(after, 100)),
            self.assertRaisesRegex(upgrade.UpgradeError, "scheduled again for 2026-12-27 03:30 CET"),
        ):
            upgrade.upgrade_host(HOST, UNIT)
        self.assertIn("shutdown -r 03:30 'flightdeck upgrade'", after.commands)


ROUTER = {"address": "admin@192.168.88.1", "os": "routeros", "reboot_at": "04:00", "via": "root@100.75.53.13"}


class FakeRouter:
    """Stand-in for a RouterOS SSH session. `statuses` is consumed one
    value per status poll; the rest answers `:put [...]` reads."""

    def __init__(
        self,
        installed="7.16.1",
        latest="7.16.2",
        statuses=None,
        date="2026-12-26",
        time="21:30:00",
        routerboard="true",
        firmware=("7.16.1", "7.16.1"),
    ):
        self.client = SimpleNamespace(set_missing_host_key_policy=lambda policy: None)
        self.commands = []
        self.scheduler = {}
        self.scheduler_policy = "ftp;reboot;read;write;policy;test;password;sniff;sensitive;romon"
        self.statuses = list(statuses or ["finding out latest version...", "New version is available"])
        self.values = {
            "/system resource get platform": "MikroTik",
            "/system package update get installed-version": installed,
            "/system package update get latest-version": latest,
            "/system clock get date": date,
            "/system clock get time": time,
            "/system clock get time-zone-name": "Europe/Berlin",
            "/system clock get gmt-offset": "3600",
            "/system routerboard get routerboard": routerboard,
            "/system routerboard get current-firmware": firmware[0],
            "/system routerboard get upgrade-firmware": firmware[1],
        }

    def run(self, command, hide=False, in_stream=None, warn=False):
        self.commands.append(command)
        if command.startswith("/system scheduler add "):
            fields = dict(re.findall(r'([a-z-]+)=("[^"]*"|\S+)', command))
            self.scheduler = {key: value.strip('"') for key, value in fields.items()}
            return SimpleNamespace(stdout="")
        if command.startswith(':put [/system scheduler get [find name="flightdeck-upgrade"] '):
            field = command.rsplit(" ", 1)[1][:-1]
            if field == "policy":
                return SimpleNamespace(stdout=self.scheduler_policy + "\r\n")
            return SimpleNamespace(stdout=self.scheduler.get(field, "") + "\r\n")
        if command == ":put [/system package update get status]":
            return SimpleNamespace(stdout=self.statuses.pop(0) + "\r\n")
        if command.startswith(":put ["):
            return SimpleNamespace(stdout=self.values[command[6:-1]] + "\r\n")
        return SimpleNamespace(stdout="")


class ConnectTest(unittest.TestCase):
    def test_connects_through_the_via_jump_host(self):
        with patch.object(upgrade, "Connection") as fake_connection:
            upgrade.connect(ROUTER)
        self.assertEqual(fake_connection.call_args_list[0].args, ("root@100.75.53.13",))
        self.assertEqual(fake_connection.call_args_list[1].args, ("admin@192.168.88.1",))
        self.assertIs(fake_connection.call_args_list[1].kwargs["gateway"], fake_connection.return_value)

    def test_connects_directly_without_via(self):
        with patch.object(upgrade, "Connection") as fake_connection:
            upgrade.connect(HOST)
        self.assertIsNone(fake_connection.call_args.kwargs["gateway"])


class RouterOSClockTest(unittest.TestCase):
    def test_parses_the_iso_date_of_routeros_7_10_and_later(self):
        now, iso = upgrade.parse_routeros_clock("2026-12-26", "21:30:05")
        self.assertEqual(now, upgrade.datetime(2026, 12, 26, 21, 30, 5))
        self.assertTrue(iso)

    def test_parses_the_older_month_name_date(self):
        now, iso = upgrade.parse_routeros_clock("dec/26/2026", "21:30:05")
        self.assertEqual(now, upgrade.datetime(2026, 12, 26, 21, 30, 5))
        self.assertFalse(iso)
        self.assertEqual(upgrade.format_routeros_date(now.date(), iso), "dec/26/2026")

    def test_next_reboot_is_today_when_still_ahead_otherwise_tomorrow(self):
        now = upgrade.datetime(2026, 12, 26, 2, 0)
        self.assertEqual(upgrade.next_reboot(now, clock(4, 0)), upgrade.datetime(2026, 12, 26, 4, 0))
        self.assertEqual(upgrade.next_reboot(now, clock(1, 30)), upgrade.datetime(2026, 12, 27, 1, 30))
        self.assertEqual(upgrade.next_reboot(upgrade.datetime(2026, 12, 31, 23, 0), clock(4, 0)).date().isoformat(), "2027-01-01")


class RebootAtTimeZoneTest(unittest.TestCase):
    def test_parses_host_time_and_a_zone(self):
        self.assertEqual(upgrade.parse_reboot_at("03:30"), (clock(3, 30), None))
        self.assertEqual(upgrade.parse_reboot_at("05:00 Europe/Berlin"), (clock(5, 0), ZoneInfo("Europe/Berlin")))

    def test_next_reboot_in_a_zone_counts_from_that_zones_date(self):
        now = utc(2026, 12, 27, 23, 30).astimezone(BERLIN)
        when = upgrade.next_reboot(now, clock(5, 0))
        self.assertEqual(when.astimezone(upgrade.UTC), utc(2026, 12, 28, 4, 0))

    def test_a_time_skipped_by_daylight_saving_moves_forward_by_the_gap(self):
        now = utc(2027, 3, 27, 12, 0).astimezone(BERLIN)
        when = upgrade.next_reboot(now, clock(2, 30))
        self.assertEqual(when.astimezone(upgrade.UTC), utc(2027, 3, 28, 1, 30))
        self.assertEqual(f"{when:%H:%M}", "03:30")

    def test_a_time_repeated_by_daylight_saving_takes_its_first_occurrence(self):
        now = utc(2027, 10, 30, 12, 0).astimezone(BERLIN)
        when = upgrade.next_reboot(now, clock(2, 30))
        self.assertEqual(when.astimezone(upgrade.UTC), utc(2027, 10, 31, 0, 30))

    def test_follows_daylight_saving_in_the_requested_zone(self):
        winter = upgrade.next_reboot(utc(2027, 1, 10, 12, 0).astimezone(BERLIN), clock(5, 0))
        summer = upgrade.next_reboot(utc(2027, 7, 10, 12, 0).astimezone(BERLIN), clock(5, 0))
        self.assertEqual(winter.astimezone(upgrade.UTC).hour, 4)
        self.assertEqual(summer.astimezone(upgrade.UTC).hour, 3)


class UpgradeRouterOSTest(unittest.TestCase):
    def test_downloads_the_new_version_and_schedules_the_installing_reboot(self):
        router = FakeRouter(
            statuses=[
                "finding out latest version...",
                "New version is available",
                "downloading",
                "Downloaded, please reboot router to upgrade it",
            ]
        )
        with patch.object(upgrade, "connect", return_value=router), patch.object(upgrade.time, "sleep"):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual(
            result,
            {
                "host": "admin@192.168.88.1",
                "packages": [{"name": "routeros", "before": "7.16.1", "after": "7.16.2"}],
                "reboot_at": "2026-12-27 04:00 Europe/Berlin",
                "os": "routeros",
            },
        )
        self.assertIn("/system package update download", router.commands)
        self.assertIn('/system scheduler remove [find name="flightdeck-upgrade"]', router.commands)
        self.assertIn(
            "/system scheduler add name=flightdeck-upgrade start-date=2026-12-27 start-time=04:00:00 "
            'interval=0 on-event="/system scheduler remove [find name=flightdeck-upgrade]; /system reboot" '
            'comment="flightdeck upgrade"',
            router.commands,
        )

    def test_writes_the_start_date_in_the_routers_own_date_style(self):
        router = FakeRouter(date="dec/26/2026", time="01:00:00", statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        with patch.object(upgrade, "connect", return_value=router), patch.object(upgrade.time, "sleep"):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual(result["reboot_at"], "2026-12-26 04:00 Europe/Berlin")
        self.assertTrue(any("start-date=dec/26/2026 " in command for command in router.commands))

    def _schedule_zoned(self, router, reboot_at, now):
        host = {**ROUTER, "reboot_at": reboot_at}
        with (
            patch.object(upgrade, "connect", return_value=router),
            patch.object(upgrade.time, "sleep"),
            patch.object(upgrade, "utc_now", return_value=now),
        ):
            return upgrade.upgrade_host(host, UNIT)

    def test_converts_a_zoned_reboot_at_into_the_routers_clock(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        result = self._schedule_zoned(router, "04:00 UTC", utc(2026, 12, 27, 21, 0))

        self.assertEqual(result["reboot_at"], "2026-12-28 04:00 UTC")
        self.assertEqual((router.scheduler["start-date"], router.scheduler["start-time"]), ("2026-12-28", "05:00:00"))

    def test_moves_the_routers_date_when_the_conversion_crosses_midnight(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        result = self._schedule_zoned(router, "23:30 UTC", utc(2026, 12, 27, 12, 0))

        self.assertEqual(result["reboot_at"], "2026-12-27 23:30 UTC")
        self.assertEqual((router.scheduler["start-date"], router.scheduler["start-time"]), ("2026-12-28", "00:30:00"))

    def test_uses_the_fixed_offset_of_a_router_with_a_manual_zone(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        router.values["/system clock get time-zone-name"] = "manual"
        router.values["/system clock get gmt-offset"] = "-18000"
        result = self._schedule_zoned(router, "04:00 Europe/Berlin", utc(2026, 12, 27, 12, 0))

        self.assertEqual(result["reboot_at"], "2026-12-28 04:00 Europe/Berlin")
        self.assertEqual((router.scheduler["start-date"], router.scheduler["start-time"]), ("2026-12-27", "22:00:00"))

    def test_refuses_a_time_the_routers_clock_shows_twice(self):
        # 00:30 and 01:30 UTC on 2027-10-31 both read 02:30 in Berlin.
        for reboot_at in ("00:30 UTC", "01:30 UTC"):
            with self.subTest(reboot_at=reboot_at):
                router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
                with self.assertRaisesRegex(upgrade.UpgradeError, "shows twice"):
                    self._schedule_zoned(router, reboot_at, utc(2027, 10, 30, 12, 0))
                self.assertFalse(any(command.startswith("/system scheduler") for command in router.commands))

    def test_schedules_the_hour_after_the_routers_clock_falls_back(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        result = self._schedule_zoned(router, "02:30 UTC", utc(2027, 10, 30, 12, 0))

        self.assertEqual(result["reboot_at"], "2027-10-31 02:30 UTC")
        self.assertEqual((router.scheduler["start-date"], router.scheduler["start-time"]), ("2027-10-31", "03:30:00"))

    def test_does_nothing_but_clean_up_when_already_up_to_date(self):
        router = FakeRouter(latest="7.16.1", statuses=["System is already up to date"])
        with patch.object(upgrade, "connect", return_value=router):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual(result, {"host": "admin@192.168.88.1", "packages": [], "reboot_at": None, "os": "routeros"})
        self.assertNotIn("/system package update download", router.commands)
        self.assertFalse(any(command.startswith("/system scheduler add") for command in router.commands))
        self.assertIn('/system scheduler remove [find name="flightdeck-upgrade"]', router.commands)

    def test_schedules_a_firmware_upgrade_once_routeros_is_current(self):
        router = FakeRouter(latest="7.16.1", statuses=["System is already up to date"], firmware=("7.15.3", "7.16.1"))
        with patch.object(upgrade, "connect", return_value=router):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual(
            result,
            {
                "host": "admin@192.168.88.1",
                "packages": [{"name": "routerboot", "before": "7.15.3", "after": "7.16.1"}],
                "reboot_at": "2026-12-27 04:00 Europe/Berlin",
                "os": "routeros",
            },
        )
        self.assertNotIn("/system package update download", router.commands)
        self.assertIn(
            "/system scheduler add name=flightdeck-upgrade start-date=2026-12-27 start-time=04:00:00 interval=0 "
            'on-event="/system scheduler remove [find name=flightdeck-upgrade]; /system routerboard upgrade; '
            ':delay 10s; /system reboot" comment="flightdeck upgrade"',
            router.commands,
        )
        self.assertNotIn("/system routerboard upgrade", router.commands)

    def test_leaves_the_firmware_for_after_a_pending_routeros_upgrade(self):
        router = FakeRouter(
            statuses=["New version is available", "Downloaded, please reboot router to upgrade it"],
            firmware=("7.15.3", "7.16.1"),
        )
        with patch.object(upgrade, "connect", return_value=router), patch.object(upgrade.time, "sleep"):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual([package["name"] for package in result["packages"]], ["routeros"])
        self.assertTrue(any(f'on-event="{upgrade.ROUTEROS_REBOOT}"' in command for command in router.commands))

    def test_skips_firmware_on_a_device_without_routerboard(self):
        router = FakeRouter(latest="7.16.1", statuses=["System is already up to date"], routerboard="false")
        with patch.object(upgrade, "connect", return_value=router):
            result = upgrade.upgrade_host(ROUTER, UNIT)

        self.assertEqual(result["packages"], [])
        self.assertFalse(any(command.startswith("/system scheduler add") for command in router.commands))

    def test_fails_when_routeros_rejects_the_scheduler_entry(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        original_run = router.run

        def rejecting_run(command, **kwargs):
            if command.startswith("/system scheduler add "):
                router.commands.append(command)
                return SimpleNamespace(stdout="invalid date (/system/scheduler/add (start-date); line 1)\r\n")
            return original_run(command, **kwargs)

        router.run = rejecting_run
        with (
            patch.object(upgrade, "connect", return_value=router),
            patch.object(upgrade.time, "sleep"),
            self.assertRaisesRegex(upgrade.UpgradeError, "could not schedule the reboot: invalid date"),
        ):
            upgrade.upgrade_host(ROUTER, UNIT)

    def test_fails_when_the_scheduler_entry_cannot_reboot(self):
        router = FakeRouter(statuses=["New version is available", "Downloaded, please reboot router to upgrade it"])
        router.scheduler_policy = "read;write;test"
        with (
            patch.object(upgrade, "connect", return_value=router),
            patch.object(upgrade.time, "sleep"),
            self.assertRaisesRegex(upgrade.UpgradeError, "lacks the reboot policy"),
        ):
            upgrade.upgrade_host(ROUTER, UNIT)

    def test_fails_when_no_latest_version_is_reported(self):
        router = FakeRouter(latest="", statuses=["System is already up to date"])
        with patch.object(upgrade, "connect", return_value=router), self.assertRaisesRegex(upgrade.UpgradeError, "no latest version"):
            upgrade.upgrade_host(ROUTER, UNIT)
        self.assertFalse(any(command.startswith("/system scheduler remove") for command in router.commands))

    def test_fails_on_an_error_status(self):
        router = FakeRouter(statuses=["ERROR: could not resolve dns name"])
        with patch.object(upgrade, "connect", return_value=router), self.assertRaisesRegex(upgrade.UpgradeError, "could not resolve"):
            upgrade.upgrade_host(ROUTER, UNIT)

    def test_rejects_a_host_that_is_not_a_mikrotik(self):
        router = FakeRouter()
        router.values["/system resource get platform"] = "Linux"
        with patch.object(upgrade, "connect", return_value=router), self.assertRaisesRegex(upgrade.UpgradeError, "platform 'Linux'"):
            upgrade.upgrade_host(ROUTER, UNIT)


class MainTest(unittest.TestCase):
    def _run_main(self, directory, manifest_text):
        manifest_path = Path(directory) / "mainframe.yml"
        manifest_path.write_text(manifest_text)
        output_path = Path(directory) / "outputs"
        config = {"target_manifest": str(manifest_path)}
        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(config))),
            patch.dict(os.environ, {"GITHUB_OUTPUT": str(output_path)}),
        ):
            exit_code = upgrade.main()
        return exit_code, output_path.read_text()

    def test_skips_a_target_without_opted_in_hosts(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(upgrade, "upgrade_host") as fake_upgrade_host,
        ):
            exit_code, outputs = self._run_main(directory, "hosts: [deploy@host, {address: root@other}]\n")

        fake_upgrade_host.assert_not_called()
        self.assertEqual(exit_code, 0)
        self.assertIn("updated=false\n", outputs)
        self.assertIn("updated_items=[]\n", outputs)
        self.assertIn("failed_hosts=[]\n", outputs)
        self.assertIn("target_name=mainframe\n", outputs)

    def test_reports_only_hosts_where_something_changed(self):
        manifest = (
            "hosts:\n"
            "  - {address: root@app1, os: ubuntu, reboot_at: \"03:30\"}\n"
            "  - {address: root@app2, os: ubuntu, reboot_at: \"04:30\"}\n"
            "  - deploy@app3\n"
        )
        results = [
            {"host": "root@app1", "packages": [], "reboot_at": None},
            {"host": "root@app2", "packages": [], "reboot_at": "2026-12-27 04:30 CET"},
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(upgrade, "upgrade_host", side_effect=results) as fake_upgrade_host,
        ):
            exit_code, outputs = self._run_main(directory, manifest)

        self.assertEqual(fake_upgrade_host.call_count, 2)
        self.assertEqual(exit_code, 0)
        self.assertIn("updated=true\n", outputs)
        items = json.loads(outputs.split("updated_items=")[1].splitlines()[0])
        self.assertEqual(items, [results[1]])

    def test_upgrades_remaining_hosts_and_fails_after_an_error(self):
        manifest = (
            "hosts:\n"
            "  - {address: root@app1, os: ubuntu, reboot_at: \"03:30\"}\n"
            "  - {address: root@app2, os: ubuntu, reboot_at: \"04:30\"}\n"
        )
        results = [
            upgrade.UpgradeError("root@app1: upgrade failed"),
            {"host": "root@app2", "packages": [{"name": "curl", "before": "1", "after": "2"}], "reboot_at": None},
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(upgrade, "upgrade_host", side_effect=results),
        ):
            exit_code, outputs = self._run_main(directory, manifest)

        self.assertEqual(exit_code, 1)
        self.assertIn("updated=true\n", outputs)
        self.assertIn("root@app2", outputs)
        self.assertIn('failed_hosts=["root@app1"]\n', outputs)

    def test_an_unexpected_error_on_one_host_does_not_stop_the_others(self):
        manifest = (
            "hosts:\n"
            "  - {address: admin@router, os: routeros, reboot_at: \"04:00\"}\n"
            "  - {address: root@app2, os: ubuntu, reboot_at: \"04:30\"}\n"
        )
        results = [
            ValueError("time data 'garbage' does not match format '%Y-%m-%d'"),
            {"host": "root@app2", "packages": [], "reboot_at": "2026-12-27 04:30 CET"},
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(upgrade, "upgrade_host", side_effect=results) as fake_upgrade_host,
        ):
            exit_code, outputs = self._run_main(directory, manifest)

        self.assertEqual(fake_upgrade_host.call_count, 2)
        self.assertEqual(exit_code, 1)
        self.assertIn("updated=true\n", outputs)
        self.assertIn('failed_hosts=["admin@router"]\n', outputs)


if __name__ == "__main__":
    unittest.main()
