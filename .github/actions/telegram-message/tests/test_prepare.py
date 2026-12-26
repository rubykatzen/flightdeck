import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ACTION_DIR = Path(__file__).resolve().parents[1]
MODULE_PATH = ACTION_DIR / "prepare.py"
SPEC = importlib.util.spec_from_file_location("prepare_telegram_operation_message", MODULE_PATH)
prepare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)


class FormatMessageTest(unittest.TestCase):
    def test_formats_deploy_header(self):
        message = prepare.format_message(
            "dupmachine/flightdeck",
            "deploy",
            "mainframe",
            "https://github.com/dupmachine/flightdeck/actions/runs/123",
        )

        self.assertEqual(
            message,
            "*dupmachine/flightdeck* • "
            "[deploy](https://github.com/dupmachine/flightdeck/actions/runs/123) completed • "
            "*mainframe*",
        )

    def test_groups_renovated_apps_by_host(self):
        message = prepare.format_message(
            "dupmachine/flightdeck",
            "renovate",
            "hawkeye",
            "https://github.com/dupmachine/flightdeck/actions/runs/123",
            [
                {"app": "gatus", "host": "root@100.75.50.2"},
                {"app": "yamtrack", "host": "root@100.75.50.2"},
                {"app": "sure", "host": "deploy@app2.example.com"},
            ],
        )

        self.assertEqual(
            message,
            "*dupmachine/flightdeck* • "
            "[renovate](https://github.com/dupmachine/flightdeck/actions/runs/123) completed • "
            "*hawkeye*\n"
            "*root@100\\.75\\.50\\.2*\n"
            "• gatus\n"
            "• yamtrack\n\n"
            "*deploy@app2\\.example\\.com*\n"
            "• sure",
        )

    def test_escapes_dynamic_markdown(self):
        message = prepare.format_message(
            "owner/repo_test",
            "deploy-now",
            "prod.main",
            "https://example.com/run/1)",
            [{"app": "api_v2", "host": "root@host.example"}],
        )

        self.assertEqual(
            message,
            "*owner/repo\\_test* • [deploy\\-now](https://example.com/run/1\\)) completed • "
            "*prod\\.main*\n*root@host\\.example*\n• api\\_v2",
        )

    def test_formats_image_version_transition(self):
        message = prepare.format_message(
            "owner/repo",
            "renovate",
            "target",
            "https://example.com",
            [
                {
                    "app": "gatus",
                    "host": "root@host",
                    "changes": [
                        {
                            "service": "gatus",
                            "image": "twinproduction/gatus:latest",
                            "before": {"id": "sha256:old", "version": "5.21.0"},
                            "after": {"id": "sha256:new", "version": "5.22.0"},
                        }
                    ],
                }
            ],
        )

        self.assertIn("• gatus • gatus: 5\\.21\\.0 → 5\\.22\\.0", message)

    def test_formats_each_changed_service_on_its_own_line(self):
        message = prepare.format_message(
            "owner/repo",
            "renovate",
            "target",
            "https://example.com",
            [
                {
                    "app": "rybbit",
                    "host": "root@host",
                    "changes": [
                        {
                            "service": "client",
                            "image": "ghcr.io/rybbit-io/rybbit-client:latest",
                            "before": {"id": "sha256:client-old", "version": "1.6.0"},
                            "after": {"id": "sha256:client-new", "version": "1.6.1"},
                        },
                        {
                            "service": "backend",
                            "image": "ghcr.io/rybbit-io/rybbit-backend:latest",
                            "before": {"id": "sha256:backend-old", "version": "1.6.0"},
                            "after": {"id": "sha256:backend-new", "version": "1.6.1"},
                        },
                    ],
                }
            ],
        )

        self.assertIn(
            "• rybbit • client: 1\\.6\\.0 → 1\\.6\\.1\n"
            "• rybbit • backend: 1\\.6\\.0 → 1\\.6\\.1",
            message,
        )

    def test_adds_image_ids_when_the_version_label_did_not_change(self):
        message = prepare.format_message(
            "owner/repo",
            "renovate",
            "target",
            "https://example.com",
            [
                {
                    "app": "app",
                    "host": "root@host",
                    "changes": [
                        {
                            "service": "web",
                            "image": "owner/app:latest",
                            "before": {"id": "sha256:1234567890abcdef", "version": "1.0.0"},
                            "after": {"id": "sha256:abcdef1234567890", "version": "1.0.0"},
                        }
                    ],
                }
            ],
        )

        self.assertIn(
            "• app • web: 1\\.0\\.0 \\(sha:12345678\\) → 1\\.0\\.0 \\(sha:abcdef12\\)",
            message,
        )

    def test_falls_back_to_image_ids_when_version_labels_are_missing(self):
        message = prepare.format_message(
            "owner/repo",
            "renovate",
            "target",
            "https://example.com",
            [
                {
                    "app": "app",
                    "host": "root@host",
                    "changes": [
                        {
                            "service": "web",
                            "image": "owner/app:latest",
                            "before": {"id": "sha256:1234567890abcdef", "version": None},
                            "after": {"id": "sha256:abcdef1234567890", "version": None},
                        }
                    ],
                }
            ],
        )

        self.assertIn("• app • web: sha:12345678 → sha:abcdef12", message)

    def test_rejects_unstructured_items(self):
        with self.assertRaisesRegex(ValueError, "items must be a JSON array"):
            prepare.format_message("owner/repo", "renovate", "target", "https://example.com", {"app": "gatus"})

    def test_rejects_empty_object_items(self):
        with self.assertRaisesRegex(ValueError, "items must be a JSON array"):
            prepare.format_message("owner/repo", "renovate", "target", "https://example.com", {})

    def test_truncates_an_oversized_item_list(self):
        items = [{"app": f"app-{index}-" + "x" * 100, "host": "root@host"} for index in range(100)]

        message = prepare.format_message("owner/repo", "renovate", "target", "https://example.com", items)

        self.assertLessEqual(len(message), prepare.TELEGRAM_MESSAGE_LIMIT)
        self.assertRegex(message, r"…and \d+ more services$")



