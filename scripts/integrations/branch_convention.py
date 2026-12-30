"""Resolve a branch key through the configured branch template."""

from __future__ import annotations

import re
from functools import reduce

UUID_KEY = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def valid_branch_template(template: object) -> bool:
    return isinstance(template, str) and (template == "" or "{key}" in template)


def branch_key(template: str, branch: str) -> str | None:
    if template.count("{key}") != 1:
        return None
    pattern = reduce(
        lambda current, replacement: current.replace(
            re.escape(replacement[0]), replacement[1]
        ),
        (
            ("{key}", rf"(?P<key>{UUID_KEY}|[A-Za-z][A-Za-z0-9_-]*-?[0-9]+|[0-9]+)"),
            ("{category}", r"[A-Za-z0-9_-]+"),
            ("{slug}", r"[A-Za-z0-9_-]+"),
            ("{user}", r"[A-Za-z0-9_-]+"),
        ),
        re.escape(template),
    )
    match = re.fullmatch(pattern, branch)
    return match.group("key") if match else None


def valid_title_template(template: str) -> bool:
    return (
        template.count("{key}") == 1
        and template.count("{title}") == 1
        and "{" not in template.replace("{key}", "").replace("{title}", "")
        and "}" not in template.replace("{key}", "").replace("{title}", "")
        and "\n" not in template
        and "\r" not in template
    )


def title_matches(template: str | None, key: str, title: str) -> bool:
    if template == "":
        return True
    if template is None:
        return bool(re.match(rf"^{re.escape(key)}(?![0-9])", title))
    if not valid_title_template(template):
        return False
    pattern = (
        re.escape(template)
        .replace(re.escape("{key}"), re.escape(key))
        .replace(re.escape("{title}"), r"\S(?:.*\S)?")
    )
    return re.fullmatch(pattern, title) is not None
