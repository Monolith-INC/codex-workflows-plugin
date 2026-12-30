import hashlib
import json
import unittest
from pathlib import Path

from scripts.orchestrator.engine import OrchestratorEngine
from scripts.orchestrator.mcp_server import process_message

PLAN = """# Implementation Plan: Task counts

## Scope

Show active and completed counts from the complete task list.

## Milestones

Deliver the counts, then verify the existing list interactions.

## File Inventory

- modify: lib/task_list.dart
- create: test/task_list_test.dart

## Validation

Run the widget tests for the full list.

## Rollback

Revert the display change if the verification fails.
"""


def invoke(draft=None, *, ref="STORY-0001"):
    engine = OrchestratorEngine(
        Path(__file__).resolve().parents[1] / "skills", quiet=True
    )
    result = json.loads(
        process_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "write-spec",
                        "arguments": {
                            "ticket_id": ref,
                            "spec_kind": "implementation-plan",
                            **({"draft_content": draft} if draft is not None else {}),
                        },
                    },
                }
            ),
            engine,
        )
    )["result"]
    return json.loads(result["content"][0]["text"])


class WriteSpecHandoffTests(unittest.TestCase):
    def test_accepted_review_returns_exact_publication_and_readback(self):
        response = invoke(PLAN)
        self.assertEqual(response["status"], "completed")
        output = response["output"]
        self.assertEqual(output["mode"], "publication_required")
        self.assertEqual(output["publication_status"], "pending")
        self.assertEqual(output["missing_kinds"], ["implementation-plan"])
        revision = "sha256:" + hashlib.sha256(PLAN.encode()).hexdigest()
        self.assertEqual(
            output["next_action"],
            {
                "tool": "tracker_publish_artifact",
                "arguments": {
                    "ref": "STORY-0001",
                    "kind": "implementation-plan",
                    "title": "Implementation Plan: Task counts",
                    "content": PLAN,
                    "revision": revision,
                },
                "verify": {
                    "tool": "tracker_list_artifacts",
                    "arguments": {"ref": "STORY-0001", "kind": "implementation-plan"},
                    "revision": revision,
                },
            },
        )
        self.assertEqual(invoke(PLAN)["output"]["next_action"], output["next_action"])

    def test_template_and_rejected_drafts_cannot_publish(self):
        for draft in (None, "", "   \n"):
            with self.subTest(draft=draft):
                output = invoke(draft)["output"]
                self.assertEqual(output["mode"], "instructions")
                self.assertNotIn("next_action", output)
        for heading in ("Milestones", "File Inventory"):
            with self.subTest(heading=heading):
                rejected = invoke(PLAN.replace("## " + heading, "## Other"))
                self.assertEqual(rejected["status"], "failed")
                self.assertNotIn("next_action", rejected.get("output", {}))

    def test_inventory_must_be_nonempty_unique_and_project_relative(self):
        for invalid in (
            "No files identified.",
            "- modify: ../outside",
            "- modify: lib/task_list.dart\n- delete: lib/task_list.dart",
        ):
            with self.subTest(inventory=invalid):
                bad = PLAN.replace(
                    "- modify: lib/task_list.dart\n- create: test/task_list_test.dart",
                    invalid,
                )
                self.assertEqual(invoke(bad)["status"], "failed")
