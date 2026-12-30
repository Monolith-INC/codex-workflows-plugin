"""Native, digest-approved handover of one already-started local Story.

Unlike ordinary import, this operation must prove the source Start through CWP,
then bind the same approved inventory and coverage to the native Markdown scope.
Historical receipts remain history; no new Ready or Start is manufactured.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from policy.story_readiness import artifact_content, task_role

from .adapters import _encode_artifact_envelope, tracker_adapter
from .board_files import FileEdit, confined, read_text
from .config import config_path, load_config
from .contracts import IntegrationError, LogicalState, WorkItemKind
from .local_story_checkpoint import _common
from .local_tracker import _artifact_filename
from .markdown_tracker import completion_verified, read_record, split_frontmatter
from .story_ready import (
    _branch,
    _scope,
    _validate_owned_scope,
    checkpoint_kinds,
    digest,
    ready_checkpoint_request,
    recover_story_start,
    start_request,
    tracker_identity,
)
from .tracker_bindings import read_tracker_children, read_tracker_item

MIGRATION_KIND = "workflow-active-migration"
HISTORY_KINDS = ("migration-source-ready", "migration-source-start")
RESERVED_KINDS = frozenset((MIGRATION_KIND, *HISTORY_KINDS))


def _check(condition: bool, message: str = "The migration evidence changed.") -> None:
    if not condition:
        raise IntegrationError("migration_conflict", message)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ("git", *args), cwd=root, capture_output=True, text=True, check=False
    )
    _check(result.returncode == 0, "Verify the source checkout and branch.")
    return result.stdout.strip()


def _row(item: Any) -> dict[str, Any]:
    return {
        "id": item.id,
        "key": item.key,
        "title": item.title,
        "kind": item.kind.value,
        "state": item.state.value,
        "description": item.description,
        "parent": item.parent_id,
    }


def _artifact(artifact: Any) -> dict[str, Any]:
    content = artifact_content(artifact)
    _check(isinstance(content, str), "The source artifact content is unavailable.")
    return {
        "kind": artifact.kind,
        "title": artifact.title,
        "revision": artifact.revision,
        "content": content,
    }


def _source(store: Any, ref: str) -> dict[str, Any]:
    config = load_config(store.project_root)
    _check(config.tracker.get("adapter") == "local_tracker")
    adapter = tracker_adapter(config.tracker)
    story = read_tracker_item(adapter, ref)
    _check(
        story.id == ref
        and story.kind == WorkItemKind.USER_STORY
        and story.state == LogicalState.IN_PROGRESS
        and story.parent_id is None,
        "Select one previously started standalone local Story.",
    )
    branch, head = (
        _git(store.project_root, "symbolic-ref", "--short", "HEAD"),
        _git(store.project_root, "rev-parse", "HEAD"),
    )
    _check(
        not _git(store.project_root, "status", "--porcelain"),
        "Preserve the clean source checkpoint before migration.",
    )
    scope = _scope(adapter)
    _check(scope["destination"] != store.checkpoint_scope()["destination"])
    kinds = checkpoint_kinds(config)
    artifacts = tuple(map(_artifact, adapter.list_artifacts(story.id)))
    starts = tuple(a for a in artifacts if a["kind"] == kinds["start"])
    readies = tuple(a for a in artifacts if a["kind"] == kinds["ready"])
    _check(
        len(starts) == len(readies) == 1,
        "Select an unambiguous historical Ready/Start pair.",
    )
    start, ready = starts[0], readies[0]
    plan = json.loads(start["content"])["plan"]
    confirmed = recover_story_start(adapter, config, ref, ready["revision"], branch)
    _check(confirmed["kind"] == "story-start-recovered")
    children = read_tracker_children(adapter, story)
    _check(
        all(
            child.kind == WorkItemKind.TASK and child.parent_id == ref
            for child in children
        )
        and sorted(child.id for child in children) == plan["proposal"]["children"]
        and all(
            child.state == LogicalState.BACKLOG
            or (child.state == LogicalState.DONE and task_role(child) == "breakdown")
            for child in children
        ),
        "This migration supports pending delivery Tasks and verified completed Breakdown only.",
    )
    _check(
        all(not adapter.list_artifacts(child.id) for child in children),
        "A child has linked evidence; this bounded migration cannot omit it.",
    )
    _check(
        not any(
            a["kind"] in (kinds["activation"], kinds["delivery"], *RESERVED_KINDS)
            for a in artifacts
        ),
        "The source has additional lifecycle evidence; reconcile before migration.",
    )
    source_root = (
        store.project_root / config.tracker.get("root", ".local-tracker")
    ).resolve()
    _check(
        source_root.is_relative_to(store.project_root)
        and source_root.is_dir()
        and source_root != store.root,
        "Use a separate project-local source board.",
    )
    _check(
        not any(source_root.glob(".*-board-pending.json")),
        "Recover the source transaction first.",
    )
    _check(
        not any(path.is_symlink() for path in source_root.rglob("*")),
        "Source board contains a symbolic link.",
    )
    source_files = {
        path.relative_to(source_root).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(source_root.rglob("*"))
        if path.is_file()
        and path.name not in (".markdown-board.lock", ".json-board.lock")
        and path.resolve() == path
    }
    _check(bool(source_files), "The source storage evidence is unavailable.")
    return {
        "scope": scope,
        "tracker": tracker_identity(config),
        "sourceFiles": source_files,
        "configSha256": hashlib.sha256(
            config_path(store.project_root).read_bytes()
        ).hexdigest(),
        "branch": branch,
        "head": head,
        "items": [_row(story), *map(_row, children)],
        "artifacts": list(artifacts),
        "ready": ready,
        "start": start,
        "readyRevision": ready["revision"],
    }


def _plan(
    store: Any, source: dict[str, Any]
) -> tuple[dict[str, Any], tuple[FileEdit, ...]]:
    _check(
        store.storage_format == "markdown" and not store.markdown_snapshot(),
        "Select an empty managed Markdown board; unmanaged drafts are preserved.",
    )
    _check(not store._records(), "The target contains legacy records.")
    _check(
        read_text(store.journal) is None,
        "Recover the existing board transaction first.",
    )
    # Native allocation is deterministic in the still-empty destination. No alternate allocator.
    rows = source["items"]
    mapping: dict[str, str] = {}
    for row in rows:
        mapping[row["id"]] = store.allocate_markdown_key(
            row["kind"], tuple(mapping.values())
        )
    _check(
        all(old not in mapping.values() or old == new for old, new in mapping.items()),
        "A source alias conflicts with a native key.",
    )
    native_rows, edits = [], []
    for row in rows:
        key = mapping[row["id"]]
        metadata = {
            "id": key,
            "key": key,
            "kind": row["kind"],
            "title": row["title"],
            "state": row["state"],
            "description": row["description"],
            "parentId": mapping.get(row["parent"]),
            "createdAt": "",
            "updatedAt": "",
            "links": [],
            "migration_source": {
                "id": row["id"],
                "scope": source["scope"]["destination"],
                "revision": digest(row),
            },
        }
        path = store.markdown_path(metadata).relative_to(store.root).as_posix()
        metadata = {**metadata, "boardPath": path}
        document = store.prepare_markdown(metadata)
        if row["state"] == "done":
            # The existing native Start validator has independently established
            # Breakdown Done and the exact child set. Record that verified fact,
            # not a fabricated user-authored checklist or unverified @TODO.
            header, body = split_frontmatter(document)
            marker = "## Definition of Done\n\n- [ ] @TODO"
            _check(
                body.count(marker) == 1,
                "The selected Breakdown template needs an explicit reviewed checklist.",
            )
            body = body.replace(
                marker,
                "## Definition of Done\n\n"
                f"- [x] Story breakdown completed: source native Start recovery verified the exact child set and Breakdown Done (Ready {source['readyRevision']}).",
            )
            document = "---\n" + header + "---\n" + body
            _check(
                completion_verified(document, metadata),
                "Historical completion did not satisfy the native checklist validator.",
            )
        _check(read_record(document) == metadata)
        native_rows.append(
            {"source": row, "record": metadata, "fileDigest": digest(document)}
        )
        edits.append(FileEdit(path, None, document))
    root_key = mapping[rows[0]["id"]]

    def artifact_edit(artifact: dict[str, Any]) -> FileEdit:
        path = (
            store.artifacts_root
            / root_key
            / _artifact_filename(
                artifact["kind"], artifact["title"], artifact["revision"]
            )
        )
        return FileEdit(
            path.relative_to(store.root).as_posix(),
            None,
            _encode_artifact_envelope(**artifact),
        )

    archived = tuple(
        {**artifact, "kind": kind}
        for artifact, kind in zip(
            (source["ready"], source["start"]), HISTORY_KINDS, strict=True
        )
    )
    ordinary = tuple(
        a for a in source["artifacts"] if a not in (source["ready"], source["start"])
    )
    edits.extend(map(artifact_edit, (*ordinary, *archived)))
    _check(
        not any(path.is_symlink() for path in store.root.rglob("*")),
        "Target board contains a symbolic link.",
    )
    before = {
        path.relative_to(store.root).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(store.root.rglob("*"))
        if path.is_file() and path.name != ".markdown-board.lock"
    }
    # Bind every proposed byte and all current target files; no overwrite.
    manifest = {
        "version": 1,
        "source": source,
        "target": store.checkpoint_scope(),
        "mapping": mapping,
        "records": native_rows,
        "artifacts": list(ordinary),
        "historical": list(archived),
        "before": before,
    }
    approved = digest(manifest)
    marker = {
        "kind": MIGRATION_KIND,
        "title": "Verified active Story migration",
        "revision": approved,
        "content": json.dumps(manifest, sort_keys=True, ensure_ascii=False),
    }
    edits.append(artifact_edit(marker))
    edits.extend(
        (
            FileEdit(store.version.name, read_text(store.version), "1\n"),
            FileEdit(
                store.sequence.name,
                read_text(store.sequence),
                str(max(int(key.rsplit("-", 1)[1]) for key in mapping.values())) + "\n",
            ),
        )
    )
    _check(len({edit.path for edit in edits}) == len(edits))
    for edit in edits:
        _check(
            read_text(confined(store.root, edit.path)) == edit.before,
            f"Target already exists: {edit.path}.",
        )
    return {"approvalDigest": approved, "manifest": manifest}, tuple(edits)


def preview(store: Any, ref: str) -> dict[str, Any]:
    return _plan(store, _source(store, ref))[0]


def apply(store: Any, ref: str, approved: str) -> dict[str, Any]:
    """Only after explicit approval; rerun source verification under board lock."""

    def commit(board: Any) -> dict[str, Any]:
        if board.markdown_snapshot():
            # The existing transaction is recovered under this same lock. A
            # lost acknowledgment may return only the exact already-applied plan.
            _, existing = board._find_record(ref)
            markers = tuple(
                a
                for a in board._list_artifacts(existing["id"])
                if a.kind == MIGRATION_KIND
            )
            _check(len(markers) == 1 and markers[0].revision == approved)
            manifest = json.loads(artifact_content(markers[0]) or "")
            _check(
                digest(manifest) == approved
                and manifest["target"] == board.checkpoint_scope()
                and manifest["mapping"].get(ref) == existing["id"]
            )
            for row in manifest["records"]:
                document = read_text(confined(board.root, row["record"]["boardPath"]))
                _check(document is not None and digest(document) == row["fileDigest"])
            actual = tuple(map(_artifact, board._list_artifacts(existing["id"])))
            _check(
                all(
                    actual.count(row) == 1
                    for row in (*manifest["artifacts"], *manifest["historical"])
                )
            )
            return {
                "kind": "active-story-migrated",
                "approvalDigest": approved,
                "id": existing["id"],
                "scope": board.checkpoint_scope(),
            }
        current, edits = _plan(board, _source(board, ref))
        _check(
            current["approvalDigest"] == approved,
            "Source or target changed; review a fresh migration preview.",
        )
        _check(
            _source(board, ref) == current["manifest"]["source"],
            "Source changed while preparing the migration.",
        )
        for edit in edits:
            confined(board.root, edit.path).parent.mkdir(parents=True, exist_ok=True)
        board.commit_markdown(edits)
        _check(
            all(
                read_text(confined(board.root, edit.path)) == edit.after
                for edit in edits
            )
        )
        manifest = current["manifest"]
        for row in manifest["records"]:
            _, actual = board._find_record(row["record"]["id"])
            _check(
                actual == row["record"],
                "Native record readback differs from the preview.",
            )
        actual_artifacts = tuple(
            map(_artifact, board._list_artifacts(manifest["mapping"][ref]))
        )
        _check(
            all(
                actual_artifacts.count(row) == 1
                for row in (*manifest["artifacts"], *manifest["historical"])
            )
        )
        _check(
            sum(
                a["kind"] == MIGRATION_KIND and a["revision"] == approved
                for a in actual_artifacts
            )
            == 1
        )
        return {
            "kind": "active-story-migrated",
            "approvalDigest": approved,
            "id": manifest["mapping"][ref],
            "scope": board.checkpoint_scope(),
        }

    return store.markdown_transaction(commit)


def recover(
    adapter: Any,
    config: Any,
    ref: str,
    revision: str | None = None,
    branch: str | None = None,
) -> dict[str, Any] | None:
    """Recover a migrated Start under its new scope, sharing native checkpoint validation."""
    story = read_tracker_item(adapter, ref)
    artifacts = tuple(adapter.list_artifacts(story.id))
    markers = tuple(a for a in artifacts if a.kind == MIGRATION_KIND)
    if not markers:
        return None
    _check(
        not any(a.kind == checkpoint_kinds(config)["start"] for a in artifacts),
        "Use the current native Start receipt instead of historical migration recovery.",
    )
    connection = config.tracker.get("connection", {})
    args = connection.get("args", []) if isinstance(connection, dict) else []
    _check(
        len(markers) == 1
        and config.tracker.get("adapter") == "local_tracker"
        and config.tracker.get("storageFormat") == "markdown"
        and isinstance(args, list)
        and bool(args)
        and isinstance(args[0], str)
        and Path(args[0]).resolve()
        == Path(__file__).with_name("run_local_tracker.py").resolve(),
        "Migration recovery requires the configured native Markdown provider.",
    )
    try:
        manifest = json.loads(artifact_content(markers[0]) or "")
        source = manifest["source"]
        scope = _scope(adapter)
        _validate_owned_scope(config, scope)
        ready, start = source["ready"], source["start"]
        plan = json.loads(start["content"])["plan"]
        proposal = plan["proposal"]
        mapping = manifest["mapping"]
        old_id = plan["id"]
        _check(
            manifest["version"] == 1
            and markers[0].revision == digest(manifest)
            and manifest["target"] == scope
            and (revision is None or revision == source["readyRevision"])
            and (branch is None or branch == source["branch"])
            and mapping[old_id] == story.id
            and story.state == LogicalState.IN_PROGRESS
            and source["branch"] == _branch(config, plan["key"], story.id, adapter)
            and ready
            == ready_checkpoint_request(
                proposal, source["readyRevision"], plan["scope"]
            )["checkpoint"]
            and start == start_request(plan, digest(plan))["expectedReady"]["marker"]
            and proposal["providerDestination"] == source["scope"]["destination"]
            and proposal["providerScope"] == source["scope"]["scope"]
            and plan["branch"] == source["branch"]
            and plan["readyRevision"] == source["readyRevision"]
            and proposal["scopeRevision"] == digest(source["tracker"])
            and proposal["projectRevision"] == digest(str(config.project_root)),
            "The historical approval, mapped branch or target scope changed.",
        )
        _check(
            all(
                sum(_artifact(a) == row for a in artifacts) == 1
                for row in (*manifest["artifacts"], *manifest["historical"])
            )
        )
        children = read_tracker_children(adapter, story)
        current_items = {item.id: item for item in (story, *children)}
        _check(set(current_items) == set(mapping.values()))
        for row in source["items"]:
            item = current_items[mapping[row["id"]]]
            provider = item.provider_data.get("provider_data", item.provider_data)
            _check(
                provider.get("migration_source")
                == {
                    "id": row["id"],
                    "scope": source["scope"]["destination"],
                    "revision": digest(row),
                }
                and item.description == row["description"]
                and item.title == row["title"]
                and item.kind.value == row["kind"]
                and item.parent_id == mapping.get(row["parent"])
                and (row["state"] != "done" or item.state == LogicalState.DONE),
                "A migrated work item no longer matches its source binding.",
            )
        rebound = {
            **proposal,
            "id": story.id,
            "key": story.key,
            "providerDestination": scope["destination"],
            "providerScope": scope["scope"],
            "children": sorted(mapping[old] for old in proposal["children"]),
            "coverage": [
                {**row, "task": mapping[row["task"]]} for row in proposal["coverage"]
            ],
        }
        # Reuse CWP's native exact-specification, inventory, hierarchy and coverage checks.
        _common(
            SimpleNamespace(project_root=config.project_root),
            rebound,
            scope,
            story,
            tuple(children),
            artifacts,
        )
        return {
            "kind": "story-start-recovered",
            "id": story.id,
            "branch": source["branch"],
            "readyDigest": source["readyRevision"],
            "migrationDigest": markers[0].revision,
            "state": "in_progress",
        }
    except (KeyError, TypeError, ValueError) as error:
        raise IntegrationError(
            "migration_conflict", "The migration receipt is unreadable."
        ) from error
