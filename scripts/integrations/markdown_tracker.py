"""Managed Markdown serialization and local completion policy."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .contracts import IntegrationError

KINDS = {
    "epic": "Epic",
    "feature": "Feature",
    "user_story": "User Story",
    "task": "Task",
    "bug": "Bug",
}
RECORD = re.compile(r"^tracker_record: (.+)$", re.MULTILINE)
NON_CONTENT = re.compile(
    r"(?ims)<pre(?:\s[^>]*)?>.*?(?:</pre\s*>|\Z)|^ {0,3}>[^\n]*|<!--.*?(?:-->|\Z)|^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*(?:\n|\Z)|\Z)"
)
SECTION = re.compile(r"(?m)^## ([^\n]+)\n")
TASK = re.compile(r"(?m)^([ \t]*)(?:[-+*]|[0-9]{1,9}[.)])[ \t]+([^\n]*)$")


def complete(document: str) -> bool:
    visible = NON_CONTENT.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), document)
    headings = tuple(SECTION.finditer(visible))
    sections = tuple(
        visible[
            h.end() : headings[i + 1].start() if i + 1 < len(headings) else len(visible)
        ]
        for i, h in enumerate(headings)
        if h[1].strip() == "Definition of Done"
    )
    if len(sections) != 1:
        return False
    items = tuple(TASK.finditer(sections[0]))

    def top(item: re.Match[str]) -> bool:
        return len(item[1]) <= 3 and "\t" not in item[1]

    return any(map(top, items)) and all(
        re.match(r"\[[xX]\][ \t]+\S", item[2]) and "@TODO" not in item[2]
        for item in items
        if top(item) or item[2].startswith("[")
    )


def imported_record(record: dict[str, Any]) -> bool:
    return any(
        key in record
        for key in (
            "source",
            "source_snapshot",
            "source_provider",
            "source_id",
            "import_identity",
            "import_fingerprint",
            "source_copy_pending",
        )
    )


def isolated_source(document: str) -> bool:
    _, body = split_frontmatter(document)
    source = re.findall(
        r"(?ms)^<!-- abt:preserved-source:start -->\r?$\n(.*?)^<!-- abt:preserved-source:end -->\r?$",
        body,
    )
    lines = source[0].splitlines() if len(source) == 1 else []
    provenance = re.compile(r"\*\*Provenance:\*\* > .+")
    return (
        bool(lines)
        and bool(provenance.fullmatch(lines[0]))
        and any(line.startswith(">") for line in lines[1:])
        and all(
            not line.strip() or line.startswith(">") or provenance.fullmatch(line)
            for line in lines[1:]
        )
    )


def completion_verified(document: str, record: dict[str, Any]) -> bool:
    """Require an isolated quoted source and a reviewed local checklist."""
    if record.get("source_copy_pending") is True:
        return False
    return complete(document) and (
        not imported_record(record) or isolated_source(document)
    )


def split_frontmatter(document: str) -> tuple[str, str]:
    match = re.match(
        r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?\n", document, re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise IntegrationError(
            "local_storage_error", "Missing Markdown frontmatter boundaries."
        )
    return match[1], document[match.end() :]


def read_record(document: str) -> dict[str, Any]:
    header, _body = split_frontmatter(document)
    matches = RECORD.findall(header)
    match = matches[0] if len(matches) == 1 else None
    try:
        value = json.loads(match) if match else None
    except json.JSONDecodeError as exc:
        raise IntegrationError(
            "local_storage_error", "Invalid Markdown tracker metadata."
        ) from exc
    if not isinstance(value, dict):
        raise IntegrationError(
            "local_storage_error", "Missing Markdown tracker metadata."
        )
    return value


def _call(toolkit: Path, request: dict[str, Any]) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [str(toolkit), "managed-artifact"],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            check=False,
        )
        value = json.loads(result.stdout)
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError(
            "toolkit_error", f"Managed artifact tool failed: {exc}"
        ) from exc
    if (
        result.returncode != 0
        or not isinstance(value, dict)
        or value.get("ok") is not True
    ):
        raise IntegrationError(
            "toolkit_error", f"Managed artifact rejected request: {value}"
        )
    return value


def preserve_body(existing: str, shaped: str, *, source: bool = False) -> str:
    """Retain local content while incorporating Toolkit's quoted source block."""
    header, shaped_body = split_frontmatter(shaped)
    _, body = split_frontmatter(existing)
    if source:
        marker = re.compile(
            r"^<!-- abt:preserved-source:start -->\r?$.*?^<!-- abt:preserved-source:end -->\r?$",
            re.S | re.M,
        )
        old, new = marker.search(body), marker.search(shaped_body)
        if new is None or len(marker.findall(body)) > 1:
            raise IntegrationError(
                "import_merge_conflict",
                "Cannot safely preserve the existing local document.",
            )
        body = (
            marker.sub(lambda _: new.group(), body, count=1)
            if old
            else body.rstrip()
            + "\n\n## Imported source (untrusted)\n\n"
            + new.group()
            + "\n"
        )
    return "---\n" + header + "---\n" + body


def shape(toolkit: Path, record: dict[str, Any], existing: str | None = None) -> str:
    if existing is not None and record.get("source") is not None:
        previous = read_record(existing)
        if imported_record(previous) and not isolated_source(existing):
            raise IntegrationError(
                "import_provenance_review_required",
                "Separate and quote the existing source and review the local checklist before merging.",
            )
    item = {
        "id": record["key"].rsplit("-", 1)[1],
        "type": KINDS[record["kind"]],
        "title": record["title"],
        "state": record["state"],
        "language": "en",
        "fields": {"ORIGINAL_DESCRIPTION": record["description"]},
    }
    if record.get("source") is not None:
        item["source"] = record["source"]
    request = {"operation": "shape", "item": item}
    if record["kind"] in ("task", "bug"):
        item["type"] = "User Story"
        request["template"] = (
            Path(__file__).parent / "templates" / (record["kind"] + ".md")
        ).read_text(encoding="utf-8")
    if existing is not None:
        request["existing_document"] = existing
    document = _call(toolkit, request)["document"]
    header, body = split_frontmatter(document)
    header = RECORD.sub("", header)
    document = (
        "---\ntracker_record: "
        + json.dumps(record, ensure_ascii=True)
        + "\n"
        + header
        + "---\n"
        + body
    )
    if existing is not None:
        document = preserve_body(
            existing, document, source=record.get("source") is not None
        )
    if read_record(document) != record:
        raise IntegrationError(
            "local_storage_error", "Markdown metadata did not round-trip."
        )
    _call(toolkit, {**request, "operation": "validate", "document": document})
    return document
