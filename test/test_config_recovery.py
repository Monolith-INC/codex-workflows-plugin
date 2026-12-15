import json
import tempfile
from pathlib import Path
from unittest import TestCase

from scripts.integrations.config import load_config
from scripts.integrations.contracts import IntegrationError


class ConfigurationRecoveryTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / ".codex-workflows" / "integrations.json"
        self.path.parent.mkdir()
        self.valid = {
            "schemaVersion": 1,
            "branchTemplate": "{category}/{key}-{slug}",
            "tracker": {"adapter": "local_tracker", "ticketFlow": {"enabled": True}},
            "scm": {"adapter": "github"},
        }
        self.path.write_text(json.dumps(self.valid))

    def test_restores_invalid_configuration_and_preserves_the_invalid_copy(self):
        load_config(self.root)
        self.path.write_text("{invalid")
        self.assertTrue(load_config(self.root).configured)
        self.assertEqual(json.loads(self.path.read_text()), self.valid)
        copies = list(self.path.parent.glob("integrations.json.invalid-*"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_text(), "{invalid")

    def test_repairs_semantically_invalid_policy(self):
        load_config(self.root)
        invalid = {
            **self.valid,
            "tracker": {
                **self.valid["tracker"],
                "ticketFlow": {"enabled": True, "planPaths": ["../outside"]},
            },
        }
        self.path.write_text(json.dumps(invalid))
        load_config(self.root)
        self.assertEqual(json.loads(self.path.read_text()), self.valid)

    def test_invalid_source_branch_recovers_the_last_valid_configuration(self):
        load_config(self.root)
        invalid = {
            **self.valid,
            "tracker": {
                **self.valid["tracker"],
                "ticketFlow": {"enabled": True, "baseBranch": "../invalid"},
            },
        }
        self.path.write_text(json.dumps(invalid))
        load_config(self.root)
        self.assertEqual(json.loads(self.path.read_text()), self.valid)

    def test_restores_missing_configuration(self):
        load_config(self.root)
        self.path.unlink()
        self.assertTrue(load_config(self.root).configured)
        self.assertEqual(json.loads(self.path.read_text()), self.valid)

    def test_upgrade_preserves_recovery_and_invalid_copies(self):
        from scripts.installer.bootstrap import install_from_source

        load_config(self.root)
        self.path.write_text("{invalid")
        load_config(self.root)
        source = self.root / "source"
        (source / "scripts").mkdir(parents=True)
        before = {
            path.name: path.read_bytes()
            for path in self.path.parent.glob("integrations.json*")
        }
        install_from_source(source, self.path.parent)
        after = {
            path.name: path.read_bytes()
            for path in self.path.parent.glob("integrations.json*")
        }
        self.assertEqual(after, before)

    def test_unrecoverable_configuration_retains_data_and_gives_action(self):
        self.path.write_text("{invalid")
        with self.assertRaises(IntegrationError) as raised:
            load_config(self.root)
        self.assertIn("rerun bootstrap", str(raised.exception))
        self.assertEqual(self.path.read_text(), "{invalid")
