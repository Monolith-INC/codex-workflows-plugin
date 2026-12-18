import tempfile
import unittest

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerStore


class LocalParity(unittest.TestCase):
    def test_keyed_creation_replay_and_conflict(self):
        with tempfile.TemporaryDirectory() as root:
            store = LocalTrackerStore({"projectRoot": root, "root": "board"})
            first = store.create_work_item(
                "user_story", "Story", "Body", request_key="a" * 64
            )
            replay = store.create_work_item(
                "user_story", "Story", "Body", request_key="a" * 64
            )
            self.assertEqual(first.id, replay.id)
            self.assertEqual(len(store.search_work_items("")["items"]), 1)
            with self.assertRaises(IntegrationError):
                store.create_work_item(
                    "user_story", "Changed", "Body", request_key="a" * 64
                )

    def test_update_preserves_identity_links_and_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            store = LocalTrackerStore(
                {
                    "projectRoot": root,
                    "root": "board",
                    "lanes": {
                        "backlog": "Backlog",
                        "ready": "Ready",
                        "in_progress": "Active",
                        "done": "Done",
                        "canceled": "Canceled",
                    },
                }
            )
            parent = store.create_work_item("user_story", "Parent", "Body")
            child = store.create_work_item("task", "Child", "Body", parent.id)
            store.link_development_artifact(
                child.id, "https://example.invalid/1", "pull_request"
            )
            store.publish_artifact(
                child.id, "requirements", "Title", "Exact content", "r1"
            )
            updated = store.update_work_item(
                child.id, {"title": "Updated", "description": "Revised"}
            )
            self.assertEqual(
                (updated.id, updated.parent_id, updated.title, updated.description),
                (child.id, parent.id, "Updated", "Revised"),
            )
            self.assertEqual(len(updated.provider_data["links"]), 1)
            self.assertEqual(store.list_artifacts(child.id)[0].revision, "r1")
            with self.assertRaises(IntegrationError):
                store.update_work_item(parent.id, {"parent": child.id})

    def test_recovery_and_changed_record_are_safe(self):
        with tempfile.TemporaryDirectory() as root:
            store = LocalTrackerStore({"projectRoot": root, "root": "board"})
            key = "b" * 64
            created = store.create_work_item(
                "feature", "Original", "Text", request_key=key
            )
            fresh = LocalTrackerStore({"projectRoot": root, "root": "board"})
            self.assertEqual(fresh.find_create_request(key).id, created.id)
            fresh.update_work_item(created.id, {"title": "Changed"})
            with self.assertRaises(IntegrationError):
                fresh.create_work_item("feature", "Original", "Text", request_key=key)
            with self.assertRaises(IntegrationError):
                fresh.find_create_request("c" * 64)

    def test_provider_dispatch_keyed_creation(self):
        from scripts.integrations.run_local_tracker import handle_call

        with tempfile.TemporaryDirectory() as root:
            store = LocalTrackerStore({"projectRoot": root})
            args = {
                "kind": "user_story",
                "title": "Story",
                "description": "Text",
                "requestKey": "d" * 64,
            }
            first = handle_call("create_work_item", args, store)
            self.assertEqual(
                handle_call("find_create_request", {"requestKey": "d" * 64}, store).id,
                first.id,
            )
            self.assertEqual(
                handle_call(
                    "update_work_item",
                    {"ref": first.id, "changes": {"description": "New"}},
                    store,
                ).description,
                "New",
            )
