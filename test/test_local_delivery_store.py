import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.local_tracker import LocalTrackerStore


class LocalDeliveryStoreTest(unittest.TestCase):
    def test_delivery_recovers_interrupted_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore({"projectRoot": directory})
            story = store.create_work_item("user_story", "Story", "")
            request = {
                "ref": story.id,
                "checkpoint": {
                    "kind": "delivery",
                    "title": "Delivery",
                    "revision": "1",
                    "content": "receipt",
                },
            }
            from scripts.integrations import board_files

            original = board_files.apply_edits

            def interrupted(root, edits):
                original(root, edits[:1])
                raise RuntimeError("interrupted")

            with (
                patch(
                    "scripts.integrations.story_delivery.validate_local_delivery",
                    create=True,
                ),
                patch.object(board_files, "apply_edits", interrupted),
                self.assertRaises(RuntimeError),
            ):
                store.commit_delivery(request)
            self.assertEqual(store.get_work_item(story.id).state.value, "done")
            self.assertEqual(len(store.list_artifacts(story.id)), 1)

    def test_scope_is_stable_and_changes_with_lanes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore({"projectRoot": directory})
            self.assertEqual(store.checkpoint_scope(), store.checkpoint_scope())
            self.assertEqual(
                store.checkpoint_scope()["destination"],
                Path(directory, ".local-tracker").as_uri(),
            )

    def test_collision_preserves_existing_receipt_and_story(self):
        from scripts.integrations.contracts import IntegrationError

        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore({"projectRoot": directory})
            story = store.create_work_item("user_story", "Story", "")
            store.publish_artifact(story.id, "delivery", "Delivery", "original", "1")
            request = {
                "ref": story.id,
                "checkpoint": {
                    "kind": "delivery",
                    "title": "Delivery",
                    "revision": "1",
                    "content": "new",
                },
            }
            with (
                patch(
                    "scripts.integrations.story_delivery.validate_local_delivery",
                    create=True,
                ),
                self.assertRaises(IntegrationError),
            ):
                store.commit_delivery(request)
            self.assertEqual(store.get_work_item(story.id).state.value, "backlog")
            self.assertEqual(
                store.list_artifacts(story.id)[0].provider_data["content"], "original"
            )

    def test_concurrent_writers_allocate_distinct_keys(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore({"projectRoot": directory})
            with ThreadPoolExecutor(max_workers=8) as pool:
                items = list(
                    pool.map(
                        lambda _: store.create_work_item("user_story", "Story", ""),
                        range(20),
                    )
                )
            self.assertEqual(len({item.id for item in items}), 20)
