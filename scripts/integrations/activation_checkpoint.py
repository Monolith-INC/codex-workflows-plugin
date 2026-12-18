"""Apply a planned activation through a configured guarded tracker capability."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from policy.story_readiness import artifact_content, valid_activity

from .contracts import IntegrationError, LogicalState
from .story_ready import _scope, _write, checkpoint_kinds


def activate_guarded(tracker: Any, config: Any, item: Any, plan: Any) -> None:
    """Write one selected plan step and verify its exact marker and state."""
    kinds = checkpoint_kinds(config)
    artifacts = tuple(tracker.list_artifacts(item.id))
    if item.state == LogicalState.IN_PROGRESS and any(
        valid_activity(item, row, kinds) for row in artifacts
    ):
        return
    origin = plan.items[0].id
    if (
        item.id != origin
        and tracker.get_activation_item(origin).state != LogicalState.IN_PROGRESS
    ):
        raise IntegrationError(
            "activation_incomplete", "Confirm the selected ticket before its ancestor."
        )
    scope = _scope(tracker)
    active = tuple(row for row in artifacts if row.kind == kinds["activation"])
    content = json.dumps(
        {"id": item.id, "originId": origin}, ensure_ascii=False, separators=(",", ":")
    )
    checkpoint = {
        "kind": kinds["activation"],
        "title": "Tracker activation",
        "revision": "sha256:" + plan.plan_id,
        "content": content,
    }
    provider_revision = item.provider_data.get("providerRevision")
    request = {
        "operation": "commit_checkpoint",
        "ref": item.id,
        "from": item.state.value,
        "to": "in_progress",
        "expectedKind": item.kind.value,
        "checkpoint": checkpoint,
        "evidence": [],
        "activeKind": kinds["activation"],
        "title": item.title,
        "parent": item.parent_id or "",
        "descriptionRevision": "sha256:"
        + hashlib.sha256(item.description.encode()).hexdigest(),
        **({"activeRevision": active[-1].revision} if active else {}),
        **({"expectedScope": scope["scope"]} if scope["scope"] is not None else {}),
        **(
            {"expectedProviderRevision": provider_revision}
            if type(provider_revision) is int
            else {}
        ),
    }

    def confirmed() -> bool:
        current = tracker.get_activation_item(item.id)
        rows = tuple(tracker.list_artifacts(item.id))
        matches = tuple(
            row
            for row in rows
            if row.kind == checkpoint["kind"]
            and row.revision == checkpoint["revision"]
            and row.title == checkpoint["title"]
            and artifact_content(row) == content
        )
        latest = tuple(row for row in rows if row.kind == checkpoint["kind"])
        return (
            current.id == item.id
            and current.kind == item.kind
            and current.parent_id == item.parent_id
            and current.state == LogicalState.IN_PROGRESS
            and len(matches) == 1
            and bool(latest)
            and latest[-1] == matches[0]
            and _scope(tracker) == scope
        )

    try:
        _write(config, scope, request)
    except IntegrationError:
        if not confirmed():
            raise
    if not confirmed():
        raise IntegrationError(
            "activation_unconfirmed",
            "The selected ticket and activation marker could not be confirmed.",
        )
