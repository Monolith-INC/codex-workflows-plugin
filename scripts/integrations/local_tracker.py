"""Filesystem-backed local tracker provider and adapter."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from .adapters import (
    TrackerAdapter,
    _artifact,
    _encode_artifact_envelope,
    _items,
    _page,
    _parse_artifact_envelope,
    _work_item,
)
from .contracts import (
    WORK_ITEM_ROLES,
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)

LOCAL_TRACKER_WRITE_CONTRACT = 1

LOCAL_TRACKER_BINDINGS = {
    "get_work_item": "get_work_item",
    "update_work_item": "update_work_item",
    "search_work_items": "search_work_items",
    "create_work_item": "create_work_item",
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
                "requestId": {"type": "string", "minLength": 1},
            },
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
        "name": "update_work_item",
        "description": "Edit a local ticket by key or ID.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "changes"],
            "properties": {
                "ref": {"type": "string"},
                "changes": {"type": "object"},
                "expectedVersion": {"type": "string"},
            },
        },
    },
    {
        "name": "transition_work_item",
        "description": "Transition a local work item to a logical state.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "state"],
            "properties": {"ref": {"type": "string"}, "state": {"type": "string"}},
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
    ) -> WorkItem:
        args = {"kind": kind, "title": title, "description": description}
        if parent_ref:
            args["parentRef"] = parent_ref
        return _work_item(self._call("create_work_item", args), self.mappings)

    def create_work_item_with_request(
        self,
        kind: str,
        title: str,
        description: str,
        parent_ref: str | None,
        request_id: str,
    ) -> WorkItem:
        return _work_item(
            self._call(
                "create_work_item",
                {
                    "kind": kind,
                    "title": title,
                    "description": description,
                    "parentRef": parent_ref,
                    "requestId": request_id,
                },
            ),
            self.mappings,
        )

    def update_work_item(
        self,
        ref: str,
        changes: dict[str, Any],
        expected_version: str | None = None,
    ) -> WorkItem:
        return _work_item(
            self._call(
                "update_work_item",
                {
                    "ref": ref,
                    "changes": changes,
                    "expectedVersion": expected_version,
                },
            ),
            self.mappings,
        )

    def transition_work_item(self, ref: str, state: str) -> WorkItem:
        return _work_item(
            self._call("transition_work_item", {"ref": ref, "state": state}),
            self.mappings,
        )

    def list_children(self, ref: str) -> list[WorkItem]:
        result = self._call("list_children", {"ref": ref})
        return [_work_item(item, self.mappings) for item in _items(result)]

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
        return [_artifact(item) for item in _items(result)]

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


def _version(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _locked_write(method):
    """Serialize mutations across both host processes with a crash-released lock."""

    @wraps(method)
    def apply(store, *args, **kwargs):
        with (store.root / ".write.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return method(store, *args, **kwargs)

    return apply


def _atomic_text(path: Path, value: str) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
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
        self.artifacts_root = root / "artifacts"
        self._ensure_layout()

    def _ensure_layout(self) -> None:
        for state in LogicalState:
            (self.root / state.value).mkdir(parents=True, exist_ok=True)
        self.artifacts_root.mkdir(parents=True, exist_ok=True)

    def get_work_item(self, ref: str) -> WorkItem:
        _path, record = self._find_record(ref)
        return self._work_item(record)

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

    @_locked_write
    def create_work_item(
        self,
        kind: str,
        title: str,
        description: str,
        parent_ref: str | None = None,
        request_id: str | None = None,
    ) -> WorkItem:
        try:
            work_kind = WorkItemKind(kind)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_work_item", f"Unsupported work-item kind: {kind}"
            ) from exc
        if request_id is not None and (
            not isinstance(request_id, str) or not request_id.strip()
        ):
            raise IntegrationError(
                "invalid_work_item", "Create request ID must be a non-empty string."
            )
        fingerprint = _version([kind, title, description, parent_ref or ""])
        if request_id is not None:
            prior = next(
                (
                    record
                    for _, record in self._records()
                    if record.get("createRequestId") == request_id
                ),
                None,
            )
            if prior is not None:
                if prior.get("createRequestFingerprint") != fingerprint:
                    raise IntegrationError(
                        "request_conflict",
                        "Create request ID already has different inputs.",
                    )
                return self._work_item(prior)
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
        if request_id is not None:
            record.update(
                createRequestId=request_id, createRequestFingerprint=fingerprint
            )
        self._write_record(
            self.root / LogicalState.BACKLOG.value / f"{key}.json", record
        )
        return self._work_item(record)

    @_locked_write
    def update_work_item(
        self,
        ref: str,
        changes: dict[str, Any],
        expected_version: str | None = None,
    ) -> WorkItem:
        path, record = self._find_record(ref)
        if (
            not isinstance(changes, dict)
            or not changes
            or any(
                key not in {"title", "description", "parent"}
                or not isinstance(value, str)
                for key, value in changes.items()
            )
            or ("title" in changes and not changes["title"].strip())
        ):
            raise IntegrationError(
                "invalid_work_item", "Expected a title, description, or parent edit."
            )
        if expected_version is not None and expected_version != _version(record):
            raise IntegrationError(
                "stale_work_item",
                "The work item changed. Read it again before editing.",
            )
        updated = {
            **record,
            **{key: changes[key] for key in ("title", "description") if key in changes},
        }
        if "parent" in changes:
            parent = changes["parent"]
            visited = {str(record["id"])}
            parent_id = None
            while parent:
                try:
                    _, ancestor = self._find_record(parent)
                except IntegrationError as exc:
                    if exc.code != "work_item_not_found":
                        raise
                    raise IntegrationError(
                        "invalid_parent", "The selected parent does not exist."
                    ) from exc
                ancestor_id = str(ancestor["id"])
                if ancestor_id in visited:
                    raise IntegrationError(
                        "invalid_parent", "The parent would create a cycle."
                    )
                visited.add(ancestor_id)
                parent_id = parent_id or ancestor_id
                parent = ancestor.get("parentId")
            updated["parentId"] = parent_id
        if updated == record:
            return self._work_item(record)
        updated["updatedAt"] = datetime.now(timezone.utc).isoformat()
        self._write_record(path, updated)
        return self._work_item(updated)

    @_locked_write
    def transition_work_item(self, ref: str, state: str) -> WorkItem:
        try:
            target_state = LogicalState(state)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_state", f"Unsupported logical state: {state}"
            ) from exc
        path, record = self._find_record(ref)
        if record["state"] != target_state.value:
            record["state"] = target_state.value
            record["updatedAt"] = datetime.now(timezone.utc).isoformat()
            self._write_record(path, record)
        target = self.root / target_state.value / path.name
        if target != path:
            path.replace(target)
        return self._work_item(record)

    def list_children(self, ref: str) -> list[WorkItem]:
        _path, parent = self._find_record(ref)
        return [
            self._work_item(record)
            for _child_path, record in self._records()
            if str(record.get("parentId") or "") == str(parent["id"])
        ]

    @_locked_write
    def publish_artifact(
        self,
        ref: str,
        kind: str,
        title: str,
        content: str,
        revision: str,
    ) -> ArtifactRef:
        _path, record = self._find_record(ref)
        existing = next(
            (
                artifact
                for artifact in self.list_artifacts(str(record["id"]), kind)
                if artifact.revision == revision
            ),
            None,
        )
        if existing is not None:
            if (
                existing.title != title
                or existing.provider_data.get("content") != content
            ):
                raise IntegrationError(
                    "artifact_conflict",
                    "That artifact revision already has a different title or body.",
                )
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
        safe_title = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-") or "artifact"
        safe_kind = re.sub(r"[^A-Za-z0-9._-]+", "-", kind).strip("-") or "artifact"
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", str(record["key"])):
            raise IntegrationError(
                "invalid_artifact", "Ticket key is not a safe directory component."
            )
        filename = f"{safe_kind}--{safe_title}--r{revision}.md"
        if (
            not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", revision)
            or len(filename) > 240
        ):
            filename = f"artifact-{_version([kind, title, revision])}.md"
        path = self.artifacts_root / str(record["key"]) / filename
        if self.artifacts_root.is_symlink() or path.parent.is_symlink():
            raise IntegrationError(
                "invalid_artifact",
                "Artifact storage must stay inside the local tracker.",
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            raise IntegrationError(
                "artifact_conflict", "Artifact destination is already occupied."
            )
        _atomic_text(
            path,
            _encode_artifact_envelope(
                kind=kind, title=title, revision=revision, content=content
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
        )

    def list_artifacts(self, ref: str, kind: str | None = None) -> list[ArtifactRef]:
        _path, record = self._find_record(ref)
        directory = self.artifacts_root / str(record["key"])
        if not directory.is_dir():
            return []
        artifacts: list[ArtifactRef] = []
        for path in sorted(directory.glob("*.md")):
            parsed = _parse_artifact_envelope(path.read_bytes().decode("utf-8"))
            if parsed is None or (kind is not None and parsed["kind"] != kind):
                continue
            artifacts.append(self._artifact(path, **parsed))
        return artifacts

    @_locked_write
    def link_development_artifact(
        self,
        ref: str,
        artifact_url: str,
        artifact_type: str = "pull_request",
    ) -> dict[str, Any]:
        path, record = self._find_record(ref)
        link = {"url": artifact_url, "type": artifact_type}
        links = list(record.get("links") or [])
        if link not in links:
            links.append(link)
            record["links"] = links
            record["updatedAt"] = datetime.now(timezone.utc).isoformat()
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
            for path in (self.root / state.value).glob("*.json"):
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise IntegrationError(
                        "local_storage_error",
                        f"Could not read local work item {path}: {exc}",
                    ) from exc
                if isinstance(value, dict):
                    records.append((path, value))
        return records

    def _find_record(self, ref: str) -> tuple[Path, dict[str, Any]]:
        normalized = str(ref)
        for path, record in self._records():
            if normalized in {str(record.get("id")), str(record.get("key"))}:
                return path, record
        raise IntegrationError(
            "work_item_not_found", f"Local work item not found: {ref}"
        )

    def _next_key(self, kind: WorkItemKind) -> str:
        prefix = _PREFIXES[kind]
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
        numbers = [
            int(match.group(1))
            for _path, record in self._records()
            if (match := pattern.fullmatch(str(record.get("key") or ""))) is not None
        ]
        return f"{prefix}-{max(numbers, default=0) + 1:04d}"

    def _write_record(self, path: Path, record: dict[str, Any]) -> None:
        _atomic_text(path, json.dumps(record, indent=2, sort_keys=True) + "\n")

    def _work_item(self, record: dict[str, Any]) -> WorkItem:
        original_url = record.get("url")
        return WorkItem(
            str(record["id"]),
            str(record["key"]),
            str(record["title"]),
            WorkItemKind(str(record["kind"])),
            LogicalState(str(record["state"])),
            original_url if isinstance(original_url, str) else str(record["key"]),
            str(record.get("description") or ""),
            str(record["parentId"]) if record.get("parentId") else None,
            {**record, "version": _version(record)},
        )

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
    ) -> ArtifactRef:
        relative = path.relative_to(self.root).as_posix()
        return ArtifactRef(
            relative,
            kind,
            title,
            revision,
            relative,
            {"content": content or "", "path": relative},
            outcome,
            attempts,
        )
