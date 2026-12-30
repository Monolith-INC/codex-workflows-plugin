"""Validate guarded Story checkpoints against a locked local JSON board."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import Counter
from typing import Any

from policy.story_readiness import (
    artifact_content,
    coverage_decision,
    inventory_decision,
    ready_prerequisites_decision,
    required_artifacts_decision,
    valid_activity,
)

from .contracts import WORK_ITEM_ROLES, IntegrationError, WorkItemKind
from .story_ready import digest, ready_checkpoint_request, safe_inventory, start_request


def _row(artifact: Any) -> dict[str, Any]:
    return {
        "kind": artifact.kind,
        "title": artifact.title,
        "revision": artifact.revision,
        "content": artifact_content(artifact),
    }


def _history(artifact: Any) -> dict[str, Any]:
    row = _row(artifact)
    return {
        "kind": row["kind"],
        "title": row["title"],
        "revision": row["revision"],
        "contentRevision": digest(row["content"]),
    }


def _check(condition: bool) -> None:
    if not condition:
        raise IntegrationError(
            "checkpoint_changed",
            "The approved Story checkpoint or its evidence changed.",
        )


def _common(
    store: Any,
    proposal: dict[str, Any],
    scope: dict[str, Any],
    story: Any,
    children: tuple[Any, ...],
    artifacts: tuple[Any, ...],
) -> None:
    kinds = proposal["checkpointKinds"]
    _check(
        scope["adapter"] == "local"
        and proposal["providerDestination"] == scope["destination"]
        and proposal["providerScope"] == scope["scope"]
        and proposal["projectRevision"] == digest(str(store.project_root))
        and story.kind == WorkItemKind.USER_STORY
        and story.id == proposal["id"]
        and story.key == proposal["key"]
        and story.title == proposal["title"]
        and story.parent_id == proposal["parent"]
        and "sha256:" + hashlib.sha256(story.description.encode()).hexdigest()
        == proposal["descriptionRevision"]
        and sorted(child.id for child in children) == proposal["children"]
        and (
            "readyCycle" not in proposal
            or story.provider_data.get("readyCycle") == proposal["readyCycle"]
        )
        and (
            "readyCycle" in proposal
            or type(story.provider_data.get("readyCycle")) is not int
        )
    )
    revisions = {row["kind"]: row["revision"] for row in proposal["artifacts"]}
    files = tuple((row["path"], row["action"]) for row in proposal["files"])
    coverage = tuple((row["requirement"], row["task"]) for row in proposal["coverage"])
    _check(
        set(revisions) == {"requirements", "implementation-plan", "tech-spec"}
        and len(proposal["artifacts"]) == 3
        and all(
            sum(_row(a) == row for a in artifacts) == 1 for row in proposal["artifacts"]
        )
        and not required_artifacts_decision(artifacts, revisions).is_denied()
        and not inventory_decision(files).is_denied()
        and safe_inventory(store.project_root, tuple(path for path, _ in files))
    )
    requirements = next(
        row["content"] for row in proposal["artifacts"] if row["kind"] == "requirements"
    )
    _check(
        not coverage_decision(story.id, requirements, children, coverage).is_denied()
    )
    _check(
        isinstance(kinds, dict)
        and len({kinds[k] for k in ("ready", "start", "activation", "delivery")}) == 4
    )


def _activation(
    store: Any,
    request: dict[str, Any],
    scope: dict[str, Any],
    item: Any,
    artifacts: tuple[Any, ...],
    kind: str,
) -> None:
    marker = request["checkpoint"]
    content = json.loads(marker["content"])
    origin = content["originId"]
    active = tuple(a for a in artifacts if a.kind == kind)
    _check(
        scope["adapter"] == "local"
        and request.get("expectedScope") == scope["scope"]
        and request["operation"] == "commit_checkpoint"
        and request["to"] == "in_progress"
        and request["from"] == item.state.value
        and item.state.value in ("backlog", "ready", "in_progress")
        and request["ref"] == item.id
        and request["expectedKind"] == item.kind.value
        and request["title"] == item.title
        and request["parent"] == (item.parent_id or "")
        and request["descriptionRevision"]
        == "sha256:" + hashlib.sha256(item.description.encode()).hexdigest()
        and request["evidence"] == []
        and request["activeKind"] == kind
        and request.get("activeRevision") == (active[-1].revision if active else None)
        and marker["title"] == "Tracker activation"
        and re.fullmatch(r"sha256:[a-f0-9]{64}", marker["revision"]) is not None
        and content == {"id": item.id, "originId": origin}
        and isinstance(origin, str)
        and bool(origin)
    )
    if origin != item.id:
        _, record = store._find_record(origin)
        child = store._work_item(record)
        _check(child.state.value == "in_progress")
        visited = {child.id}
        while child.id != item.id and child.parent_id is not None:
            _, parent_record = store._find_record(child.parent_id)
            parent = store._work_item(parent_record)
            _check(
                parent.id not in visited
                and child.kind in WORK_ITEM_ROLES[parent.kind].child_kinds
            )
            visited.add(parent.id)
            child = parent
        _check(child.id == item.id)


def validate(
    store: Any,
    request: dict[str, Any],
    scope: dict[str, Any],
    story: Any,
    children: tuple[Any, ...],
    artifacts: tuple[Any, ...],
) -> tuple[dict[str, Any], str]:
    """Reject stale, malformed, or unrelated requests and return the receipt and state."""
    try:
        if request.get("operation") == "commit_checkpoint":
            marker = request["checkpoint"]
            from .config import load_config
            from .story_ready import checkpoint_kinds

            activation = checkpoint_kinds(load_config(store.project_root))["activation"]
            if marker.get("kind") == activation:
                _activation(store, request, scope, story, artifacts, activation)
                return marker, "in_progress"
            proposal = json.loads(marker["content"])["proposal"]
            _check(
                request
                == ready_checkpoint_request(
                    proposal, marker["revision"], scope["scope"]
                )
            )
            _common(store, proposal, scope, story, children, artifacts)
            kinds = proposal["checkpointKinds"]
            history = [
                _history(a)
                for a in artifacts
                if a.kind in (kinds["activation"], kinds["ready"], kinds["start"])
            ]
            revisions = {row["kind"]: row["revision"] for row in proposal["artifacts"]}
            files = tuple((row["path"], row["action"]) for row in proposal["files"])
            coverage = tuple(
                (row["requirement"], row["task"]) for row in proposal["coverage"]
            )
            _check(
                story.state.value == proposal["state"]
                and history == proposal["history"]
                and not ready_prerequisites_decision(
                    story, artifacts, children, revisions, files, coverage, kinds
                ).is_denied()
            )
            return marker, request["to"]
        _check(request.get("operation") == "transition_work_item")
        marker = request["expectedReady"]["marker"]
        plan = json.loads(marker["content"])["plan"]
        _check(request == start_request(plan, digest(plan)))
        proposal = plan["proposal"]
        _common(store, proposal, scope, story, children, artifacts)
        _check(
            plan["id"] == story.id
            and plan["key"] == story.key
            and plan["destination"] == scope["destination"]
            and plan["scope"] == scope["scope"]
            and plan["readyRevision"] == digest(proposal)
            and story.state.value == plan["expectedState"]
            and plan["expectedState"] in ("ready", "in_progress")
            and plan["receipt"]
            == ready_checkpoint_request(
                proposal, plan["readyRevision"], scope["scope"]
            )["checkpoint"]
        )
        branch = subprocess.run(
            ("git", "symbolic-ref", "--short", "HEAD"),
            cwd=store.project_root,
            capture_output=True,
            text=True,
            check=False,
        )
        _check(branch.returncode == 0 and branch.stdout.strip() == plan["branch"])
        from types import SimpleNamespace

        from .config import load_config
        from .story_ready import _branch

        config = load_config(store.project_root)
        adapter = SimpleNamespace(
            config={**config.tracker, "adapter": "local_tracker"},
            get_work_item=lambda ref: store._work_item(store._find_record(ref)[1]),
        )
        _check(
            _branch(config, plan["key"], story.id, adapter, recover=False)
            == plan["branch"]
        )
        kinds = proposal["checkpointKinds"]
        ready = tuple(a for a in artifacts if a.kind == kinds["ready"])
        _check(
            bool(ready)
            and _row(ready[-1]) == plan["receipt"]
            and sum(_row(a) == plan["receipt"] for a in ready) == 1
            and not any(
                a.kind == kinds["start"] and a.revision == plan["readyRevision"]
                for a in artifacts
            )
        )
        groups = [
            {"kind": kind, "artifacts": [_row(a) for a in artifacts if a.kind == kind]}
            for kind in (kinds["activation"], kinds["ready"])
        ]
        _check(groups == plan["guardSets"])
        history = [
            a
            for a in artifacts
            if a.kind in (kinds["activation"], kinds["ready"], kinds["start"])
            and a is not ready[-1]
        ]
        old, current = (
            Counter(digest(row) for row in proposal["history"]),
            Counter(digest(_history(a)) for a in history),
        )
        allowed = {
            digest(_history(a)) for a in artifacts if valid_activity(story, a, kinds)
        }
        _check(not (old - current) and all(key in allowed for key in current - old))
        return marker, "in_progress"
    except (KeyError, TypeError, ValueError, StopIteration, AttributeError) as error:
        raise IntegrationError(
            "checkpoint_changed", "The approved Story checkpoint request is invalid."
        ) from error
