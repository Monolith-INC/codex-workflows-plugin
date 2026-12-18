import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.hook_runtime import evaluate_event
from scripts.integrations.config import write_config
from scripts.policy.events import CanonicalToolEvent


class SmallEditPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.git("init", "-q", "-b", "main")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "note.md").write_text("old\n")
        self.git("add", "docs/note.md")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-qm", "base"
        )
        (self.root / ".git/info/exclude").write_text("/.codex-workflows/\n")
        write_config(
            self.root,
            {
                "schemaVersion": 1,
                "branchTemplate": "{category}/{key}-{slug}",
                "tracker": {
                    "adapter": "local_tracker",
                    "ticketFlow": {
                        "enabled": True,
                        "smallEdit": {
                            "mode": "allow",
                            "maxBytes": 512,
                            "paths": ["docs"],
                        },
                    },
                },
                "scm": {"adapter": "github"},
            },
        )
        self.event = CanonicalToolEvent(
            client="codex",
            tool_name="apply_patch",
            workspace_root=str(self.root),
            branch="main",
        )

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def decide(self, content, event=None):
        return evaluate_event(event or self.event, {"tool_input": {"command": content}})

    def assertDenied(self, decision):
        self.assertTrue(decision.is_denied(), decision.reason)

    def patch(self, path="docs/note.md", extra=""):
        return f"*** Begin Patch\n*** Update File: {path}\n@@\n-old\n+new\n{extra}*** End Patch\n"

    def test_one_bounded_patch_in_selected_path_is_allowed(self):
        result = self.decide(self.patch())
        self.assertTrue(result.allowed)
        self.assertIn(
            "Use an existing ticket, create a ticket, or continue", result.reason
        )

    def test_outside_multiple_deletion_and_large_patches_are_not_exempt(self):
        self.assertDenied(self.decide(self.patch("other.txt")))
        self.assertDenied(
            self.decide(self.patch(extra="*** Update File: docs/other.md\n@@\n+x\n"))
        )
        self.assertDenied(
            self.decide(
                "*** Begin Patch\n*** Delete File: docs/note.md\n*** End Patch\n"
            )
        )
        self.assertDenied(self.decide(self.patch(extra="+" + "x" * 513 + "\n")))

    def test_active_ticket_or_existing_changes_prevent_exemption(self):
        self.git(
            "config",
            "workflow.ticketFlow",
            json.dumps({"branch": "feature/WORK-1-task", "merge": "", "tip": ""}),
        )
        self.assertDenied(self.decide(self.patch()))
        self.git("config", "--unset", "workflow.ticketFlow")
        (self.root / "docs/note.md").write_text("existing work\n")
        self.assertDenied(self.decide(self.patch()))

    def test_pending_pause_blocks_both_edit_tools_with_a_null_active_binding(self):
        self.git("config", "workflow.ticketFlow", "null")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        checkpoint = {
            "branch": "feature/WORK-1-task",
            "tip": self.git("rev-parse", "HEAD").stdout.strip(),
            "version": 1,
        }
        self.git(
            "config",
            "workflow.ticketFlowPause",
            json.dumps({**checkpoint, "status": "paused"}),
        )
        for decision in (self.decide(self.patch()), self.claude_edit()):
            self.assertDenied(decision)
            self.assertIn(
                "Resume the paused branch feature/WORK-1-task", decision.reason
            )

        self.git(
            "config",
            "workflow.ticketFlowPause",
            json.dumps({**checkpoint, "status": "resumed"}),
        )
        for decision in (self.decide(self.patch()), self.claude_edit()):
            self.assertTrue(decision.allowed, decision.reason)

    def test_ticket_branch_uses_normal_safeguards(self):
        self.git("switch", "-qc", "feature/WORK-1-task")
        event = CanonicalToolEvent(
            client="codex",
            tool_name="apply_patch",
            workspace_root=str(self.root),
            branch="feature/WORK-1-task",
        )
        self.assertDenied(self.decide(self.patch(), event))

    def test_scope_blocks_both_edit_tools_on_source_branch(self):
        guard = (
            Path(__file__).resolve().parents[1]
            / "scripts/ticket-flow/inventory-guard.py"
        )
        subprocess.run(
            [
                sys.executable,
                str(guard),
                "set",
                "--branch",
                "main",
                "--files",
                "other.md",
            ],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        codex = self.decide(self.patch())
        claude = self.claude_edit()
        for decision in (codex, claude):
            self.assertDenied(decision)
            self.assertIn("--path=docs/note.md", decision.reason)

    def test_claude_single_replacement_has_same_bounded_choice(self):
        result = self.claude_edit()
        self.assertTrue(result.allowed, result.reason)
        self.assertIn(
            "Use an existing ticket, create a ticket, or continue", result.reason
        )
        self.assertDenied(self.claude_edit(replace_all=True))

    def test_source_checkout_remains_clean_after_preview(self):
        self.assertTrue(self.decide(self.patch()).allowed)
        self.assertEqual((self.root / "docs" / "note.md").read_text(), "old\n")
        self.assertEqual(self.git("status", "--porcelain").stdout, "")

    def claude_edit(self, **options):
        path = str(self.root / "docs" / "note.md")
        return evaluate_event(
            CanonicalToolEvent(
                client="claude",
                tool_name="Edit",
                file_path=path,
                workspace_root=str(self.root),
                branch="main",
            ),
            {
                "tool_input": {
                    "file_path": path,
                    "old_string": "old",
                    "new_string": "new",
                    **options,
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
