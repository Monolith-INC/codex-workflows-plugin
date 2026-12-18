import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from scripts.installer.bootstrap import configure_integrations
from scripts.installer.interactive import WizardIO, collect_answers, run_bootstrap


class SmallEditSetupTests(unittest.TestCase):
    def test_new_sharing_choice_reaches_installer_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()

            def ask(prompt, default=None):
                if prompt.startswith("Share verified ticket associations"):
                    return "y"
                if prompt == "Shared repository identity":
                    return "owner/project"
                return default

            io = WizardIO(stdin=StringIO(), stdout=StringIO(), ask=ask)
            answers = collect_answers(io, cwd=root)
            self.assertTrue(answers.share_associations)
            self.assertEqual(answers.association_repository, "owner/project")

            def capture():
                import sys

                self.assertIn("--share-associations", sys.argv)
                self.assertEqual(
                    sys.argv[sys.argv.index("--association-repository") + 1],
                    "owner/project",
                )
                return 1

            with patch("scripts.installer.bootstrap.main", side_effect=capture):
                self.assertEqual(run_bootstrap(answers, zip_path=None), 1)

    def test_upgrade_preserves_opt_in_and_records_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            choice = {"mode": "allow", "maxBytes": 1024, "paths": ["docs", "README.md"]}
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template="{key}-{slug}",
                ticket_flow_enabled=True,
                one_ticket_mode="warn",
                small_edit=choice,
                share_associations=True,
                association_repository="owner/project",
                discover=False,
            )
            self.assertEqual(
                json.loads(path.read_text())["tracker"]["ticketFlow"]["smallEdit"],
                choice,
            )
            self.assertIn(
                '"maxBytes": 1024',
                path.with_name("selected-safeguards.generated.md").read_text(),
            )
            io = WizardIO(
                stdin=StringIO(),
                stdout=StringIO(),
                ask=lambda _prompt, default=None: default,
            )
            answers = collect_answers(io, cwd=root)
            self.assertEqual(answers.small_edit, choice)
            self.assertTrue(answers.share_associations)
            self.assertEqual(answers.one_ticket_mode, "warn")
            self.assertEqual(answers.association_repository, "owner/project")
            self.assertIn('"mode": "allow"', io.stdout.getvalue())
            configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template=None,
                small_edit=answers.small_edit,
                one_ticket_mode=answers.one_ticket_mode,
                share_associations=answers.share_associations,
                association_repository=answers.association_repository,
                discover=False,
            )
            self.assertEqual(
                json.loads(path.read_text())["tracker"]["ticketFlow"]["smallEdit"],
                choice,
            )
            self.assertTrue(
                json.loads(path.read_text())["tracker"]["ticketFlow"][
                    "shareAssociations"
                ]
            )
            self.assertEqual(
                json.loads(path.read_text())["tracker"]["ticketFlow"]["oneTicketMode"],
                "warn",
            )
            self.assertIn(
                '"oneTicketMode": "warn"',
                path.with_name("selected-safeguards.generated.md").read_text(),
            )
            self.assertIn(
                '"shareAssociations": true',
                path.with_name("selected-safeguards.generated.md").read_text(),
            )

    def test_invalid_selection_does_not_replace_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = configure_integrations(
                root,
                tracker="local_tracker",
                scm="github",
                branch_template="{key}-{slug}",
                discover=False,
            )
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                configure_integrations(
                    root,
                    tracker="local_tracker",
                    scm="github",
                    branch_template=None,
                    one_ticket_mode="ignore",
                    discover=False,
                )
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ValueError):
                configure_integrations(
                    root,
                    tracker="local_tracker",
                    scm="github",
                    branch_template=None,
                    small_edit={
                        "mode": "allow",
                        "maxBytes": 9000,
                        "paths": ["../secret"],
                    },
                    discover=False,
                )
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ValueError):
                configure_integrations(
                    root,
                    tracker="local_tracker",
                    scm="github",
                    branch_template=None,
                    share_associations=True,
                    association_repository="../bad",
                    discover=False,
                )
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ValueError):
                configure_integrations(
                    root,
                    tracker="local_tracker",
                    scm="github",
                    branch_template=None,
                    small_edit={"mode": "allow", "maxBytes": 1024, "paths": ["./"]},
                    discover=False,
                )
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
