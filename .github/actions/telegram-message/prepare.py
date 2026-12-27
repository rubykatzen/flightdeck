#!/usr/bin/env python3
import json
import os
import uuid
from collections import OrderedDict

MARKDOWN_V2_SPECIAL_CHARACTERS = frozenset("_*[]()~`>#+-=|{}.!\\")
TELEGRAM_MESSAGE_LIMIT = 4096


def escape_markdown(value):
    return "".join(
        f"\\{character}" if character in MARKDOWN_V2_SPECIAL_CHARACTERS else character for character in str(value)
    )


def escape_link_url(value):
    return str(value).replace("\\", "\\\\").replace(")", "\\)")


def require_text(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def validate_items(items):
    if not isinstance(items, list):
        raise ValueError("items must be a JSON array")

    validated = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index}] must be an object")
        validated_item = {
            "app": require_text(item.get("app"), f"items[{index}].app"),
            "host": require_text(item.get("host"), f"items[{index}].host"),
        }
        changes = item.get("changes", [])
        if not isinstance(changes, list):
            raise ValueError(f"items[{index}].changes must be an array")
        validated_item["changes"] = []
        for change_index, change in enumerate(changes):
            if not isinstance(change, dict):
                raise ValueError(f"items[{index}].changes[{change_index}] must be an object")
            before = change.get("before")
            after = change.get("after")
            if not isinstance(before, dict):
                raise ValueError(f"items[{index}].changes[{change_index}].before must be an object")
            if not isinstance(after, dict):
                raise ValueError(f"items[{index}].changes[{change_index}].after must be an object")
            validated_item["changes"].append(
                {
                    "service": require_text(
                        change.get("service"), f"items[{index}].changes[{change_index}].service"
                    ),
                    "image": require_text(
                        change.get("image"), f"items[{index}].changes[{change_index}].image"
                    ),
                    "before": validate_image(before, f"items[{index}].changes[{change_index}].before"),
                    "after": validate_image(after, f"items[{index}].changes[{change_index}].after"),
                }
            )
        validated.append(validated_item)
    return validated


def optional_text(value, name):
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError(f"{name} must be a non-empty string or null")
    return value


def validate_upgrade_items(items):
    if not isinstance(items, list):
        raise ValueError("items must be a JSON array")

    validated = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index}] must be an object")
        packages = item.get("packages", [])
        if not isinstance(packages, list):
            raise ValueError(f"items[{index}].packages must be an array")
        validated_packages = []
        for package_index, package in enumerate(packages):
            name = f"items[{index}].packages[{package_index}]"
            if not isinstance(package, dict):
                raise ValueError(f"{name} must be an object")
            before = optional_text(package.get("before"), f"{name}.before")
            after = optional_text(package.get("after"), f"{name}.after")
            if before is None and after is None:
                raise ValueError(f"{name} must set before, after, or both")
            validated_packages.append(
                {"name": require_text(package.get("name"), f"{name}.name"), "before": before, "after": after}
            )
        validated.append(
            {
                "host": require_text(item.get("host"), f"items[{index}].host"),
                "packages": validated_packages,
                "reboot_at": optional_text(item.get("reboot_at"), f"items[{index}].reboot_at"),
                "os": optional_text(item.get("os"), f"items[{index}].os"),
            }
        )
    return validated


def validate_image(image, name):
    image_id = require_text(image.get("id"), f"{name}.id")
    version = image.get("version")
    if version is not None and (not isinstance(version, str) or not version):
        raise ValueError(f"{name}.version must be a non-empty string or null")
    return {"id": image_id, "version": version}


def short_image_id(image_id):
    return image_id.removeprefix("sha256:")[:8]


def format_versions(before, after):
    before_version = before["version"]
    after_version = after["version"]
    if before_version and after_version and before_version != after_version:
        return before_version, after_version
    if before_version and after_version:
        return (
            f"{before_version} (sha:{short_image_id(before['id'])})",
            f"{after_version} (sha:{short_image_id(after['id'])})",
        )
    return (
        before_version or f"sha:{short_image_id(before['id'])}",
        after_version or f"sha:{short_image_id(after['id'])}",
    )


def format_app(item, change=None):
    app = escape_markdown(item["app"])
    if change is None:
        return f"• {app}"
    previous, current = format_versions(change["before"], change["after"])
    service = escape_markdown(change["service"])
    return f"• {app} • {service}: {escape_markdown(previous)} → {escape_markdown(current)}"


