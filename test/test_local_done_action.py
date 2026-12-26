import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts.integrations import board_files
from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerStore


class LocalDoneActionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = LocalTrackerStore({"projectRoot": self.temp.name})
        self.item = self.store.create_work_item("user_story", "Original", "body")
        self.store.transition_work_item(self.item.id, "done")
        self.store.publish_artifact(
            self.item.id, "verification", "Evidence", "preserved", "1"
        )

    def request(self, action="correct", operation="one"):
        from scripts.integrations.done_action import snapshot_digest

        scope = self.store.checkpoint_scope()
        return {
            "originalId": self.item.id,
            "operationId": operation,
            "action": action,
            "reason": "Completed by mistake",
            "expectedScope": scope["scope"],
            "expectedDestination": scope["destination"],
            "snapshotDigest": snapshot_digest(
                self.store.get_work_item(self.item.id),
                tuple(self.store.list_artifacts(self.item.id)),
            ),
            **(
                {"title": "Recurred", "description": "Again"}
                if action == "recur"
                else {}
            ),
        }

    def test_correct_is_recoverable_and_rejects_changed_retry(self):
        request = self.request()
        original_apply = board_files.apply_edits

        def interrupted(root, edits):
            original_apply(root, edits[:1])
            raise RuntimeError("lost")

        with (
            patch.object(board_files, "apply_edits", interrupted),
            self.assertRaises(RuntimeError),
        ):
            self.store.commit_done_action(request)
        result = self.store.commit_done_action(request)
        self.assertEqual(result["itemId"], self.item.id)
        corrected = self.store.get_work_item(self.item.id)
        self.assertEqual(corrected.state.value, "in_progress")
        self.assertEqual(
            corrected.provider_data["doneCorrections"][-1]["reason"],
            "Completed by mistake",
        )
        self.assertEqual(
            self.store.list_artifacts(self.item.id)[0].provider_data["content"],
            "preserved",
        )
        self.assertEqual(
            self.store.read_done_action(self.item.id, "one")["request"], request
        )
        with self.assertRaises(IntegrationError):
            self.store.commit_done_action({**request, "reason": "different"})

    def test_concurrent_recurrence_creates_one_linked_item(self):
        request = self.request("recur")
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(lambda _: self.store.commit_done_action(request), range(6))
            )
        self.assertEqual(len({x["itemId"] for x in results}), 1)
        new = self.store.get_work_item(results[0]["itemId"])
        self.assertEqual(new.state.value, "backlog")
        self.assertEqual(new.parent_id, self.item.parent_id)
        self.assertIn(self.item.id, str(new.provider_data["links"]))
        self.assertEqual(self.store.get_work_item(self.item.id).state.value, "done")

    def test_stale_snapshot_and_missing_reason_are_refused(self):
        request = self.request()
        self.store.publish_artifact(self.item.id, "verification", "New", "new", "2")
        with self.assertRaises(IntegrationError):
            self.store.commit_done_action(request)
        with self.assertRaises(IntegrationError):
            self.store.commit_done_action({**self.request(), "reason": " "})

    def test_each_interrupted_recurrence_stage_recovers(self):
        for stage in (0, 1, 2):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                store = LocalTrackerStore({"projectRoot": directory})
                item = store.create_work_item("task", "Done", "")
                store.transition_work_item(item.id, "done")
                from scripts.integrations.done_action import snapshot_digest

                scope = store.checkpoint_scope()
                request = {
                    "originalId": item.id,
                    "operationId": "retry",
                    "action": "recur",
                    "reason": "Returned",
                    "title": "Again",
                    "description": "Repeated",
                    "snapshotDigest": snapshot_digest(store.get_work_item(item.id), ()),
                    "expectedScope": scope["scope"],
                    "expectedDestination": scope["destination"],
                }
                apply = board_files.apply_edits

                def interrupt(root, edits, apply=apply, stage=stage):
                    apply(root, edits[:stage])
                    raise RuntimeError("lost")

                with (
                    patch.object(board_files, "apply_edits", interrupt),
                    self.assertRaises(RuntimeError),
                ):
                    store.commit_done_action(request)
                result = store.commit_done_action(request)
                self.assertEqual(
                    store.get_work_item(result["itemId"]).state.value, "backlog"
                )
                self.assertEqual(len(store.search_work_items("Again")["items"]), 1)

    def test_wrong_scope_and_changed_state_are_refused(self):
        request = self.request()
        with self.assertRaises(IntegrationError):
            self.store.commit_done_action({**request, "expectedScope": "different"})
        self.store.transition_work_item(self.item.id, "in_progress")
        with self.assertRaises(IntegrationError):
            self.store.commit_done_action(request)

    def test_each_interrupted_correction_stage_recovers(self):
        from scripts.integrations.done_action import snapshot_digest

        for stage in (0, 1, 2, 3):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                store = LocalTrackerStore({"projectRoot": directory})
                item = store.create_work_item("task", "Done", "")
                store.transition_work_item(item.id, "done")
                scope = store.checkpoint_scope()
                request = {
                    "originalId": item.id,
                    "operationId": "retry",
                    "action": "correct",
                    "reason": "Mistaken",
                    "snapshotDigest": snapshot_digest(store.get_work_item(item.id), ()),
                    "expectedScope": scope["scope"],
                    "expectedDestination": scope["destination"],
                }
                apply = board_files.apply_edits

                def interrupt(root, edits, apply=apply, stage=stage):
                    apply(root, edits[:stage])
                    raise RuntimeError("lost")

                with (
                    patch.object(board_files, "apply_edits", interrupt),
                    self.assertRaises(RuntimeError),
                ):
                    store.commit_done_action(request)
                result = store.commit_done_action(request)
                self.assertEqual(result["itemId"], item.id)
                self.assertEqual(
                    store.get_work_item(item.id).state.value, "in_progress"
                )

    def test_direct_edit_during_validation_is_not_lost(self):
        import json

        from scripts.integrations import done_action

        request = self.request()
        path = self.store.root / self.store.lanes["done"] / f"{self.item.id}.json"
        original_digest = done_action.snapshot_digest

        def concurrent_edit(story, artifacts):
            digest = original_digest(story, artifacts)
            record = json.loads(path.read_text())
            path.write_text(json.dumps({**record, "description": "concurrent edit"}))
            return digest

        with (
            patch.object(done_action, "snapshot_digest", concurrent_edit),
            self.assertRaises(IntegrationError),
        ):
            self.store.commit_done_action(request)
        self.assertEqual(json.loads(path.read_text())["description"], "concurrent edit")
        self.assertIsNone(self.store.read_done_action(self.item.id, "one"))


