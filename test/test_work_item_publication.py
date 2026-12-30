"""Exercise the native gateway with real managed Markdown writes and retries."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS

TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")


@unittest.skipUnless(Path(TOOLKIT).is_file(), "Set native Agile Toolkit executable")
class NativePublicationTests(unittest.TestCase):
    def test_native_preview_commit_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".codex-workflows" / "integrations.json"
            config.parent.mkdir()
            provider = (
                Path(__file__).resolve().parent.parent
                / "scripts/integrations/run_local_tracker.py"
            )
            config.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            "adapter": "local_tracker",
                            "connection": {
                                "command": sys.executable,
                                "args": [
                                    str(provider),
                                    "--project-root",
                                    str(root),
                                    "--storage-format",
                                    "markdown",
                                    "--toolkit-executable",
                                    TOOLKIT,
                                ],
                            },
                            "bindings": LOCAL_TRACKER_BINDINGS,
                            "mappings": {
                                "kinds": {
                                    v: v
                                    for v in (
                                        "epic",
                                        "feature",
                                        "user_story",
                                        "task",
                                        "bug",
                                    )
                                },
                                "states": {
                                    v: v
                                    for v in (
                                        "backlog",
                                        "ready",
                                        "in_progress",
                                        "done",
                                        "canceled",
                                    )
                                },
                            },
                        },
                        "scm": {
                            "adapter": "github",
                            "connection": {"command": "true", "args": []},
                        },
                    }
                )
            )

            def call(name, args):
                return handle_call(name, args, project_root=root)

            content = "Specification for the refined title."
            row = {
                "ref": "draft:story",
                "requestKey": "a" * 64,
                "kind": "user_story",
                "title": "Show active and completed task counts",
                "description": "# Show active and completed task counts\n\nOriginal title: Show both task counts.",
                "artifact": {
                    "kind": "draft-spec",
                    "title": "Spec",
                    "content": content,
                    "revision": "sha256:"
                    + hashlib.sha256(content.encode()).hexdigest(),
                },
            }
            preview = call("tracker_preview_work_item_publication", {"items": [row]})
            self.assertEqual(preview["kind"], "publication-preview")
            self.assertFalse(call("tracker_search_work_items", {"query": ""})["items"])
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_commit_work_item_publication",
                    {
                        "items": [{**row, "title": "Changed"}],
                        "approvalDigest": preview["approvalDigest"],
                    },
                )
            self.assertFalse(call("tracker_search_work_items", {"query": ""})["items"])
            args = {"items": [row], "approvalDigest": preview["approvalDigest"]}
            receipt = call("tracker_commit_work_item_publication", args)
            self.assertEqual(
                receipt, call("tracker_commit_work_item_publication", args)
            )
            ref = receipt["items"][0]["id"]
            self.assertEqual(
                len(call("tracker_search_work_items", {"query": ""})["items"]), 1
            )
            self.assertEqual(
                call("tracker_get_work_item", {"ref": ref})["description"],
                row["description"],
            )
            self.assertEqual(len(call("tracker_list_artifacts", {"ref": ref})), 1)
            child = {
                "ref": "draft:task",
                "requestKey": "b" * 64,
                "kind": "task",
                "title": "Test task counts",
                "description": "Run the tests.",
                "parentId": ref,
            }
            task_batch = call(
                "tracker_preview_work_item_publication", {"items": [child]}
            )
            task_args = {
                "items": [child],
                "approvalDigest": task_batch["approvalDigest"],
            }
            result = call("tracker_commit_work_item_publication", task_args)
            self.assertEqual(
                result, call("tracker_commit_work_item_publication", task_args)
            )
            self.assertEqual(len(call("tracker_list_children", {"ref": ref})), 1)
            breakdown = {
                "ref": "draft:breakdown",
                "requestKey": "c" * 64,
                "kind": "task",
                "title": "Breakdown",
                "parentId": ref,
                "description": (
                    "---\ntype: ticket\nwork_item_type: Task\nprovider: local\n"
                    "task_role: breakdown\n---\n\n# Breakdown\n\nState: Done\n\n"
                    "## Result\n\nStory decomposed.\n\n## Work\n\nApproved Tasks.\n\n"
                    "## Verification\n\nChecked all requirements.\n\n"
                    "## Definition of Done\n\n- [x] Confirmed completed decomposition.\n\n"
                    "## Original Description\n\nRecord the approved breakdown.\n"
                ),
            }
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {
                        "items": [
                            {
                                **breakdown,
                                "description": breakdown["description"].replace(
                                    "[x]", "[ ]"
                                ),
                            }
                        ]
                    },
                )
            self.assertEqual(len(call("tracker_list_children", {"ref": ref})), 1)
            done_preview = call(
                "tracker_preview_work_item_publication", {"items": [breakdown]}
            )
            done_args = {
                "items": [breakdown],
                "approvalDigest": done_preview["approvalDigest"],
            }
            finished = call("tracker_commit_work_item_publication", done_args)
            self.assertEqual(
                finished, call("tracker_commit_work_item_publication", done_args)
            )
            done_id = finished["items"][0]["id"]
            self.assertEqual(
                call("tracker_get_work_item", {"ref": done_id})["state"], "done"
            )
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {"items": [{**row, "requestKey": "d" * 64}]},
                )
