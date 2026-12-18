import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.integrations import done_action
from scripts.integrations.contracts import IntegrationError, LogicalState, WorkItemKind
from scripts.integrations.local_tracker import (
    LOCAL_TRACKER_BINDINGS,
    LocalTrackerAdapter,
    LocalTrackerStore,
)


class DoneActionGateway(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        script = Path(done_action.__file__).with_name("run_local_tracker.py")
        tracker = {
            "adapter": "local_tracker",
            "bindings": dict(LOCAL_TRACKER_BINDINGS),
            "mappings": {
                "kinds": {k.value: k.value for k in WorkItemKind},
                "states": {k.value: k.value for k in LogicalState},
            },
            "connection": {
                "command": sys.executable,
                "args": ["-B", str(script), "--project-root", str(root)],
            },
        }
        self.config = SimpleNamespace(project_root=root, tracker=tracker)
        self.adapter = LocalTrackerAdapter(tracker)
        self.store = LocalTrackerStore({"projectRoot": str(root)})
        self.ref = self.store.create_work_item("user_story", "Story", "Criteria").id
        self.store.publish_artifact(self.ref, "evidence", "Proof", "prior", "r1")
        self.store.transition_work_item(self.ref, "done")

    def test_correction_replays_lost_reply_and_preserves_evidence(self):
        data = {
            "action": "correct",
            "originalId": self.ref,
            "operationId": "correction-1",
            "reason": "Done was recorded prematurely",
        }
        proposal = done_action.preview(self.adapter, self.config, data)
        original = done_action._write

        def lost(*args):
            original(*args)
            raise IntegrationError("lost", "response lost")

        with patch.object(done_action, "_write", side_effect=lost):
            result = done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )
        self.assertEqual(result["itemId"], self.ref)
        self.assertEqual(
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            ),
            result,
        )
        self.assertEqual(
            self.store.get_work_item(self.ref).state, LogicalState.IN_PROGRESS
        )
        self.assertEqual(
            self.store.list_artifacts(self.ref)[0].provider_data["content"], "prior"
        )

    def test_recurrence_replays_without_duplicate(self):
        data = {
            "action": "recur",
            "originalId": self.ref,
            "operationId": "recurrence-1",
            "reason": "The problem returned",
            "title": "Returned problem",
            "description": "New work",
        }
        proposal = done_action.preview(self.adapter, self.config, data)
        original_write = done_action._write

        def lost(*args):
            original_write(*args)
            raise IntegrationError("lost", "response lost")

        with patch.object(done_action, "_write", side_effect=lost):
            result = done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )
        self.assertEqual(
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            ),
            result,
        )
        real_read = done_action.read_tracker_item

        def altered(adapter, ref):
            item = real_read(adapter, ref)
            return replace(item, title="tampered") if ref == result["itemId"] else item

        with (
            patch.object(done_action, "read_tracker_item", side_effect=altered),
            self.assertRaises(IntegrationError),
        ):
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )

        def unlinked(adapter, ref):
            item = real_read(adapter, ref)
            if ref != result["itemId"]:
                return item
            raw = dict(item.provider_data)
            raw["provider_data"] = {**raw["provider_data"], "links": []}
            return replace(item, provider_data=raw)

        with (
            patch.object(done_action, "read_tracker_item", side_effect=unlinked),
            self.assertRaises(IntegrationError),
        ):
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )
        self.assertNotEqual(result["itemId"], self.ref)
        self.assertEqual(self.store.get_work_item(self.ref).state, LogicalState.DONE)
        self.assertEqual(
            self.store.get_work_item(result["itemId"]).state, LogicalState.BACKLOG
        )
        self.assertEqual(
            len(self.store.search_work_items("Returned problem")["items"]), 1
        )
        with self.assertRaises(IntegrationError):
            done_action.commit(
                self.adapter, self.config, proposal["snapshot"], "sha256:" + "0" * 64
            )

    def test_snapshot_change_blocks_write(self):
        data = {
            "action": "correct",
            "originalId": self.ref,
            "operationId": "correction-2",
            "reason": "Incorrect completion",
        }
        proposal = done_action.preview(self.adapter, self.config, data)
        self.store.publish_artifact(self.ref, "evidence", "Later", "changed", "r2")
        with self.assertRaises(IntegrationError):
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )
        self.assertEqual(self.store.get_work_item(self.ref).state, LogicalState.DONE)

    def test_recompleted_item_rejects_old_approval(self):
        data = {
            "action": "correct",
            "originalId": self.ref,
            "operationId": "old-cycle",
            "reason": "Incorrect completion",
        }
        proposal = done_action.preview(self.adapter, self.config, data)
        self.store.transition_work_item(self.ref, "in_progress")
        self.store.transition_work_item(self.ref, "done")
        with self.assertRaises(IntegrationError):
            done_action.commit(
                self.adapter,
                self.config,
                proposal["snapshot"],
                proposal["approvalDigest"],
            )
        self.assertEqual(self.store.get_work_item(self.ref).state, LogicalState.DONE)

    def test_gateway_discovers_actions_and_local_write_needs_grant(self):
        from scripts.integrations.gateway import TOOLS

        names = {tool["name"] for tool in TOOLS}
        self.assertTrue(
            {"tracker_preview_done_action", "tracker_commit_done_action"} <= names
        )
        self.assertNotIn(
            "commit_done_action",
            {tool["name"] for tool in self.adapter.client.list_tools()},
        )
        with self.assertRaises(IntegrationError):
            self.adapter.client.call("commit_done_action", {"request": {}})

    def test_preview_refuses_missing_guarded_provider_capability(self):
        data = {
            "action": "correct",
            "originalId": self.ref,
            "operationId": "unsupported",
            "reason": "Incorrect completion",
        }
        with (
            patch.object(self.adapter.client, "list_tools", return_value=[]),
            self.assertRaises(IntegrationError),
        ):
            done_action.preview(self.adapter, self.config, data)
