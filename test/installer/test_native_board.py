import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts.installer.bootstrap import install_from_source
from scripts.installer.native_board import select

ROOT = Path(__file__).resolve().parents[2]
TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")


@unittest.skipUnless(Path(TOOLKIT).is_file(), "Use released Toolkit")
class NativeBoardSetupTest(unittest.TestCase):
    def test_new_owner_board_and_version_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "AI_Codex").mkdir()
            runtime = project / ".upf-tools/native-codex-workflows/old"
            install_from_source(ROOT, runtime)
            proposed = select(project, runtime, TOOLKIT, apply=False)
            self.assertEqual(proposed["state"], "absent")
            self.assertFalse((project / ".codex-workflows/integrations.json").exists())
            applied = select(project, runtime, TOOLKIT, apply=True)
            self.assertEqual(applied["state"], "verified")
            self.assertEqual(applied["root"], "AI_Codex/Tickets")
            config = project / ".codex-workflows/integrations.json"
            before = json.loads(config.read_text())
            self.assertEqual(before["tracker"]["storageFormat"], "markdown")
            self.assertNotIn("checkpointConnection", before["tracker"])
            self.assertFalse((project / ".unified-plugin-framework").exists())
            next_runtime = project / ".upf-tools/native-codex-workflows/new"
            install_from_source(ROOT, next_runtime)
            self.assertEqual(
                select(project, next_runtime, TOOLKIT, apply=False)["state"],
                "upgradeable",
            )
            self.assertEqual(json.loads(config.read_text()), before)
            self.assertEqual(
                select(project, next_runtime, TOOLKIT, apply=True)["state"], "verified"
            )
            after = json.loads(config.read_text())
            self.assertEqual(
                {k: v for k, v in before["tracker"].items() if k != "connection"},
                {k: v for k, v in after["tracker"].items() if k != "connection"},
            )
