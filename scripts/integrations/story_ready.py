"""Read and preview a Ready proposal; no tracker writes occur here."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from policy.story_readiness import (
    DEFAULT_CHECKPOINT_KINDS,
    REQUIRED_SPEC_KINDS,
    artifact_content,
    coverage_decision,
    inventory_decision,
    plan_file_inventory,
    plan_input_revisions,
    plan_requirement_coverage,
    ready_prerequisites_decision,
    required_artifacts_decision,
    valid_activity,
)

from ..ticket_flow import scoped_branch_item
from .branch_convention import branch_key
from .contracts import IntegrationError, LogicalState
from .mcp_client import client_from_connection
from .tracker_bindings import read_tracker_children, read_tracker_item


def digest(value: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
    )


def tracker_identity(config: Any) -> dict[str, Any]:
    """Bind tracker identity without coupling receipts to replaceable runtime settings."""
    keys = (
        "adapter",
        "root",
        "scope",
        "organization",
        "project",
        "team",
        "storageFormat",
    )
    return {key: config.tracker[key] for key in keys if key in config.tracker}


def checkpoint_kinds(config: Any) -> dict[str, str]:
    configured = config.tracker.get("checkpointKinds", DEFAULT_CHECKPOINT_KINDS)
    if (
        not isinstance(configured, dict)
        or set(configured) != set(DEFAULT_CHECKPOINT_KINDS)
        or not all(
            isinstance(value, str) and value.strip() for value in configured.values()
        )
    ):
        raise IntegrationError(
            "invalid_config", "Configure all checkpoint kinds and titles."
        )
    if (
        len({configured[key] for key in ("activation", "ready", "start", "delivery")})
        != 4
    ):
        raise IntegrationError("invalid_config", "Checkpoint kinds must be distinct.")
    return dict(configured)


def ready_checkpoint_request(
    snapshot: dict[str, Any], approved: str, scope: str | None
) -> dict[str, Any]:
    """Build a guarded provider request only for the exact approved snapshot."""
    if digest(snapshot) != approved:
        raise IntegrationError(
            "readiness_changed", "Preview the changed Ready proposal again."
        )
    kinds = snapshot["checkpointKinds"]
    ready = tuple(
        item for item in snapshot["history"] if item["kind"] == kinds["ready"]
    )
    content = json.dumps(
        {
            "id": snapshot["id"],
            "key": snapshot["key"],
            **(
                {"readyCycle": snapshot["readyCycle"]}
                if "readyCycle" in snapshot
                else {}
            ),
            "files": snapshot["files"],
            "coverage": snapshot["coverage"],
            "artifacts": [
                {"kind": item["kind"], "revision": item["revision"]}
                for item in snapshot["artifacts"]
            ],
            "proposal": snapshot,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return {
        "operation": "commit_checkpoint",
        "ref": snapshot["id"],
        "expectedKind": "user_story",
        "from": snapshot["state"],
        "to": "in_progress" if snapshot["state"] == "in_progress" else "ready",
        "checkpoint": {
            "kind": kinds["ready"],
            "title": kinds["readyTitle"],
            "revision": approved,
            "content": content,
        },
        "evidence": snapshot["artifacts"],
        "activeKind": kinds["ready"],
        **({"activeRevision": ready[-1]["revision"]} if ready else {}),
        **({"expectedScope": scope} if scope is not None else {}),
        "childIds": snapshot["children"],
        "title": snapshot["title"],
        "parent": snapshot["parent"] or "",
        "descriptionRevision": snapshot["descriptionRevision"],
    }


def safe_inventory(root: Path, paths: tuple[str, ...]) -> bool:
    """Reject any existing symlink in the selected relative paths."""

    def safe(path: Path) -> bool:
        try:
            return not stat.S_ISLNK(path.lstat().st_mode)
        except FileNotFoundError:
            return True
        except OSError:
            return False

    return all(
        safe(root.joinpath(*parts[:index]))
        for path in paths
        for parts in (Path(path).parts,)
        for index in range(1, len(parts) + 1)
    )


def _pairs(value: Any, left: str, right: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get(left), str)
        and isinstance(row.get(right), str)
        for row in value
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact proposal entries."
        )
    return tuple((row[left], row[right]) for row in value)


def preview_story_ready(
    adapter: Any, config: Any, args: dict[str, Any]
) -> dict[str, Any]:
    ref, revisions = args.get("ref"), args.get("revisions")
    if (
        not isinstance(ref, str)
        or not ref
        or not isinstance(revisions, dict)
        or not all(isinstance(revisions.get(kind), str) for kind in REQUIRED_SPEC_KINDS)
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the exact Story and specification revisions."
        )
    files = _pairs(args.get("files"), "path", "action")
    coverage = _pairs(args.get("coverage"), "requirement", "task")
    inventory = inventory_decision(files)
    if inventory.is_denied() or not safe_inventory(
        config.project_root, tuple(path for path, _ in files)
    ):
        raise IntegrationError(
            "readiness_denied",
            inventory.reason or "A file path contains a symbolic link.",
        )
    story = read_tracker_item(adapter, ref)
    # Initial readiness must bind real files. Replaying an already started
    # Story must not require deleted files or newly created paths to revert.
    if story.state in (LogicalState.BACKLOG, LogicalState.READY):
        mismatches = tuple(
            (path, action)
            for path, action in files
            if (
                action in ("modify", "delete")
                and not (config.project_root / path).is_file()
            )
            or (action == "create" and (config.project_root / path).exists())
        )
        if mismatches:
            targets = ", ".join(f"{action}: {path}" for path, action in mismatches)
            raise IntegrationError(
                "readiness_denied",
                f"File Inventory does not match the current project: {targets}. "
                "Inspect the actual files, refine the same plan, publish and verify it, then retry planning.",
            )
    if args.get("key") is not None and args["key"] != story.key:
        raise IntegrationError(
            "readiness_denied", "The selected key does not identify the same Story."
        )
    if not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", story.key):
        raise IntegrationError(
            "readiness_denied", "The Story does not have a canonical ticket key."
        )
    artifacts = tuple(adapter.list_artifacts(story.id))
    children = read_tracker_children(adapter, story)
    kinds = checkpoint_kinds(config)
    result = ready_prerequisites_decision(
        story, artifacts, children, revisions, files, coverage, kinds
    )
    if result.is_denied():
        raise IntegrationError(
            "readiness_denied",
            result.reason or "Ready prerequisites were not verified.",
        )
    scope = _scope(adapter)
    _validate_owned_scope(config, scope)
    snapshot = {
        "id": story.id,
        "key": story.key,
        "title": story.title,
        "parent": story.parent_id,
        "state": story.state.value,
        "descriptionRevision": "sha256:"
        + hashlib.sha256(story.description.encode()).hexdigest(),
        "scopeRevision": digest(tracker_identity(config)),
        "providerDestination": scope["destination"],
        "providerScope": scope["scope"],
        "checkpointKinds": kinds,
        "projectRevision": digest(str(config.project_root)),
        "artifacts": [
            {
                "kind": kind,
                "title": artifact.title,
                "revision": artifact.revision,
                "content": artifact_content(artifact),
            }
            for kind in REQUIRED_SPEC_KINDS
            for artifact in artifacts
            if artifact.kind == kind and artifact.revision == revisions[kind]
        ],
        "children": sorted(child.id for child in children),
        "history": [
            {
                "kind": artifact.kind,
                "title": artifact.title,
                "revision": artifact.revision,
                "contentRevision": digest(artifact_content(artifact)),
            }
            for artifact in artifacts
            if artifact.kind in (kinds["activation"], kinds["ready"], kinds["start"])
        ],
        "files": [{"path": path, "action": action} for path, action in files],
        "coverage": [{"requirement": req, "task": task} for req, task in coverage],
        **(
            {"readyCycle": story.provider_data["readyCycle"]}
            if type(story.provider_data.get("readyCycle")) is int
            else {}
        ),
    }
    return {
        "kind": "story-ready-preview",
        "approvalDigest": digest(snapshot),
        "snapshot": snapshot,
    }


def assess_story_planning(adapter: Any, config: Any, ref: str) -> dict[str, Any]:
    """Return the native Ready preview only after all planning inputs verify.

    The latest native revisions are read from the same Story. The existing
    readiness policy remains the single authority; no Ready/Start write occurs.
    """
    story = read_tracker_item(adapter, ref)
    if story.id != ref:
        raise IntegrationError("story_changed", "Use the exact existing Story ID.")
    artifacts = tuple(adapter.list_artifacts(story.id))
    latest = {
        kind: next((item for item in reversed(artifacts) if item.kind == kind), None)
        for kind in REQUIRED_SPEC_KINDS
    }
    revisions = {
        kind: item.revision for kind, item in latest.items() if item is not None
    }
    missing = [kind for kind, item in latest.items() if item is None]
    pending = {
        "kind": "story-planning-incomplete",
        "id": story.id,
        "revisions": revisions,
        "missing": missing,
    }
    if missing:
        return {
            **pending,
            "reason": "Prepare and register the missing exact specifications.",
        }
    plan = latest["implementation-plan"]
    content = (artifact_content(plan) or "") if plan is not None else ""
    if plan_input_revisions(content) != {
        kind: revisions[kind] for kind in ("requirements", "tech-spec")
    }:
        return {
            **pending,
            "reason": "Refine the same plan against the exact current requirements and technical specification revisions in Planning Inputs.",
        }
    files = [
        {"path": path, "action": action}
        for path, action in plan_file_inventory(content)
    ]
    coverage = [
        {"requirement": requirement, "task": task}
        for requirement, task in plan_requirement_coverage(content)
    ]
    try:
        preview = preview_story_ready(
            adapter,
            config,
            {
                "ref": story.id,
                "revisions": revisions,
                "files": files,
                "coverage": coverage,
            },
        )
    except IntegrationError as error:
        return {**pending, "reason": str(error), "code": error.code}
    return {
        "kind": "story-planning-complete",
        "id": story.id,
        "revisions": revisions,
        "preview": preview,
    }


def _proposal_args(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "ref": snapshot["id"],
        "revisions": {item["kind"]: item["revision"] for item in snapshot["artifacts"]},
        "files": snapshot["files"],
        "coverage": snapshot["coverage"],
    }


def _scope(adapter: Any) -> dict[str, Any]:
    from .local_tracker import LocalTrackerAdapter

    value = (
        adapter.client.call("checkpoint_scope", {})
        if isinstance(adapter, LocalTrackerAdapter)
        and not adapter.bindings.get("checkpoint_scope")
        else adapter._call("checkpoint_scope", {})
    )
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("destination"), str)
        or not (value.get("scope") is None or isinstance(value.get("scope"), str))
    ):
        raise IntegrationError(
            "unsupported_capability",
            "The tracker did not provide its guarded checkpoint scope.",
        )
    return value


def _confirmed(
    adapter: Any,
    config: Any,
    snapshot: dict[str, Any],
    request: dict[str, Any],
    destination: str,
) -> bool:
    """Read back the exact receipt, selected item and still-current evidence."""
    if _scope(adapter).get("destination") != destination:
        return False
    actual = preview_story_ready(adapter, config, _proposal_args(snapshot))["snapshot"]
    receipt = request["checkpoint"]
    receipt_history = {
        "kind": receipt["kind"],
        "title": receipt["title"],
        "revision": receipt["revision"],
        "contentRevision": digest(receipt["content"]),
    }
    matches = tuple(item for item in actual["history"] if item == receipt_history)
    latest = tuple(
        item for item in actual["history"] if item["kind"] == receipt["kind"]
    )
    if (
        len(matches) != 1
        or not latest
        or latest[-1] != receipt_history
        or actual["state"] != request["to"]
    ):
        return False
    restored = {
        **actual,
        "state": snapshot["state"],
        "history": [item for item in actual["history"] if item != receipt_history],
    }
    if "readyCycle" in snapshot:
        restored["readyCycle"] = snapshot["readyCycle"]
    else:
        restored.pop("readyCycle", None)
    return restored == snapshot


def bundled_local_connection(config: Any) -> bool:
    connection = config.tracker.get("connection")
    args = connection.get("args") if isinstance(connection, dict) else None
    command = connection.get("command") if isinstance(connection, dict) else None
    return bool(
        isinstance(command, str)
        and re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(command).name)
        and isinstance(args, list)
        and args
        and isinstance(args[0], str)
        and Path(args[0]).resolve()
        == Path(__file__).with_name("run_local_tracker.py").resolve()
    )


def _bundled_story_connection(config: Any, request: dict[str, Any]) -> bool:
    if not bundled_local_connection(config):
        return False
    kinds = checkpoint_kinds(config)
    checkpoint = request.get("checkpoint")
    expected = request.get("expectedReady")
    return (
        request.get("operation") == "commit_checkpoint"
        and request.get("to") in ("ready", "in_progress")
        and isinstance(checkpoint, dict)
        and checkpoint.get("kind") in (kinds["ready"], kinds["activation"])
        and request.get("activeKind") == checkpoint.get("kind")
    ) or (
        request.get("operation") == "transition_work_item"
        and request.get("state") == "in_progress"
        and isinstance(expected, dict)
        and isinstance(expected.get("marker"), dict)
        and expected["marker"].get("kind") == kinds["start"]
    )


def _validate_owned_scope(config: Any, scope: dict[str, Any]) -> None:
    """Bind the bundled transport to the configured project and board layout."""
    connection = config.tracker.get("connection")
    args = connection.get("args") if isinstance(connection, dict) else None
    if not (
        isinstance(args, list)
        and args
        and isinstance(args[0], str)
        and Path(args[0]).resolve()
        == Path(__file__).with_name("run_local_tracker.py").resolve()
    ):
        return
    from .local_tracker import LocalTrackerStore

    expected = LocalTrackerStore(
        {**config.tracker, "projectRoot": str(config.project_root), "readOnly": True}
    ).checkpoint_scope()
    if (
        scope.get("destination") != expected["destination"]
        or scope.get("scope") != expected["scope"]
    ):
        raise IntegrationError(
            "invalid_config",
            "The bundled tracker transport does not match the configured project and board layout.",
        )


def _write(config: Any, scope: dict[str, Any], request: dict[str, Any]) -> Any:
    _validate_owned_scope(config, scope)
    connection = config.tracker.get("checkpointConnection")
    story_grant = False
    if (
        connection is None
        and config.tracker.get("adapter") == "local_tracker"
        and scope.get("adapter") == "local"
        and _bundled_story_connection(config, request)
    ):
        connection = {
            **config.tracker["connection"],
            "grantEnv": "CWP_LOCAL_STORY_CHECKPOINT_GRANT",
            "tool": "commit_story_checkpoint",
        }
        story_grant = True
    if (
        connection is None
        and config.tracker.get("adapter") == "local_tracker"
        and scope.get("adapter") == "local"
        and request.get("to") == "done"
        and isinstance(config.tracker.get("connection"), dict)
    ):
        connection = {
            **config.tracker["connection"],
            "grantEnv": "CWP_LOCAL_DELIVERY_GRANT",
            "tool": "commit_checkpoint",
        }
    if not isinstance(connection, dict):
        raise IntegrationError(
            "unsupported_capability", "Configure a guarded checkpoint connection."
        )
    env_name, tool = connection.get("grantEnv"), connection.get("tool")
    grant_mode = connection.get("grantMode", "request")
    if grant_mode not in ("request", "requestDigest"):
        raise IntegrationError("invalid_config", "Unknown checkpoint grant mode.")
    compact_grant = story_grant or grant_mode == "requestDigest"
    if (
        not isinstance(env_name, str)
        or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", env_name)
        or not isinstance(tool, str)
        or not tool
    ):
        raise IntegrationError(
            "invalid_config", "The guarded checkpoint capability is incomplete."
        )
    grant = json.dumps(
        {
            "destination": scope["destination"],
            **(
                {"requestDigest": digest(request)}
                if compact_grant
                else {"request": request}
            ),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return client_from_connection(connection, environment={env_name: grant}).call(
        tool, {"request": request}
    )


def commit_story_ready(
    adapter: Any, config: Any, snapshot: dict[str, Any], approved: str
) -> dict[str, Any]:
    """Recheck, perform the configured guarded write and confirm the same receipt."""
    if (
        digest(snapshot) != approved
        or snapshot.get("projectRevision") != digest(str(config.project_root))
        or snapshot.get("scopeRevision") != digest(tracker_identity(config))
    ):
        raise IntegrationError(
            "readiness_changed", "The approved Ready proposal or tracker scope changed."
        )
    scope = _scope(adapter)
    if scope["destination"] != snapshot.get("providerDestination") or scope[
        "scope"
    ] != snapshot.get("providerScope"):
        raise IntegrationError(
            "readiness_changed", "The approved tracker destination changed."
        )
    request = ready_checkpoint_request(snapshot, approved, scope["scope"])
    if _confirmed(adapter, config, snapshot, request, scope["destination"]):
        return {
            "kind": "story-ready-confirmed",
            "id": snapshot["id"],
            "approvalDigest": approved,
        }
    preview = preview_story_ready(adapter, config, _proposal_args(snapshot))
    if preview["approvalDigest"] != approved:
        raise IntegrationError(
            "readiness_changed", "The Ready prerequisites changed. Preview again."
        )
    try:
        _write(config, scope, request)
    except IntegrationError:
        if not _confirmed(adapter, config, snapshot, request, scope["destination"]):
            raise
    if not _confirmed(adapter, config, snapshot, request, scope["destination"]):
        raise IntegrationError(
            "readiness_unconfirmed",
            "The selected Story and Ready receipt could not be confirmed.",
        )
    return {
        "kind": "story-ready-confirmed",
        "id": snapshot["id"],
        "approvalDigest": approved,
    }


def _branch(
    config: Any, key: str, item_id: str, adapter: Any, *, recover: bool = True
) -> str:
    result = subprocess.run(
        ("git", "symbolic-ref", "--short", "HEAD"),
        cwd=config.project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    branch = result.stdout.strip()
    if result.returncode != 0:
        raise IntegrationError(
            "branch_not_verified", "Check out the selected Story branch."
        )
    try:
        selected = scoped_branch_item(
            config.project_root, config.tracker, branch, adapter, recover=recover
        )
    except (OSError, ValueError) as error:
        raise IntegrationError("branch_not_verified", str(error)) from error
    matches = (
        selected.id == item_id
        if selected
        else branch_key(config.branch_template, branch) == key
    )
    if not matches:
        raise IntegrationError(
            "branch_not_verified",
            "The current branch does not match the selected Story.",
        )
    return branch


def _confirmed_after_activation(
    adapter: Any, config: Any, snapshot: dict[str, Any], request: dict[str, Any]
) -> bool:
    """Allow separately recorded activation after Ready without weakening other evidence."""
    story = read_tracker_item(adapter, snapshot["id"])
    if story.state.value != "in_progress" or request["to"] != "ready":
        return False
    artifacts = tuple(adapter.list_artifacts(story.id))
    kinds = checkpoint_kinds(config)
    actual = preview_story_ready(adapter, config, _proposal_args(snapshot))["snapshot"]
    receipt = request["checkpoint"]
    recorded = {
        "kind": receipt["kind"],
        "title": receipt["title"],
        "revision": receipt["revision"],
        "contentRevision": digest(receipt["content"]),
    }
    ready = tuple(item for item in actual["history"] if item["kind"] == kinds["ready"])
    if not ready or ready[-1] != recorded or actual["history"].count(recorded) != 1:
        return False
    remaining = [item for item in actual["history"] if item != recorded]
    old = Counter(digest(item) for item in snapshot["history"])
    current = Counter(digest(item) for item in remaining)
    allowed = {
        digest(
            {
                "kind": row.kind,
                "title": row.title,
                "revision": row.revision,
                "contentRevision": digest(artifact_content(row)),
            }
        )
        for row in artifacts
        if valid_activity(story, row, kinds)
    }
    if (
        old - current
        or not current - old
        or any(key not in allowed for key in current - old)
    ):
        return False
    restored = {**actual, "state": snapshot["state"], "history": snapshot["history"]}
    if "readyCycle" in snapshot:
        restored["readyCycle"] = snapshot["readyCycle"]
    else:
        restored.pop("readyCycle", None)
    return restored == snapshot


def verify_story_ready(
    adapter: Any, config: Any, ref: str, ready_revision: str
) -> dict[str, Any]:
    """Verify the current Ready receipt without granting Start."""
    story = read_tracker_item(adapter, ref)
    artifacts = tuple(adapter.list_artifacts(story.id))
    kinds = checkpoint_kinds(config)
    ready = tuple(a for a in artifacts if a.kind == kinds["ready"])
    if not ready or ready[-1].revision != ready_revision:
        raise IntegrationError(
            "readiness_changed", "The requested Ready receipt is missing or superseded."
        )
    try:
        snapshot = json.loads(artifact_content(ready[-1]) or "")["proposal"]
    except (ValueError, KeyError, TypeError) as error:
        raise IntegrationError(
            "readiness_changed", "The Ready receipt has no recoverable proposal."
        ) from error
    if (
        not isinstance(snapshot, dict)
        or digest(snapshot) != ready_revision
        or snapshot.get("id") != story.id
    ):
        raise IntegrationError(
            "readiness_changed", "The Ready receipt does not match its proposal."
        )
    if snapshot.get("projectRevision") != digest(
        str(config.project_root)
    ) or snapshot.get("scopeRevision") != digest(tracker_identity(config)):
        raise IntegrationError(
            "readiness_changed",
            "The Ready receipt belongs to a different project or tracker.",
        )
    scope = _scope(adapter)
    if scope["destination"] != snapshot.get("providerDestination") or scope[
        "scope"
    ] != snapshot.get("providerScope"):
        raise IntegrationError(
            "readiness_changed",
            "The Ready receipt belongs to a different tracker destination.",
        )
    request = ready_checkpoint_request(snapshot, ready_revision, scope["scope"])
    if not _confirmed(
        adapter, config, snapshot, request, scope["destination"]
    ) and not _confirmed_after_activation(adapter, config, snapshot, request):
        raise IntegrationError(
            "readiness_changed", "The Ready evidence no longer matches the Story."
        )
    return {
        "kind": "story-ready-verified",
        "id": story.id,
        "revision": ready_revision,
        "snapshot": snapshot,
        "receipt": request["checkpoint"],
        "scope": scope,
        "state": story.state.value,
    }


def preview_story_start(
    adapter: Any, config: Any, ref: str, ready_revision: str
) -> dict[str, Any]:
    """Bind a separate Start approval to the current branch and Ready receipt."""
    verified = verify_story_ready(adapter, config, ref, ready_revision)
    snapshot, scope = verified["snapshot"], verified["scope"]
    kinds = checkpoint_kinds(config)
    artifacts = tuple(adapter.list_artifacts(verified["id"]))
    selected = tuple(
        row
        for row in artifacts
        if row.kind in (kinds["activation"], kinds["ready"], kinds["start"])
    )
    history = [
        {
            "kind": row.kind,
            "title": row.title,
            "revision": row.revision,
            "contentRevision": digest(artifact_content(row)),
        }
        for row in selected
    ]
    current = preview_story_ready(adapter, config, _proposal_args(snapshot))["snapshot"]
    if history != current["history"]:
        raise IntegrationError(
            "start_changed", "The checkpoint history changed while preparing Start."
        )
    guard_sets = [
        {
            "kind": kind,
            "artifacts": [
                {
                    "kind": row.kind,
                    "title": row.title,
                    "revision": row.revision,
                    "content": artifact_content(row),
                }
                for row in selected
                if row.kind == kind
            ],
        }
        for kind in (kinds["activation"], kinds["ready"])
    ]
    plan = {
        "id": verified["id"],
        "key": snapshot["key"],
        "branch": _branch(config, snapshot["key"], verified["id"], adapter),
        "readyRevision": ready_revision,
        "proposal": snapshot,
        "receipt": verified["receipt"],
        "destination": scope["destination"],
        "scope": scope["scope"],
        "expectedState": verified["state"],
        "guardSets": guard_sets,
    }
    return {"kind": "story-start-preview", "approvalDigest": digest(plan), "plan": plan}


def start_request(plan: dict[str, Any], approved: str) -> dict[str, Any]:
    if digest(plan) != approved:
        raise IntegrationError(
            "start_changed", "The Start plan changed. Preview it again."
        )
    proposal = plan["proposal"]
    marker = {
        "kind": proposal["checkpointKinds"]["start"],
        "title": proposal["checkpointKinds"]["startTitle"],
        "revision": plan["readyRevision"],
        "content": json.dumps(
            {
                "id": plan["id"],
                "branch": plan["branch"],
                "readyRevision": plan["readyRevision"],
                "plan": plan,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    return {
        "operation": "transition_work_item",
        "ref": plan["id"],
        "state": "in_progress",
        "expectedState": plan["expectedState"],
        "expectedReady": {
            "expectedKind": "user_story",
            "receipt": plan["receipt"],
            "marker": marker,
            "artifactSets": plan["guardSets"],
            "artifacts": proposal["artifacts"],
            "taskIds": proposal["children"],
            "title": proposal["title"],
            "parent": proposal["parent"] or "",
            "descriptionRevision": proposal["descriptionRevision"],
            "branch": plan["branch"],
            "expectedState": plan["expectedState"],
            **({"expectedScope": plan["scope"]} if plan["scope"] is not None else {}),
        },
    }


def _start_confirmed(adapter: Any, config: Any, plan: dict[str, Any]) -> bool:
    proposal = plan["proposal"]
    scope = _scope(adapter)
    if (
        proposal.get("projectRevision") != digest(str(config.project_root))
        or proposal.get("scopeRevision") != digest(tracker_identity(config))
        or proposal.get("id") != plan["id"]
        or digest(proposal) != plan["readyRevision"]
        or scope["destination"] != plan["destination"]
        or scope["scope"] != plan["scope"]
        or proposal.get("providerDestination") != plan["destination"]
        or proposal.get("providerScope") != plan["scope"]
        or _branch(config, plan["key"], plan["id"], adapter) != plan["branch"]
    ):
        return False
    story = read_tracker_item(adapter, plan["id"])
    artifacts = tuple(adapter.list_artifacts(story.id))
    children = read_tracker_children(adapter, story)
    kinds = checkpoint_kinds(config)
    if kinds != proposal.get("checkpointKinds"):
        return False
    selected = tuple(a for a in artifacts if a.kind == kinds["ready"])
    starts = tuple(
        a
        for a in artifacts
        if a.kind == kinds["start"] and a.revision == plan["readyRevision"]
    )
    start_content = start_request(plan, digest(plan))["expectedReady"]["marker"][
        "content"
    ]
    receipt = plan["receipt"]
    if (
        story.id != plan["id"]
        or story.state.value != "in_progress"
        or story.title != proposal["title"]
        or story.parent_id != proposal["parent"]
        or "sha256:" + hashlib.sha256(story.description.encode()).hexdigest()
        != proposal["descriptionRevision"]
        or not selected
        or selected[-1].revision != receipt["revision"]
        or selected[-1].title != receipt["title"]
        or artifact_content(selected[-1]) != receipt["content"]
        or sum(
            a.revision == receipt["revision"]
            and a.title == receipt["title"]
            and artifact_content(a) == receipt["content"]
            for a in selected
        )
        != 1
        or len(starts) != 1
        or starts[0].title != kinds["startTitle"]
        or artifact_content(starts[0]) != start_content
    ):
        return False
    revisions = {item["kind"]: item["revision"] for item in proposal["artifacts"]}
    spec = required_artifacts_decision(artifacts, revisions)
    requirements = next(
        (
            artifact_content(a)
            for a in artifacts
            if a.kind == "requirements" and a.revision == revisions["requirements"]
        ),
        "",
    )
    files = tuple((row["path"], row["action"]) for row in proposal["files"])
    links = tuple((row["requirement"], row["task"]) for row in proposal["coverage"])
    coverage = coverage_decision(story.id, requirements or "", children, links)
    exact_specs = all(
        sum(
            a.kind == expected["kind"]
            and a.title == expected["title"]
            and a.revision == expected["revision"]
            and artifact_content(a) == expected["content"]
            for a in artifacts
        )
        == 1
        for expected in proposal["artifacts"]
    )
    guard_sets_match = all(
        Counter(
            digest(
                {
                    "kind": row.kind,
                    "title": row.title,
                    "revision": row.revision,
                    "content": artifact_content(row),
                }
            )
            for row in artifacts
            if row.kind == group["kind"]
        )
        == Counter(digest(row) for row in group["artifacts"])
        for group in plan["guardSets"]
    )
    history = [
        {
            "kind": a.kind,
            "title": a.title,
            "revision": a.revision,
            "contentRevision": digest(artifact_content(a)),
        }
        for a in artifacts
        if a.kind in (kinds["activation"], kinds["ready"], kinds["start"])
        and a is not selected[-1]
        and a is not starts[0]
    ]
    original_history = Counter(digest(item) for item in proposal["history"])
    current_history = Counter(digest(item) for item in history)
    allowed_history = {
        digest(
            {
                "kind": row.kind,
                "title": row.title,
                "revision": row.revision,
                "contentRevision": digest(artifact_content(row)),
            }
        )
        for row in artifacts
        if valid_activity(story, row, kinds)
    }
    return (
        not spec.is_denied()
        and exact_specs
        and guard_sets_match
        and not (original_history - current_history)
        and all(key in allowed_history for key in current_history - original_history)
        and not coverage.is_denied()
        and not inventory_decision(files).is_denied()
        and safe_inventory(config.project_root, tuple(path for path, _ in files))
        and sorted(child.id for child in children) == proposal["children"]
    )


def commit_story_start(
    adapter: Any, config: Any, plan: dict[str, Any], approved: str
) -> dict[str, Any]:
    """Apply an approved Start transition once and verify the resulting receipt."""
    request = start_request(plan, approved)
    result = {
        "kind": "story-start-confirmed",
        "id": plan["id"],
        "branch": plan["branch"],
        "readyRevision": plan["readyRevision"],
    }
    if _start_confirmed(adapter, config, plan):
        return result
    preview = preview_story_start(adapter, config, plan["id"], plan["readyRevision"])
    if preview["approvalDigest"] != approved:
        raise IntegrationError(
            "start_changed", "The Start prerequisites changed. Preview again."
        )
    scope = _scope(adapter)
    if scope["destination"] != plan["destination"] or scope["scope"] != plan["scope"]:
        raise IntegrationError(
            "start_changed", "The tracker scope changed. Preview Start again."
        )
    try:
        _write(config, scope, request)
    except IntegrationError:
        if not _start_confirmed(adapter, config, plan):
            raise
    if not _start_confirmed(adapter, config, plan):
        raise IntegrationError(
            "start_unconfirmed",
            "The selected Story and Start receipt could not be confirmed.",
        )
    return result


def _recovery_plan(
    adapter: Any, config: Any, ref: str, ready_revision: str, branch: str
) -> dict[str, Any]:
    story = read_tracker_item(adapter, ref)
    kinds = checkpoint_kinds(config)
    starts = tuple(
        a
        for a in adapter.list_artifacts(story.id)
        if a.kind == kinds["start"] and a.revision == ready_revision
    )
    if len(starts) != 1:
        raise IntegrationError(
            "start_unconfirmed",
            "The matching Start receipt is unavailable or ambiguous.",
        )
    try:
        plan = json.loads(artifact_content(starts[0]) or "")["plan"]
        if (
            not isinstance(plan, dict)
            or plan.get("id") != story.id
            or plan.get("branch") != branch
            or plan.get("readyRevision") != ready_revision
        ):
            raise IntegrationError(
                "start_unconfirmed",
                "The Start receipt belongs to a different ticket or branch.",
            )
    except (KeyError, ValueError, TypeError) as error:
        raise IntegrationError(
            "start_unconfirmed", "The stored Start evidence is unreadable."
        ) from error
    return plan


def recover_story_start(
    adapter: Any, config: Any, ref: str, ready_revision: str, branch: str
) -> dict[str, Any]:
    """Recover only a confirmed Start receipt for the same Story and branch."""
    try:
        plan = _recovery_plan(adapter, config, ref, ready_revision, branch)
    except IntegrationError as error:
        if error.code != "start_unconfirmed":
            raise
        from .active_migration import recover

        migrated = recover(adapter, config, ref, ready_revision, branch)
        if migrated is not None:
            return migrated
        raise
    if not _start_confirmed(adapter, config, plan):
        raise IntegrationError(
            "start_unconfirmed", "The matching Start receipt could not be verified."
        )
    return {
        "kind": "story-start-recovered",
        "id": plan["id"],
        "branch": branch,
        "readyDigest": ready_revision,
        "state": "in_progress",
    }


def commit_ready_input(
    adapter: Any, config: Any, args: dict[str, Any], approved: str
) -> dict[str, Any]:
    """Read back a committed Ready proposal before considering another write."""
    ref = args.get("ref")
    if not isinstance(ref, str) or not ref:
        raise IntegrationError("invalid_arguments", "Supply the existing Story ID.")
    story = read_tracker_item(adapter, ref)
    kinds = checkpoint_kinds(config)
    receipts = tuple(
        row for row in adapter.list_artifacts(story.id) if row.kind == kinds["ready"]
    )
    if receipts and receipts[-1].revision == approved:
        try:
            snapshot = json.loads(artifact_content(receipts[-1]) or "")["proposal"]
            submitted = {
                "ref": story.id,
                "revisions": {
                    kind: args["revisions"][kind] for kind in REQUIRED_SPEC_KINDS
                },
                "files": [
                    {"path": p, "action": a}
                    for p, a in _pairs(args["files"], "path", "action")
                ],
                "coverage": [
                    {"requirement": r, "task": t}
                    for r, t in _pairs(args["coverage"], "requirement", "task")
                ],
            }
            if (
                _proposal_args(snapshot) != submitted
                or args.get("key", snapshot["key"]) != snapshot["key"]
            ):
                raise IntegrationError(
                    "readiness_changed",
                    "The approved receipt belongs to different Ready input.",
                )
        except (ValueError, TypeError, KeyError) as error:
            raise IntegrationError(
                "readiness_changed", "The Ready receipt or input is unreadable."
            ) from error
        return commit_story_ready(adapter, config, snapshot, approved)
    preview = preview_story_ready(adapter, config, args)
    return commit_story_ready(adapter, config, preview["snapshot"], approved)


def commit_start_input(
    adapter: Any,
    config: Any,
    ref: str,
    key: str,
    branch: str,
    ready_revision: str,
    approved: str,
) -> dict[str, Any]:
    """Recover the confirmed Start before considering a new guarded transition."""
    try:
        plan = _recovery_plan(adapter, config, ref, ready_revision, branch)
        if plan["key"] == key and _start_confirmed(adapter, config, plan):
            if digest(plan) != approved:
                raise IntegrationError(
                    "start_changed",
                    "The approval does not match the confirmed Start plan.",
                )
            return commit_story_start(adapter, config, plan, approved)
    except IntegrationError as error:
        if error.code != "start_unconfirmed":
            raise
    preview = preview_story_start(adapter, config, ref, ready_revision)
    plan = preview["plan"]
    if plan["key"] != key or plan["branch"] != branch:
        raise IntegrationError(
            "start_changed",
            "The Start plan does not match the selected key and branch.",
        )
    return commit_story_start(adapter, config, plan, approved)
