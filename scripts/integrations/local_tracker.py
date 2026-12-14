"""Filesystem-backed local tracker provider and adapter."""

from __future__ import annotations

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
    _encode_artifact_envelope,
    _items,
    _page,
    _parse_artifact_envelope,
    _work_item,
)
from .board_files import FileEdit, board_lock, commit_edits, read_text, recover
from .board_links import repair_links
from .contracts import (
    WORK_ITEM_ROLES,
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from .markdown_tracker import completion_verified, read_record, shape, split_frontmatter

LOCAL_TRACKER_BINDINGS = {
    "get_work_item": "get_work_item",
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


@contextmanager
def _board_lock(root: Path):
    with board_lock(root):
        yield


def _locked_mutation(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        if self.storage_format == "markdown":
            with _board_lock(self.root):
                recover(self.root, self.journal)
                return method(self, *args, **kwargs)
        return method(self, *args, **kwargs)

    return invoke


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
        if self.storage_format == "markdown" and (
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
        self.journal = root / ".markdown-board-pending.json"
        self.sequence = root / ".markdown-board-sequence"
        self.version = root / ".markdown-board-version"
        self.artifacts_root = root / "artifacts"
        if not config.get("readOnly"):
            self._ensure_layout()

    def _ensure_layout(self) -> None:
        for state in LogicalState:
            (
                self.root
                / (
                    self.lanes[state.value]
                    if self.storage_format == "markdown"
                    else state.value
                )
            ).mkdir(parents=True, exist_ok=True)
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

    @_locked_mutation
    def create_work_item(
        self,
        kind: str,
        title: str,
        description: str,
        parent_ref: str | None = None,
    ) -> WorkItem:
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
        path = (
            self.root
            / (
                self.lanes[LogicalState.BACKLOG.value]
                if self.storage_format == "markdown"
                else LogicalState.BACKLOG.value
            )
            / f"{key}.{'md' if self.storage_format == 'markdown' else 'json'}"
        )
        if path.suffix == ".md":
            record = {**record, "boardPath": path.relative_to(self.root).as_posix()}
            sequence_before = read_text(self.sequence)
            self.commit_markdown(
                (
                    FileEdit(
                        str(path.relative_to(self.root)),
                        None,
                        self.prepare_markdown(record),
                    ),
                    FileEdit(
                        self.sequence.name,
                        sequence_before,
                        f"{int(key.rsplit('-', 1)[1])}\n",
                    ),
                    FileEdit(self.version.name, read_text(self.version), "1\n"),
                )
            )
        else:
            self._write_record(path, record)
        return self._work_item(record)

    @_locked_mutation
    def transition_work_item(self, ref: str, state: str) -> WorkItem:
        try:
            target_state = LogicalState(state)
        except ValueError as exc:
            raise IntegrationError(
                "invalid_state", f"Unsupported logical state: {state}"
            ) from exc
        path, record = self._find_record(ref)
        previous = {
            key: value for key, value in record.items() if key != "completion_pending"
        }
        record = {
            **previous,
            "state": target_state.value,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        target = (
            self.root
            / (
                self.lanes[target_state.value]
                if path.suffix == ".md"
                else target_state.value
            )
            / path.name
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
        existing = next(
            (
                artifact
                for artifact in self.list_artifacts(str(record["id"]), kind)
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
        safe_title = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-") or "artifact"
        safe_kind = re.sub(r"[^A-Za-z0-9._-]+", "-", kind).strip("-") or "artifact"
        filename = f"{safe_kind}--{safe_title}--r{revision}.md"
        path = self.artifacts_root / str(record["key"]) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            _encode_artifact_envelope(
                kind=kind, title=title, revision=revision, content=content
            ),
            encoding="utf-8",
        )
        return self._artifact(
            path,
            kind=kind,
            title=title,
            revision=revision,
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
            parsed = _parse_artifact_envelope(path.read_text(encoding="utf-8"))
            if parsed is None or (kind is not None and parsed["kind"] != kind):
                continue
            artifacts.append(self._artifact(path, **parsed))
        return artifacts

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
            directories = {self.root / state.value}
            if self.storage_format == "markdown":
                directories.add(self.root / self.lanes[state.value])
            for path in (
                path
                for directory in sorted(directories)
                if directory.is_dir()
                for path in directory.iterdir()
                if (path.suffix == ".json" and directory == self.root / state.value)
                or (
                    self.storage_format == "markdown"
                    and path.suffix == ".md"
                    and directory == self.root / self.lanes[state.value]
                )
            ):
                try:
                    content = path.read_text(encoding="utf-8")
                    if path.suffix == ".md" and not re.search(
                        r"(?m)^tracker_record\s*:", content
                    ):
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
            if p != path and p.suffix == ".md"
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
            title_match = re.search(r"(?m)^title: ([^\n]*)$", header)
            title = original["title"]
            if title_match:
                raw_title = title_match.group(1).strip()
                try:
                    title = json.loads(raw_title)
                except json.JSONDecodeError:
                    title = raw_title
            if not isinstance(title, str) or not title.strip() or "\n" in title:
                raise IntegrationError(
                    "invalid_title", f"{path.name} needs a valid title."
                )
            desired = {
                **original,
                "title": title,
                "state": observed["state"],
                "boardPath": path.relative_to(self.root).as_posix(),
            }
            if desired == original and "completion_pending" not in read_record(before):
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
                    path, path, before, content, original.get("boardPath")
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
        target = path.with_name(f"{key}.md")
        revised = {
            **record,
            "id": key,
            "key": key,
            "boardPath": target.relative_to(self.root).as_posix(),
        }
        header, body = split_frontmatter(before)
        header, substitutions = re.subn(
            r"(?m)^provider_id: [^\n]*$",
            "provider_id: " + json.dumps(key.rsplit("-", 1)[1]),
            header,
        )
        if substitutions != 1:
            raise IntegrationError(
                "local_storage_error",
                "Cannot safely change an ambiguous provider identity.",
            )
        content = shape(self.toolkit, revised, "---\n" + header + "---\n" + body)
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
        return self.root / self.lanes[record["state"]] / f"{record['key']}.md"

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
