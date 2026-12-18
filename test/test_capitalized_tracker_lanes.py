import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.local_tracker import LocalTrackerStore


class CapitalizedTrackerLanesTests(unittest.TestCase):
    def test_setup_propagates_json_lane_options_without_overwriting_custom_transport(
        self,
    ):
        from scripts.installer.bootstrap import (
            _local_tracker_connection,
            _with_local_tracker_transport,
        )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = root / ".codex-workflows"
            script = runtime / "scripts/integrations/run_local_tracker.py"
            script.parent.mkdir(parents=True)
            script.touch()
            lanes = {
                "backlog": "Backlog",
                "ready": "Ready",
                "in_progress": "Active",
                "done": "Done",
                "canceled": "Canceled",
            }
            old = _local_tracker_connection(root, runtime, "Tickets")
            tracker = {
                "adapter": "local_tracker",
                "root": "Tickets",
                "lanes": lanes,
                "artifactsLane": "Artifacts",
                "connection": old,
            }
            updated = _with_local_tracker_transport(
                {"tracker": tracker}, project_dest=root, runtime_dir=runtime
            )["tracker"]["connection"]
            self.assertEqual(
                json.loads(updated["args"][updated["args"].index("--lanes") + 1]), lanes
            )
            self.assertEqual(
                updated["args"][updated["args"].index("--artifacts-lane") + 1],
                "Artifacts",
            )
            self.assertEqual(
                _with_local_tracker_transport(
                    {"tracker": {**tracker, "connection": updated}},
                    project_dest=root,
                    runtime_dir=runtime,
                )["tracker"]["connection"],
                updated,
            )
            custom = {"command": "custom-provider", "args": ["--keep"]}
            self.assertEqual(
                _with_local_tracker_transport(
                    {"tracker": {**tracker, "connection": custom}},
                    project_dest=root,
                    runtime_dir=runtime,
                )["tracker"]["connection"],
                custom,
            )

    def test_setup_rejects_invalid_lanes_before_creating_the_board(self):
        from scripts.installer.bootstrap import _initialize_local_tracker

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(IntegrationError):
                _initialize_local_tracker(
                    root, {"root": "Tickets", "artifactsLane": "../outside"}
                )
            self.assertFalse((root / "Tickets").exists())

    def test_setup_keeps_existing_configuration_when_new_layout_is_invalid(self):
        from scripts.installer.bootstrap import configure_integrations

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template="{category}/{key}-{slug}",
                discover=False,
            )
            before = path.read_bytes()
            proposed = json.loads(before)
            proposed["tracker"]["artifactsLane"] = "../outside"
            source = root / "proposed.json"
            source.write_text(json.dumps(proposed))
            with self.assertRaises(IntegrationError):
                configure_integrations(
                    root,
                    tracker="local_tracker",
                    scm="github",
                    branch_template=None,
                    config_source=source,
                    discover=False,
                )
            self.assertEqual(path.read_bytes(), before)

    def test_transport_creates_only_capitalized_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            lanes = {
                "backlog": "Backlog",
                "ready": "Ready",
                "in_progress": "Active",
                "done": "Done",
                "canceled": "Canceled",
            }
            executable = (
                Path(__file__).resolve().parents[1]
                / "scripts/integrations/run_local_tracker.py"
            )
            command = [
                sys.executable,
                str(executable),
                "--project-root",
                temp,
                "--root",
                "Tickets",
                "--lanes",
                json.dumps(lanes),
                "--artifacts-lane",
                "Artifacts",
            ]
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_work_item",
                    "arguments": {"kind": "user_story", "title": "Story"},
                },
            }
            result = subprocess.run(
                command,
                input=json.dumps(request) + "\n",
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertNotIn("isError", json.loads(result.stdout)["result"])
            self.assertEqual(
                {p.name for p in (Path(temp) / "Tickets").iterdir() if p.is_dir()},
                set(lanes.values()) | {"Artifacts"},
            )

    def test_json_records_and_artifacts_use_configured_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            lanes = {
                "backlog": "Backlog",
                "ready": "Ready",
                "in_progress": "Active",
                "done": "Done",
                "canceled": "Canceled",
            }
            store = LocalTrackerStore(
                {
                    "projectRoot": str(root),
                    "root": "Tickets",
                    "lanes": lanes,
                    "artifactsLane": "Artifacts",
                }
            )
            item = store.create_work_item("user_story", "Story", "description")
            self.assertTrue(
                (root / "Tickets" / "Backlog" / f"{item.id}.json").is_file()
            )
            store.transition_work_item(item.id, "in_progress")
            self.assertEqual(store.get_work_item(item.id).state.value, "in_progress")
            self.assertTrue((root / "Tickets" / "Active" / f"{item.id}.json").is_file())
            self.assertEqual(
                {p.name for p in (root / "Tickets").iterdir() if p.is_dir()},
                set(lanes.values()) | {"Artifacts"},
            )

    def test_rejects_lane_collisions_and_unsafe_artifact_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            for name in ("../outside", "Backlog"):
                with self.subTest(name=name), self.assertRaises(IntegrationError):
                    LocalTrackerStore({"projectRoot": temp, "artifactsLane": name})


if __name__ == "__main__":
    unittest.main()
