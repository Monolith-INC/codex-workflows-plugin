"""Filesystem-backed local tracker provider and adapter."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any

from .adapters import (
    TrackerAdapter,
    _artifact,
    _complete_items,
    _encode_artifact_envelope,
    _page,
    _parse_artifact_envelope,
    _work_item,
)
from .board_files import (
    FileEdit,
    board_lock,
    commit_edits,
    confined,
    read_text,
    recover,
)
from .board_links import repair_links
from .contracts import (
    WORK_ITEM_ROLES,
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from .local_identity import numeric_alias
from .markdown_record import encode_header, filename
from .markdown_tracker import (
    completion_verified,
    managed_document,
    read_record,
    shape,
    split_frontmatter,
)

LOCAL_TRACKER_BINDINGS = {
    "checkpoint_scope": "checkpoint_scope",
    "get_work_item": "get_work_item",
    "search_work_items": "search_work_items",
    "create_work_item": "create_work_item",
    "update_work_item": "update_work_item",
    "find_create_request": "find_create_request",
    "list_children": "list_children",
    "transition_work_item": "transition_work_item",
    "publish_artifact": "publish_artifact",
    "list_artifacts": "list_artifacts",
    "link_development_artifact": "link_development_artifact",
}

LOCAL_TRACKER_TOOLS = [
    {
        "name": "get_work_item",
        "description": "Retrieve one local tracker work item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "search_work_items",
        "description": "Search local tracker work items.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {"query": {"type": "string"}, "cursor": {"type": "string"}},
        },
    },
    {
        "name": "create_work_item",
        "description": "Create a local epic, feature, story, task, or bug.",
        "inputSchema": {
            "type": "object",
            "required": ["kind", "title"],
            "properties": {
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "parentRef": {"type": "string"},
                "requestKey": {"type": "string"},
            },
        },
    },
    {
        "name": "update_work_item",
        "description": "Update a local JSON item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "changes"],
            "properties": {"ref": {"type": "string"}, "changes": {"type": "object"}},
        },
    },
    {
        "name": "find_create_request",
        "description": "Read an existing keyed creation.",
        "inputSchema": {
            "type": "object",
            "required": ["requestKey"],
            "properties": {"requestKey": {"type": "string"}},
        },
    },
    {
        "name": "list_children",
        "description": "List local child work items.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "transition_work_item",
        "description": "Transition a local work item to a logical state.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "state"],
            "properties": {
                "ref": {"type": "string"},
                "state": {"type": "string"},
                "expectedState": {
                    "type": "string",
                    "description": "For guarded local Task Done: in_progress for normal work, or backlog for exact reconciliation. Native Definition of Done still applies.",
                },
                "expectedTask": {
                    "type": "object",
                    "description": "Exact parent, title and description; required for backlog reconciliation and optional for an in_progress Task.",
                },
            },
        },
    },
    {
        "name": "publish_artifact",
        "description": "Publish a versioned artifact to a local work item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "kind", "title", "content", "revision"],
            "properties": {
                "ref": {"type": "string"},
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "revision": {"type": "string"},
            },
        },
    },
    {
        "name": "list_artifacts",
        "description": "List local artifacts for a work item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}, "kind": {"type": "string"}},
        },
    },
    {
        "name": "link_development_artifact",
        "description": "Persist a local development artifact link.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "url"],
            "properties": {
                "ref": {"type": "string"},
                "url": {"type": "string"},
                "type": {"type": "string"},
            },
        },
    },
]

_PREFIXES = {
    WorkItemKind.EPIC: "EPIC",
    WorkItemKind.FEATURE: "FEATURE",
    WorkItemKind.USER_STORY: "STORY",
    WorkItemKind.TASK: "TASK",
    WorkItemKind.BUG: "BUG",
}


class LocalTrackerAdapter(TrackerAdapter):
    """Local tracker transport through its project-local MCP provider."""

    def get_work_item(self, ref: str) -> WorkItem:
        return _work_item(self._call("get_work_item", {"ref": ref}), self.mappings)

    def search_work_items(
        self, query: str, cursor: str | None = None
    ) -> dict[str, Any]:
        return _page(
            self._call("search_work_items", {"query": query, "cursor": cursor}),
            self.mappings,
        )

    def create_work_item(
        self,
        kind: str,
        title: str,
        description: str,
        parent_ref: str | None = None,
        request_key: str | None = None,
    ) -> WorkItem:
        args = {"kind": kind, "title": title, "description": description}
        if parent_ref:
            args["parentRef"] = parent_ref
        if request_key is not None:
            args["requestKey"] = request_key
        return _work_item(self._call("create_work_item", args), self.mappings)

    def update_work_item(self, ref: str, changes: dict[str, Any]) -> WorkItem:
        return _work_item(
            self._call("update_work_item", {"ref": ref, "changes": changes}),
            self.mappings,
        )

    def find_create_request(self, request_key: str) -> WorkItem:
        return _work_item(
            self._call("find_create_request", {"requestKey": request_key}),
            self.mappings,
        )

    def transition_work_item(
        self, ref: str, state: str, *, expected_state=None, expected_task=None
    ) -> WorkItem:
        return _work_item(
            self._call(
                "transition_work_item",
                {
                    "ref": ref,
                    "state": state,
                    **(
                        {"expectedState": expected_state, "expectedTask": expected_task}
                        if expected_state is not None or expected_task is not None
                        else {}
                    ),
                },
            ),
            self.mappings,
        )

    def list_children(self, ref: str) -> list[WorkItem]:
        result = self._call("list_children", {"ref": ref})
        return [_work_item(item, self.mappings) for item in _complete_items(result)]

    def publish_artifact(
        self,
        ref: str,
        kind: str,
        title: str,
        content: str,
        revision: str,
    ) -> ArtifactRef:
        value = self._call(
            "publish_artifact",
            {
                "ref": ref,
                "kind": kind,
                "title": title,
                "content": content,
                "revision": revision,
            },
        )
        artifact = _artifact(
            value,
            fallback_kind=kind,
            fallback_title=title,
            fallback_revision=revision,
        )
        attempts = value.get("attempts") if isinstance(value, dict) else None
        return ArtifactRef(
            artifact.id,
            artifact.kind,
            artifact.title,
            artifact.revision,
            artifact.url,
            dict(artifact.provider_data),
            value.get("outcome") if isinstance(value, dict) else None,
            int(attempts) if isinstance(attempts, int) else attempts,
        )

    def list_artifacts(self, ref: str, kind: str | None = None) -> list[ArtifactRef]:
        result = self._call("list_artifacts", {"ref": ref, "kind": kind})
        return [_artifact(item) for item in _complete_items(result)]

    def link_development_artifact(
        self,
        ref: str,
        artifact_url: str,
        artifact_type: str = "pull_request",
    ) -> dict[str, Any]:
        return self._call(
            "link_development_artifact",
            {"ref": ref, "url": artifact_url, "type": artifact_type},
        )


@contextmanager
def _board_lock(root: Path):
    with board_lock(root):
        yield


def _locked_mutation(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with _board_lock(self.root):
            recover(self.root, self.journal)
            return method(self, *args, **kwargs)

    return invoke


def _locked_read(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with _board_lock(self.root):
            recover(self.root, self.journal)
            return method(self, *args, **kwargs)

    return invoke


def _artifact_filename(kind: str, title: str, revision: str) -> str:
    safe_kind = re.sub(r"[^A-Za-z0-9._-]+", "-", kind).strip("-") or "artifact"
    safe_title = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-") or "artifact"
    return f"{safe_kind}--{safe_title}--r{revision}.md"


def _publish_markdown(
    path: Path, target: Path, before: str | None, content: str
) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    ) as staged:
        temporary = Path(staged.name)
        staged.write(content)
        staged.flush()
        os.fsync(staged.fileno())
    try:
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != before:
            raise IntegrationError(
                "board_write_conflict",
                "Markdown work item changed; retry the operation.",
            )
        if path != target or before is None:
            try:
                os.link(temporary, target)
            except FileExistsError as exc:
                raise IntegrationError(
                    "board_write_conflict", "Markdown target already exists."
                ) from exc
            if path != target:
                if path.read_text(encoding="utf-8") != before:
                    raise IntegrationError(
                        "board_write_conflict",
                        "Markdown source changed during move; reconcile both files.",
                    )
                path.unlink()
        else:
            os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


class LocalTrackerStore:
    """Store work items and workflow artifacts below ``.local-tracker``."""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        project_root = Path(str(config.get("projectRoot") or Path.cwd())).resolve()
        candidate = Path(str(config.get("root") or ".local-tracker"))
        root = (
            (project_root / candidate).resolve()
            if not candidate.is_absolute()
            else candidate.resolve()
        )
        try:
            root.relative_to(project_root)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_config", "local tracker root must be inside the project."
            ) from exc
        self.root = root
        self.project_root = project_root
        self.storage_format = config.get("storageFormat", "json")
        if self.storage_format not in ("json", "markdown"):
            raise IntegrationError(
                "invalid_config", "storageFormat must be json or markdown."
            )
        self.toolkit = Path(str(config.get("toolkitExecutable") or ""))
        if self.storage_format == "markdown" and not self.toolkit.is_file():
            raise IntegrationError(
                "invalid_config", "Markdown storage requires toolkitExecutable."
            )
        self.lanes = config.get("lanes") or {
            state.value: state.value for state in LogicalState
        }
        if (
            not isinstance(self.lanes, dict)
            or set(self.lanes) != {state.value for state in LogicalState}
            or any(
                not isinstance(name, str)
                or not name
                or Path(name).name != name
                or name in (".", "..")
                for name in self.lanes.values()
            )
            or len({name.casefold() for name in self.lanes.values()}) != len(self.lanes)
        ):
            raise IntegrationError(
                "invalid_board_lanes",
                "Choose a distinct simple directory name for each logical state.",
            )
        self.journal = root / (
            ".markdown-board-pending.json"
            if self.storage_format == "markdown"
            else ".json-board-pending.json"
        )
        self.sequence = root / ".markdown-board-sequence"
        self.version = root / ".markdown-board-version"
        artifacts_lane = config.get("artifactsLane", "artifacts")
        if (
            not isinstance(artifacts_lane, str)
            or not artifacts_lane
            or Path(artifacts_lane).name != artifacts_lane
            or artifacts_lane in (".", "..")
            or artifacts_lane.casefold()
            in {name.casefold() for name in self.lanes.values()}
        ):
            raise IntegrationError(
                "invalid_board_lanes",
                "Choose a distinct simple artifacts directory name.",
            )
        self.artifacts_root = root / artifacts_lane
        if not config.get("readOnly"):
            self._ensure_layout()

    def checkpoint_scope(self):
        identity = {
            "project": str(self.project_root),
            "root": str(self.root),
            "lanes": self.lanes,
            "artifacts": str(self.artifacts_root),
            "format": self.storage_format,
        }
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {
            "adapter": "local",
            "destination": self.root.as_uri(),
            "scope": self._continuity_scope(identity, digest)
            if self.storage_format == "json"
            else digest,
            "receipt": {"kind": "local", "label": "Delivery"},
        }

    def _continuity_scope(self, identity: dict[str, Any], current: str) -> str:
        marker = self.root / ".layout-continuity.json"
        capitalized = {
            "backlog": "Backlog",
            "ready": "Ready",
            "in_progress": "Active",
            "done": "Done",
            "canceled": "Canceled",
        }
        if self.lanes != capitalized or self.artifacts_root != self.root / "Artifacts":
            return current
        if marker.is_symlink():
            raise IntegrationError(
                "invalid_layout_continuity", "The binding must be a regular file."
            )
        if not marker.exists():
            return current
        legacy = {
            **identity,
            "lanes": {state.value: state.value for state in LogicalState},
            "artifacts": str(self.root / "artifacts"),
        }
        expected = hashlib.sha256(
            json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        try:
            binding = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IntegrationError(
                "invalid_layout_continuity",
                "Restore the validated layout continuity binding.",
            ) from exc
        index = self.root / ".layout-artifact-identities.json"
        try:
            if index.is_symlink():
                raise ValueError("index must be a regular file")
            index_hash = hashlib.sha256(index.read_bytes()).hexdigest()
        except (OSError, ValueError) as exc:
            raise IntegrationError(
                "invalid_layout_continuity",
                "Restore the bound artifact identity index.",
            ) from exc
        if binding != {
            "version": 1,
            "project": str(self.project_root),
            "root": str(self.root),
            "legacyScope": expected,
            "artifactIndexSha256": index_hash,
        }:
            raise IntegrationError(
                "invalid_layout_continuity",
                "The layout continuity binding does not match this tracker.",
            )
        return expected

    def _record_edits(self, path, record, updated, target):
        """Plan one locked record change using the existing format's storage effects."""
        before = path.read_text(encoding="utf-8")
        observed = read_record(before) if path.suffix == ".md" else json.loads(before)
        if observed != record:
            raise IntegrationError(
                "board_write_conflict", "Reconcile the item before retrying the change."
            )
        if path.suffix == ".md":
            updated = {**updated, "boardPath": target.relative_to(self.root).as_posix()}
            content = self.prepare_markdown(updated, before)
            if updated["state"] == "done" and not (
                completion_verified(before, record)
                and completion_verified(content, updated)
            ):
                raise IntegrationError(
                    "completion_pending",
                    "Verify the local Definition of Done before marking Done.",
                )
            return self.plan_markdown_move(
                path, target, before, content, record.get("boardPath")
            )
        if self.storage_format == "markdown":
            raise IntegrationError(
                "legacy_record_requires_import",
                "Import this legacy JSON record before mutating it in Markdown mode.",
            )
        content = json.dumps(updated, indent=2, sort_keys=True) + "\n"
        return (
            (
                FileEdit(target.relative_to(self.root).as_posix(), None, content),
                FileEdit(path.relative_to(self.root).as_posix(), before, None),
            )
            if target != path
            else (FileEdit(path.relative_to(self.root).as_posix(), before, content),)
        )

    def _checkpoint_record(self, path, record, checkpoint, state, *, ordered=False):
        key, revision = str(record["key"]), checkpoint["revision"]
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]+", key)
            or not isinstance(revision, str)
            or not re.fullmatch(r"[A-Za-z0-9._:-]+", revision)
            or revision in (".", "..")
        ):
            raise IntegrationError(
                "unsafe_path", "Invalid checkpoint receipt identity."
            )
        target = (
            self.markdown_path({**record, "state": state})
            if path.suffix == ".md"
            else self.root / self.lanes[state] / path.name
        )
        receipt = (
            self.artifacts_root
            / key
            / _artifact_filename(checkpoint["kind"], checkpoint["title"], revision)
        )
        confined(self.root, target.relative_to(self.root).as_posix())
        confined(self.root, receipt.relative_to(self.root).as_posix())
        if receipt.exists() or (target != path and target.exists()):
            raise IntegrationError(
                "board_write_conflict", "Checkpoint destination already exists."
            )
        updated = {
            **record,
            "state": state,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            **(
                {
                    "checkpointArtifactOrder": [
                        *(p.name for p in self._ordered_artifact_paths(record)),
                        receipt.name,
                    ]
                }
                if ordered
                else {}
            ),
        }
        move = self._record_edits(path, record, updated, target)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        commit_edits(
            self.root,
            self.journal,
            (
                FileEdit(
                    receipt.relative_to(self.root).as_posix(),
                    None,
                    _encode_artifact_envelope(**checkpoint),
                ),
                *move,
            ),
        )
        return {"id": str(record["id"]), "receiptRevision": revision}

    def _checkpoint_snapshot(self, request):
        scope = self.checkpoint_scope()
        path, record = self._find_record(request["ref"])
        story = self._work_item(record)
        children = tuple(
            self._work_item(child)
            for _, child in self._records()
            if str(child.get("parentId") or "") == story.id
        )
        artifacts = tuple(self._list_artifacts(story.id))
        return scope, path, record, story, children, artifacts

    @_locked_mutation
    def commit_delivery(self, request):
        from .story_delivery import validate_local_delivery

        scope, path, record, story, children, artifacts = self._checkpoint_snapshot(
            request
        )
        validate_local_delivery(request, scope, story, children, artifacts)
        return self._checkpoint_record(path, record, request["checkpoint"], "done")

    @_locked_mutation
    def commit_story_checkpoint(self, request):
        from .local_story_checkpoint import validate

        scope, path, record, story, children, artifacts = self._checkpoint_snapshot(
            request
        )
        checkpoint, state = validate(self, request, scope, story, children, artifacts)
        return self._checkpoint_record(path, record, checkpoint, state, ordered=True)

    def _done_receipt_path(self, original_id, operation_id):
        from .board_files import confined

        if not all(
            isinstance(value, str) and value.strip() and len(value) <= 512
            for value in (original_id, operation_id)
        ):
            raise IntegrationError(
                "invalid_arguments", "Supply an item and stable operation ID."
            )
        identity = json.dumps(
            [original_id, operation_id], separators=(",", ":"), ensure_ascii=False
        )
        name = hashlib.sha256(identity.encode()).hexdigest() + ".json"
        return confined(self.root, f".done-actions/{name}")

    def _read_done_action(self, original_id, operation_id):
        path = self._done_receipt_path(original_id, operation_id)
        raw = read_text(path)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IntegrationError(
                "local_storage_error", "Invalid correction receipt."
            ) from exc
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("request"), dict)
            or not isinstance(value.get("result"), dict)
        ):
            raise IntegrationError("local_storage_error", "Invalid correction receipt.")
        if (
            value["request"].get("originalId") != original_id
            or value["request"].get("operationId") != operation_id
        ):
            raise IntegrationError(
                "local_storage_error", "Correction receipt identity mismatch."
            )
        return value

    @_locked_read
    def read_done_action(self, original_id, operation_id):
        self.checkpoint_scope()
        return self._read_done_action(original_id, operation_id)

    @_locked_mutation
    def commit_done_action(self, request):
        from .board_files import confined
        from .done_action import snapshot_digest

        scope = self.checkpoint_scope()
        if not isinstance(request, dict):
            raise IntegrationError("invalid_arguments", "Supply the approved action.")
        original_id, operation_id = (
            request.get("originalId"),
            request.get("operationId"),
        )
        receipt_path = self._done_receipt_path(original_id, operation_id)
        if (
            request.get("expectedScope") != scope["scope"]
            or request.get("expectedDestination") != scope["destination"]
        ):
            raise IntegrationError("scope_changed", "The tracker destination changed.")
        existing = self._read_done_action(original_id, operation_id)
        if existing is not None:
            if existing["request"] != request:
                raise IntegrationError(
                    "operation_conflict",
                    "The operation ID is bound to different input.",
                )
            return existing["result"]
        action, reason = request.get("action"), request.get("reason")
        if (
            action not in ("correct", "recur")
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise IntegrationError(
                "invalid_arguments", "Choose an action and give a reason."
            )
        path, record = self._find_record(original_id)
        before = path.read_text(encoding="utf-8")
        try:
            observed = (
                read_record(before) if path.suffix == ".md" else json.loads(before)
            )
        except json.JSONDecodeError as exc:
            raise IntegrationError(
                "board_write_conflict", "The item changed; retry."
            ) from exc
        if observed != record:
            raise IntegrationError("board_write_conflict", "The item changed; retry.")
        story = self._work_item(record)
        if story.id != original_id or story.state != LogicalState.DONE:
            raise IntegrationError(
                "delivery_changed", "The selected item is not the exact Done item."
            )
        if request.get("snapshotDigest") != snapshot_digest(
            story, tuple(self._list_artifacts(story.id))
        ):
            raise IntegrationError(
                "delivery_changed", "The item or its evidence changed."
            )
        now = datetime.now(timezone.utc).isoformat()
        if action == "correct":
            target = (
                self.markdown_path({**record, "state": "in_progress"})
                if path.suffix == ".md"
                else self.root / self.lanes[LogicalState.IN_PROGRESS.value] / path.name
            )
            history = record.get("doneCorrections", [])
            if not isinstance(history, list):
                raise IntegrationError(
                    "local_storage_error", "Invalid correction history."
                )
            updated = {
                **record,
                "state": "in_progress",
                "updatedAt": now,
                "doneCorrections": [
                    *history,
                    {
                        "operationId": operation_id,
                        "reason": reason,
                        "receipt": receipt_path.relative_to(self.root).as_posix(),
                    },
                ],
            }
            item_id = story.id
        else:
            title, description = request.get("title"), request.get("description")
            if (
                not isinstance(title, str)
                or not title.strip()
                or not isinstance(description, str)
            ):
                raise IntegrationError(
                    "invalid_arguments", "Supply the recurrence title and description."
                )
            item_id = self._next_key(story.kind)
            updated = {
                "id": item_id,
                "key": item_id,
                "title": title,
                "kind": story.kind.value,
                "state": "backlog",
                "description": description,
                "parentId": story.parent_id,
                "createdAt": now,
                "updatedAt": now,
                "links": [{"type": "recurrence_of", "workItemId": story.id}],
            }
            target = self._new_record_path(updated)
        confined(self.root, target.relative_to(self.root).as_posix())
        if target.exists():
            raise IntegrationError(
                "board_write_conflict", "The target item already exists."
            )
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        result = {
            "originalId": original_id,
            "operationId": operation_id,
            "action": action,
            "itemId": item_id,
        }
        receipt = (
            json.dumps({"request": request, "result": result}, sort_keys=True, indent=2)
            + "\n"
        )
        changes = (
            self._record_edits(path, record, updated, target)
            if action == "correct"
            else self._new_record_edits(updated, target)
        )
        edits = (
            FileEdit(receipt_path.relative_to(self.root).as_posix(), None, receipt),
            *changes,
        )
        commit_edits(self.root, self.journal, edits)
        return result

    def _ensure_layout(self) -> None:
        for state in LogicalState:
            (self.root / self.lanes[state.value]).mkdir(parents=True, exist_ok=True)
        self.artifacts_root.mkdir(parents=True, exist_ok=True)

    @_locked_read
    def get_work_item(self, ref: str) -> WorkItem:
        _path, record = self._find_record(ref)
        return self._work_item(record)

    @_locked_read
    def search_work_items(
        self, query: str, cursor: str | None = None
    ) -> dict[str, Any]:
        needle = query.strip().lower()
        matches = [
            self._work_item(record)
            for _path, record in self._records()
            if not needle
            or needle in str(record.get("key", "")).lower()
            or needle in str(record.get("title", "")).lower()
            or needle in str(record.get("description", "")).lower()
        ]
        matches.sort(key=lambda item: item.key)
        start = int(cursor or 0)
        page = matches[start : start + 50]
        next_cursor = (
            str(start + len(page)) if start + len(page) < len(matches) else None
        )
        return {"items": [item.__dict__ for item in page], "nextCursor": next_cursor}

    @_locked_mutation
    def create_work_item(
        self,
        kind: str,
        title: str,
        description: str,
        parent_ref: str | None = None,
        request_key: str | None = None,
    ) -> WorkItem:
        if request_key is not None and (
            not isinstance(request_key, str)
            or not re.fullmatch(r"[a-f0-9]{64}", request_key)
        ):
            raise IntegrationError(
                "create_request_conflict",
                "A valid tracker create key is required.",
            )
        try:
            work_kind = WorkItemKind(kind)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_work_item", f"Unsupported work-item kind: {kind}"
            ) from exc
        if (
            self.storage_format == "markdown"
            and work_kind == WorkItemKind.TASK
            and not parent_ref
        ):
            raise IntegrationError(
                "invalid_hierarchy", "A Task requires a User Story or Bug parent."
            )
        parent_id: str | None = None
        if parent_ref:
            _parent_path, parent = self._find_record(parent_ref)
            parent_kind = WorkItemKind(str(parent["kind"]))
            if work_kind not in WORK_ITEM_ROLES[parent_kind].child_kinds:
                raise IntegrationError(
                    "invalid_hierarchy",
                    f"{parent_kind.value} work items cannot contain {work_kind.value} work items.",
                )
            parent_id = str(parent["id"])
        creation_digest = hashlib.sha256(
            json.dumps(
                [kind, title, description, parent_id or ""],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if request_key is not None:
            matches = [
                record
                for _, record in self._records()
                if isinstance(record.get("creation"), dict)
                and record["creation"].get("key") == request_key
            ]
            if matches:
                if (
                    len(matches) != 1
                    or matches[0].get("creation", {}).get("digest") != creation_digest
                    or any(
                        matches[0].get(k) != v
                        for k, v in {
                            "kind": kind,
                            "title": title,
                            "description": description,
                            "parentId": parent_id,
                        }.items()
                    )
                ):
                    raise IntegrationError(
                        "create_request_conflict",
                        "The create key conflicts with an existing item.",
                    )
                return self._work_item(matches[0])
        key = self._next_key(work_kind)
        now = datetime.now(timezone.utc).isoformat()
        record = {
            "id": key,
            "key": key,
            "title": title,
            "kind": work_kind.value,
            "state": LogicalState.BACKLOG.value,
            "description": description,
            "parentId": parent_id,
            "createdAt": now,
            "updatedAt": now,
            "links": [],
        }
        if request_key is not None:
            record = {
                **record,
                "creation": {"key": request_key, "digest": creation_digest},
            }
        path = self._new_record_path(record)
        commit_edits(self.root, self.journal, self._new_record_edits(record, path))
        if path.suffix == ".md":
            record = {**record, "boardPath": path.relative_to(self.root).as_posix()}
        return self._work_item(record)

    def _new_record_path(self, record):
        return (
            self.markdown_path(record)
            if self.storage_format == "markdown"
            else self.root / self.lanes[record["state"]] / f"{record['key']}.json"
        )

    def _new_record_edits(self, record, path):
        name = path.relative_to(self.root).as_posix()
        if path.suffix == ".md":
            record = {**record, "boardPath": name}
            return (
                FileEdit(name, None, self.prepare_markdown(record)),
                FileEdit(
                    self.sequence.name,
                    read_text(self.sequence),
                    f"{int(record['key'].rsplit('-', 1)[1])}\n",
                ),
                FileEdit(self.version.name, read_text(self.version), "1\n"),
            )
        return (
            FileEdit(name, None, json.dumps(record, indent=2, sort_keys=True) + "\n"),
        )

    @_locked_read
    def find_create_request(self, request_key: str) -> WorkItem:
        if not isinstance(request_key, str) or not re.fullmatch(
            r"[a-f0-9]{64}", request_key
        ):
            raise IntegrationError(
                "create_request_conflict",
                "A valid tracker create key is required.",
            )
        matches = [
            record
            for _, record in self._records()
            if isinstance(record.get("creation"), dict)
            and record["creation"].get("key") == request_key
        ]
        if not matches:
            raise IntegrationError(
                "work_item_not_found", "No item has the requested create key."
            )
        if len(matches) != 1:
            raise IntegrationError(
                "create_request_conflict", "The create key is ambiguous."
            )
        return self._work_item(matches[0])

    @_locked_mutation
    def update_work_item(self, ref: str, changes: dict[str, Any]) -> WorkItem:
        if (
            not isinstance(changes, dict)
            or not changes
            or set(changes) - {"title", "description", "parent"}
            or any(not isinstance(value, str) for value in changes.values())
            or ("title" in changes and not changes["title"].strip())
        ):
            raise IntegrationError(
                "invalid_work_item",
                "Supply valid title, description, or parent changes.",
            )
        path, record = self._find_record(ref)
        parent_id = record.get("parentId")
        if "parent" in changes:
            parent_id = None
            if changes["parent"]:
                _, parent = self._find_record(changes["parent"])
                if (
                    parent["id"] == record["id"]
                    or WorkItemKind(record["kind"])
                    not in WORK_ITEM_ROLES[WorkItemKind(parent["kind"])].child_kinds
                ):
                    raise IntegrationError(
                        "invalid_hierarchy",
                        "The selected parent cannot contain this item.",
                    )
                parent_id = parent["id"]
        updated = {
            **record,
            **{k: v for k, v in changes.items() if k != "parent"},
            "parentId": parent_id,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        target = self.markdown_path(updated) if path.suffix == ".md" else path
        commit_edits(
            self.root, self.journal, self._record_edits(path, record, updated, target)
        )
        return self._work_item(updated)

    @_locked_mutation
    def transition_work_item(
        self, ref: str, state: str, *, expected_state=None, expected_task=None
    ) -> WorkItem:
        try:
            target_state = LogicalState(state)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_state", f"Unsupported logical state: {state}"
            ) from exc
        path, record = self._find_record(ref)
        if expected_state is not None or expected_task is not None:
            if not (
                target_state == LogicalState.DONE
                and record["kind"] == WorkItemKind.TASK.value
                and expected_state in ("backlog", "in_progress")
                and (
                    (expected_state == "in_progress" and expected_task is None)
                    or expected_task
                    == {
                        "parent": record["parentId"],
                        "title": record["title"],
                        "description": record["description"],
                    }
                )
                and record["state"] in (expected_state, "done")
            ):
                raise IntegrationError(
                    "checkpoint_changed",
                    "The approved Task or its expected state changed.",
                )
            if record["state"] == "done":
                return self._work_item(record)
        if (
            record["kind"] == WorkItemKind.USER_STORY.value
            and target_state == LogicalState.READY
        ):
            raise IntegrationError(
                "guarded_checkpoint_required",
                "Use the approved Story Ready checkpoint.",
            )
        previous = {
            key: value for key, value in record.items() if key != "completion_pending"
        }
        record = {
            **previous,
            "state": target_state.value,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        target = (
            self.markdown_path(record)
            if path.suffix == ".md"
            else self.root / self.lanes[target_state.value] / path.name
        )
        if path.suffix == ".md":
            before = path.read_text(encoding="utf-8")
            if {
                **{
                    key: value
                    for key, value in read_record(before).items()
                    if key != "completion_pending"
                },
                "state": previous["state"],
            } != previous:
                raise IntegrationError(
                    "board_write_conflict", "Markdown identity changed; retry."
                )
            record = {**record, "boardPath": target.relative_to(self.root).as_posix()}
            if target_state == LogicalState.DONE and not completion_verified(
                before, previous
            ):
                raise IntegrationError(
                    "completion_pending",
                    "Verify the local Definition of Done and isolate imported source before marking this item Done.",
                )
            content = shape(self.toolkit, record, before)
            if target_state == LogicalState.DONE and not (
                completion_verified(before, previous)
                and completion_verified(content, record)
            ):
                raise IntegrationError(
                    "completion_pending",
                    "Verify the local Definition of Done before marking this item Done.",
                )
            self.commit_markdown(
                self.plan_markdown_move(
                    path, target, before, content, previous.get("boardPath")
                )
            )
        else:
            self._write_record(path, record)
            if target != path:
                path.replace(target)
        return self._work_item(record)

    @_locked_read
    def list_children(self, ref: str) -> list[WorkItem]:
        _path, parent = self._find_record(ref)
        return [
            self._work_item(record)
            for _child_path, record in self._records()
            if str(record.get("parentId") or "") == str(parent["id"])
        ]

    @_locked_mutation
    def publish_artifact(
        self,
        ref: str,
        kind: str,
        title: str,
        content: str,
        revision: str,
    ) -> ArtifactRef:
        _path, record = self._find_record(ref)
        from scripts.policy.story_readiness import DEFAULT_CHECKPOINT_KINDS

        from .config import config_path, load_config
        from .story_ready import checkpoint_kinds

        configured = (
            checkpoint_kinds(load_config(self.project_root))
            if (
                config_path(self.project_root).is_file()
                or os.environ.get("CODEX_WORKFLOWS_CONFIG")
            )
            else DEFAULT_CHECKPOINT_KINDS
        )
        reserved = {
            configured["activation"],
            DEFAULT_CHECKPOINT_KINDS["activation"],
            configured["ready"],
            configured["start"],
            configured["delivery"],
            DEFAULT_CHECKPOINT_KINDS["ready"],
            DEFAULT_CHECKPOINT_KINDS["start"],
            DEFAULT_CHECKPOINT_KINDS["delivery"],
        }
        from .active_migration import RESERVED_KINDS

        if kind in reserved or kind in RESERVED_KINDS:
            raise IntegrationError(
                "guarded_checkpoint_required",
                "Ready, Start and Delivery receipts require a guarded checkpoint.",
            )
        identities = self._legacy_artifact_identities()
        existing = next(
            (
                artifact
                for artifact in self._list_artifacts(
                    str(record["id"]), kind, identities
                )
                if artifact.title == title and artifact.revision == revision
            ),
            None,
        )
        if existing is not None:
            return ArtifactRef(
                existing.id,
                existing.kind,
                existing.title,
                existing.revision,
                existing.url,
                existing.provider_data,
                "reused",
                0,
            )
        filename = _artifact_filename(kind, title, revision)
        path = self.artifacts_root / str(record["key"]) / filename
        confined(self.root, path.relative_to(self.root).as_posix())
        path.parent.mkdir(parents=True, exist_ok=True)
        # Preserve native publication order in the same atomic board edit as
        # the artifact. Hash filenames cannot identify the current revision.
        updated = {
            **record,
            "checkpointArtifactOrder": [
                *(p.name for p in self._ordered_artifact_paths(record)),
                path.name,
            ],
        }
        if path.exists():
            raise IntegrationError(
                "board_write_conflict", "Artifact destination already exists."
            )
        commit_edits(
            self.root,
            self.journal,
            (
                FileEdit(
                    path.relative_to(self.root).as_posix(),
                    None,
                    _encode_artifact_envelope(
                        kind=kind, title=title, revision=revision, content=content
                    ),
                ),
                *self._record_edits(_path, record, updated, _path),
            ),
        )
        return self._artifact(
            path,
            kind=kind,
            title=title,
            revision=revision,
            content=content,
            outcome="created",
            attempts=1,
            identities=identities,
        )

    @_locked_read
    def list_artifacts(self, ref: str, kind: str | None = None) -> list[ArtifactRef]:
        return self._list_artifacts(ref, kind)

    def _list_artifacts(
        self,
        ref: str,
        kind: str | None = None,
        identities: dict[str, str] | None = None,
    ) -> list[ArtifactRef]:
        _path, record = self._find_record(ref)
        identities = (
            self._legacy_artifact_identities() if identities is None else identities
        )
        artifacts: list[ArtifactRef] = []
        for path in self._ordered_artifact_paths(record):
            parsed = _parse_artifact_envelope(path.read_text(encoding="utf-8"))
            if parsed is None or (kind is not None and parsed["kind"] != kind):
                continue
            artifacts.append(self._artifact(path, identities=identities, **parsed))
        return artifacts

    def _ordered_artifact_paths(self, record: dict[str, Any]) -> tuple[Path, ...]:
        directory = self.artifacts_root / str(record["key"])
        paths = tuple(sorted(directory.glob("*.md"))) if directory.is_dir() else ()
        by_name = {path.name: path for path in paths}
        order = record.get("checkpointArtifactOrder", [])
        if (
            not isinstance(order, list)
            or not all(isinstance(name, str) and name in by_name for name in order)
            or len(order) != len(set(order))
        ):
            raise IntegrationError(
                "invalid_checkpoint_order", "The persisted artifact order is invalid."
            )
        known = set(order)
        return tuple(by_name[name] for name in order) + tuple(
            path for path in paths if path.name not in known
        )

    @_locked_mutation
    def link_development_artifact(
        self,
        ref: str,
        artifact_url: str,
        artifact_type: str = "pull_request",
    ) -> dict[str, Any]:
        path, record = self._find_record(ref)
        before = path.read_text(encoding="utf-8") if path.suffix == ".md" else None
        if before is not None and {
            key: value
            for key, value in read_record(before).items()
            if key != "completion_pending"
        } != {
            key: value for key, value in record.items() if key != "completion_pending"
        }:
            raise IntegrationError(
                "board_write_conflict", "Markdown metadata changed; retry."
            )
        link = {"url": artifact_url, "type": artifact_type}
        links = list(record.get("links") or [])
        if link not in links:
            links.append(link)
            record["links"] = links
            record["updatedAt"] = datetime.now(timezone.utc).isoformat()
            if before is not None:
                _publish_markdown(
                    path, path, before, shape(self.toolkit, record, before)
                )
            else:
                self._write_record(path, record)
        return {
            "linked": True,
            "mechanism": "local-record",
            "workItem": record["key"],
            **link,
        }

    def _records(self) -> list[tuple[Path, dict[str, Any]]]:
        records: list[tuple[Path, dict[str, Any]]] = []
        for state in LogicalState:
            directories = {self.root / self.lanes[state.value]}
            if self.storage_format == "markdown":
                directories.add(self.root / state.value)
            for path in (
                path
                for directory in sorted(directories)
                if directory.is_dir()
                for path in directory.iterdir()
                if (
                    path.suffix == ".json"
                    and directory
                    == self.root
                    / (
                        state.value
                        if self.storage_format == "markdown"
                        else self.lanes[state.value]
                    )
                )
                or (
                    self.storage_format == "markdown"
                    and path.suffix == ".md"
                    and directory == self.root / self.lanes[state.value]
                )
            ):
                try:
                    content = path.read_text(encoding="utf-8")
                    if path.suffix == ".md" and not managed_document(content):
                        continue
                    value = (
                        read_record(content)
                        if path.suffix == ".md"
                        else json.loads(content)
                    )
                except (OSError, json.JSONDecodeError) as exc:
                    raise IntegrationError(
                        "local_storage_error",
                        f"Could not read local work item {path}: {exc}",
                    ) from exc
                if isinstance(value, dict):
                    if path.suffix == ".md":
                        value = {
                            key: item
                            for key, item in value.items()
                            if key != "completion_pending"
                        }
                        if state == LogicalState.DONE and not completion_verified(
                            content, value
                        ):
                            value = {
                                **value,
                                "state": value.get("state")
                                if value.get("state") != "done"
                                else "ready",
                                "completion_pending": True,
                            }
                        else:
                            value = {**value, "state": state.value}
                    records.append((path, value))
        return records

    def _find_record(self, ref: str) -> tuple[Path, dict[str, Any]]:
        normalized = str(ref)
        matches = [
            (path, record)
            for path, record in self._records()
            if normalized in {str(record.get("id")), str(record.get("key"))}
        ]
        aliases = [
            (path, record)
            for path, record in self._records()
            if isinstance(record.get("migration_source"), dict)
            and record["migration_source"].get("id") == normalized
            and (path, record) not in matches
        ]
        matches += aliases
        if not matches and normalized.isdecimal():
            matches = [
                (path, record)
                for path, record in self._records()
                if numeric_alias(normalized, str(record.get("key", "")))
            ]
        if len(matches) > 1:
            raise IntegrationError(
                "duplicate_board_id",
                f"{ref} occurs more than once; choose a record to reassign.",
            )
        if matches:
            candidate = matches[0]
            number = re.search(r"-(\d+)$", str(candidate[1].get("key", "")))
            if (
                self.storage_format == "markdown"
                and number
                and sum(
                    1
                    for path, record in self._records()
                    if path.suffix == ".md"
                    and (found := re.search(r"-(\d+)$", str(record.get("key", ""))))
                    and int(found.group(1)) == int(number.group(1))
                )
                > 1
            ):
                raise IntegrationError(
                    "duplicate_board_id",
                    f"Numeric ID {number.group(1)} is assigned more than once; choose a record to reassign.",
                )
            return candidate
        raise IntegrationError(
            "work_item_not_found", f"Local work item not found: {ref}"
        )

    def _next_key(self, kind: WorkItemKind) -> str:
        if self.storage_format == "markdown":
            return self.allocate_markdown_key(kind)
        prefix = _PREFIXES[kind]
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
        numbers = [
            int(match.group(1))
            for _path, record in self._records()
            if (match := pattern.fullmatch(str(record.get("key") or ""))) is not None
        ]
        return f"{prefix}-{max(numbers, default=0) + 1:04d}"

    def plan_markdown_move(self, path, target, before, content, old_path=None):
        current = PurePosixPath(path.relative_to(self.root).as_posix())
        destination = PurePosixPath(target.relative_to(self.root).as_posix())
        original = PurePosixPath(str(old_path or current))
        if original.is_absolute() or ".." in original.parts:
            raise IntegrationError("unsafe_path", "Stored board path is invalid.")
        files = tuple(
            p for p in self.root.rglob("*") if p.is_file() and p.resolve() == p
        )
        known = frozenset(
            PurePosixPath(p.relative_to(self.root).as_posix())
            for p in files
            if p != path
        ) | {original}
        moved = repair_links(
            content, original, destination, original, destination, known
        )
        others = tuple(
            (p, p.read_text(encoding="utf-8"))
            for p in files
            if p != path
            and p.suffix == ".md"
            and not p.is_relative_to(self.artifacts_root)
        )
        repairs = tuple(
            (
                p,
                old,
                repair_links(
                    old,
                    PurePosixPath(p.relative_to(self.root).as_posix()),
                    PurePosixPath(p.relative_to(self.root).as_posix()),
                    original,
                    destination,
                    known,
                ),
            )
            for p, old in others
        )
        if moved.issues or any(result.issues for _, _, result in repairs):
            raise IntegrationError(
                "ambiguous_board_link",
                "A link cannot be repaired safely; resolve it before moving this item.",
            )
        incoming = tuple(
            FileEdit(p.relative_to(self.root).as_posix(), old, result.contents)
            for p, old, result in repairs
            if old != result.contents
        )
        if current == destination:
            return (FileEdit(str(current), before, moved.contents), *incoming)
        return (
            FileEdit(str(destination), None, moved.contents),
            *incoming,
            FileEdit(str(current), before, None),
        )

    @_locked_mutation
    def reconcile_markdown(self):
        if self.storage_format != "markdown":
            raise IntegrationError(
                "unsupported_capability", "Reconciliation requires Markdown storage."
            )
        reconciled = []
        for path, observed in self._records():
            if path.suffix != ".md":
                continue
            before = path.read_text(encoding="utf-8")
            original = {
                key: value
                for key, value in read_record(before).items()
                if key != "completion_pending"
            }
            if observed.get("completion_pending"):
                raise IntegrationError(
                    "completion_pending",
                    f"{path.name} was moved to Done without a complete local checklist.",
                )
            header, _ = split_frontmatter(before)
            title = original["title"]
            if "tracker_record:" in header:
                from scripts.vendor import yaml

                from .markdown_record import StrictLoader

                title = yaml.load(header, Loader=StrictLoader).get("title", title)
            if not isinstance(title, str) or not title.strip() or "\n" in title:
                raise IntegrationError(
                    "invalid_title", f"{path.name} needs a valid title."
                )
            desired = {
                **original,
                "title": title,
                "state": observed["state"],
            }
            target = self.markdown_path(desired)
            desired = {**desired, "boardPath": target.relative_to(self.root).as_posix()}
            if (
                desired == original
                and path == target
                and "tracker_schema:" in header
                and "completion_pending" not in read_record(before)
            ):
                continue
            content = shape(self.toolkit, desired, before)
            if desired["state"] == "done" and not (
                completion_verified(before, original)
                and completion_verified(content, desired)
            ):
                raise IntegrationError(
                    "completion_pending",
                    "Verify the local checklist before moving to Done.",
                )
            self.commit_markdown(
                self.plan_markdown_move(
                    path, target, before, content, original.get("boardPath")
                )
            )
            reconciled.append(desired["key"])
        return reconciled

    @_locked_mutation
    def reassign_markdown_collision(self, relative):
        path = self.root / relative
        if (
            path.resolve() != path
            or path.parent not in {self.root / name for name in self.lanes.values()}
            or path.suffix != ".md"
        ):
            raise IntegrationError(
                "unsafe_path", "Select a Markdown file directly inside a board lane."
            )
        before = path.read_text(encoding="utf-8")
        record = read_record(before)
        number = re.search(r"-(\d+)$", str(record.get("key", "")))
        matches = [
            (p, r)
            for p, r in self._records()
            if (m := re.search(r"-(\d+)$", str(r.get("key", ""))))
            and number
            and int(m.group(1)) == int(number.group(1))
        ]
        if len(matches) < 2:
            raise IntegrationError(
                "no_duplicate_board_id", "Select one of the colliding records."
            )
        key = self.allocate_markdown_key(record["kind"])
        revised = {**record, "id": key, "key": key}
        target = self.markdown_path(revised)
        revised = {**revised, "boardPath": target.relative_to(self.root).as_posix()}
        _, body = split_frontmatter(before)
        content = shape(
            self.toolkit, revised, "---\n" + encode_header(revised) + "---\n" + body
        )
        if record["state"] == "done" and not (
            completion_verified(before, record)
            and completion_verified(content, revised)
        ):
            raise IntegrationError(
                "completion_pending",
                "Verify the local checklist before changing this Done item.",
            )
        sequence = read_text(self.sequence)
        # Existing links are ambiguous between colliding identities; leave them intact.
        self.commit_markdown(
            (
                FileEdit(target.relative_to(self.root).as_posix(), None, content),
                FileEdit(path.relative_to(self.root).as_posix(), before, None),
                FileEdit(
                    self.sequence.name, sequence, f"{int(key.rsplit('-', 1)[1])}\n"
                ),
                FileEdit(self.version.name, read_text(self.version), "1\n"),
            )
        )
        return self._work_item(revised)

    def markdown_transaction(self, callback):
        with board_lock(self.root):
            recover(self.root, self.journal)
            return callback(self)

    def markdown_snapshot(self):
        return tuple(
            (path, record, path.read_text(encoding="utf-8"))
            for path, record in self._records()
            if path.suffix == ".md"
        )

    def prepare_markdown(self, record, existing=None, source=None):
        return shape(
            self.toolkit,
            {**record, **({"source": source} if source is not None else {})},
            existing,
        )

    def markdown_path(self, record):
        return self.root / self.lanes[record["state"]] / filename(record)

    def allocate_markdown_key(self, kind, reserved=()):
        kind = WorkItemKind(kind)
        raw = read_text(self.sequence)
        records = self._records()
        if raw is None and read_text(self.version) is not None:
            raise IntegrationError(
                "missing_board_sequence",
                "Restore the board sequence before allocating IDs.",
            )
        if raw is None and any(
            path.suffix == ".md"
            and not re.fullmatch(
                r"(?:EPIC|FEATURE|STORY|TASK|BUG)-[0-9]+", str(record.get("key", ""))
            )
            for path, record in records
        ):
            raise IntegrationError(
                "invalid_board_sequence",
                "Cannot migrate a board containing invalid managed identities.",
            )
        if raw is not None and not raw.strip().isdigit():
            raise IntegrationError(
                "invalid_board_sequence", "Restore the last valid board sequence."
            )
        values = [
            int(match.group(1))
            for _, record in records
            if (match := re.search(r"-(\d+)$", str(record.get("key", ""))))
        ]
        values += [
            int(match.group(1))
            for key in reserved
            if (match := re.search(r"-(\d+)$", str(key)))
        ]
        return f"{_PREFIXES[kind]}-{max([int(raw.strip()) if raw else 0, *values]) + 1:04d}"

    def commit_markdown(self, edits):
        return commit_edits(self.root, self.journal, tuple(edits))

    def _write_record(self, path: Path, record: dict[str, Any]) -> None:
        if path.suffix == ".md":
            existing = path.read_text(encoding="utf-8") if path.exists() else None
            content = shape(self.toolkit, record, existing)
            _publish_markdown(path, path, existing, content)
        else:
            path.write_text(
                json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )

    def _work_item(self, record: dict[str, Any]) -> WorkItem:
        return WorkItem(
            str(record["id"]),
            str(record["key"]),
            str(record["title"]),
            WorkItemKind(str(record["kind"])),
            LogicalState(str(record["state"])),
            str(record["key"]),
            str(record.get("description") or ""),
            str(record["parentId"]) if record.get("parentId") else None,
            dict(record),
        )

    def _legacy_artifact_identities(self) -> dict[str, str]:
        canonical = {
            "backlog": "Backlog",
            "ready": "Ready",
            "in_progress": "Active",
            "done": "Done",
            "canceled": "Canceled",
        }
        if (
            self.storage_format != "json"
            or self.lanes != canonical
            or self.artifacts_root != self.root / "Artifacts"
        ):
            return {}
        index = self.root / ".layout-artifact-identities.json"
        if not index.exists() and not index.is_symlink():
            if (self.root / ".layout-continuity.json").exists():
                self.checkpoint_scope()
            return {}
        if index.is_symlink() or self.artifacts_root != self.root / "Artifacts":
            raise IntegrationError(
                "invalid_layout_continuity", "Invalid artifact identity index."
            )
        # The index is meaningful only alongside the exact validated scope binding.
        if (
            self._continuity_scope(
                {
                    "project": str(self.project_root),
                    "root": str(self.root),
                    "lanes": self.lanes,
                    "artifacts": str(self.artifacts_root),
                    "format": self.storage_format,
                },
                "unbound",
            )
            == "unbound"
        ):
            raise IntegrationError(
                "invalid_layout_continuity",
                "Artifact identities require a layout binding.",
            )
        try:
            data = json.loads(index.read_text(encoding="utf-8"))
            identities = data["artifacts"]
            if (
                set(data) != {"version", "artifacts"}
                or data["version"] != 1
                or not isinstance(identities, dict)
            ):
                raise ValueError("invalid index")
            for name, digest in identities.items():
                parts = PurePosixPath(name).parts
                if (
                    len(parts) != 3
                    or parts[0] != "artifacts"
                    or parts[1] in (".", "..")
                    or not parts[2].endswith(".md")
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)
                ):
                    raise ValueError("invalid artifact identity")
                target = confined(self.root, f"Artifacts/{parts[1]}/{parts[2]}")
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise ValueError("artifact content changed")
            return identities
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise IntegrationError(
                "invalid_layout_continuity",
                "Restore the validated artifact identity index and files.",
            ) from exc

    def _artifact(
        self,
        path: Path,
        *,
        kind: str,
        title: str,
        revision: str,
        content: str | None = None,
        outcome: str | None = None,
        attempts: int | None = None,
        identities: dict[str, str] | None = None,
    ) -> ArtifactRef:
        relative = path.relative_to(self.root).as_posix()
        legacy = "artifacts/" + path.relative_to(self.artifacts_root).as_posix()
        known = self._legacy_artifact_identities() if identities is None else identities
        identity = legacy if legacy in known else relative
        return ArtifactRef(
            identity,
            kind,
            title,
            revision,
            relative,
            {"content": content or "", "path": relative},
            outcome,
            attempts,
        )
