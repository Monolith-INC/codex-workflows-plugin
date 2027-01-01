"""Native tracker publication of an already refined and approved batch.

The drafting owner supplies the final description and artifact bytes. No raw
draft title, design format, or Agile validation policy belongs to this gateway.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from policy.story_readiness import requirement_ids

from .contracts import WORK_ITEM_ROLES, IntegrationError, WorkItem, WorkItemKind
from .markdown_record import parse_header
from .markdown_tracker import native_breakdown_document, split_frontmatter


def digest(value: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
    )


def invalid(message: str) -> IntegrationError:
    return IntegrationError("publication_invalid", message)


def conflict(message: str) -> IntegrationError:
    return IntegrationError("publication_conflict", message)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _artifact_content(artifact: Any) -> Any:
    data = artifact.provider_data
    return data.get("content", (data.get("provider_data") or {}).get("content"))


def _desired_state(row: dict[str, Any]) -> str:
    if row["kind"] != "task":
        return "backlog"
    description = row["description"]
    if not description.startswith(("---\n", "---\r\n")):
        return "backlog"
    header, body = split_frontmatter(description)
    if parse_header(header).get("task_role") != "breakdown":
        return "backlog"
    # Native ABT checks are accepted only if the managed view can carry a
    # verified checked DoD without fabricating completion evidence.
    if native_breakdown_document(description) is None:
        raise invalid(
            "Finish the native Breakdown Task: mark its current State Done and check every current acceptance or Definition of Done item before publishing."
        )
    return "done"


def _rows(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 256:
        raise invalid("Supply a nonempty, bounded list of final work items.")
    seen: dict[str, str] = {}
    keys: set[str] = set()
    titles: set[tuple[str | None, str | None, str]] = set()
    result = []
    for row in raw:
        if (
            not isinstance(row, dict)
            or set(row)
            - {
                "ref",
                "requestKey",
                "kind",
                "title",
                "description",
                "parent",
                "parentId",
                "artifact",
                "additionalArtifacts",
            }
            or not all(_text(row.get(key)) for key in ("ref", "title", "description"))
            or not isinstance(row.get("requestKey"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", row["requestKey"])
            or row["ref"] in seen
            or row["requestKey"] in keys
            or row.get("kind") not in {kind.value for kind in WorkItemKind}
        ):
            raise invalid(
                "Supply distinct draft refs and creation keys, with titles, kinds and final descriptions."
            )
        parent = row.get("parent")
        parent_id = row.get("parentId")
        if (
            parent is not None
            and (
                not isinstance(parent, str)
                or parent not in seen
                or parent_id is not None
            )
        ) or (parent_id is not None and not _text(parent_id)):
            raise invalid(
                "Supply a previous draft parent or one existing tracker parent."
            )
        if (
            parent is not None
            and WorkItemKind(row["kind"])
            not in WORK_ITEM_ROLES[WorkItemKind(seen[parent])].child_kinds
        ):
            raise invalid("The selected parent kind cannot contain this work item.")
        title_scope = (parent, parent_id, row["title"].strip().casefold())
        if title_scope in titles:
            raise invalid("Supply distinct titles within the same work-item parent.")
        if row["kind"] == "task" and parent is None and parent_id is None:
            raise invalid("A Task requires its native parent.")
        additional = row.get("additionalArtifacts", [])
        if not isinstance(additional, list) or len(additional) > 16:
            raise invalid("Supply a bounded list of additional artifacts.")
        artifacts = _artifacts(row)
        if any(
            not isinstance(artifact, dict)
            or set(artifact) != {"kind", "title", "content", "revision"}
            or not all(_text(artifact.get(key)) for key in artifact)
            or artifact["revision"]
            != "sha256:" + hashlib.sha256(artifact["content"].encode()).hexdigest()
            for artifact in artifacts
        ):
            raise invalid(
                "The artifact must contain its exact content and SHA-256 revision."
            )
        if len({(a["kind"], a["title"]) for a in artifacts}) != len(artifacts):
            raise invalid("Supply unique artifact kinds and titles per work item.")
        for artifact in artifacts:
            if artifact["kind"] == "requirements":
                ids = requirement_ids(artifact["content"])
                if not ids or len(ids) != len(set(ids)):
                    raise invalid(
                        "Named requirements must use unique leading requirement IDs."
                    )
        seen[row["ref"]] = row["kind"]
        keys.add(row["requestKey"])
        titles.add(title_scope)
        result.append({**row, "state": _desired_state(row)})
    return tuple(result)


def _identity(item: WorkItem, row: dict[str, Any], parent: str | None) -> bool:
    return (
        item.kind.value == row["kind"]
        and item.title == row["title"]
        and item.description == row["description"]
        and (item.parent_id or None) == parent
    )


def _existing(tracker: Any, row: dict[str, Any], parent: str | None) -> WorkItem | None:
    try:
        item = tracker.find_create_request(row["requestKey"])
    except IntegrationError as error:
        if error.code != "work_item_not_found":
            raise
        return None
    if not _identity(item, row, parent):
        raise conflict(
            "The existing keyed item differs from the approved batch; reconcile it without creating a replacement."
        )
    return item


def _duplicates(
    tracker: Any, row: dict[str, Any], parent: str | None, expected: WorkItem | None
) -> None:
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page = tracker.search_work_items(row["title"], cursor)
        for item in page["items"]:
            # Adapter pages contain normalized dictionaries.
            if (
                item["title"].strip().casefold() == row["title"].strip().casefold()
                and (item["parent_id"] or None) == parent
                and (expected is None or item["id"] != expected.id)
            ):
                raise conflict(
                    "A possible duplicate already exists; reconcile the existing work item."
                )
        cursor = page.get("nextCursor") or page.get("cursor")
        if cursor is None:
            return
        if cursor in seen or len(seen) >= 100:
            raise conflict("Duplicate lookup did not complete.")
        seen.add(cursor)


def _artifacts(row: dict[str, Any]) -> tuple[Any, ...]:
    first = row.get("artifact")
    return (*(() if first is None else (first,)), *row.get("additionalArtifacts", []))


def _artifact_present(tracker: Any, item: WorkItem, artifact: dict[str, Any]) -> bool:
    matching = tuple(
        value
        for value in tracker.list_artifacts(item.id, artifact["kind"])
        if value.title == artifact["title"]
    )
    if any(
        value.revision != artifact["revision"]
        or _artifact_content(value) != artifact["content"]
        for value in matching
    ):
        raise conflict("An existing artifact differs from the approved artifact.")
    return bool(matching)


def _parent(
    tracker: Any, row: dict[str, Any], parents: dict[str, WorkItem]
) -> str | None:
    if row.get("parent") is not None:
        return parents[row["parent"]].id
    if row.get("parentId") is None:
        return None
    parent = tracker.get_work_item(row["parentId"])
    if WorkItemKind(row["kind"]) not in WORK_ITEM_ROLES[parent.kind].child_kinds:
        raise invalid("The existing tracker parent cannot contain this work item.")
    return parent.id


def publication(
    tracker: Any,
    config: Any,
    raw: Any,
    approved: str | None = None,
    *,
    read_only: bool = False,
) -> dict[str, Any]:
    """Preview or commit the same exact logical batch on the configured tracker."""
    if config.tracker.get("adapter") != "local_tracker":
        raise invalid(
            "Keyed native batch publication is not qualified for this tracker."
        )
    rows = _rows(raw)
    # Bind to the actual provider configuration, not a path chosen by a caller.
    destination = {"project": str(config.project_root), "tracker": config.tracker}
    approval = digest({"destination": destination, "items": rows})
    if read_only and approved is None:
        raise invalid("Supply the exact saved publication approval for read-back.")
    if approved is not None and approval != approved:
        raise conflict(
            "Publication approval does not match this exact batch and destination."
        )
    # Preflight each existing key, duplicate and attachment before any write.
    parents: dict[str, WorkItem] = {}
    for row in rows:
        parent = row.get("parent")
        parent_known = parent is None or parent in parents
        parent_id = _parent(tracker, row, parents) if parent_known else None
        item = _existing(tracker, row, parent_id) if parent_known else None
        if parent_known:
            _duplicates(tracker, row, parent_id, item)
        if item is not None:
            for artifact in _artifacts(row):
                _artifact_present(tracker, item, artifact)
            parents[row["ref"]] = item
    if approved is None:
        return {
            "kind": "publication-preview",
            "approvalDigest": approval,
            "destination": {
                "project": str(config.project_root),
                "board": config.tracker.get("root") or "Configured local board",
            },
            "items": [
                {
                    "ref": row["ref"],
                    "kind": row["kind"],
                    "title": row["title"],
                    "parent": row.get("parent"),
                    "parentId": row.get("parentId"),
                    "descriptionRevision": "sha256:"
                    + hashlib.sha256(row["description"].encode()).hexdigest(),
                    "artifactRevision": (row.get("artifact") or {}).get("revision"),
                    **(
                        {
                            "additionalArtifacts": [
                                {
                                    key: artifact[key]
                                    for key in ("kind", "title", "revision")
                                }
                                for artifact in row["additionalArtifacts"]
                            ]
                        }
                        if row.get("additionalArtifacts")
                        else {}
                    ),
                    "state": row["state"],
                }
                for row in rows
            ],
        }
    parents = {}
    receipts = []
    for row in rows:
        parent_id = _parent(tracker, row, parents)
        item = _existing(tracker, row, parent_id)
        _duplicates(tracker, row, parent_id, item)
        if item is None:
            if read_only:
                raise IntegrationError(
                    "publication_incomplete",
                    "The approved batch is not fully published. Reconcile the existing native operation before authorizing further writes.",
                )
            item = tracker.create_work_item(
                row["kind"],
                row["title"],
                row["description"],
                parent_id,
                request_key=row["requestKey"],
            )
        item = tracker.get_work_item(item.id)
        if not _identity(item, row, parent_id):
            raise conflict("Tracker read-back does not match the approved item.")
        for artifact in _artifacts(row):
            if not _artifact_present(tracker, item, artifact):
                if read_only:
                    raise IntegrationError(
                        "publication_incomplete",
                        "An approved artifact is missing. Reconcile the existing native operation before authorizing further writes.",
                    )
                tracker.publish_artifact(
                    item.id,
                    artifact["kind"],
                    artifact["title"],
                    artifact["content"],
                    artifact["revision"],
                )
            if not _artifact_present(tracker, item, artifact):
                raise conflict("Tracker artifact read-back could not be verified.")
        if row["state"] == "done" and item.state.value != "done":
            if read_only:
                raise IntegrationError(
                    "publication_incomplete",
                    "The approved completed Task has not reached Done. Reconcile the existing native operation before authorizing further writes.",
                )
            tracker.transition_work_item(
                item.id,
                "done",
                expected_state="backlog",
                expected_task={
                    "parent": parent_id,
                    "title": row["title"],
                    "description": row["description"],
                },
            )
            item = tracker.get_work_item(item.id)
        if row["state"] == "done" and item.state.value != "done":
            raise conflict("The native completed Task state could not be verified.")
        parents[row["ref"]] = item
        receipts.append(
            {
                "ref": row["ref"],
                "id": item.id,
                "kind": row["kind"],
                "parent": parent_id or "",
            }
        )
    return {
        "kind": "publication-read-back",
        "approvalDigest": approval,
        "items": receipts,
    }
