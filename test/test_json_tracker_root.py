import json
import tempfile
import unittest
from pathlib import Path

from scripts.installer.bootstrap import configure_integrations


class JsonRoot(unittest.TestCase):
    def test_explicit_root_and_upgrade_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = {
                "tracker": "local_tracker",
                "scm": "github",
                "branch_template": None,
                "discover": False,
            }
            path = configure_integrations(root, local_tracker_root="board", **kwargs)
            first = json.loads(path.read_text())["tracker"]
            self.assertEqual(first["root"], "board")
            args = first["connection"]["args"]
            self.assertEqual(args[args.index("--root") + 1], "board")
            again = configure_integrations(root, **kwargs)
            self.assertEqual(json.loads(again.read_text())["tracker"]["root"], "board")
            explicit = configure_integrations(root, reset_local_format=True, **kwargs)
            self.assertEqual(
                json.loads(explicit.read_text())["tracker"]["root"], "board"
            )

    def test_unsafe_roots_and_changed_root_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = {
                "tracker": "local_tracker",
                "scm": "github",
                "branch_template": None,
                "discover": False,
            }
            for bad in (".", ".git/board", "../outside", "a*"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    configure_integrations(root, local_tracker_root=bad, **kwargs)
            configure_integrations(root, local_tracker_root="board", **kwargs)
            with self.assertRaises(ValueError):
                configure_integrations(root, local_tracker_root="different", **kwargs)

    def test_mismatched_connection_options_are_preserved(self):
        from scripts.installer.bootstrap import (
            _local_tracker_connection,
            _with_local_tracker_transport,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            connection = _local_tracker_connection(root, None, "board")
            connection["args"].extend(["--artifacts-lane", "OldArtifacts"])
            payload = {
                "tracker": {
                    "adapter": "local_tracker",
                    "root": "board",
                    "artifactsLane": "NewArtifacts",
                    "connection": connection,
                }
            }
            result = _with_local_tracker_transport(payload, project_dest=root)
            self.assertEqual(result["tracker"]["connection"], connection)
