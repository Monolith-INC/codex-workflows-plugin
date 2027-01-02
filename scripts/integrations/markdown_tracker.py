"""Managed Markdown serialization and local completion policy."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .contracts import IntegrationError
from .markdown_record import (
    KINDS,
    decode_header,
    encode_header,
    filename,
    parse_header,
    toolkit_header,
)

NON_CONTENT = re.compile(
    r"(?ims)<pre(?:\s[^>]*)?>.*?(?:</pre\s*>|\Z)|^ {0,3}>[^\n]*|<!--.*?(?:-->|\Z)|^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*(?:\n|\Z)|\Z)"
)
SECTION = re.compile(r"(?m)^## ([^\n]+)\n")
TASK = re.compile(r"(?m)^([ \t]*)(?:[-+*]|[0-9]{1,9}[.)])[ \t]+([^\n]*)$")


# ABT preserves the raw draft in Original Description; it is never current
# completion evidence. The native Task's checked ACs are its completion checks.
ORIGINAL = re.compile(
    r"(?im)^## (?:📄 )?(?:Original Description|Descrição Original)\s*$"
)
ACCEPTANCE = re.compile(
    r"(?im)^## (?:✅ )?(?:Acceptance Criteria|Critérios de Aceite)\s*$"
)


def native_current(document: str) -> tuple[str, str, str, str]:
    header, body = split_frontmatter(document)
    history = ORIGINAL.search(body)
    current = body[: history.start()] if history else body
    archived = body[history.start() :] if history else ""
    visible = NON_CONTENT.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), current)
    return header, current, archived, visible


def native_checklist(visible: str) -> str | None:
    sections = tuple(ACCEPTANCE.finditer(visible))
    if len(sections) != 1:
        return None
    rest = visible[sections[0].end() :]
    end = SECTION.search(rest)
    checklist = (rest[: end.start()] if end else rest).strip()
    items = tuple(TASK.finditer(checklist))
    if not items or any(
        not re.match(r"\[[ xX]\][ \t]+\S", item[2]) or "@TODO" in item[2]
        for item in items
    ):
        return None
    return checklist


def native_reviewed_document(document: str) -> str:
    """Retain the native approved body and copy exact existing AC checks into
    the managed view only when a current DoD is missing. Never mark a check."""
    if not document.startswith(("---\n", "---\r\n")):
        return document
    header, current, archived, visible = native_current(document)
    metadata = parse_header(header)
    if metadata.get("type") != "ticket" or metadata.get("work_item_type") not in (
        "Task",
        "User Story",
    ):
        return document
    if not archived or re.search(r"(?m)^## Definition of Done\s*$", visible):
        return document
    checklist = native_checklist(visible)
    if checklist is None:
        return document
    return (
        "---\n"
        + header
        + "\n---\n"
        + current.rstrip()
        + "\n\n## Definition of Done\n\n"
        + checklist
        + "\n\n"
        + archived
    )


def native_breakdown_document(document: str) -> str | None:
    """Accept only verified current completed Breakdown evidence."""
    if not document.startswith(("---\n", "---\r\n")):
        return None
    header, _, _, visible = native_current(document)
    if parse_header(header).get("task_role") != "breakdown":
        return None
    states = re.findall(r"(?m)^(?:State|Estado):[^\n]*", visible)
    if states not in (["State: Done"], ["Estado: Concluído"]):
        return None
    projected = native_reviewed_document(document)
    _, _, _, current = native_current(projected)
    return projected if complete(current) else None


def native_task_template(toolkit: Path, document: str) -> str | None:
    """Reuse the pinned ABT canonical Task template for an already enriched
    native Task, not the unrelated generic CWP Task placeholder sections."""
    if not document.startswith(("---\n", "---\r\n")):
        return None
    header, _, _, _ = native_current(document)
    metadata = parse_header(header)
    if metadata.get("type") != "ticket" or metadata.get("work_item_type") != "Task":
        return None
    # The executable is a public command, not a promise about filesystem layout.
    # Ask the ABT owner for its canonical template through its native contract.
    language = metadata.get("language", "en")
    result = _call(
        toolkit,
        {"operation": "template", "item": {"type": "Task", "language": language}},
    )
    template = result.get("template")
    if not isinstance(template, str) or not template.strip():
        raise IntegrationError(
            "toolkit_error", "The native Agile Task template was not returned."
        )
    # Match the original accepted artifact, not an imagined shape.
    _, body = split_frontmatter(document)
    expected = {m[1].strip() for m in SECTION.finditer(template)}
    present = {m[1].strip() for m in SECTION.finditer(body)}
    return template if expected and expected <= present else None


def complete(document: str) -> bool:
    try:
        bounds = _linked_bounds(document)
    except IntegrationError:
        return False
    clean = (
        document
        if bounds is None
        else document[: bounds[0]] + "\n" + document[bounds[1] :]
    )
    visible = NON_CONTENT.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), clean)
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


def managed_document(document: str) -> bool:
    if not document.startswith(("---\n", "---\r\n")):
        return False
    marker = r"(?m)^(?:tracker_record|tracker_schema)\s*:"
    try:
        header, _ = split_frontmatter(document)
    except IntegrationError:
        if re.search(marker, document):
            raise
        return False
    return bool(re.search(marker, header))


def read_record(document: str) -> dict[str, Any]:
    header, _body = split_frontmatter(document)
    return decode_header(header)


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
    previous = read_record(existing)
    previous_title = previous.get("title")
    new_title = read_record(shaped).get("title")
    existing_heading = re.match(r"\A[\r\n]*(#[^\r\n]*)(?=\r?\n|\Z)", body)
    if (
        not isinstance(new_title, str)
        or "\n" in new_title
        or "\r" in new_title
        or existing_heading is None
    ):
        raise IntegrationError(
            "title_merge_conflict", "Cannot safely identify the managed title heading."
        )
    heading = existing_heading.group(1)
    if heading not in (f"# {previous_title}", f"# {new_title}") and (
        not heading.startswith("# ")
        or Path(str(previous.get("boardPath", ""))).name
        != filename({**previous, "title": heading[2:]})
    ):
        raise IntegrationError(
            "title_merge_conflict", "Cannot safely reconcile competing title edits."
        )
    if heading != f"# {new_title}":
        body = (
            body[: existing_heading.start(1)]
            + f"# {new_title}"
            + body[existing_heading.end(1) :]
        )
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
    # Native publication often supplies an already reviewed Agile document. Its
    # exact accepted description remains in metadata; do not nest a complete
    # managed document in Original Description or generate another set of gates.
    accepted = record["description"]
    if record.get("source") is None:
        accepted = native_reviewed_document(accepted)
        if record["kind"] == "task":
            native_template = native_task_template(toolkit, accepted)
            if native_template is not None:
                request["template"] = native_template
    if record.get("source") is None and accepted.startswith(("---\n", "---\r\n")):
        header, body = split_frontmatter(accepted)
        supplied = parse_header(header)
        recognized = supplied.get("work_item_type") == KINDS[record["kind"]]
        if recognized:
            item["fields"] = {}
        if (
            existing is None
            and recognized
            and re.match(
                r"\A[\r\n]*# " + re.escape(record["title"]) + r"(?:\r?\n|\Z)", body
            )
        ):
            transport = (
                "---\n"
                + toolkit_header(record, transport_kind=item["type"])
                + "---\n"
                + body
            )
            try:
                _call(
                    toolkit, {**request, "operation": "validate", "document": transport}
                )
            except IntegrationError as exc:
                if not str(exc).startswith("Managed artifact rejected request:"):
                    raise
                request["existing_document"] = transport
            else:
                return "---\n" + encode_header(record) + "---\n" + body
    if existing is not None:
        _, existing_body = split_frontmatter(existing)
        request["existing_document"] = (
            "---\n"
            + toolkit_header(read_record(existing), transport_kind=item["type"])
            + "---\n"
            + existing_body
        )
    document = _call(toolkit, request)["document"]
    _, body = split_frontmatter(document)
    document = "---\n" + encode_header(record) + "---\n" + body
    if existing is not None:
        document = preserve_body(
            existing, document, source=record.get("source") is not None
        )
    if read_record(document) != record:
        raise IntegrationError(
            "local_storage_error", "Markdown metadata did not round-trip."
        )
    _, body = split_frontmatter(document)
    # Preserve native Task/Bug identity in YAML while the current Toolkit shape API
    # validates those supplied templates under its User Story transport.
    transport_document = (
        "---\n" + toolkit_header(record, transport_kind=item["type"]) + "---\n" + body
    )
    _call(toolkit, {**request, "operation": "validate", "document": transport_document})
    return document


LINKED_START = "<!-- upf:linked-description:start -->"
LINKED_END = "<!-- upf:linked-description:end -->"


def _linked_bounds(document: str) -> tuple[int, int] | None:
    """Find one standalone body block, excluding frontmatter and quoted examples."""
    body_offset = 0
    if document.startswith("---\n") or document.startswith("---\r\n"):
        _, body = split_frontmatter(document)
        body_offset = len(document) - len(body)
    else:
        body = document
    marker = re.compile(r"(?m)^<!-- upf:linked-description:(start|end) -->[ \t]*\r?$")

    # Marker comments themselves must remain visible; exclude only enclosing examples.
    def visible_matches(text):
        hidden = NON_CONTENT.sub(
            lambda m: m[0] if marker.fullmatch(m[0]) else re.sub(r"[^\n]", " ", m[0]),
            text,
        )
        return tuple(marker.finditer(hidden))

    matches = visible_matches(body)
    starts = tuple(m for m in matches if m.group(1) == "start")
    if not starts:
        if matches:
            raise IntegrationError(
                "ambiguous_linked_description", "Repair linked-description boundaries."
            )
        return None
    start = starts[0].start()
    # The content may contain an unclosed fence or comment. Locate its explicit end
    # before parsing the surrounding document so it cannot hide that boundary.
    ends = tuple(
        m for m in marker.finditer(body, starts[0].end()) if m.group(1) == "end"
    )
    if len(starts) != 1 or not ends:
        raise IntegrationError(
            "ambiguous_linked_description",
            "Repair duplicate or missing linked-description markers.",
        )
    end = ends[0].end()
    if tuple(
        marker.finditer(body, starts[0].end(), ends[0].start())
    ) or visible_matches(body[end:]):
        raise IntegrationError(
            "ambiguous_linked_description",
            "Repair duplicate linked-description markers.",
        )
    return body_offset + start, body_offset + end


def linked_description(document: str) -> str | None:
    bounds = _linked_bounds(document)
    if bounds is None:
        return None
    block = document[bounds[0] : bounds[1]]
    value = block[len(LINKED_START) : -len(LINKED_END)]
    if not value.startswith("\n") or not value.endswith("\n"):
        raise IntegrationError(
            "ambiguous_linked_description", "Repair linked-description boundaries."
        )
    return value[1:-1]


def with_linked_description(document: str, description: str) -> str:
    if LINKED_START in description or LINKED_END in description:
        raise IntegrationError(
            "ambiguous_linked_description", "Description contains reserved markers."
        )
    bounds = _linked_bounds(document)
    block = LINKED_START + "\n" + description + "\n" + LINKED_END
    if bounds is None:
        return (
            document
            + ("\n" if document.endswith("\n") else "\n\n")
            + "## Linked description\n\n"
            + block
            + "\n"
        )
    return document[: bounds[0]] + block + document[bounds[1] :]
