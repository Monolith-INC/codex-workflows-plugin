from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .activation import IncompleteActivation, apply_activation, plan_activation
from .adapters import scm_adapter, tracker_adapter
from .config import load_config, set_tracking_mode
from .contracts import IntegrationError, LogicalState

TOOLS = [
    {
        "name": "tracker_preview_work_item_publication",
        "description": "Preview an exact native batch of already refined work items. Does not write.",
        "inputSchema": {
            "type": "object",
            "required": ["items"],
            "properties": {"items": {"type": "array", "items": {"type": "object"}}},
        },
    },
    {
        "name": "tracker_commit_work_item_publication",
        "description": "Publish or recover the exact separately approved batch and verify native read-back.",
        "inputSchema": {
            "type": "object",
            "required": ["items", "approvalDigest"],
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_read_work_item_publication",
        "description": "Verify an already published, exact approved batch. Never creates, changes or completes work items.",
        "inputSchema": {
            "type": "object",
            "required": ["items", "approvalDigest"],
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_preview_done_action",
        "description": "Preview correction or recurrence of a completed local item.",
        "inputSchema": {
            "type": "object",
            "required": ["action", "originalId", "operationId", "reason"],
            "properties": {
                "action": {"type": "string", "enum": ["correct", "recur"]},
                "originalId": {"type": "string"},
                "operationId": {"type": "string"},
                "reason": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_done_action",
        "description": "Commit or recover the exact approved Done action.",
        "inputSchema": {
            "type": "object",
            "required": ["snapshot", "approvalDigest"],
            "properties": {
                "snapshot": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_get_work_item",
        "description": "Retrieve one configured tracker work item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "tracker_search_work_items",
        "description": "Search configured tracker work items.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {"query": {"type": "string"}, "cursor": {"type": "string"}},
        },
    },
    {
        "name": "tracker_create_work_item",
        "description": "Create a logical epic, feature, story, task, or bug.",
        "inputSchema": {
            "type": "object",
            "required": ["kind", "title"],
            "properties": {
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "parentRef": {"type": "string"},
                "requestKey": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            },
        },
    },
    {
        "name": "tracker_update_work_item",
        "description": "Update neutral work item fields.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "changes"],
            "properties": {
                "ref": {"type": "string"},
                "changes": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": False,
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "parent": {"type": "string"},
                    },
                },
            },
        },
    },
    {
        "name": "tracker_find_create_request",
        "description": "Read the item associated with a creation request key.",
        "inputSchema": {
            "type": "object",
            "required": ["requestKey"],
            "properties": {
                "requestKey": {"type": "string", "pattern": "^[a-f0-9]{64}$"}
            },
        },
    },
    {
        "name": "tracker_list_children",
        "description": "List child work items.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "tracker_commit_delivery_input",
        "description": "Recover or commit the exact approved delivery input.",
        "inputSchema": {
            "type": "object",
            "required": ["input", "approvalDigest"],
            "properties": {
                "input": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_local_delivery_input",
        "description": "Recover or commit approved delivery only to a local tracker.",
        "inputSchema": {
            "type": "object",
            "required": ["input", "approvalDigest"],
            "properties": {
                "input": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_ready_input",
        "description": "Recover or commit the exact approved Ready input.",
        "inputSchema": {
            "type": "object",
            "required": ["input", "approvalDigest"],
            "properties": {
                "input": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_start_input",
        "description": "Recover or commit the exact approved branch-bound Start input.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "key", "branch", "readyRevision", "approvalDigest"],
            "properties": {
                "ref": {"type": "string"},
                "key": {"type": "string"},
                "branch": {"type": "string"},
                "readyRevision": {"type": "string"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_resume_story",
        "description": "Determine the next step for a published Story.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {
                "ref": {"type": "string"},
                "head": {"type": ["string", "null"]},
            },
        },
    },
    {
        "name": "tracker_assess_story_progress",
        "description": "Assess current Story verification and review evidence against the checked-out revision.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {
                "ref": {"type": "string"},
                "head": {"type": ["string", "null"]},
            },
        },
    },
    {
        "name": "tracker_preview_delivery",
        "description": "Preview exact reviewed delivery and parent completion evidence.",
        "inputSchema": {
            "type": "object",
            "required": ["input"],
            "properties": {"input": {"type": "object"}},
        },
    },
    {
        "name": "tracker_commit_delivery",
        "description": "Apply an explicitly approved delivery through the guarded tracker capability and verify read-back.",
        "inputSchema": {
            "type": "object",
            "required": ["snapshot", "approvalDigest"],
            "properties": {
                "snapshot": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_verify_delivery_receipt",
        "description": "Read back and verify the selected Story's delivery receipt.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}, "receipt": {"type": "object"}},
        },
    },
    {
        "name": "tracker_verify_story_ready",
        "description": "Read back the exact Ready receipt without granting Start.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "readyRevision"],
            "properties": {
                "ref": {"type": "string"},
                "readyRevision": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_recover_story_start",
        "description": "Read back the exact Start receipt for an existing Story and branch.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "readyRevision", "branch"],
            "properties": {
                "ref": {"type": "string"},
                "readyRevision": {"type": "string"},
                "branch": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_preview_story_start",
        "description": "Preview a separate Start approval for the selected Story, branch and Ready receipt.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "readyRevision"],
            "properties": {
                "ref": {"type": "string"},
                "readyRevision": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_story_start",
        "description": "Apply an explicitly approved Start preview through a guarded tracker capability and verify read-back.",
        "inputSchema": {
            "type": "object",
            "required": ["plan", "approvalDigest"],
            "properties": {
                "plan": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_commit_story_ready",
        "description": "Apply an explicitly approved Ready preview through a guarded tracker capability and verify read-back.",
        "inputSchema": {
            "type": "object",
            "required": ["snapshot", "approvalDigest"],
            "properties": {
                "snapshot": {"type": "object"},
                "approvalDigest": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_assess_story_planning",
        "description": "Read native planning prerequisites and return a verified Ready preview or the exact missing prerequisites. Does not write or approve.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "tracker_preview_story_ready",
        "description": "Preview Story Ready prerequisites without changing tracker state.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "revisions", "files", "coverage"],
            "properties": {
                "ref": {"type": "string"},
                "key": {"type": "string"},
                "revisions": {"type": "object"},
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["path", "action"],
                        "properties": {
                            "path": {"type": "string"},
                            "action": {
                                "type": "string",
                                "enum": ["create", "modify", "delete"],
                            },
                        },
                    },
                },
                "coverage": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["requirement", "task"],
                        "properties": {
                            "requirement": {"type": "string"},
                            "task": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "tracker_assess_story_specifications",
        "description": "Check the exact required specification artifacts for a Story.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "revisions"],
            "properties": {
                "ref": {"type": "string"},
                "revisions": {"type": "object"},
            },
        },
    },
    {
        "name": "tracker_assess_story_coverage",
        "description": "Check requirement-to-task coverage against the selected Story and exact requirements revision.",
        "inputSchema": {
            "type": "object",
            "required": ["ref", "requirementsRevision", "coverage"],
            "properties": {
                "ref": {"type": "string"},
                "requirementsRevision": {"type": "string"},
                "coverage": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["requirement", "task"],
                        "properties": {
                            "requirement": {"type": "string"},
                            "task": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "tracker_transition_work_item",
        "description": "Transition a work item to a logical state.",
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
        "name": "tracker_activate_work_item",
        "description": "Preview or apply status activation up the direct parent chain. Does not grant Start approval.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {
                "ref": {"type": "string"},
                "reconcile": {"type": "boolean"},
                "expectedPlan": {"type": "string"},
            },
        },
    },
    {
        "name": "tracker_publish_artifact",
        "description": "Publish a versioned workflow artifact to a work item.",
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
        "name": "tracker_list_artifacts",
        "description": "List workflow artifacts for a work item.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}, "kind": {"type": "string"}},
        },
    },
    {
        "name": "tracker_link_development_artifact",
        "description": "Link a pull request or branch to a work item.",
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
    {
        "name": "scm_get_pull_request",
        "description": "Retrieve one configured pull request.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "scm_create_pull_request",
        "description": "Create a pull request in the configured repository.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "sourceBranch", "targetBranch"],
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string"},
                "sourceBranch": {"type": "string"},
                "targetBranch": {"type": "string"},
            },
        },
    },
    {
        "name": "scm_list_review_threads",
        "description": "List active review threads.",
        "inputSchema": {
            "type": "object",
            "required": ["ref"],
            "properties": {"ref": {"type": "string"}},
        },
    },
    {
        "name": "scm_reply_to_thread",
        "description": "Reply to a review thread without changing its status.",
        "inputSchema": {
            "type": "object",
            "required": ["pullRequestRef", "threadRef", "content"],
            "properties": {
                "pullRequestRef": {"type": "string"},
                "threadRef": {"type": "string"},
                "content": {"type": "string"},
            },
        },
    },
    {
        "name": "scm_link_work_item",
        "description": "Link a work item to a pull request.",
        "inputSchema": {
            "type": "object",
            "required": ["pullRequestRef", "workItemRef"],
            "properties": {
                "pullRequestRef": {"type": "string"},
                "workItemRef": {"type": "string"},
            },
        },
    },
    {
        "name": "workflow_tracking_status",
        "description": "Report whether tracker workflows are enforced or paused.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "workflow_skip_tracker",
        "description": "Pause tracker-backed workflow enforcement without removing the configured provider.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "workflow_resume_tracker",
        "description": "Resume the configured tracker-backed workflow enforcement.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle_call(
    name: str, args: dict[str, Any], *, project_root: Path | None = None
) -> Any:
    config = load_config(project_root)
    if name == "workflow_tracking_status":
        return _tracking_status(config)
    if name == "workflow_skip_tracker":
        return _tracking_status(set_tracking_mode(config.project_root, "skipped"))
    if name == "workflow_resume_tracker":
        return _tracking_status(set_tracking_mode(config.project_root, "enforced"))
    if name.startswith("tracker_"):
        if not config.tracking_enabled:
            raise IntegrationError(
                "tracking_paused",
                "Tracker operations are paused. Run /resume-tracker to restore the configured tracker.",
            )
        tracker = tracker_adapter(config.tracker)
        match name:
            case (
                "tracker_preview_work_item_publication"
                | "tracker_commit_work_item_publication"
                | "tracker_read_work_item_publication"
            ):
                from .work_item_publication import publication

                approved = args.get("approvalDigest")
                if name != "tracker_preview_work_item_publication" and (
                    not isinstance(approved, str) or not approved
                ):
                    raise IntegrationError(
                        "publication_invalid", "Supply exact publication approval."
                    )
                return publication(
                    tracker,
                    config,
                    args.get("items"),
                    approved
                    if name != "tracker_preview_work_item_publication"
                    else None,
                    read_only=name == "tracker_read_work_item_publication",
                )
            case "tracker_preview_done_action":
                from .done_action import preview

                return preview(tracker, config, args)
            case "tracker_commit_done_action":
                from .done_action import commit

                return commit(
                    tracker, config, args.get("snapshot"), args.get("approvalDigest")
                )
            case "tracker_get_work_item":
                return _serialize(tracker.get_work_item(args["ref"]))
            case "tracker_search_work_items":
                return tracker.search_work_items(args["query"], args.get("cursor"))
            case "tracker_create_work_item":
                values = (
                    args["kind"],
                    args["title"],
                    args.get("description", ""),
                    args.get("parentRef"),
                )
                key = args.get("requestKey")
                if key is not None and (
                    not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key)
                ):
                    raise IntegrationError(
                        "invalid_arguments", "Supply a valid creation request key."
                    )
                if key is not None and tracker.config.get("adapter") != "local_tracker":
                    raise IntegrationError(
                        "unsupported_capability",
                        "This tracker does not support keyed creation.",
                    )
                return _serialize(
                    tracker.create_work_item(*values)
                    if key is None
                    else tracker.create_work_item(*values, request_key=key)
                )
            case "tracker_update_work_item":
                changes = args.get("changes")
                if (
                    not isinstance(args.get("ref"), str)
                    or not args["ref"]
                    or not isinstance(changes, dict)
                    or not changes
                    or not set(changes) <= {"title", "description", "parent"}
                    or not all(isinstance(value, str) for value in changes.values())
                    or ("title" in changes and not changes["title"].strip())
                ):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply a work item and valid neutral field changes.",
                    )
                return _serialize(tracker.update_work_item(args["ref"], changes))
            case "tracker_find_create_request":
                key = args.get("requestKey")
                if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
                    raise IntegrationError(
                        "invalid_arguments", "Supply a valid creation request key."
                    )
                return _serialize(tracker.find_create_request(key))
            case "tracker_list_children":
                return [_serialize(item) for item in tracker.list_children(args["ref"])]
            case (
                "tracker_commit_delivery_input" | "tracker_commit_local_delivery_input"
            ):
                from scripts.integrations.story_delivery import commit_delivery_input

                approved = args.get("approvalDigest")
                if not isinstance(approved, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the exact delivery approval digest.",
                    )
                if name == "tracker_commit_local_delivery_input":
                    from scripts.integrations.story_ready import _scope

                    if _scope(tracker).get("adapter") != "local":
                        raise IntegrationError(
                            "unsupported_capability",
                            "Local delivery requires a local tracker.",
                        )
                return commit_delivery_input(
                    tracker, config, args.get("input"), approved
                )
            case "tracker_commit_ready_input":
                from scripts.integrations.story_ready import commit_ready_input

                raw, approved = args.get("input"), args.get("approvalDigest")
                if not isinstance(raw, dict) or not isinstance(approved, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the exact Ready input and approval digest.",
                    )
                return commit_ready_input(tracker, config, raw, approved)
            case "tracker_commit_start_input":
                from scripts.integrations.story_ready import commit_start_input

                values = tuple(
                    args.get(key)
                    for key in (
                        "ref",
                        "key",
                        "branch",
                        "readyRevision",
                        "approvalDigest",
                    )
                )
                if not all(isinstance(value, str) and value for value in values):
                    raise IntegrationError(
                        "invalid_arguments", "Supply the exact approved Start input."
                    )
                return commit_start_input(tracker, config, *values)
            case "tracker_resume_story":
                from scripts.integrations.story_delivery import resume_story

                ref, head = args.get("ref"), args.get("head")
                if (
                    not isinstance(ref, str)
                    or not ref
                    or (head is not None and not isinstance(head, str))
                ):
                    raise IntegrationError(
                        "invalid_arguments", "Supply the Story and current revision."
                    )
                return resume_story(tracker, config, ref, head)
            case "tracker_assess_story_progress":
                from scripts.integrations.story_delivery import assess_story_progress

                ref, head = args.get("ref"), args.get("head")
                if (
                    not isinstance(ref, str)
                    or not ref
                    or (head is not None and not isinstance(head, str))
                ):
                    raise IntegrationError(
                        "invalid_arguments", "Supply the Story and current revision."
                    )
                return assess_story_progress(tracker, ref, head)
            case "tracker_preview_delivery":
                from scripts.integrations.story_delivery import preview_delivery

                return preview_delivery(tracker, config, args.get("input"))
            case "tracker_commit_delivery":
                from scripts.integrations.story_delivery import commit_delivery

                snapshot, approved = args.get("snapshot"), args.get("approvalDigest")
                if not isinstance(snapshot, dict) or not isinstance(approved, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the exact delivery snapshot and approval digest.",
                    )
                try:
                    return commit_delivery(tracker, config, snapshot, approved)
                except (KeyError, TypeError, ValueError) as error:
                    raise IntegrationError(
                        "invalid_arguments",
                        "The delivery snapshot is incomplete or invalid.",
                    ) from error
            case "tracker_verify_delivery_receipt":
                from scripts.integrations.story_delivery import verify_delivery_receipt

                ref = args.get("ref")
                if not isinstance(ref, str) or not ref:
                    raise IntegrationError(
                        "invalid_arguments", "Supply the exact Story reference."
                    )
                expected = args.get("receipt")
                if expected is not None and not isinstance(expected, dict):
                    raise IntegrationError(
                        "invalid_arguments", "Supply a valid delivery receipt."
                    )
                return verify_delivery_receipt(tracker, config, ref, expected)
            case "tracker_verify_story_ready":
                from scripts.integrations.story_ready import verify_story_ready

                ref, revision = args.get("ref"), args.get("readyRevision")
                if not isinstance(ref, str) or not ref or not isinstance(revision, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the Story and exact Ready revision.",
                    )
                return verify_story_ready(tracker, config, ref, revision)
            case "tracker_recover_story_start":
                from scripts.integrations.story_ready import recover_story_start

                ref, revision, branch = (
                    args.get("ref"),
                    args.get("readyRevision"),
                    args.get("branch"),
                )
                if not all(
                    isinstance(value, str) and value
                    for value in (ref, revision, branch)
                ):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the Story, Ready revision and branch.",
                    )
                return recover_story_start(tracker, config, ref, revision, branch)
            case "tracker_preview_story_start":
                from scripts.integrations.story_ready import preview_story_start

                ref, revision = args.get("ref"), args.get("readyRevision")
                if not isinstance(ref, str) or not ref or not isinstance(revision, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the Story and exact Ready revision.",
                    )
                return preview_story_start(tracker, config, ref, revision)
            case "tracker_commit_story_start":
                from scripts.integrations.story_ready import commit_story_start

                plan, approved = args.get("plan"), args.get("approvalDigest")
                if not isinstance(plan, dict) or not isinstance(approved, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the exact Start plan and approval digest.",
                    )
                try:
                    return commit_story_start(tracker, config, plan, approved)
                except (KeyError, TypeError, ValueError) as error:
                    raise IntegrationError(
                        "invalid_arguments", "The Start plan is incomplete or invalid."
                    ) from error
            case "tracker_commit_story_ready":
                from scripts.integrations.story_ready import commit_story_ready

                snapshot, approved = args.get("snapshot"), args.get("approvalDigest")
                if not isinstance(snapshot, dict) or not isinstance(approved, str):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the exact approved Ready snapshot and digest.",
                    )
                try:
                    return commit_story_ready(tracker, config, snapshot, approved)
                except (KeyError, TypeError, ValueError) as error:
                    raise IntegrationError(
                        "invalid_arguments",
                        "The Ready snapshot is incomplete or invalid.",
                    ) from error
            case "tracker_assess_story_planning":
                from scripts.integrations.story_ready import assess_story_planning

                return assess_story_planning(tracker, config, args["ref"])
            case "tracker_preview_story_ready":
                from scripts.integrations.story_ready import preview_story_ready

                return preview_story_ready(tracker, config, args)
            case "tracker_assess_story_specifications":
                from scripts.integrations.contracts import WorkItemKind
                from scripts.integrations.tracker_bindings import read_tracker_item
                from scripts.policy.story_readiness import required_artifacts_decision

                ref, revisions = args.get("ref"), args.get("revisions")
                if (
                    not isinstance(ref, str)
                    or not ref
                    or not isinstance(revisions, dict)
                    or not all(
                        isinstance(revisions.get(kind), str)
                        for kind in ("requirements", "implementation-plan", "tech-spec")
                    )
                ):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the Story and three specification revisions.",
                    )
                story = read_tracker_item(tracker, ref)
                if story.kind != WorkItemKind.USER_STORY:
                    raise IntegrationError(
                        "invalid_arguments", "Select an existing Story."
                    )
                decision = required_artifacts_decision(
                    tracker.list_artifacts(story.id), revisions
                )
                return {"allowed": decision.allowed, "reason": decision.reason}
            case "tracker_assess_story_coverage":
                from scripts.policy.story_readiness import assess_tracker_coverage

                ref, revision, coverage = (
                    args.get("ref"),
                    args.get("requirementsRevision"),
                    args.get("coverage"),
                )
                if (
                    not isinstance(ref, str)
                    or not ref
                    or not isinstance(revision, str)
                    or not isinstance(coverage, list)
                    or not all(
                        isinstance(edge, dict)
                        and isinstance(edge.get("requirement"), str)
                        and isinstance(edge.get("task"), str)
                        for edge in coverage
                    )
                ):
                    raise IntegrationError(
                        "invalid_arguments",
                        "Supply the Story, requirements revision and coverage links.",
                    )
                decision = assess_tracker_coverage(
                    tracker,
                    ref,
                    revision,
                    tuple((edge["requirement"], edge["task"]) for edge in coverage),
                )
                return {"allowed": decision.allowed, "reason": decision.reason}
            case "tracker_activate_work_item":
                reconcile = args.get("reconcile", False)
                if not isinstance(reconcile, bool):
                    raise IntegrationError(
                        "invalid_arguments", "Reconcile must be a boolean."
                    )
                plan = plan_activation(tracker, args["ref"], reconcile=reconcile)
                if "expectedPlan" not in args:
                    return plan.report("preview")
                if args["expectedPlan"] != plan.plan_id:
                    raise IntegrationError(
                        "activation_plan_changed",
                        "Preview the changed activation plan again.",
                    )
                return apply_activation(tracker, plan, config)
            case "tracker_transition_work_item" if (
                "expectedState" in args or "expectedTask" in args
            ):
                if (
                    tracker.config.get("adapter") != "local_tracker"
                    or args["state"] != "done"
                ):
                    raise IntegrationError(
                        "unsupported_capability",
                        "Exact Task completion requires the native local tracker.",
                    )
                return _serialize(
                    tracker.transition_work_item(
                        args["ref"],
                        args["state"],
                        expected_state=args.get("expectedState"),
                        expected_task=args.get("expectedTask"),
                    )
                )
            case "tracker_transition_work_item" if (
                args["state"] == LogicalState.IN_PROGRESS
            ):
                plan = plan_activation(tracker, args["ref"], reconcile=False)
                result = apply_activation(tracker, plan, config)
                if result["status"] != "activated":
                    raise IncompleteActivation(result)
                return _serialize(tracker.get_activation_item(plan.items[0].id))
            case "tracker_transition_work_item":
                return _serialize(
                    tracker.transition_work_item(args["ref"], args["state"])
                )
            case "tracker_publish_artifact":
                artifact = tracker.publish_artifact(
                    args["ref"],
                    args["kind"],
                    args["title"],
                    args["content"],
                    args["revision"],
                )
                payload = _serialize(artifact)
                outcome = artifact.outcome or "created"
                attempts = artifact.attempts if artifact.attempts is not None else 1
                payload["outcome"] = outcome
                payload["attempts"] = attempts
                _emit_telemetry(
                    {
                        "operation": "tracker_publish_artifact",
                        "adapter": config.tracker.get("adapter"),
                        "attempts": attempts,
                        "outcome": outcome,
                        "error_code": None,
                    }
                )
                return payload
            case "tracker_list_artifacts":
                return [
                    _serialize(item)
                    for item in tracker.list_artifacts(args["ref"], args.get("kind"))
                ]
            case "tracker_link_development_artifact":
                return tracker.link_development_artifact(
                    args["ref"], args["url"], args.get("type", "pull_request")
                )
    if name.startswith("scm_"):
        scm = scm_adapter(config.scm)
        match name:
            case "scm_get_pull_request":
                return _serialize(scm.get_pull_request(args["ref"]))
            case "scm_create_pull_request":
                return _serialize(
                    scm.create_pull_request(
                        args["title"],
                        args.get("description", ""),
                        args["sourceBranch"],
                        args["targetBranch"],
                    )
                )
            case "scm_list_review_threads":
                return [
                    _serialize(item) for item in scm.list_review_threads(args["ref"])
                ]
            case "scm_reply_to_thread":
                return scm.reply_to_thread(
                    args["pullRequestRef"], args["threadRef"], args["content"]
                )
            case "scm_link_work_item":
                return scm.link_work_item(args["pullRequestRef"], args["workItemRef"])
    raise IntegrationError(
        "unsupported_capability", f"Unknown integration operation: {name}"
    )


def process_message(line: str, *, project_root: Path | None = None) -> str:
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
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "workflow-integrations", "version": "1.0.0"},
            }
        elif method == "tools/list":
            response["result"] = {"tools": _tools_for_project(project_root)}
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                result = handle_call(
                    str(params.get("name")),
                    params.get("arguments") or {},
                    project_root=project_root,
                )
                response["result"] = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, default=_json_default),
                        }
                    ]
                }
            except IntegrationError as exc:
                _emit_telemetry(
                    {
                        "operation": str((message.get("params") or {}).get("name")),
                        "adapter": None,
                        "attempts": 1,
                        "outcome": "error",
                        "error_code": exc.code,
                    }
                )
                response["result"] = {
                    "isError": True,
                    "content": [{"type": "text", "text": json.dumps(exc.to_dict())}],
                }
        elif method == "notifications/initialized":
            return ""
        else:
            response["error"] = {
                "code": -32601,
                "message": f"Method not found: {method}",
            }
    except Exception as exc:
        response["error"] = {"code": -32603, "message": str(exc)}
    return json.dumps(response)


def _serialize(value: Any) -> Any:
    if hasattr(value, "__dict__"):
        payload = dict(value.__dict__)
        for key, item in list(payload.items()):
            if hasattr(item, "value"):
                payload[key] = item.value
        return payload
    return value


def _tracking_status(config: Any) -> dict[str, Any]:
    return {
        "mode": config.tracking_mode,
        "enabled": config.tracking_enabled,
        "adapter": config.tracker.get("adapter"),
    }


def _tools_for_project(project_root: Path | None) -> list[dict[str, Any]]:
    try:
        config = load_config(project_root)
    except IntegrationError:
        return TOOLS
    if config.tracking_enabled:
        return TOOLS
    return [tool for tool in TOOLS if not tool["name"].startswith("tracker_")]


def _emit_telemetry(payload: dict[str, Any]) -> None:
    import sys

    sys.stderr.write(json.dumps({"telemetry": payload}) + "\n")
    sys.stderr.flush()


def _json_default(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    raise TypeError(f"not JSON serializable: {type(value).__name__}")