@unittest.skipUnless(
    Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")).is_file(),
    "Set the released Toolkit launcher",
)
class MarkdownDoneActionTest(unittest.TestCase):
    def test_markdown_correction_and_recurrence_preserve_evidence(self):
        from scripts.integrations.done_action import snapshot_digest

        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": os.environ["AGILE_BACKLOG_TOOLKIT_EXECUTABLE"],
                }
            )
            original = store.create_work_item("user_story", "Original", "body")
            path, _ = store._find_record(original.id)
            path.write_text(
                path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Local test evidence",
                )
            )
            store.transition_work_item(original.id, "done")
            store.publish_artifact(
                original.id, "verification", "Evidence", "preserved", "1"
            )
            scope = store.checkpoint_scope()

            def request(action):
                return {
                    "originalId": original.id,
                    "operationId": action,
                    "action": action,
                    "reason": "Test operation",
                    "expectedScope": scope["scope"],
                    "expectedDestination": scope["destination"],
                    "snapshotDigest": snapshot_digest(
                        store.get_work_item(original.id),
                        tuple(store.list_artifacts(original.id)),
                    ),
                    **(
                        {"title": "Recurred", "description": "Again"}
                        if action == "recur"
                        else {}
                    ),
                }

            recur = request("recur")
            result = store.commit_done_action(recur)
            self.assertEqual(store.commit_done_action(recur), result)
            self.assertEqual(result["itemId"], "STORY-0002")
            self.assertEqual(
                store.get_work_item(result["itemId"]).state.value, "backlog"
            )
            correction = request("correct")
            result = store.commit_done_action(correction)
            self.assertEqual(store.commit_done_action(correction), result)
            self.assertEqual(
                store.get_work_item(original.id).state.value, "in_progress"
            )
            self.assertEqual(
                store.list_artifacts(original.id)[0].provider_data["content"],
                "preserved",
            )
