import importlib.util
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "load-targets-matrix.py"
SPEC = importlib.util.spec_from_file_location("load_targets_matrix", MODULE_PATH)
load_targets_matrix = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(load_targets_matrix)


HEIMDALL = """\
app_refs: [rubykatzen/flightdeck@latest]
apps:
  traefik: {}
hosts: [root@100.75.53.13]
ssh_private_key_secret: DEPLOY_SSH_PRIVATE_KEY
sops_age_key_secret: HEIMDALL_AGE_PRIVATE_KEY
"""

MAINFRAME = """\
app_refs: [rubykatzen/flightdeck@latest, owner/extra-apps@latest]
apps:
  rybbit: {}
hosts: [deploy@app1.example.com, deploy@app2.example.com]
path: ~/flightdeck
ssh_private_key_secret: DEPLOY_SSH_PRIVATE_KEY
sops_age_key_secret: MAINFRAME_AGE_PRIVATE_KEY
"""


class LoadTargetsMatrixTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.directory = Path(self.temporary_directory.name)
        (self.directory / "heimdall.yml").write_text(HEIMDALL)
        (self.directory / "mainframe.yml").write_text(MAINFRAME)

    def test_builds_matrix_from_all_manifests(self):
        matrix = load_targets_matrix.build_matrix(self.directory)
        self.assertEqual(
            sorted(item["name"] for item in matrix["include"]),
            ["heimdall", "mainframe"],
        )

    def test_merges_manifest_fields_with_name_and_manifest(self):
        matrix = load_targets_matrix.build_matrix(self.directory)
        item = next(item for item in matrix["include"] if item["name"] == "heimdall")
        self.assertEqual(item["manifest"], str(self.directory / "heimdall.yml"))
        self.assertEqual(item["hosts"], ["root@100.75.53.13"])
        self.assertEqual(item["ssh_private_key_secret"], "DEPLOY_SSH_PRIVATE_KEY")
        self.assertEqual(item["sops_age_key_secret"], "HEIMDALL_AGE_PRIVATE_KEY")

    def test_rejects_empty_directory(self):
        empty = self.directory / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "no manifests found"):
            load_targets_matrix.build_matrix(empty)

    def test_rejects_invalid_manifest_filename(self):
        (self.directory / "Heimdall_Prod.yml").write_text(HEIMDALL)
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "invalid manifest filename"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_duplicate_manifest_name(self):
        (self.directory / "heimdall.yaml").write_text(HEIMDALL)
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "duplicate manifest name"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_non_mapping_manifest(self):
        (self.directory / "heimdall.yml").write_text("- one\n- two\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must contain a YAML mapping"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_duplicate_yaml_key(self):
        (self.directory / "heimdall.yml").write_text("hosts: [one]\nhosts: [two]\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "duplicate YAML key"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_missing_hosts(self):
        (self.directory / "heimdall.yml").write_text(HEIMDALL.replace("hosts: [root@100.75.53.13]\n", ""))
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set hosts"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_missing_app_refs(self):
        (self.directory / "heimdall.yml").write_text(
            HEIMDALL.replace("app_refs: [rubykatzen/flightdeck@latest]\n", "")
        )
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set app_refs"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_missing_apps(self):
        (self.directory / "heimdall.yml").write_text(HEIMDALL.replace("apps:\n  traefik: {}\n", ""))
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set apps"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_missing_ssh_private_key_secret(self):
        (self.directory / "heimdall.yml").write_text(
            HEIMDALL.replace("ssh_private_key_secret: DEPLOY_SSH_PRIVATE_KEY\n", "")
        )
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set ssh_private_key_secret"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_missing_sops_age_key_secret(self):
        (self.directory / "heimdall.yml").write_text(
            HEIMDALL.replace("sops_age_key_secret: HEIMDALL_AGE_PRIVATE_KEY\n", "")
        )
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set sops_age_key_secret"):
            load_targets_matrix.build_matrix(self.directory)

    def _write_hosts(self, hosts_yaml):
        (self.directory / "heimdall.yml").write_text(
            HEIMDALL.replace("hosts: [root@100.75.53.13]\n", hosts_yaml)
        )

    def test_accepts_host_objects_alongside_strings(self):
        self._write_hosts(
            "hosts:\n"
            "  - address: root@app1.example.com\n"
            "    os: ubuntu\n"
            '    reboot_at: "03:30"\n'
            "  - address: root@app2.example.com\n"
            "  - deploy@app3.example.com\n"
        )
        matrix = load_targets_matrix.build_matrix(self.directory)
        item = next(item for item in matrix["include"] if item["name"] == "heimdall")
        self.assertEqual(
            item["hosts"],
            [
                {"address": "root@app1.example.com", "os": "ubuntu", "reboot_at": "03:30"},
                {"address": "root@app2.example.com"},
                "deploy@app3.example.com",
            ],
        )

    def test_rejects_host_object_without_address(self):
        self._write_hosts("hosts:\n  - os: ubuntu\n    reboot_at: \"03:30\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, r"hosts\[0\] must set address"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_unknown_host_fields(self):
        self._write_hosts("hosts:\n  - address: root@host\n    port: 2222\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "unknown fields: port"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_unsupported_os(self):
        self._write_hosts("hosts:\n  - address: root@host\n    os: windows\n    reboot_at: \"03:30\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "os must be one of: ubuntu, routeros"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_os_without_reboot_at(self):
        self._write_hosts("hosts:\n  - address: root@host\n    os: ubuntu\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set reboot_at"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_unquoted_reboot_at_parsed_by_yaml_as_a_number(self):
        self._write_hosts("hosts:\n  - address: root@host\n    os: ubuntu\n    reboot_at: 14:30\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "quoted"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_out_of_range_reboot_at(self):
        self._write_hosts("hosts:\n  - address: root@host\n    os: ubuntu\n    reboot_at: \"24:00\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set reboot_at"):
            load_targets_matrix.build_matrix(self.directory)

    def test_accepts_reboot_at_with_an_iana_time_zone(self):
        self._write_hosts("hosts:\n  - address: root@host\n    os: ubuntu\n    reboot_at: \"05:00 Europe/Berlin\"\n")
        matrix = load_targets_matrix.build_matrix(self.directory)
        item = next(item for item in matrix["include"] if item["name"] == "heimdall")
        self.assertEqual(item["hosts"][0]["reboot_at"], "05:00 Europe/Berlin")

    def test_rejects_an_unknown_time_zone(self):
        for zone in ("Mars/Base", "+01:00", "europe/berlin", "../etc/passwd"):
            with self.subTest(zone=zone):
                self._write_hosts(f"hosts:\n  - address: root@host\n    os: ubuntu\n    reboot_at: \"05:00 {zone}\"\n")
                with self.assertRaisesRegex(load_targets_matrix.ManifestError, "unknown time zone"):
                    load_targets_matrix.build_matrix(self.directory)

    def test_rejects_a_malformed_reboot_at_with_a_zone(self):
        for value in ("5:00 Europe/Berlin", "05:00  Europe/Berlin", "05:00 Europe/Berlin extra", "Europe/Berlin 05:00"):
            with self.subTest(value=value):
                self._write_hosts(f"hosts:\n  - address: root@host\n    os: ubuntu\n    reboot_at: \"{value}\"\n")
                with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set reboot_at"):
                    load_targets_matrix.build_matrix(self.directory)

    def test_rejects_reboot_at_without_os(self):
        self._write_hosts("hosts:\n  - address: root@host\n    reboot_at: \"03:30\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "reboot_at without os"):
            load_targets_matrix.build_matrix(self.directory)

    def test_accepts_a_host_reached_through_a_jump_host(self):
        self._write_hosts("hosts:\n  - address: root@10.0.0.5\n    via: root@bastion.example.com\n")
        matrix = load_targets_matrix.build_matrix(self.directory)
        item = next(item for item in matrix["include"] if item["name"] == "heimdall")
        self.assertEqual(item["hosts"], [{"address": "root@10.0.0.5", "via": "root@bastion.example.com"}])

    def test_rejects_an_empty_via(self):
        self._write_hosts("hosts:\n  - address: root@host\n    via: \"\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set via"):
            load_targets_matrix.build_matrix(self.directory)

    def test_accepts_an_upgrade_only_target_without_apps(self):
        (self.directory / "routers.yml").write_text(
            "hosts:\n"
            "  - address: admin@192.168.88.1\n"
            "    os: routeros\n"
            '    reboot_at: "04:00"\n'
            "    via: root@100.75.53.13\n"
            "ssh_private_key_secret: ROUTERS_SSH_PRIVATE_KEY\n"
        )
        matrix = load_targets_matrix.build_matrix(self.directory)
        item = next(item for item in matrix["include"] if item["name"] == "routers")
        self.assertNotIn("apps", item)
        self.assertNotIn("sops_age_key_secret", item)

    def test_rejects_a_target_without_apps_whose_host_is_not_upgraded(self):
        (self.directory / "routers.yml").write_text(
            "hosts: [admin@192.168.88.1]\nssh_private_key_secret: ROUTERS_SSH_PRIVATE_KEY\n"
        )
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "has no apps, so every host must set os"):
            load_targets_matrix.build_matrix(self.directory)

    def test_still_requires_every_app_field_once_one_is_set(self):
        (self.directory / "routers.yml").write_text(
            "apps:\n  traefik: {}\n"
            "hosts:\n  - {address: root@host, os: ubuntu, reboot_at: \"04:00\"}\n"
            "ssh_private_key_secret: KEY\n"
        )
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "must set app_refs"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_routeros_hosts_in_a_target_with_apps(self):
        self._write_hosts("hosts:\n  - address: admin@router\n    os: routeros\n    reboot_at: \"04:00\"\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "cannot use os routeros"):
            load_targets_matrix.build_matrix(self.directory)

    def test_rejects_non_string_non_object_host(self):
        self._write_hosts("hosts: [42]\n")
        with self.assertRaisesRegex(load_targets_matrix.ManifestError, "string or an object"):
            load_targets_matrix.build_matrix(self.directory)


if __name__ == "__main__":
    unittest.main()