def format_package(package):
    name = escape_markdown(package["name"])
    before = package["before"]
    after = package["after"]
    if before is None:
        return f"• {name}: installed {escape_markdown(after)}"
    if after is None:
        return f"• {name}: removed {escape_markdown(before)}"
    return f"• {name}: {escape_markdown(before)} → {escape_markdown(after)}"


def flatten_items(items):
    entries = []
    for item in items:
        changes = item["changes"]
        entries.extend((item["host"], format_app(item, change)) for change in changes)
        if not changes:
            entries.append((item["host"], format_app(item)))
    return entries


def summarize_packages(packages):
    """One line counting upgraded, installed and removed packages, leaving
    out a category that is zero: an apt run can change hundreds, and the
    full list is in the job log and `updated-items`."""
    counts = (
        ("upgraded", sum(1 for package in packages if package["before"] and package["after"])),
        ("installed", sum(1 for package in packages if package["before"] is None)),
        ("removed", sum(1 for package in packages if package["after"] is None)),
    )
    (first_label, first_count), *rest = [(label, count) for label, count in counts if count]
    noun = "package" if first_count == 1 else "packages"
    parts = [f"{first_count} {noun} {first_label}", *(f"{count} {label}" for label, count in rest)]
    return f"• {', '.join(parts)}"


def validate_failed_hosts(failed_hosts):
    if not isinstance(failed_hosts, list):
        raise ValueError("failed-hosts must be a JSON array")
    return [require_text(host, f"failed-hosts[{index}]") for index, host in enumerate(failed_hosts)]


def flatten_upgrade_items(items, failed_hosts=()):
    """Failures and the reboot lines of every host come first, so they
    survive truncation. A router lists its few version changes (`routeros`,
    `routerboot`); any other host gets a single count line. format_entries
    still groups the lines by host."""
    entries = [(host, "• upgrade failed, see the run") for host in failed_hosts]
    entries.extend(
        (item["host"], f"• reboot at {escape_markdown(item['reboot_at'])}") for item in items if item["reboot_at"]
    )
    for item in items:
        if item["os"] == "routeros":
            entries.extend((item["host"], format_package(package)) for package in item["packages"])
        elif item["packages"]:
            entries.append((item["host"], summarize_packages(item["packages"])))
    return entries


def format_entries(entries):
    groups = OrderedDict()
    for host, line in entries:
        groups.setdefault(host, []).append(line)

    sections = []
    for host, lines in groups.items():
        sections.append("\n".join([f"*{escape_markdown(host)}*", *lines]))
    return "\n\n".join(sections)


def format_message(repository, operation, target, run_url, items=None, failed_hosts=None):
    repository = require_text(repository, "repository")
    operation = require_text(operation, "operation")
    target = require_text(target, "target")
    run_url = require_text(run_url, "run-url")
    items = [] if items is None else items
    failed_hosts = validate_failed_hosts([] if failed_hosts is None else failed_hosts)
    outcome = "failed" if failed_hosts else "completed"
    if operation == "upgrade":
        entries = flatten_upgrade_items(validate_upgrade_items(items), failed_hosts)
        noun = "lines"
    else:
        entries = flatten_items(validate_items(items))
        noun = "services"
    header = (
        f"*{escape_markdown(repository)}* • "
        f"[{escape_markdown(operation[0].upper() + operation[1:])}]({escape_link_url(run_url)}) {outcome} • "
        f"*{escape_markdown(target)}*"
    )
    if not entries:
        return header

    message = f"{header}\n{format_entries(entries)}"
    if len(message) <= TELEGRAM_MESSAGE_LIMIT:
        return message

    for visible_count in range(len(entries) - 1, -1, -1):
        remaining = len(entries) - visible_count
        suffix = escape_markdown(f"…and {remaining} more {noun}")
        body = format_entries(entries[:visible_count])
        candidate = f"{header}\n{body}\n\n{suffix}" if body else f"{header}\n{suffix}"
        if len(candidate) <= TELEGRAM_MESSAGE_LIMIT:
            return candidate
    raise ValueError("operation notification header exceeds Telegram's message limit")


def write_output(message):
    delimiter = f"ghdelim_{uuid.uuid4().hex}"
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"message<<{delimiter}", file=output)
        print(message, file=output)
        print(delimiter, file=output)


def main():
    items = json.loads(os.environ.get("ITEMS") or "[]")
    message = format_message(
        repository=os.environ["REPOSITORY"],
        operation=os.environ["OPERATION"],
        target=os.environ["TARGET"],
        run_url=os.environ["RUN_URL"],
        items=items,
        failed_hosts=json.loads(os.environ.get("FAILED_HOSTS") or "[]"),
    )
    write_output(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
