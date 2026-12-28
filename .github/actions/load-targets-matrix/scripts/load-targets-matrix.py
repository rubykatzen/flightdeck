#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
from functools import cache
from pathlib import Path
from zoneinfo import available_timezones

import yaml

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
REBOOT_AT_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9](?: (?P<zone>\S+))?$")
HOST_FIELDS = ("address", "os", "reboot_at", "via")
SUPPORTED_OS = ("ubuntu", "routeros")
APP_FIELDS = ("app_refs", "apps", "sops_age_key_secret")


class ManifestError(Exception):
    pass


class UniqueKeyLoader(yaml.SafeLoader):
    pass


def construct_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ManifestError(f"duplicate YAML key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    construct_mapping,
)


def load_manifest(path):
    try:
        value = yaml.load(path.read_text(), Loader=UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(value, dict):
        raise ManifestError(f"{path} must contain a YAML mapping")
    return value


def validate_host(name, index, host):
    label = f"target {name!r} hosts[{index}]"
    if isinstance(host, str):
        if not host:
            raise ManifestError(f"{label} must be a non-empty string")
        return
    if not isinstance(host, dict):
        raise ManifestError(f"{label} must be a user@host string or an object")
    unknown = sorted(set(host) - set(HOST_FIELDS))
    if unknown:
        raise ManifestError(f"{label} has unknown fields: {', '.join(unknown)}")
    if not isinstance(host.get("address"), str) or not host["address"]:
        raise ManifestError(f"{label} must set address to a non-empty string")
    if "via" in host and (not isinstance(host["via"], str) or not host["via"]):
        raise ManifestError(f"{label} must set via to a non-empty user@host string")
    if "os" not in host:
        if "reboot_at" in host:
            raise ManifestError(f"{label} sets reboot_at without os")
        return
    if host["os"] not in SUPPORTED_OS:
        raise ManifestError(f"{label} os must be one of: {', '.join(SUPPORTED_OS)}")
    reboot_at = host.get("reboot_at")
    match = REBOOT_AT_RE.fullmatch(reboot_at) if isinstance(reboot_at, str) else None
    if not match:
        raise ManifestError(f'{label} must set reboot_at to a quoted "HH:MM" or "HH:MM Area/City" string')
    if match["zone"]:
        validate_time_zone(label, match["zone"])


@cache
def known_time_zones():
    return available_timezones()


def validate_time_zone(label, zone):
    """Only IANA names such as Europe/Berlin: a fixed offset would not
    follow daylight saving time. Checked against the list of known names
    rather than by loading the zone, since a case-insensitive filesystem
    (macOS) would otherwise accept europe/berlin."""
    if zone not in known_time_zones():
        raise ManifestError(f"{label} reboot_at has unknown time zone {zone!r}, expected an IANA name such as Europe/Berlin")


def host_os(host):
    return host.get("os") if isinstance(host, dict) else None


def validate_target(name, manifest):
    if not isinstance(manifest.get("hosts"), list) or not manifest["hosts"]:
        raise ManifestError(f"target {name!r} must set hosts to a non-empty list")
    for index, host in enumerate(manifest["hosts"]):
        validate_host(name, index, host)
    if not isinstance(manifest.get("ssh_private_key_secret"), str) or not manifest["ssh_private_key_secret"]:
        raise ManifestError(f"target {name!r} must set ssh_private_key_secret to a non-empty string")
    host_systems = [host_os(host) for host in manifest["hosts"]]
    if not any(field in manifest for field in APP_FIELDS):
        if None in host_systems:
            raise ManifestError(
                f"target {name!r} has no apps, so every host must set os to be upgraded; "
                f"otherwise set {', '.join(APP_FIELDS)}"
            )
        return
    if "routeros" in host_systems:
        raise ManifestError(f"target {name!r} runs apps, so its hosts cannot use os routeros")
    if not isinstance(manifest.get("app_refs"), list) or not manifest["app_refs"]:
        raise ManifestError(f"target {name!r} must set app_refs to a non-empty list")
    if not isinstance(manifest.get("apps"), dict) or not manifest["apps"]:
        raise ManifestError(f"target {name!r} must set apps to a non-empty object")
    if not isinstance(manifest.get("sops_age_key_secret"), str) or not manifest["sops_age_key_secret"]:
        raise ManifestError(f"target {name!r} must set sops_age_key_secret to a non-empty string")


def build_matrix(directory):
    paths = sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml"))
    if not paths:
        raise ManifestError(f"no manifests found in {directory}")
    include = []
    seen_names = set()
    for path in paths:
        name = path.stem
        if not NAME_RE.fullmatch(name):
            raise ManifestError(f"invalid manifest filename: {path.name}")
        if name in seen_names:
            raise ManifestError(f"duplicate manifest name: {name}")
        seen_names.add(name)
        manifest = load_manifest(path)
        validate_target(name, manifest)
        item = {"name": name, "manifest": str(path)}
        item.update(manifest)
        include.append(item)
    return {"include": include}


def write_github_output(name, value):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        matrix = build_matrix(args.directory)
        encoded = json.dumps(matrix, separators=(",", ":"))
        write_github_output("matrix", encoded)
        write_github_output("count", len(matrix["include"]))
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
