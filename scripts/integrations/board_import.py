"""Controlled, digest-checked import into the Markdown local tracker.

Source reads happen before the board transaction. Imported content is passed to
Toolkit as untrusted source material; only an existing local document is trusted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .adapters import tracker_adapter
from .board_files import FileEdit, confined, read_text
from .config import load_config
from .contracts import WORK_ITEM_ROLES, IntegrationError, WorkItemKind
from .tracker_bindings import (
    read_tracker_attachment,
    read_tracker_children,
    read_tracker_item,
)


@dataclass(frozen=True)
class Source:
    selection: str
    provider: str
    scope: str
    source_id: str
    title: str
    kind: str
    description: str
    status: str
    created: str | None
    updated: str | None
    parent: str | None
    local_parent: str | None
    context: tuple[str, ...] = ()
    attachments: tuple[dict[str, str], ...] = ()
    issues: tuple[str, ...] = ()


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()


def _text(value: Any) -> str | None:
    return str(value) if value is not None and str(value).strip() else None


def _confined(project: Path, name: str) -> Path:
    path = (project / name).resolve()
    if not path.is_relative_to(project.resolve()):
        raise ValueError("Source path is outside the project.")
    return path


def _attachment(project: Path, ref: str) -> dict[str, str]:
    path = _confined(project, ref)
    data = path.read_bytes()
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("Attachment exceeds 16 MiB.")
    return {
        "source": ref,
        "name": path.name,
        "content_base64": base64.b64encode(data).decode(),
    }


def _frontmatter(header: str) -> dict[str, Any]:
    """Use the same packaged safe YAML parser as native Markdown storage."""
    from .markdown_record import parse_header

    try:
        return parse_header(header)
    except IntegrationError as exc:
        raise ValueError(str(exc)) from exc


def _file(project: Path, scope: str, entry: dict[str, Any]) -> Source:
    ref = entry["file"]
    path = _confined(project, ref)
    content = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(content)
        if not isinstance(data, dict):
            raise ValueError("Legacy record must be an object.")
        source = {
            "id": data.get("id") or data.get("key"),
            "title": data.get("title"),
            "kind": data.get("kind"),
            "description": data.get("description"),
            "status": data.get("state"),
            "created": data.get("createdAt"),
            "updated": data.get("updatedAt"),
            "parent": data.get("parentId"),
        }
    elif path.suffix.lower() == ".md":
        match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", content, re.S)
        if content.startswith("---") and not match:
            raise ValueError("Markdown frontmatter is not closed.")
        meta = _frontmatter(match[1]) if match else {}
        if any(
            isinstance(meta.get(field), (dict, list, bool))
            for field in (
                "source_id",
                "provider_id",
                "title",
                "work_item_type",
                "kind",
                "status",
                "created_at",
                "date",
                "updated_at",
                "parent_id",
                "source_provider",
                "provider",
                "source_scope",
            )
        ):
            raise ValueError("Identity and status frontmatter fields must be scalar.")
        body = content[match.end() :] if match else content
        heading = re.search(r"(?m)^#{1,6}\s+(.+)$", body)
        managed = None
        if "tracker_schema" in meta or "tracker_record" in meta:
            from .markdown_record import decode_header

            managed = decode_header(match[1])
        source = {
            "id": (managed.get("key") if managed else None)
            or meta.get("source_id")
            or meta.get("provider_id")
            or ref,
            "title": meta.get("title") or (heading[1] if heading else None),
            "kind": meta.get("work_item_type") or meta.get("kind"),
            "description": content,
            "status": meta.get("status"),
            "created": meta.get("created_at") or meta.get("date"),
            "updated": meta.get("updated_at"),
            "parent": meta.get("parent_id"),
            "provider": meta.get("source_provider") or meta.get("provider"),
            "scope": meta.get("source_scope"),
        }
        if managed:
            source = {
                **source,
                "title": managed.get("title"),
                "kind": managed.get("kind"),
                "status": managed.get("state"),
                "created": managed.get("createdAt"),
                "updated": managed.get("updatedAt"),
                "parent": managed.get("parentId"),
                "provider": "local",
            }
    else:
        raise ValueError("Select Markdown or legacy JSON.")
    attachments, issues = (), ()
    for ref_attachment in entry.get("attachments", []):
        try:
            attachments += (_attachment(project, ref_attachment),)
        except (OSError, ValueError) as exc:
            issues += (f"Attachment unavailable: {ref_attachment}: {exc}",)
    return _normalize(
        ref,
        {**source, "kind": entry.get("kind", source.get("kind"))},
        _text(source.get("provider")) or "local",
        _text(source.get("scope")) or scope,
        _text(entry.get("local_parent")),
        attachments,
        issues,
    )


def _normalize(
    selection: str,
    data: dict[str, Any],
    provider: str,
    scope: str,
    local_parent: str | None,
    attachments: tuple[dict[str, str], ...] = (),
    issues: tuple[str, ...] = (),
    context: tuple[str, ...] = (),
) -> Source:
    title, source_id = _text(data.get("title")), _text(data.get("id"))
    kind = (_text(data.get("kind")) or "").lower().replace(" ", "_").replace("-", "_")
    kind = {"story": "user_story"}.get(kind, kind)
    if (
        not title
        or "\n" in title
        or "\r" in title
        or not source_id
        or kind not in {k.value for k in WorkItemKind}
    ):
        raise ValueError(
            "Source requires an ID, single-line title, and supported kind."
        )
    return Source(
        selection,
        provider,
        scope,
        source_id,
        title,
        kind,
        str(data.get("description") or ""),
        str(data.get("status") or ""),
        _text(data.get("created")),
        _text(data.get("updated")),
        _text(data.get("parent")),
        local_parent,
        context,
        attachments,
        issues,
    )


def _provider_data(item: Any, expected_project: str | None) -> dict[str, Any]:
    raw = item.provider_data
    fields = raw.get("fields") or {}
    actual_project = _text(fields.get("System.TeamProject"))
    if expected_project and (
        not actual_project or actual_project.casefold() != expected_project.casefold()
    ):
        raise ValueError(
            "Provider item project is missing or does not match the configured project."
        )
    status = raw.get("state") or raw.get("status")
    parent = raw.get("parent")
    return {
        "id": item.id,
        "title": fields.get("System.Title") or item.title,
        "kind": fields.get("System.WorkItemType") or item.kind.value,
        "description": fields.get("System.Description") or item.description,
        "status": fields.get("System.State")
        or (status.get("name") if isinstance(status, dict) else status)
        or item.state.value,
        "created": fields.get("System.CreatedDate") or raw.get("createdAt"),
        "updated": fields.get("System.ChangedDate") or raw.get("updatedAt"),
        "parent": fields.get("System.Parent")
        or item.parent_id
        or (parent.get("id") if isinstance(parent, dict) else None),
    }


def _remote(project: Path, scope: str, entry: dict[str, Any]) -> Source:
    ref = entry["tracker"]
    primary = load_config(project).tracker
    configured = primary.get("importSources", {})
    config = configured.get(scope) if isinstance(configured, dict) else None
    if (
        not isinstance(config, dict)
        or config.get("scope") != scope
        or scope.lower() == "auto"
        or config.get("adapter") not in ("azure_devops", "linear")
    ):
        raise ValueError("Select a configured provider with the same explicit scope.")
    provider = config["adapter"]
    if provider == "azure_devops" and not _text(config.get("project")):
        raise ValueError("Azure import requires a configured project scope.")
    if provider == "azure_devops" and not re.fullmatch(r"[0-9]+", ref):
        raise ValueError("Azure reference must be numeric.")
    adapter = tracker_adapter(config)
    item = read_tracker_item(adapter, ref)
    if provider == "azure_devops" and item.id != str(int(ref)):
        raise ValueError("Provider returned a different item.")
    expected = _text(config.get("project")) if provider == "azure_devops" else None
    data = _provider_data(item, expected)
    source = _normalize(ref, data, provider, scope, _text(entry.get("local_parent")))
    issues, context, attachments = (), (), ()
    if source.kind == "task" and source.parent:
        try:
            parent = read_tracker_item(adapter, source.parent)
            siblings = read_tracker_children(adapter, parent)
            context = tuple(
                f"{candidate.id}: {_provider_data(candidate, expected)['title']}"
                for candidate in (parent, *siblings)
            )
        except (IntegrationError, OSError, ValueError) as exc:
            issues += (f"Parent and siblings unavailable: {exc}",)
    relations = item.provider_data.get("relations") or []
    listed = item.provider_data.get("attachments") or []
    refs = tuple(
        (
            v.get("url"),
            (v.get("attributes") or {}).get("name")
            or v.get("name")
            or v.get("title")
            or "attachment",
        )
        for v in (*relations, *listed)
        if isinstance(v, dict)
        and v.get("url")
        and (v.get("rel") in (None, "AttachedFile"))
    )
    for url, name in refs:
        try:
            encoded = base64.b64encode(read_tracker_attachment(adapter, url)).decode()
            attachments += (
                {"source": url, "name": str(name), "content_base64": encoded},
            )
        except (IntegrationError, OSError, ValueError) as exc:
            issues += (f"Attachment unavailable: {url}: {exc}",)
    return replace(source, context=context, attachments=attachments, issues=issues)


def read_sources(
    project: Path, manifest: dict[str, Any]
) -> tuple[tuple[Source, ...], tuple[dict[str, str], ...]]:
    if (
        not isinstance(manifest, dict)
        or not _text(manifest.get("scope"))
        or not isinstance(manifest.get("items"), list)
        or len(manifest["items"]) > 200
    ):
        raise IntegrationError(
            "invalid_import_manifest",
            "Specify a stable scope and up to 200 selections.",
        )
    sources, issues = (), ()
    for entry in manifest["items"]:
        selection = (
            str(entry.get("file") or entry.get("tracker") or "<selection>")
            if isinstance(entry, dict)
            else "<selection>"
        )
        try:
            if not isinstance(entry, dict) or ("file" in entry) == ("tracker" in entry):
                raise ValueError("Select exactly one file or tracker reference.")
            source = (
                _file(project, manifest["scope"], entry)
                if "file" in entry
                else _remote(project, manifest["scope"], entry)
            )
            sources += (source,)
            issues += tuple(
                {"selection": selection, "message": issue} for issue in source.issues
            )
        except (
            IntegrationError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            issues += ({"selection": selection, "message": str(exc)},)
    return sources, issues


def _identity(source: Source) -> tuple[str, str, str]:
    return source.provider, source.scope, source.source_id


def _state(source: Source) -> str:
    state = source.status.lower().replace("_", " ").strip()
    return {
        "active": "in_progress",
        "in progress": "in_progress",
        "started": "in_progress",
        "resolved": "in_progress",
        "done": "in_progress",
        "closed": "in_progress",
        "completed": "in_progress",
        "ready": "ready",
        "removed": "canceled",
        "cancelled": "canceled",
        "canceled": "canceled",
    }.get(state, "backlog")


def _plan(
    store: Any,
    sources: tuple[Source, ...],
    issues: tuple[dict[str, str], ...],
    merges: tuple[str, ...],
) -> dict[str, Any]:
    notes = store.markdown_snapshot()
    records = tuple((str(path), record, content) for path, record, content in notes)
    rows, problems, reserved = (), issues, ()
    # Repeated passes allow parents to be selected after their children.
    pending = sources
    while pending:
        remaining = ()
        for source in pending:
            duplicate = (
                sum(
                    _identity(other) == _identity(source)
                    or other.selection == source.selection
                    for other in sources
                )
                != 1
            )
            matches = tuple(
                (path, record, content)
                for path, record, content in records
                if tuple(record.get("import_identity", ())) == _identity(source)
            )
            if duplicate or len(matches) > 1:
                problems += (
                    {
                        "selection": source.selection,
                        "message": "Duplicate selection or local source identity.",
                    },
                )
                continue
            if source.issues:
                continue
            existing = matches[0] if matches else None
            if existing and existing[1]["kind"] != source.kind:
                problems += (
                    {
                        "selection": source.selection,
                        "message": "Local and source kinds differ.",
                    },
                )
                continue
            if existing:
                action = (
                    "unchanged"
                    if existing[1].get("import_fingerprint") == _hash(asdict(source))
                    else ("merge" if source.selection in merges else "review_merge")
                )
                rows += (
                    {
                        "source": source,
                        "key": existing[1]["key"],
                        "parent": existing[1].get("parentId"),
                        "action": action,
                        "existing": existing,
                    },
                )
                continue
            candidate = (
                next(
                    (
                        (record["key"], record["kind"])
                        for _, record, _ in records
                        if record["key"] == source.local_parent
                    ),
                    None,
                )
                if source.local_parent
                else None
            )
            if not source.local_parent and source.parent:
                parent_identity = (source.provider, source.scope, source.parent)
                candidate = next(
                    (
                        (record["key"], record["kind"])
                        for _, record, _ in records
                        if tuple(record.get("import_identity", ())) == parent_identity
                    ),
                    None,
                )
                candidate = candidate or next(
                    (
                        (row["key"], row["source"].kind)
                        for row in rows
                        if _identity(row["source"]) == parent_identity
                    ),
                    None,
                )
                if candidate is None and any(
                    _identity(other) == parent_identity for other in pending
                ):
                    remaining += (source,)
                    continue
            valid_parent = (
                candidate is not None
                and WorkItemKind(source.kind)
                in WORK_ITEM_ROLES[WorkItemKind(candidate[1])].child_kinds
            )
            if (source.kind == "task" and not valid_parent) or (
                (source.parent or source.local_parent) and not valid_parent
            ):
                problems += (
                    {
                        "selection": source.selection,
                        "message": "Select an eligible local parent or include the source parent.",
                    },
                )
                continue
            key = store.allocate_markdown_key(source.kind, reserved)
            reserved += (key,)
            rows += (
                {
                    "source": source,
                    "key": key,
                    "parent": candidate[0] if candidate else None,
                    "action": "create",
                    "existing": None,
                },
            )
        if remaining == pending:
            problems += tuple(
                {
                    "selection": source.selection,
                    "message": "Source hierarchy is cyclic or unresolved.",
                }
                for source in remaining
            )
            break
        pending = remaining
    serial = tuple(
        {
            "selection": row["source"].selection,
            "identity": _identity(row["source"]),
            "fingerprint": _hash(asdict(row["source"])),
            "key": row["key"],
            "parent": row["parent"],
            "action": row["action"],
        }
        for row in rows
    )
    digest = _hash(
        {
            "root": str(store.root),
            "records": tuple((path, _hash(content)) for path, _, content in records),
            "sources": tuple(asdict(source) for source in sources),
            "rows": serial,
            "issues": problems,
        }
    )
    return {"digest": digest, "rows": rows, "issues": problems}


def _display(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "approval_digest": plan["digest"],
        "items": tuple(
            {
                "selection": row["source"].selection,
                "action": row["action"],
                "key": row["key"],
                "parentId": row["parent"],
                "title": row["source"].title,
                "kind": row["source"].kind,
                "state": _state(row["source"]),
                "source": {
                    "provider": row["source"].provider,
                    "scope": row["source"].scope,
                    "id": row["source"].source_id,
                    "createdAt": row["source"].created,
                    "updatedAt": row["source"].updated,
                },
                "parent_and_siblings": row["source"].context,
                "attachments": tuple(
                    {"source": attachment["source"], "name": attachment["name"]}
                    for attachment in row["source"].attachments
                ),
            }
            for row in plan["rows"]
        ),
        "unresolved": plan["issues"],
    }


def preview_import(
    store: Any, project: Path, manifest: dict[str, Any], merges: tuple[str, ...] = ()
) -> dict[str, Any]:
    sources, issues = read_sources(project, manifest)
    return preview_sources(store, sources, issues, merges)


def preview_sources(
    store: Any,
    sources: tuple[Source, ...],
    issues: tuple[dict[str, str], ...],
    merges: tuple[str, ...] = (),
) -> dict[str, Any]:
    return _display(_plan(store, sources, issues, tuple(merges)))


def _plan_attachment(
    board: Any, attachment: dict[str, str]
) -> tuple[dict[str, str], FileEdit | None]:
    content = base64.b64decode(attachment["content_base64"], validate=True)
    fingerprint = hashlib.sha256(content).hexdigest()
    name = (
        re.sub(r"[^A-Za-z0-9._-]", "-", attachment["name"]).strip(".-")[:96]
        or "attachment"
    )
    relative = str(
        (board.artifacts_root / f"import-{fingerprint}-{name}").relative_to(board.root)
    )
    path = confined(board.root, relative)
    before = path.read_bytes() if path.exists() else None
    if before is not None and before != content:
        raise IntegrationError(
            "attachment_conflict",
            "Existing attachment copy differs; preserve it and reconcile.",
        )
    metadata = {
        "source": attachment["source"],
        "name": name,
        "path": relative,
        "sha256": fingerprint,
    }
    return metadata, FileEdit(
        relative, None, attachment["content_base64"], binary=True
    ) if before is None else None


def _source_text(
    source: Source, attachments: tuple[dict[str, str], ...], directory: Path, board: Any
) -> str:
    links = tuple(
        f"- [{entry['name']}]({quote(os.path.relpath(board.root / entry['path'], directory), safe='/-._~')})"
        for entry in attachments
    )
    return (
        source.title
        + ("\n\n" + source.description if source.description else "")
        + ("\n\nAttachments:\n" + "\n".join(links) if links else "")
    )


def apply_import(
    store: Any,
    project: Path,
    manifest: dict[str, Any],
    digest: str,
    merges: tuple[str, ...] = (),
) -> dict[str, Any]:
    sources, issues = read_sources(project, manifest)
    return apply_sources(store, sources, issues, digest, merges)


def apply_sources(
    store: Any,
    sources: tuple[Source, ...],
    issues: tuple[dict[str, str], ...],
    digest: str,
    merges: tuple[str, ...] = (),
    *,
    guard: Any = None,
) -> dict[str, Any]:
    """Apply already-read sources using the normal digest-checked transaction."""

    def commit(board: Any) -> dict[str, Any]:
        if guard is not None:
            guard(board)
        plan = _plan(board, sources, issues, tuple(merges))
        if not digest or digest != plan["digest"]:
            raise IntegrationError(
                "import_preview_stale",
                "Source or local board changed; review a new preview.",
            )
        edits = ()
        for row in plan["rows"]:
            if row["action"] not in ("create", "merge"):
                continue
            source, existing = row["source"], row["existing"]
            now = datetime.now(timezone.utc).isoformat()
            planned = tuple(
                _plan_attachment(board, attachment) for attachment in source.attachments
            )
            attachments = tuple(item for item, _ in planned)
            edits += tuple(
                edit for _, edit in planned if edit is not None and edit not in edits
            )
            previous = (
                tuple(existing[1].get("import_attachments", ())) if existing else ()
            )
            combined = previous + tuple(
                item for item in attachments if item not in previous
            )
            metadata = {
                "import_identity": list(_identity(source)),
                "import_fingerprint": _hash(asdict(source)),
                "import_createdAt": source.created,
                "import_updatedAt": source.updated,
                "import_status": source.status,
                "import_context": list(source.context),
                "import_attachments": list(combined),
            }
            record = (
                {**existing[1], **metadata, "updatedAt": now}
                if existing
                else {
                    "id": row["key"],
                    "key": row["key"],
                    "title": source.title,
                    "kind": source.kind,
                    "state": _state(source),
                    "description": "",
                    "parentId": row["parent"],
                    "createdAt": source.created or now,
                    "updatedAt": now,
                    "links": [],
                    **metadata,
                }
            )
            provenance = f"{source.provider} / {source.scope} / {source.source_id}"
            path = Path(existing[0]) if existing else board.markdown_path(record)
            record = {**record, "boardPath": str(path.relative_to(board.root))}
            document = board.prepare_markdown(
                record,
                existing[2] if existing else None,
                {
                    "provenance": provenance,
                    "text": _source_text(source, attachments, path.parent, board),
                },
            )
            edits += (
                FileEdit(
                    str(path.relative_to(board.root)),
                    existing[2] if existing else None,
                    document,
                ),
            )
        created = tuple(row["key"] for row in plan["rows"] if row["action"] == "create")
        if created:
            if read_text(board.version) is None:
                edits += (
                    FileEdit(str(board.version.relative_to(board.root)), None, "1\n"),
                )
            highest = max(int(key.rsplit("-", 1)[1]) for key in created)
            edits += (
                FileEdit(
                    str(board.sequence.relative_to(board.root)),
                    read_text(board.sequence),
                    f"{highest}\n",
                ),
            )
        if edits:
            board.commit_markdown(tuple(dict.fromkeys(edits)))
        return {
            **_display(plan),
            "applied": tuple(
                row["key"]
                for row in plan["rows"]
                if row["action"] in ("create", "merge")
            ),
        }

    return store.markdown_transaction(commit)
