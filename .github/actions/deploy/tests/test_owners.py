import json
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

DEPLOY_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY_DIR))

import owners  # noqa: E402

DATA_DIR = "/srv/apps-data/app"


def section(declared):
    return {"name": "app", "x-flightdeck": {"data_dir": {"chown": declared}}}


class FakeHost:
    """Keeps an owner per path and applies the few commands owners.py runs,
    with a change reaching everything below its target."""

    def __init__(self, tree=None, links=None, config=None, files=()):
        self.tree = {f"{DATA_DIR}/{path}": owner for path, owner in (tree or {}).items()}
        self.links = links or {}
        self.config = config
        self.files = [f"{DATA_DIR}/{path}" for path in files]
        self.commands = []
        self.hidden = []
        self.fail_chown = False

    def run(self, command, hide=False):
        self.commands.append(command)
        self.hidden.append(hide)
        output = ""
        if "docker compose config" in command:
            output = json.dumps(self.config)
        elif match := re.fullmatch(r"realpath -m -- (\S+) (\S+)", command):
            output = "\n".join(self.links.get(path, path) for path in match.groups()) + "\n"
        elif match := re.match(r"for parent in (.+?); do ", command):
            output = "\n".join(path for path in match[1].split() if path in self.files)
        elif match := re.fullmatch(r"if \[ -e (\S+) \]; then stat .*", command):
            output = self.tree.get(match[1], "")
        elif match := re.fullmatch(r"mkdir -p -- (\S+)", command):
            self.tree[match[1]] = "0:0"
        elif match := re.fullmatch(
            r"find (\S+) -mindepth 1 -exec chown -h (\S+) -- \{\} \+ && chown -h \2 -- \1", command
        ):
            if self.fail_chown:
                raise RuntimeError("Operation not permitted")
            for path in self.tree:
                if path == match[1] or path.startswith(f"{match[1]}/"):
                    self.tree[path] = match[2]
        return SimpleNamespace(stdout=output)

    def owner(self, path):
        return self.tree[f"{DATA_DIR}/{path}"]

    def count(self, text):
        return sum(text in command for command in self.commands)

    def apply(self, declared):
        owners.apply_owners(self, "app", "app", DATA_DIR, owners.parse_owners(section(declared), "app"))


class ParseOwnersTest(unittest.TestCase):
    def test_returns_nothing_without_a_section_or_paths(self):
        self.assertEqual(owners.parse_owners({"services": {}}, "app"), [])
        self.assertEqual(owners.parse_owners({"x-flightdeck": {}}, "app"), [])
        self.assertEqual(owners.parse_owners({"x-flightdeck": {"data_dir": {}}}, "app"), [])

    def test_normalizes_paths_and_puts_parents_before_nested_paths(self):
        declared = {"data/cache/": "2:2", "data-old": "3:3", "./data": "1:1"}
        self.assertEqual(
            owners.parse_owners(section(declared), "app"),
            [("data", "1:1"), ("data/cache", "2:2"), ("data-old", "3:3")],
        )

    def test_rejects_paths_not_below_data_dir(self):
        for path in ("", ".", "./", "/etc", "..", "../other", "data/../..", "data/../cache"):
            with self.subTest(path=path), self.assertRaises(owners.OwnersError):
                owners.parse_owners(section({path: "1:1"}), "app")

    def test_rejects_a_path_declared_twice_in_different_spellings(self):
        with self.assertRaises(owners.OwnersError):
            owners.parse_owners(section({"data": "1:1", "./data": "2:2"}), "app")

    def test_rejects_owners_that_are_not_numeric_uid_gid(self):
        for owner in ("1000", "node", "node:node", ":", "1000:", ":1000", "", "01:1", "1:1\n", 1000, None):
            with self.subTest(owner=owner), self.assertRaises(owners.OwnersError):
                owners.parse_owners(section({"data": owner}), "app")

    def test_accepts_ids_up_to_the_largest_valid_one(self):
        for owner in ("4294967294:0", "0:4294967294"):
            with self.subTest(owner=owner):
                self.assertEqual(owners.parse_owners(section({"data": owner}), "app"), [("data", owner)])
        for owner in ("4294967295:0", "0:4294967295"):
            with self.subTest(owner=owner), self.assertRaises(owners.OwnersError):
                owners.parse_owners(section({"data": owner}), "app")

    def test_rejects_unknown_keys_and_wrong_shapes(self):
        for value in (
            None,
            [],
            {"chown": {}},
            {"data_dir": None},
            {"data_dir": {"data": "1:1"}},
            {"data_dir": {"chown": None}},
            {"data_dir": {"chown": ["data"]}},
        ):
            with self.subTest(value=value), self.assertRaises(owners.OwnersError):
                owners.parse_owners({"x-flightdeck": value}, "app")