class FormatUpgradeMessageTest(unittest.TestCase):
    RUN_URL = "https://github.com/owner/repo/actions/runs/1"

    def test_lists_the_reboot_first_then_changed_packages_per_host(self):
        message = prepare.format_message(
            "owner/repo",
            "upgrade",
            "mainframe",
            self.RUN_URL,
            [
                {
                    "host": "root@app1.example.com",
                    "packages": [
                        {"name": "linux-image-6.8.0-52", "before": None, "after": "6.8.0-52.53"},
                        {"name": "old-tool", "before": "1.0", "after": None},
                        {"name": "openssl", "before": "3.0.2-1", "after": "3.0.2-2"},
                    ],
                    "reboot_at": "2026-12-27 03:30 CET",
                },
                {"host": "root@app2.example.com", "packages": [], "reboot_at": "2026-12-27 04:30 CET"},
            ],
        )

        self.assertEqual(
            message,
            "*owner/repo* • [upgrade](https://github.com/owner/repo/actions/runs/1) completed • *mainframe*\n"
            "*root@app1\\.example\\.com*\n"
            "• reboot at 2026\\-12\\-27 03:30 CET\n"
            "• linux\\-image\\-6\\.8\\.0\\-52: installed 6\\.8\\.0\\-52\\.53\n"
            "• old\\-tool: removed 1\\.0\n"
            "• openssl: 3\\.0\\.2\\-1 → 3\\.0\\.2\\-2\n\n"
            "*root@app2\\.example\\.com*\n"
            "• reboot at 2026\\-12\\-27 04:30 CET",
        )

    def test_omits_the_reboot_line_when_none_is_scheduled(self):
        message = prepare.format_message(
            "owner/repo",
            "upgrade",
            "mainframe",
            self.RUN_URL,
            [{"host": "root@host", "packages": [{"name": "curl", "before": "1", "after": "2"}], "reboot_at": None}],
        )

        self.assertNotIn("reboot", message)
        self.assertTrue(message.endswith("*root@host*\n• curl: 1 → 2"))

    def test_rejects_a_package_without_any_version(self):
        with self.assertRaisesRegex(ValueError, "must set before, after, or both"):
            prepare.format_message(
                "owner/repo",
                "upgrade",
                "mainframe",
                self.RUN_URL,
                [{"host": "root@host", "packages": [{"name": "curl", "before": None, "after": None}]}],
            )

    def test_truncates_a_long_package_list_but_keeps_the_reboot(self):
        packages = [{"name": f"package-{index}", "before": "1.0", "after": "2.0"} for index in range(400)]
        message = prepare.format_message(
            "owner/repo",
            "upgrade",
            "mainframe",
            self.RUN_URL,
            [{"host": "root@host", "packages": packages, "reboot_at": "2026-12-27 03:30 CET"}],
        )

        self.assertLessEqual(len(message), prepare.TELEGRAM_MESSAGE_LIMIT)
        self.assertIn("• reboot at", message)
        self.assertRegex(message, r"…and \d+ more lines$")

    def test_keeps_the_reboot_of_every_host_when_the_first_has_many_packages(self):
        packages = [{"name": f"package-{index}", "before": "1.0", "after": "2.0"} for index in range(150)]
        message = prepare.format_message(
            "owner/repo",
            "upgrade",
            "mainframe",
            self.RUN_URL,
            [
                {"host": "root@app1", "packages": packages, "reboot_at": "2026-12-27 03:30 CET"},
                {"host": "root@app2", "packages": [], "reboot_at": "2026-12-27 04:30 CET"},
            ],
        )

        self.assertLessEqual(len(message), prepare.TELEGRAM_MESSAGE_LIMIT)
        self.assertIn("*root@app2*\n• reboot at 2026\\-12\\-27 04:30 CET", message)
        self.assertRegex(message, r"…and \d+ more lines$")

    def test_reports_failed_hosts_in_the_header_and_first(self):
        message = prepare.format_message(
            "owner/repo",
            "upgrade",
            "mainframe",
            self.RUN_URL,
            [{"host": "root@app2", "packages": [{"name": "curl", "before": "1", "after": "2"}], "reboot_at": None}],
            failed_hosts=["admin@router"],
        )

        self.assertEqual(
            message,
            "*owner/repo* • [upgrade](https://github.com/owner/repo/actions/runs/1) failed • *mainframe*\n"
            "*admin@router*\n"
            "• upgrade failed, see the run\n\n"
            "*root@app2*\n"
            "• curl: 1 → 2",
        )

    def test_reports_a_run_where_every_host_failed(self):
        message = prepare.format_message("owner/repo", "upgrade", "mainframe", self.RUN_URL, [], failed_hosts=["root@app1"])

        self.assertIn(") failed • ", message)
        self.assertIn("*root@app1*\n• upgrade failed, see the run", message)


class MainTest(unittest.TestCase):
    def test_writes_multiline_message_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "output"
            environment = {
                "GITHUB_OUTPUT": str(output_path),
                "REPOSITORY": "dupmachine/flightdeck",
                "OPERATION": "renovate",
                "TARGET": "hawkeye",
                "RUN_URL": "https://github.com/dupmachine/flightdeck/actions/runs/123",
                "ITEMS": json.dumps([{"app": "gatus", "host": "root@host"}]),
            }
            with patch.dict(os.environ, environment, clear=True):
                prepare.main()

            output = output_path.read_text()

        self.assertIn("message<<ghdelim_", output)
        self.assertIn("*dupmachine/flightdeck*", output)
        self.assertIn("*root@host*\n• gatus", output)


if __name__ == "__main__":
    unittest.main()
