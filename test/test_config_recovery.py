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

    def test_invalid_naming_mode_recovers_the_last_valid_configuration(self):
        load_config(self.root)
        invalid = {
            **self.valid,
            "tracker": {
                **self.valid["tracker"],
                "ticketFlow": {"enabled": True, "prTitleMode": "ignore"},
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

    def test_structured_safeguard_record_preserves_user_edits(self):
        from scripts.integrations.config import write_config

        policy = self.path.with_name("selected-safeguards.generated.md")
        write_config(self.root, self.valid)
        original_config = self.path.read_text()
        self.assertIn('"scopeMode": "block"', policy.read_text())
        policy.write_text(policy.read_text() + "User note\n")
        modified = policy.read_text()
        with self.assertRaisesRegex(ValueError, "Preserve the modified"):
            write_config(self.root, {**self.valid, "branchTemplate": "{key}-{slug}"})
        self.assertEqual(self.path.read_text(), original_config)
        self.assertEqual(policy.read_text(), modified)

    def test_runtime_upgrade_preserves_safeguard_record(self):
        from scripts.installer.bootstrap import install_from_source
        from scripts.integrations.config import write_config

        write_config(self.root, self.valid)
        policy = self.path.with_name("selected-safeguards.generated.md")
        original = policy.read_bytes()
        source = self.root / "source"
        (source / "scripts").mkdir(parents=True)
        install_from_source(source, self.path.parent)
        self.assertEqual(policy.read_bytes(), original)

    def test_receipt_verifier_requires_explicit_scoped_binding(self):
        from scripts.integrations.config import write_config

        verifier = {
            "command": "/usr/bin/node",
            "args": ["cli.js", "project", "verify-delivery"],
            "associationTracker": "local_tracker",
            "associationScope": "tickets",
            "provider": "local",
            "scope": "/project",
        }
        tracker = {
            **self.valid["tracker"],
            "ticketFlow": {"enabled": True, "receiptVerifier": verifier},
        }
        write_config(self.root, {**self.valid, "tracker": tracker})
        invalid = {
            **verifier,
            "args": ["project", "verify-delivery", "--project=/other"],
        }
        with self.assertRaisesRegex(ValueError, "receiptVerifier"):
            write_config(
                self.root,
                {
                    **self.valid,
                    "tracker": {
                        **tracker,
                        "ticketFlow": {"enabled": True, "receiptVerifier": invalid},
                    },
                },
            )

    def test_completion_command_requires_scoped_receipt_and_safe_arguments(self):
        from scripts.integrations.config import write_config

        verifier = {
            "command": "/usr/bin/node",
            "args": ["cli.js", "project", "verify-delivery"],
            "associationTracker": "local_tracker",
            "associationScope": "tickets",
            "provider": "local",
            "scope": "/project",
        }
        completion = {
            "command": "/usr/bin/node",
            "args": ["cli.js", "project", "closeout-delivery"],
        }
        policy = {
            "enabled": True,
            "receiptVerifier": verifier,
            "completionCommand": completion,
        }
        write_config(
            self.root,
            {**self.valid, "tracker": {**self.valid["tracker"], "ticketFlow": policy}},
        )
        for invalid in (
            {**policy, "receiptVerifier": None},
            {**policy, "completionCommand": {**completion, "args": ["--input=/other"]}},
        ):
            with self.assertRaisesRegex(ValueError, "completionCommand"):
                write_config(
                    self.root,
                    {
                        **self.valid,
                        "tracker": {**self.valid["tracker"], "ticketFlow": invalid},
                    },
                )
