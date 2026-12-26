import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ACTION_DIR = Path(__file__).resolve().parents[1]
MODULE_PATH = ACTION_DIR / "upgrade.py"
SPEC = importlib.util.spec_from_file_location("upgrade_entrypoint", MODULE_PATH)
upgrade = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(upgrade)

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
        if command == upgrade.SCHEDULED_REBOOT:
            return SimpleNamespace(stdout="2026-12-27 03:30 CET\n")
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
            },
        )
        self.assertIn(f"rm -f {upgrade.STATE_DIR}/{UNIT}.*", after.commands)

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


if __name__ == "__main__":
    unittest.main()
