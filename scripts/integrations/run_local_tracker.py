from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(_SCRIPTS_DIR)
for _path in (_REPO_ROOT, _SCRIPTS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LOCAL_TRACKER_TOOLS, LocalTrackerStore
from scripts.integrations.story_ready import digest

_PROTOCOL_VERSION = "2024-11-05"
_GRANT_ENV = "CWP_LOCAL_DELIVERY_GRANT"
_STORY_GRANT_ENV = "CWP_LOCAL_STORY_CHECKPOINT_GRANT"
_SCOPE_TOOL = {
    "name": "checkpoint_scope",
    "description": "Read the local checkpoint destination.",
    "inputSchema": {"type": "object", "properties": {}},
}
_WRITE_TOOL = {
    "name": "commit_checkpoint",
    "description": "Commit the granted delivery checkpoint.",
    "inputSchema": {
        "type": "object",
        "required": ["request"],
        "properties": {"request": {"type": "object"}},
    },
}
_STORY_WRITE_TOOL = {
    "name": "commit_story_checkpoint",
    "description": "Commit the granted Ready or Start checkpoint.",
    "inputSchema": {
        "type": "object",
        "required": ["request"],
        "properties": {"request": {"type": "object"}},
    },
}

_DONE_READ_TOOL = {
    "name": "read_done_action",
    "description": "Read the durable Done action receipt.",
    "inputSchema": {
        "type": "object",
        "required": ["originalId", "operationId"],
        "properties": {
            "originalId": {"type": "string"},
            "operationId": {"type": "string"},
        },
    },
}
_DONE_WRITE_TOOL = {
    "name": "commit_done_action",
    "description": "Commit the granted Done action.",
    "inputSchema": {
        "type": "object",
        "required": ["request"],
        "properties": {"request": {"type": "object"}},
    },
}


def _done_grant(store: LocalTrackerStore) -> dict[str, Any] | None:
    try:
        value = json.loads(os.environ.get("CWP_LOCAL_DONE_ACTION_GRANT", ""))
        if (
            isinstance(value, dict)
            and set(value) == {"destination", "request"}
            and isinstance(value["request"], dict)
            and value["destination"] == store.checkpoint_scope()["destination"]
        ):
            return value
    except (ValueError, IntegrationError, KeyError, TypeError):
        return None
    return None


def _grant(store: LocalTrackerStore) -> dict[str, Any] | None:
    try:
        value = json.loads(os.environ.get(_GRANT_ENV, ""))
        if (
            isinstance(value, dict)
            and set(value) == {"destination", "request"}
            and isinstance(value["request"], dict)
            and value["destination"] == store.checkpoint_scope()["destination"]
        ):
            return value
    except (ValueError, IntegrationError, KeyError, TypeError):
        return None
    return None


def _story_grant(store: LocalTrackerStore) -> dict[str, Any] | None:
    try:
        value = json.loads(os.environ.get(_STORY_GRANT_ENV, ""))
        if (
            isinstance(value, dict)
            and set(value) == {"destination", "requestDigest"}
            and isinstance(value["requestDigest"], str)
            and len(value["requestDigest"]) == 71
            and value["requestDigest"].startswith("sha256:")
            and all(c in "0123456789abcdef" for c in value["requestDigest"][7:])
            and value["destination"] == store.checkpoint_scope()["destination"]
        ):
            return value
    except (ValueError, IntegrationError, KeyError, TypeError):
        return None
    return None


def process_message(line: str, store: LocalTrackerStore) -> str:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return ""
    if not isinstance(message, dict) or "id" not in message or "method" not in message:
        return ""
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        method = message["method"]
        if method == "initialize":
            response["result"] = {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local-tracker", "version": "1.0.0"},
            }
        elif method == "tools/list":
            response["result"] = {
                "tools": [
                    *LOCAL_TRACKER_TOOLS,
                    _SCOPE_TOOL,
                    _DONE_READ_TOOL,
                    *([_WRITE_TOOL] if _grant(store) is not None else []),
                    *([_STORY_WRITE_TOOL] if _story_grant(store) is not None else []),
                    *([_DONE_WRITE_TOOL] if _done_grant(store) is not None else []),
                ]
            }
        elif method == "tools/call":
            params = message.get("params") or {}
            result = handle_call(
                str(params.get("name")), params.get("arguments") or {}, store
            )
            response["result"] = {
                "content": [
                    {"type": "text", "text": json.dumps(result, default=_json_default)}
                ]
            }
        elif method == "notifications/initialized":
            return ""
        else:
            response["error"] = {
                "code": -32601,
                "message": f"Method not found: {method}",
            }
    except IntegrationError as exc:
        response["result"] = {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(exc.to_dict())}],
        }
    except Exception as exc:
        response["error"] = {"code": -32603, "message": str(exc)}
    return json.dumps(response)


