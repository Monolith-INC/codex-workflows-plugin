import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerStore
from scripts.integrations.tracker_bindings import read_tracker_item


class LocalNumericIdentityTests(unittest.TestCase):
    def test_unique_numeric_reference_resolves_to_canonical_item_and_conflict_refuses(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LocalTrackerStore(
                {"projectRoot": str(root), "root": ".local-tracker"}
            )
            store.create_work_item("user_story", "First", "")
            story = store.create_work_item("user_story", "Second", "")
            self.assertEqual(story.id, "STORY-0002")
            self.assertEqual(store.get_work_item("0002").id, story.id)
            self.assertEqual(store.get_work_item("2").id, story.id)
            adapter = SimpleNamespace(
                config={"adapter": "local_tracker"}, get_work_item=store.get_work_item
            )
            self.assertEqual(read_tracker_item(adapter, "0002").id, story.id)
            external = SimpleNamespace(
                config={"adapter": "linear"}, get_work_item=store.get_work_item
            )
            with self.assertRaisesRegex(IntegrationError, "different work item"):
                read_tracker_item(external, "0002")
            store.create_work_item("task", "First task", "")
            store.create_work_item("task", "Second task", "")
            with self.assertRaisesRegex(IntegrationError, "occurs more than once"):
                store.get_work_item("0002")
            self.assertEqual(store.get_work_item(story.id).id, story.id)

    def test_ticket_uses_verified_canonical_local_identity(self):
        path = (
            Path(__file__).resolve().parents[1] / "scripts/ticket-flow/ticket-flow.py"
        )
        spec = importlib.util.spec_from_file_location("local_ticket_flow", path)
        module = importlib.util.module_from_spec(spec)
        import sys

        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        records = [
            {
                "primary": {"tracker": "local_tracker", "item": "STORY-0002"},
                "primary_key": "0002",
            }
        ]
        with (
            patch.object(module, "configured_branch_key", return_value="0002"),
            patch.object(module, "branch_associations", return_value=records),
        ):
            ticket = module.ticket_for(Path("/fixture"), "user-story/0002-check")
            self.assertEqual(ticket.key, "STORY-0002")
            self.assertEqual(ticket.primary_key, "0002")


if __name__ == "__main__":
    unittest.main()