class LoadOwnersTest(unittest.TestCase):
    def test_reads_the_resolved_config_without_printing_it(self):
        host = FakeHost(config=section({"data": "1000:1000"}))
        result = owners.load_owners(host, "app", "/srv/releases/r1/apps/app", DATA_DIR)
        self.assertEqual(result, ("app", [("data", "1000:1000")]))
        self.assertEqual(host.commands[0], "cd /srv/releases/r1/apps/app && docker compose config --format json")
        self.assertTrue(all(host.hidden))

    def test_rejects_a_path_that_goes_through_a_link(self):
        host = FakeHost(config=section({"data": "1000:1000"}), links={f"{DATA_DIR}/data": "/etc"})
        with self.assertRaisesRegex(owners.OwnersError, "symbolic link to /etc"):
            owners.load_owners(host, "app", "/srv/releases/r1/apps/app", DATA_DIR)

    def test_rejects_a_path_below_a_file(self):
        host = FakeHost(config=section({"data/a/b": "1000:1000"}), files=["data"])
        with self.assertRaisesRegex(owners.OwnersError, "not a directory"):
            owners.load_owners(host, "app", "/srv/releases/r1/apps/app", DATA_DIR)

    def test_allows_a_file_as_the_path_itself(self):
        host = FakeHost(config=section({"conf/app.toml": "1000:1000"}), files=["conf/app.toml"])
        owners.load_owners(host, "app", "/srv/releases/r1/apps/app", DATA_DIR)

    def test_allows_data_dir_itself_to_be_a_link(self):
        links = {DATA_DIR: "/mnt/disk/app", f"{DATA_DIR}/data": "/mnt/disk/app/data"}
        host = FakeHost(config=section({"data": "1000:1000"}), links=links)
        owners.load_owners(host, "app", "/srv/releases/r1/apps/app", DATA_DIR)


class ApplyOwnersTest(unittest.TestCase):
    def test_does_nothing_without_owners(self):
        host = FakeHost({"data": "0:0"})
        host.apply({})
        self.assertEqual(host.commands, [])

    def test_creates_a_missing_directory_with_its_owner(self):
        host = FakeHost()
        host.apply({"data": "1000:1000"})
        self.assertEqual(host.owner("data"), "1000:1000")

    def test_leaves_matching_owners_alone_and_the_app_running(self):
        host = FakeHost({"data": "1000:1000", "data/file": "5:5"})
        host.apply({"data": "1000:1000"})
        self.assertEqual(host.count("chown"), 0)
        self.assertEqual(host.count("stop"), 0)
        self.assertEqual(host.owner("data/file"), "5:5")

    def test_changes_contents_too_but_not_unlisted_paths(self):
        host = FakeHost({"data": "1000:1000", "data/file": "1000:1000", "postgres": "999:999"})
        host.apply({"data": "1001:1001"})
        self.assertEqual(host.owner("data/file"), "1001:1001")
        self.assertEqual(host.owner("postgres"), "999:999")

    def test_corrects_a_wrong_group(self):
        host = FakeHost({"data": "1000:0"})
        host.apply({"data": "1000:1000"})
        self.assertEqual(host.owner("data"), "1000:1000")

    def test_stops_the_app_once_before_the_first_change(self):
        host = FakeHost({"a": "0:0", "b": "0:0"})
        host.apply({"a": "1:1", "b": "2:2"})
        self.assertEqual(host.count("docker compose -p app stop"), 1)
        stop = host.commands.index("cd / && docker compose -p app stop")
        first_change = next(i for i, command in enumerate(host.commands) if "chown" in command)
        self.assertLess(stop, first_change)

    def test_nested_path_keeps_its_owner_when_only_the_parent_changes(self):
        host = FakeHost({"data": "0:0", "data/cache": "999:999", "data/cache/file": "999:999"})
        host.apply({"data/cache": "999:999", "data": "1000:1000"})
        self.assertEqual(host.owner("data"), "1000:1000")
        self.assertEqual(host.owner("data/cache"), "999:999")
        self.assertEqual(host.owner("data/cache/file"), "999:999")

    def test_completes_a_change_interrupted_before_the_nested_path(self):
        host = FakeHost({"data": "1000:1000", "data/cache": "1000:1000"})
        host.apply({"data": "1000:1000", "data/cache": "999:999"})
        self.assertEqual(host.owner("data/cache"), "999:999")

    def test_completes_a_change_interrupted_inside_the_parent(self):
        host = FakeHost({"data": "0:0", "data/file": "1000:1000", "data/cache": "999:999", "data/cache/file": "1000:1000"})
        host.apply({"data": "1000:1000", "data/cache": "999:999"})
        self.assertEqual(host.owner("data"), "1000:1000")
        self.assertEqual(host.owner("data/cache/file"), "999:999")

    def test_checks_links_again_after_the_app_is_stopped(self):
        host = FakeHost({"data": "0:0"}, links={f"{DATA_DIR}/data": "/etc"})
        with self.assertRaises(owners.OwnersError):
            host.apply({"data": "1000:1000"})
        self.assertEqual(host.count("chown"), 0)

    def test_a_failed_change_fails(self):
        host = FakeHost({"data": "0:0"})
        host.fail_chown = True
        with self.assertRaises(RuntimeError):
            host.apply({"data": "1000:1000"})


if __name__ == "__main__":
    unittest.main()
