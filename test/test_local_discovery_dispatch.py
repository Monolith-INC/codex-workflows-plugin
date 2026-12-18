import json
import tempfile
import unittest
from pathlib import Path

from scripts.installer.bootstrap import configure_integrations
from scripts.integrations.local_tracker import LocalTrackerAdapter


class LocalDiscoveryDispatch(unittest.TestCase):
    def test_discovery_retains_and_dispatches_local_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = Path(__file__).resolve().parents[1]
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template=None,
                discover=True,
                runtime_dir=runtime,
            )
            tracker = json.loads(path.read_text())["tracker"]
            self.assertTrue(
                {
                    "create_work_item",
                    "find_create_request",
                    "update_work_item",
                    "checkpoint_scope",
                }
                <= set(tracker["bindings"])
            )
            adapter = LocalTrackerAdapter(tracker)
            item = adapter.create_work_item(
                "user_story", "Story", "Body", request_key="e" * 64
            )
            self.assertEqual(adapter.find_create_request("e" * 64).id, item.id)
            self.assertEqual(
                adapter.update_work_item(
                    item.id, {"description": "Updated"}
                ).description,
                "Updated",
            )
