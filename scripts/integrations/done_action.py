"""Guarded correction and recurrence of completed local work items."""

from __future__ import annotations

import json
import re
from typing import Any

from policy.story_readiness import artifact_content

from .contracts import IntegrationError, LogicalState
from .mcp_client import client_from_connection
from .story_ready import _scope, digest, tracker_identity
from .tracker_bindings import read_tracker_item


def snapshot_digest(story: Any, artifacts: tuple[Any, ...]) -> str:
    """Bind the selected item and the exact, order-independent artifact history."""
    rows = sorted(
        (
            {
                "kind": a.kind,
                "title": a.title,
                "revision": a.revision,
                "content": artifact_content(a),
            }
            for a in artifacts
        ),
        key=lambda a: json.dumps(a, sort_keys=True, ensure_ascii=False),
    )
    return digest(
        {
            "id": story.id,
            "key": story.key,
            "title": story.title,
            "kind": story.kind.value,
            "state": story.state.value,
            "description": story.description,
            "parent": story.parent_id,
            "providerData": story.provider_data.get(
                "provider_data", story.provider_data
            ),
            "artifacts": rows,
        }
    )


def _input(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("action") not in ("correct", "recur"):
        raise IntegrationError("invalid_arguments", "Choose correction or recurrence.")
    keys = ("action", "originalId", "operationId", "reason")
    if not all(isinstance(raw.get(k), str) and raw[k].strip() for k in keys):
        raise IntegrationError(
            "invalid_arguments", "Supply the item, stable operation ID and reason."
        )
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", raw["operationId"]):
        raise IntegrationError(
            "invalid_arguments", "Supply a safe stable operation ID."
        )
    if raw["action"] == "recur" and (
        not isinstance(raw.get("title"), str)
        or not raw["title"].strip()
        or not isinstance(raw.get("description", ""), str)
    ):
        raise IntegrationError(
            "invalid_arguments", "Supply the recurrence title and description."
        )
    allowed = set(keys) | (
        {"title", "description"} if raw["action"] == "recur" else set()
    )
    if set(raw) - allowed:
        raise IntegrationError("invalid_arguments", "Unexpected Done action input.")
    return {
        **{k: raw[k] for k in keys},
        **(
            {"title": raw["title"], "description": raw.get("description", "")}
            if raw["action"] == "recur"
            else {}
        ),
    }


def _local(adapter: Any, config: Any) -> dict[str, Any]:
    if config.tracker.get("adapter") != "local_tracker":
        raise IntegrationError(
            "unsupported_capability",
            "This tracker cannot safely perform a Done action.",
        )
    scope = _scope(adapter)
    if scope.get("adapter") != "local" or "read_done_action" not in {
        tool.get("name") for tool in adapter.client.list_tools()
    }:
        raise IntegrationError(
            "unsupported_capability",
            "This tracker cannot safely perform a Done action.",
        )
    return scope


def preview(adapter: Any, config: Any, raw: Any) -> dict[str, Any]:
    data = _input(raw)
    scope = _local(adapter, config)
    story = read_tracker_item(adapter, data["originalId"])
    if story.id != data["originalId"] or story.state != LogicalState.DONE:
        raise IntegrationError(
            "done_action_changed", "Select the exact completed item."
        )
    request = {
        **data,
        "expectedScope": scope["scope"],
        "expectedDestination": scope["destination"],
        "snapshotDigest": snapshot_digest(
            story, tuple(adapter.list_artifacts(story.id))
        ),
    }
    snapshot = {
        "request": request,
        "projectRevision": digest(str(config.project_root)),
        "scopeRevision": digest(tracker_identity(config)),
    }
    return {"snapshot": snapshot, "approvalDigest": digest(snapshot)}


def _read(adapter: Any, request: dict[str, Any]) -> Any:
    return adapter.client.call(
        "read_done_action",
        {"originalId": request["originalId"], "operationId": request["operationId"]},
    )


def _write(config: Any, scope: dict[str, Any], request: dict[str, Any]) -> Any:
    connection = config.tracker.get("connection")
    if not isinstance(connection, dict):
        raise IntegrationError(
            "unsupported_capability", "A local guarded connection is required."
        )
    grant = json.dumps(
        {"destination": scope["destination"], "request": request},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return client_from_connection(
        connection, environment={"CWP_LOCAL_DONE_ACTION_GRANT": grant}
    ).call("commit_done_action", {"request": request})


def commit(adapter: Any, config: Any, snapshot: Any, approved: str) -> dict[str, Any]:
    if (
        not isinstance(snapshot, dict)
        or digest(snapshot) != approved
        or snapshot.get("projectRevision") != digest(str(config.project_root))
        or snapshot.get("scopeRevision") != digest(tracker_identity(config))
    ):
        raise IntegrationError(
            "done_action_changed", "The approved proposal or tracker identity changed."
        )
    request = snapshot.get("request")
    if not isinstance(request, dict):
        raise IntegrationError("invalid_arguments", "Supply the approved Done action.")
    data = _input(
        {
            k: v
            for k, v in request.items()
            if k not in ("expectedScope", "expectedDestination", "snapshotDigest")
        }
    )
    scope = _local(adapter, config)
    if scope["scope"] != request.get("expectedScope") or scope[
        "destination"
    ] != request.get("expectedDestination"):
        raise IntegrationError("done_action_changed", "The tracker scope changed.")
    saved = _read(adapter, request)
    if saved is None:
        current = preview(adapter, config, data)
        if current["snapshot"] != snapshot:
            raise IntegrationError(
                "done_action_changed", "The completed item or its evidence changed."
            )
        try:
            _write(config, scope, request)
        except IntegrationError:
            if _read(adapter, request) is None:
                raise
        saved = _read(adapter, request)
    if (
        not isinstance(saved, dict)
        or saved.get("request") != request
        or not isinstance(saved.get("result"), dict)
    ):
        raise IntegrationError(
            "done_action_changed", "The operation ID belongs to a different request."
        )
    result = saved["result"]
    if (
        result.get("originalId") != data["originalId"]
        or result.get("operationId") != data["operationId"]
        or result.get("action") != data["action"]
        or not isinstance(result.get("itemId"), str)
    ):
        raise IntegrationError(
            "done_action_unconfirmed", "The saved Done action could not be verified."
        )
    item = read_tracker_item(adapter, result["itemId"])
    original = read_tracker_item(adapter, data["originalId"])
    if original.id != data["originalId"] or item.id != result["itemId"]:
        raise IntegrationError(
            "done_action_unconfirmed", "The saved item identity changed."
        )
    record = item.provider_data.get("provider_data", item.provider_data)
    recurrence_matches = (
        item.id != original.id
        and item.state == LogicalState.BACKLOG
        and original.state == LogicalState.DONE
        and item.kind == original.kind
        and item.parent_id == original.parent_id
        and item.title == data.get("title")
        and item.description == data.get("description")
        and {"type": "recurrence_of", "workItemId": original.id}
        in record.get("links", [])
    )
    corrections = record.get("doneCorrections", [])
    correction_matches = (
        item.id == original.id
        and original.state == LogicalState.IN_PROGRESS
        and any(
            isinstance(row, dict)
            and row.get("operationId") == data["operationId"]
            and row.get("reason") == data["reason"]
            for row in corrections
        )
    )
    if (data["action"] == "correct" and not correction_matches) or (
        data["action"] == "recur" and not recurrence_matches
    ):
        raise IntegrationError(
            "done_action_unconfirmed",
            "The recorded item state changed; reconcile the same operation.",
        )
    return result