def handle_call(name: str, args: dict[str, Any], store: LocalTrackerStore) -> Any:
    match name:
        case "checkpoint_scope":
            return store.checkpoint_scope()
        case "read_done_action":
            return store.read_done_action(args["originalId"], args["operationId"])
        case "commit_done_action":
            expected = {
                "destination": store.checkpoint_scope()["destination"],
                "request": args.get("request"),
            }
            if _done_grant(store) != expected:
                raise IntegrationError(
                    "unsupported_capability",
                    "The Done action grant does not match this request.",
                )
            return store.commit_done_action(args["request"])
        case "commit_checkpoint":
            grant = _grant(store)
            expected = {
                "destination": store.checkpoint_scope()["destination"],
                "request": args.get("request"),
            }
            if grant is None or json.dumps(grant, sort_keys=True) != json.dumps(
                expected, sort_keys=True
            ):
                raise IntegrationError(
                    "unsupported_capability",
                    "The local delivery grant does not match this request.",
                )
            return store.commit_delivery(args["request"])
        case "commit_story_checkpoint":
            request = args.get("request")
            if not isinstance(request, dict) or _story_grant(store) != {
                "destination": store.checkpoint_scope()["destination"],
                "requestDigest": digest(request),
            }:
                raise IntegrationError(
                    "unsupported_capability",
                    "The local story checkpoint grant does not match this request.",
                )
            return store.commit_story_checkpoint(request)
        case "get_work_item":
            return store.get_work_item(args["ref"])
        case "search_work_items":
            return store.search_work_items(args["query"], args.get("cursor"))
        case "create_work_item":
            return store.create_work_item(
                args["kind"],
                args["title"],
                args.get("description", ""),
                args.get("parentRef"),
                args.get("requestKey"),
            )
        case "update_work_item":
            return store.update_work_item(args["ref"], args.get("changes"))
        case "find_create_request":
            return store.find_create_request(args.get("requestKey"))
        case "list_children":
            return store.list_children(args["ref"])
        case "transition_work_item":
            return store.transition_work_item(
                args["ref"],
                args["state"],
                expected_state=args.get("expectedState"),
                expected_task=args.get("expectedTask"),
            )
        case "publish_artifact":
            return store.publish_artifact(
                args["ref"],
                args["kind"],
                args["title"],
                args["content"],
                args["revision"],
            )
        case "list_artifacts":
            return store.list_artifacts(args["ref"], args.get("kind"))
        case "link_development_artifact":
            return store.link_development_artifact(
                args["ref"], args["url"], args.get("type", "pull_request")
            )
    raise IntegrationError(
        "unsupported_capability", f"Unknown local tracker operation: {name}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local tracker MCP provider", allow_abbrev=False
    )
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--root", default=".local-tracker")
    parser.add_argument("--artifacts-lane", default="artifacts")
    parser.add_argument(
        "--storage-format", choices=("json", "markdown"), default="json"
    )
    parser.add_argument("--toolkit-executable", type=Path)
    parser.add_argument(
        "--lanes",
        default=None,
        help="JSON mapping from logical states to lane directory names",
    )
    parser.add_argument("--reconcile-board", action="store_true")
    parser.add_argument("--reassign-collision", metavar="RELATIVE_PATH")
    parser.add_argument("--import-manifest", type=Path)
    parser.add_argument("--migrate-active-story")
    parser.add_argument("--migration-apply-digest")
    parser.add_argument("--import-apply-digest")
    parser.add_argument("--import-merge", action="append", default=[])
    parser.add_argument("--format-manifest", type=Path)
    parser.add_argument("--format-apply-digest")
    parser.add_argument("--sync-children-ref")
    parser.add_argument("--sync-ref")
    parser.add_argument("--sync-scope")
    parser.add_argument("--sync-confirm-baseline", action="store_true")
    parser.add_argument(
        "--sync-resolve", action="append", default=[], metavar="FIELD=local|source"
    )
    args = parser.parse_args(argv)
    if (
        sum(
            bool(option)
            for option in (
                args.reconcile_board,
                args.reassign_collision,
                args.import_manifest,
                args.migrate_active_story,
                args.sync_ref,
                args.sync_children_ref,
                args.format_manifest,
            )
        )
        > 1
    ):
        parser.error("Choose only one board or import operation.")
    if args.migration_apply_digest and not args.migrate_active_story:
        parser.error("--migration-apply-digest requires --migrate-active-story.")
    if args.migrate_active_story and args.storage_format != "markdown":
        parser.error("Active Story migration requires Markdown storage.")
    if args.format_apply_digest and not args.format_manifest:
        parser.error("--format-apply-digest requires --format-manifest.")
    if (args.sync_confirm_baseline or args.sync_resolve) and not args.sync_ref:
        parser.error("Sync resolution options require --sync-ref.")
    if args.sync_scope and not (args.sync_ref or args.sync_children_ref):
        parser.error("Sync options require --sync-ref.")
    if (args.sync_ref or args.sync_children_ref) and (
        not args.sync_scope or args.storage_format != "markdown"
    ):
        parser.error("Sync requires --sync-scope and Markdown storage.")
    if args.format_manifest and args.storage_format != "markdown":
        parser.error("Formatting requires Markdown storage.")
    if (args.import_apply_digest or args.import_merge) and not args.import_manifest:
        parser.error("Import options require --import-manifest.")
    if (
        args.import_manifest or args.reconcile_board or args.reassign_collision
    ) and args.storage_format != "markdown":
        parser.error("Board and import operations require Markdown storage.")
    if args.import_manifest and not args.import_apply_digest:
        candidate = (
            Path(args.root)
            if Path(args.root).is_absolute()
            else args.project_root / args.root
        )
        if not candidate.is_dir():
            parser.error("Import preview requires an existing configured board root.")
    store = LocalTrackerStore(
        {
            "projectRoot": str(args.project_root.resolve()),
            "root": args.root,
            "readOnly": bool(
                args.import_manifest
                and not args.import_apply_digest
                or args.migrate_active_story
            ),
            "lanes": json.loads(args.lanes) if args.lanes else None,
            "artifactsLane": args.artifacts_lane,
            "storageFormat": args.storage_format,
            "toolkitExecutable": str(args.toolkit_executable or ""),
        }
    )
    if args.migrate_active_story:
        from scripts.integrations.active_migration import apply, preview

        result = (
            apply(store, args.migrate_active_story, args.migration_apply_digest)
            if args.migration_apply_digest
            else preview(store, args.migrate_active_story)
        )
        print(json.dumps(result))
        return 0
    if args.format_manifest:
        from scripts.integrations.sync_batch import apply_formatting, preview_formatting

        changes = json.loads(args.format_manifest.read_text(encoding="utf-8"))
        result = (
            apply_formatting(store, changes, args.format_apply_digest)
            if args.format_apply_digest
            else preview_formatting(store, changes)
        )
        print(json.dumps(result, default=_json_default))
        return 0
    if args.sync_children_ref:
        from scripts.integrations.sync_children import adopt_children
        from scripts.integrations.sync_connector import SyncConnector

        path, record = store.markdown_transaction(
            lambda board: board._find_record(args.sync_children_ref)
        )
        connector = SyncConnector.load(args.project_root.resolve(), args.sync_scope)
        identity = record.get("import_identity")
        if (
            not isinstance(identity, list)
            or len(identity) != 3
            or identity[:2] != [connector.provider, connector.scope]
        ):
            raise IntegrationError(
                "invalid_source_identity",
                "Parent source does not match the selected connector.",
            )
        try:
            parent = connector.read(str(identity[2])).item
        except (IntegrationError, OSError, TimeoutError) as error:
            result = {
                "unresolved": [
                    {
                        "selection": str(identity[2]),
                        "message": f"Child discovery pending: {error}",
                    }
                ],
                "retry": {
                    "parent_ref": str(identity[2]),
                    "local_parent": str(record["key"]),
                    "provider": connector.provider,
                    "scope": connector.scope,
                },
            }
        else:
            result = adopt_children(store, connector, parent, str(record["key"]))
        print(json.dumps(result, default=_json_default))
        return 0
    if args.sync_ref:
        from scripts.integrations.board_sync import synchronize
        from scripts.integrations.sync_connector import SyncConnector

        resolutions = {}
        for option in args.sync_resolve:
            field, separator, choice = option.partition("=")
            if (
                not separator
                or field in resolutions
                or field not in ("title", "description", "state")
                or choice not in ("local", "source")
            ):
                parser.error(
                    "Each sync resolution must be a unique FIELD=local|source."
                )
            resolutions[field] = choice
        connector = SyncConnector.load(args.project_root.resolve(), args.sync_scope)
        result = synchronize(
            store,
            args.sync_ref,
            connector,
            resolutions,
            confirm_baseline=args.sync_confirm_baseline,
        )
        print(json.dumps(result, default=_json_default))
        return 0
    if args.reconcile_board or args.reassign_collision:
        result = (
            store.reconcile_markdown()
            if args.reconcile_board
            else store.reassign_markdown_collision(args.reassign_collision)
        )
        print(json.dumps(result, default=_json_default))
        return 0
    if args.import_manifest:
        from scripts.integrations.board_import import apply_import, preview_import

        manifest = json.loads(args.import_manifest.read_text(encoding="utf-8"))
        result = (
            apply_import(
                store,
                args.project_root.resolve(),
                manifest,
                args.import_apply_digest,
                tuple(args.import_merge),
            )
            if args.import_apply_digest
            else preview_import(
                store, args.project_root.resolve(), manifest, tuple(args.import_merge)
            )
        )
        print(json.dumps(result, default=_json_default))
        return 0
    for line in sys.stdin:
        if line.strip():
            response = process_message(line, store)
            if response:
                print(response, flush=True)
    return 0


def _json_default(value: Any) -> Any:
    if hasattr(value, "__dict__"):
        payload = dict(value.__dict__)
        for key, item in list(payload.items()):
            if hasattr(item, "value"):
                payload[key] = item.value
        return payload
    if hasattr(value, "value"):
        return value.value
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


if __name__ == "__main__":
    raise SystemExit(main())
