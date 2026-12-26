import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.integrations import story_delivery as delivery
from scripts.integrations.contracts import IntegrationError, LogicalState, WorkItemKind
from scripts.integrations.local_tracker import (
    LOCAL_TRACKER_BINDINGS,
    LocalTrackerAdapter,
    LocalTrackerStore,
)
from scripts.integrations.story_ready import digest


class DeliveryRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        script = Path(delivery.__file__).with_name("run_local_tracker.py")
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
        self.config = SimpleNamespace(
            project_root=root, tracker=tracker, scm={"adapter": "github"}
        )
        self.adapter = LocalTrackerAdapter(tracker)
        self.store = LocalTrackerStore({"projectRoot": str(root)})
        self.ref = self.store.create_work_item("user_story", "Story", "Criteria").id
        self.store.transition_work_item(self.ref, "in_progress")
        self.child = self.store.create_work_item("task", "Task", "", self.ref).id
        self.store.transition_work_item(self.child, "done")
        self.publish(
            "parent-acceptance-review",
            decision="accepted",
            acceptanceCriteria={
                "decision": "accepted",
                "descriptionRevision": "sha256:"
                + hashlib.sha256(b"Criteria").hexdigest(),
            },
        )
        tested = self.publish("implementation-verification", result="passed")
        review = self.publish(
            "requirements-review", decision="accepted", verification=tested
        )
        self.data = {
            "id": self.ref,
            "reviewedSha": "a" * 40,
            "baseSha": "b" * 40,
            "landedSha": "c" * 40,
            "destination": "refs/heads/main",
            "pullRequest": {"id": "7", "sourceRef": "refs/heads/story/proof"},
            "review": review,
            "verification": tested,
        }

    def publish(self, kind, **fields):
        payload = {"id": self.ref, "revision": "a" * 40, **fields}
        return self.store.publish_artifact(
            self.ref,
            kind,
            kind,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            digest(payload),
        ).revision

    def preview(self):
        return delivery.preview_delivery(self.adapter, self.config, self.data)

    def test_lost_reply_and_readback_after_finish(self):
        original = delivery._write

        def lost(*args):
            original(*args)
            raise IntegrationError("lost", "Response lost")

        with (
            patch.object(
                delivery,
                "_scoped_github_landing",
                return_value={**self.data, "ticketBranch": "story/proof"},
            ),
            patch.object(delivery, "_write", side_effect=lost) as writer,
        ):
            approved = self.preview()["approvalDigest"]
            delivery.commit_delivery_input(
                self.adapter, self.config, self.data, approved
            )
            writer.assert_called_once()
        with patch.object(
            delivery, "_landing", side_effect=AssertionError("active binding cleared")
        ):
            delivery.commit_delivery_input(
                self.adapter, self.config, self.data, approved
            )
            self.assertEqual(
                delivery.verify_delivery_receipt(self.adapter, self.config, self.ref)[
                    "receiptRevision"
                ],
                approved,
            )
            with self.assertRaises(IntegrationError):
                delivery.commit_delivery_input(
                    self.adapter, self.config, self.data, digest("other")
                )
        self.assertEqual(len(self.store.list_artifacts(self.ref)), 4)

    def test_reopened_story_receipt_selection_ignores_filename_order(self):
        with patch.object(delivery, "_scoped_github_landing", return_value=self.data):
            first = self.preview()["approvalDigest"]
            delivery.commit_delivery_input(self.adapter, self.config, self.data, first)
            self.store.transition_work_item(self.ref, "in_progress")
            second = self.preview()["approvalDigest"]
            delivery.commit_delivery_input(self.adapter, self.config, self.data, second)
        with patch.object(
            delivery, "_landing", side_effect=AssertionError("no active binding")
        ):
            verified = delivery.verify_delivery_receipt(
                self.adapter, self.config, self.ref
            )
            self.assertEqual(verified["receiptRevision"], second)
            self.assertEqual(verified["inputDigest"], digest(self.data))
            delivery.commit_delivery_input(self.adapter, self.config, self.data, second)
            with self.assertRaises(IntegrationError):
                delivery.commit_delivery_input(
                    self.adapter, self.config, self.data, first
                )

    def test_request_binds_all_evidence_and_empty_receipt_set(self):
        with patch.object(delivery, "_scoped_github_landing", return_value=self.data):
            preview = self.preview()
        request = delivery.delivery_request(
            preview["snapshot"], preview["approvalDigest"]
        )
        sets = {item["kind"]: item["artifacts"] for item in request["artifactSets"]}
        self.assertEqual(
            sets["requirements-review"], [preview["snapshot"]["evidence"][0]]
        )
        self.assertEqual(
            sets["implementation-verification"], [preview["snapshot"]["evidence"][1]]
        )
        self.assertEqual(sets[request["checkpoint"]["kind"]], [])
        self.assertEqual(request["activeKind"], request["checkpoint"]["kind"])
        self.assertNotIn("activeRevision", request)
        with self.assertRaises(IntegrationError):
            self.publish(request["checkpoint"]["kind"], result="prior")
        # A real guarded receipt supersedes the previously empty receipt set.
        self.store.commit_delivery(request)
        self.store.transition_work_item(self.ref, "in_progress")
        with self.assertRaises(IntegrationError):
            self.store.commit_delivery(request)

    def test_writer_rechecks_approved_snapshot(self):
        with patch.object(delivery, "_scoped_github_landing", return_value=self.data):
            preview = self.preview()
        request = delivery.delivery_request(
            preview["snapshot"], preview["approvalDigest"]
        )
        scope = self.store.checkpoint_scope()
        self.assertNotIn(
            "commit_checkpoint",
            [tool["name"] for tool in self.adapter.client.list_tools()],
        )
        with self.assertRaises(IntegrationError):
            self.adapter.client.call("commit_checkpoint", {"request": request})
        for key in ("expectedScope", "expectedDestination"):
            with self.assertRaises(IntegrationError):
                self.store.commit_delivery({**request, key: "other"})
        self.store.transition_work_item(self.child, "in_progress")
        with self.assertRaises(IntegrationError):
            self.store.commit_delivery(request)
        self.store.transition_work_item(self.child, "done")
        self.publish(
            "implementation-verification",
            result="failed",
            supersedes=self.data["verification"],
        )
        with self.assertRaises(IntegrationError):
            delivery._write(self.config, scope, request)
        self.assertEqual(self.store.get_work_item(self.ref).state.value, "in_progress")
