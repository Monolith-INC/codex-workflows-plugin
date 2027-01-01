"""Ticket flow against disposable Git repositories and stub host boundaries."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ticket-flow.py"
A = "feature/WORK-1-first"
B = "feature/WORK-2-next"


class TicketFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / "remote"
        self.writer = self.root / "writer"
        self.repo = self.root / "project"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.pr = self.root / "pr.json"
        self.open_prs = self.root / "open.json"
        self.source_pr = self.root / "source.json"
        self.delivery_pr = self.root / "delivery.json"
        self.open_prs.write_text("[]")
        self.stub(
            "gh",
            """#!/usr/bin/env python3
import os, sys
from pathlib import Path
key = ('FIXTURE_SOURCE' if sys.argv[2:4] == ['view', '83'] else
       'FIXTURE_DELIVERY' if sys.argv[2:4] == ['view', '84'] else
       'FIXTURE_PR' if sys.argv[2] == 'view' or 'merged' in sys.argv else 'FIXTURE_OPEN')
path = Path(os.environ[key])
print(path.read_text() if path.exists() else '[]')
""",
        )
        self.stub(
            "harness",
            """#!/usr/bin/env python3
import os, sys
from pathlib import Path
if sys.argv[1:] == ['session', 'status']:
    print("HS-ABC: WORK-1 on feature/WORK-1-first (active)")
else:
    Path(os.environ['FIXTURE_SESSION']).write_text("closed")
""",
        )
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FIXTURE_PR": str(self.pr),
            "FIXTURE_OPEN": str(self.open_prs),
            "FIXTURE_SOURCE": str(self.source_pr),
            "FIXTURE_DELIVERY": str(self.delivery_pr),
            "FIXTURE_SESSION": str(self.root / "session"),
        }
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git(self.root, "init", "-q", "-b", "main", str(self.writer))
        self.commit(self.writer, "initial")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.root, "clone", "-q", str(self.remote), str(self.repo))

    def stub(self, name, source):
        path = self.bin / name
        path.write_text(source)
        path.chmod(0o755)

    def git(self, cwd, *args):
        command = (
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        )
        return subprocess.run(
            command, cwd=cwd, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, cwd, message):
        self.git(cwd, "commit", "-q", "--allow-empty", "-m", message)
        return self.git(cwd, "rev-parse", "HEAD")

    def flow(self, *args, cwd=None, code=0):
        result = subprocess.run(
            (sys.executable, "-B", str(SCRIPT), *args),
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        return result.stdout + result.stderr

    def record_pr(self, state, head, merge, *, base="main"):
        self.pr.write_text(
            json.dumps(
                {
                    "state": state,
                    "baseRefName": base,
                    "headRefName": A,
                    "headRefOid": head,
                    "isCrossRepository": False,
                    "mergeCommit": {"oid": merge},
                }
            )
        )

    def test_start_source_guard_preserves_generated_and_unrelated_untracked_paths(self):
        self.git(self.repo, "switch", "-c", "test/upf-qualification")
        generated = (
            ".agent-continuity/project-hooks-codex.json",
            "_bmad-output/prd.md",
        )
        for name in generated:
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("Generated native evidence")
        self.assertIn("Switch to main first", self.flow("start", A, code=2))
        self.git(self.repo, "switch", "main")
        for name in generated:
            self.assertEqual(
                (self.repo / name).read_text(), "Generated native evidence"
            )
        blocked = self.flow("start", A, code=2)
        self.assertTrue(all(name in blocked for name in generated))
        unrelated = self.repo / "unrelated-user.txt"
        unrelated.write_text("Preserve user work")
        self.assertIn(unrelated.name, self.flow("start", A, code=2))
        self.assertEqual(unrelated.read_text(), "Preserve user work")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")
        self.assertNotIn(
            A, self.git(self.repo, "branch", "--format=%(refname:short)").splitlines()
        )
        self.assertNotIn(
            "workflow.ticketflow=", self.git(self.repo, "config", "--local", "--list")
        )
        # Fixture-supplied exact local storage disposition models the owner
        # repairing its own configuration; ticket-flow does not perform it.
        # The actual native setup owners are qualified separately. No whole
        # output directory is ignored, and unrelated work still blocks Start.
        exclude = self.repo / ".git/info/exclude"
        with exclude.open("a") as stream:
            stream.write("\n" + "\n".join("/" + name for name in generated) + "\n")
        self.assertIn(unrelated.name, self.flow("start", A, code=2))
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")
        # A synthetic project owner resolves the remaining unrelated work by
        # preserving it outside the checkout. The original native Start retries.
        preserved = self.root / unrelated.name
        unrelated.rename(preserved)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.flow("start", A)
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), A)
        self.assertEqual(preserved.read_text(), "Preserve user work")
        for name in generated:
            self.assertEqual(
                (self.repo / name).read_text(), "Generated native evidence"
            )

    def test_start_pulls_latest_main_and_refuses_another_worktree(self):
        updated = self.commit(self.writer, "remote update")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.flow("start", A)
        self.assertEqual(self.git(self.repo, "rev-parse", A), updated)
        other = self.root / "second checkout"
        self.git(self.repo, "worktree", "add", "-q", str(other), "main")
        self.assertIn(A, self.flow("start", B, cwd=other, code=2))

    def test_warn_mode_preserves_each_ticket_and_pause_checkpoint(self):
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{category}/{key}-{slug}",
            "tracker": {
                "adapter": "local_tracker",
                "ticketFlow": {"enabled": False, "oneTicketMode": "warn"},
            },
            "scm": {"adapter": "github"},
        }
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        (directory / "integrations.json").write_text(json.dumps(config))
        (self.repo / ".git" / "info" / "exclude").write_text("/.codex-workflows/\n")
        self.flow("start", A)
        self.commit(self.repo, "first ticket work")
        self.open_prs.write_text(
            json.dumps([{"headRefName": A, "url": "https://example.invalid/pr/1"}])
        )
        self.flow("pause", "--next", "Resume first")
        self.git(self.repo, "switch", "-q", "main")
        self.assertIn("Warning:", self.flow("start", B))
        self.flow("pause", "--next", "Resume second")
        self.git(self.repo, "switch", "-q", A)
        self.assertIn("Resume first", self.flow("resume"))
        self.assertEqual(self.flow("key").strip(), "WORK-1")
        self.git(self.repo, "switch", "-q", B)
        self.assertIn("Resume second", self.flow("resume"))
        self.assertEqual(self.flow("key").strip(), "WORK-2")
        self.git(self.repo, "config", "workflow.ticketFlowRecords", "{invalid")
        self.git(self.repo, "switch", "-q", A)
        self.flow("resume", code=2)
        self.assertEqual(
            self.git(self.repo, "config", "workflow.ticketFlowRecords"), "{invalid"
        )

    def test_block_mode_resumes_its_own_archived_pause_without_reviving_it(self):
        _, config, settings = self.configured_local_tracker()
        config["tracker"]["ticketFlow"] = {"enabled": False, "oneTicketMode": "warn"}
        settings.write_text(json.dumps(config))
        self.flow("start", A)
        self.flow("pause", "--next", "First paused ticket")
        self.git(self.repo, "switch", "-q", "main")
        self.flow("start", B)
        self.flow("pause", "--next", "Second paused ticket")
        config["tracker"]["ticketFlow"]["oneTicketMode"] = "block"
        backup = settings.with_name(settings.name + ".last-good")
        settings.rename(settings.with_name("removed.json"))
        backup.rename(backup.with_name("removed.last-good"))
        self.git(self.repo, "switch", "-q", A)
        self.assertIn(f"Finish {B}", self.flow("resume", code=2))
        self.assertIn("paused", self.flow("guard", A, code=2))

        self.git(self.repo, "config", "workflow.ticketFlow", "null")
        self.assertIn("First paused ticket", self.flow("resume"))
        settings.write_text(json.dumps(config))
        self.git(self.repo, "switch", "-q", B)
        self.git(self.repo, "config", "workflow.ticketFlow", "null")
        self.assertIn("Second paused ticket", self.flow("resume"))

        records = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlowPauseRecords")
        )
        self.assertEqual(records[A]["status"], "resumed")
        self.assertEqual(records[B]["status"], "resumed")
        self.git(self.repo, "config", "workflow.ticketFlow", "null")
        self.git(self.repo, "switch", "-q", A)
        self.commit(self.repo, "Work after the pause was resolved")
        self.assertIn("Active ticket branch", self.flow("resume"))

    def test_start_and_resume_respect_key_slug_convention(self):
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{key}-{slug}",
            "tracker": {"adapter": "local_tracker"},
            "scm": {"adapter": "github"},
        }
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        (directory / "integrations.json").write_text(json.dumps(config))
        (self.repo / ".git" / "info" / "exclude").write_text("/.codex-workflows/\n")
        self.flow("start", "WORK-1-first")
        self.assertEqual(self.flow("key").strip(), "WORK-1")
        self.assertIn("WORK-1-first", self.flow("resume"))

    def test_resume_registers_existing_local_uuid_story(self):
        key = "b36e4594-a951-4563-9cab-75d54c63e046"
        name = f"user-story/{key}-weekly-repeats"
        self.git(self.repo, "switch", "-c", name)
        self.assertEqual(self.flow("branch-key", name).strip(), key)
        self.assertIn(name, self.flow("resume"))
        self.assertEqual(self.flow("key").strip(), key)
        self.assertIn(name, self.flow("resume"))

    def test_existing_paused_branch_keeps_its_primary_key_after_convention_changes(
        self,
    ):
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{key}-{slug}",
            "tracker": {"adapter": "local_tracker"},
            "scm": {"adapter": "github"},
        }
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        path = directory / "integrations.json"
        path.write_text(json.dumps(config))
        (self.repo / ".git" / "info" / "exclude").write_text("/.codex-workflows/\n")
        self.flow("start", "WORK-1-first")
        self.flow("pause", "--next", "Review convention")
        path.write_text(
            json.dumps({**config, "branchTemplate": "{user}/{category}/{key}-{slug}"})
        )
        self.assertEqual(self.flow("branch-key", "WORK-1-first").strip(), "WORK-1")
        self.assertIn("Review convention", self.flow("resume"))
        self.assertEqual(self.flow("key").strip(), "WORK-1")

    def test_start_and_resume_respect_user_category_convention(self):
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{user}/{category}/{key}-{slug}",
            "tracker": {"adapter": "local_tracker"},
            "scm": {"adapter": "github"},
        }
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        (directory / "integrations.json").write_text(json.dumps(config))
        (self.repo / ".git" / "info" / "exclude").write_text("/.codex-workflows/\n")
        self.flow("start", "alice/feature/WORK-1-first")
        self.assertEqual(self.flow("key").strip(), "WORK-1")
        self.assertIn("alice/feature/WORK-1-first", self.flow("resume"))

    def test_pause_preserves_index_and_work_and_refuses_a_second_start(self):
        self.flow("start", A)
        note = self.repo / "mixed.txt"
        note.write_bytes(b"staged")
        self.git(self.repo, "add", "mixed.txt")
        note.write_bytes(b"unstaged")
        (self.repo / "untracked.txt").write_bytes(b"not staged")
        before = self.git(self.repo, "status", "--porcelain")
        self.flow("pause", "--next", "Review notes", "--verification", "One pass")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(self.git(self.repo, "show", ":mixed.txt"), "staged")
        self.assertEqual(note.read_bytes(), b"unstaged")
        self.assertEqual((self.repo / "untracked.txt").read_bytes(), b"not staged")
        self.assertIn("paused", self.flow("guard", A, code=2))
        self.assertIn("paused", self.flow("start", B, code=2))
        checkpoint = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlowPause")
        )
        self.assertEqual(checkpoint["inventory"], ["AM mixed.txt", "?? untracked.txt"])
        self.assertEqual(checkpoint["verification"], "One pass")
        self.assertIn("Review notes", self.flow("resume"))
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), A)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), before)
        self.flow("guard", A)

    def test_pause_preserves_association_and_rejects_a_changed_claim(self):
        store, _, _ = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        name = f"feature/{feature.key}-example"
        self.flow("start", name)
        registry = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketAssociations")
        )
        self.flow("pause", "--next", "Review association")
        checkpoint = json.loads(
            self.git(self.repo, "config", "workflow.ticketFlowPause")
        )
        self.assertEqual(checkpoint["associations"], registry["associations"])
        self.flow("resume")
        self.flow("pause", "--next", "Review association")
        registry["associations"][0]["primary"]["item"] = "WORK-9"
        self.git(
            self.repo, "config", "workflow.ticketAssociations", json.dumps(registry)
        )
        self.assertIn("association changed", self.flow("resume", code=2))
        checkpoint = json.loads(
            self.git(self.repo, "config", "workflow.ticketFlowPause")
        )
        self.assertEqual(checkpoint["status"], "paused")

    def start_pause_child(self):
        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Paused feature", "")
        child = store.create_work_item("user_story", "Paused child", "", feature.id)
        name = f"feature/{feature.key}-example"
        self.flow("start", name, "--ticket", child.key)
        return child, name, config, settings

    def test_resume_paused_child_from_checkpoint_preserves_index_and_work(self):
        child, name, _, _ = self.start_pause_child()
        mixed = self.repo / "mixed.txt"
        mixed.write_bytes(b"staged bytes")
        self.git(self.repo, "add", "mixed.txt")
        mixed.write_bytes(b"unstaged bytes")
        untracked = self.repo / "untracked.txt"
        untracked.write_bytes(b"untracked bytes")
        self.flow("pause", "--next", "Review notes", "--verification", "One pass")
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        changed = self.git(
            self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "changed tip"
        )
        self.git(self.repo, "update-ref", "HEAD", changed)
        index = (self.repo / ".git" / "index").read_bytes()
        self.assertIn(changed, self.flow("resume", code=2))
        self.assertIn("Review notes", self.flow("resume", "--accept-tip", changed))
        self.assertEqual(self.flow("key").strip(), child.key)
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), name)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), changed)
        self.assertEqual(self.git(self.repo, "show", ":mixed.txt"), "staged bytes")
        self.assertEqual(mixed.read_bytes(), b"unstaged bytes")
        self.assertEqual(untracked.read_bytes(), b"untracked bytes")
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        checkpoint = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlowPause")
        )
        self.assertEqual(checkpoint["resumed_tip"], changed)
        self.assertEqual(checkpoint["verification"], "One pass")
        self.assertEqual(checkpoint["session"], child.key)
        self.assertEqual(checkpoint["inventory"], ["AM mixed.txt", "?? untracked.txt"])

    def test_resume_paused_child_blocks_missing_setup_outage_and_scope_switch(self):
        child, _, config, settings = self.start_pause_child()
        self.flow("pause", "--next", "Continue child work")
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        checkpoint_key = "workflow.ticketFlowPause"
        before = self.git(self.repo, "config", "--get", checkpoint_key)
        backup = settings.with_name(settings.name + ".last-good")
        known_good = backup.read_bytes()
        settings.rename(settings.with_name("removed.json"))
        backup.rename(backup.with_name("removed.last-good"))

        def assert_pending(message):
            self.assertIn(message, self.flow("resume", code=2))
            self.assertEqual(
                self.git(self.repo, "config", "--get", checkpoint_key), before
            )
            self.assertEqual(
                self.git(self.repo, "config", "--get", "workflow.ticketFlow"), "null"
            )
            self.assertIn("paused", self.flow("start", B, code=2))

        assert_pending("Integration setup is missing")
        config["tracker"]["connection"]["command"] = "fixture-tracker-outage"
        settings.write_text(json.dumps(config))
        assert_pending("Retry or repair")
        config["tracker"]["scope"] = "different-tracker"
        settings.write_text(json.dumps(config))
        assert_pending("configured tracker differs")

        settings.write_text("{invalid")
        backup.write_bytes(known_good)
        self.assertIn("Continue child work", self.flow("resume"))
        self.assertEqual(settings.read_bytes(), known_good)
        self.assertEqual(self.flow("key").strip(), child.key)

    def test_resume_requires_the_exact_changed_tip_when_paused(self):
        self.flow("start", A)
        self.flow("pause", "--next", "Review tip")
        changed = self.commit(self.repo, "approved checkpoint")
        self.assertIn(changed, self.flow("resume", code=2))
        self.flow("resume", "--accept-tip", "0" * len(changed), code=2)
        self.assertIn("Review tip", self.flow("resume", "--accept-tip", changed))
        checkpoint = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlowPause")
        )
        self.assertEqual(checkpoint["resumed_tip"], changed)

    def test_corrupt_active_binding_recovers_without_losing_the_invalid_value(self):
        self.flow("start", A)
        original = self.git(self.repo, "config", "--get", "workflow.ticketFlow")
        self.git(self.repo, "config", "workflow.ticketFlow", "{invalid")
        self.assertEqual(self.flow("key").strip(), "WORK-1")
        self.assertEqual(
            self.git(self.repo, "config", "--get", "workflow.ticketFlow"), original
        )
        self.assertEqual(
            self.git(self.repo, "config", "--get", "workflow.ticketFlowInvalid"),
            "{invalid",
        )

    def test_corrupt_binding_does_not_restore_another_active_branch(self):
        self.flow("start", A)
        self.git(self.repo, "switch", "-q", "-c", B)
        self.git(self.repo, "config", "workflow.ticketFlow", "{invalid")
        self.assertIn("restore a verified ticket record", self.flow("key", code=2))
        self.assertEqual(
            self.git(self.repo, "config", "--get", "workflow.ticketFlow"), "{invalid"
        )

    def test_corrupt_binding_does_not_restore_an_idle_backup(self):
        self.git(self.repo, "config", "workflow.ticketFlow", "{invalid")
        self.git(self.repo, "config", "workflow.ticketFlowLastGood", "null")
        self.assertIn("restore a verified ticket record", self.flow("key", code=2))
        self.assertEqual(
            self.git(self.repo, "config", "--get", "workflow.ticketFlow"), "{invalid"
        )

    def test_delivery_uses_the_configured_source_branch(self):
        self.git(self.writer, "switch", "-q", "-c", "develop")
        self.git(self.writer, "push", "-q", str(self.remote), "develop")
        self.git(self.repo, "fetch", "-q", "origin")
        self.git(self.repo, "switch", "-q", "-c", "develop", "origin/develop")
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        (directory / "integrations.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{category}/{key}-{slug}",
                    "tracker": {
                        "adapter": "local_tracker",
                        "ticketFlow": {"baseBranch": "develop"},
                    },
                    "scm": {"adapter": "github"},
                }
            )
        )
        (self.repo / ".git" / "info" / "exclude").write_text("/.codex-workflows/\n")
        self.flow("start", A)
        tip = self.commit(self.repo, "ticket work")
        merge = self.commit(self.writer, "delivered work")
        self.git(self.writer, "push", "-q", str(self.remote), "develop")
        self.record_pr("MERGED", tip, merge, base="develop")
        self.flow("closeout", "7")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "develop")
        self.assertIn("WORK-1 closed", self.flow("finish", "--done", "WORK-1"))

    def test_supports_other_ticket_categories_and_numeric_keys(self):
        name = "user-story/0019-example"
        self.flow("start", name)
        self.assertEqual(self.flow("key").strip(), "0019")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), name)

    def test_start_preserves_open_pr_local_commits_and_dirty_main(self):
        self.open_prs.write_text(
            json.dumps([{"headRefName": A, "url": "https://example.invalid/pull/8"}])
        )
        self.assertIn("/pull/8", self.flow("start", B, code=2))
        self.open_prs.write_text("[]")
        file = self.repo / "local.txt"
        file.write_text("preserve")
        self.assertIn("uncommitted", self.flow("start", B, code=2))
        self.assertEqual(file.read_text(), "preserve")
        self.git(self.repo, "add", "local.txt")
        tip = self.commit(self.repo, "local only")
        self.assertIn("unpushed", self.flow("start", B, code=2))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), tip)

    def test_unfinished_legacy_branch_can_be_resumed(self):
        self.git(self.repo, "switch", "-c", A)
        self.commit(self.repo, "unfinished")
        self.git(self.repo, "switch", "main")
        self.assertIn(A, self.flow("start", B, code=2))
        self.git(self.repo, "switch", A)
        self.assertIn(A, self.flow("resume"))

    def test_combined_delivery_requires_current_source_and_merged_main_evidence(self):
        self.git(self.repo, "switch", "-c", A)
        (self.repo / "delivered.txt").write_text("reviewed change\n")
        self.git(self.repo, "add", "delivered.txt")
        tip = self.commit(self.repo, "source work")
        self.git(self.repo, "switch", "-c", "combined")
        head = self.commit(self.repo, "later reviewed work")
        self.git(self.repo, "switch", "main")
        (self.writer / "delivered.txt").write_text("reviewed change\n")
        self.git(self.writer, "add", "delivered.txt")
        merge = self.commit(self.writer, "combined delivery")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.repo, "fetch", "-q", "origin")
        source = {
            "number": 83,
            "state": "CLOSED",
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRefName": A,
            "headRefOid": tip,
        }
        combined = {
            "state": "MERGED",
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRefName": "combined",
            "headRefOid": head,
            "mergeCommit": {"oid": merge},
            "body": "This PR combines #83.",
        }
        self.source_pr.write_text(json.dumps(source))
        self.delivery_pr.write_text(json.dumps(combined))
        self.pr.write_text("[]")
        self.assertIn(A, self.flow("start", B, code=2))
        args = (
            "record-combined",
            A,
            "--source-pr",
            "83",
            "--delivery-pr",
            "84",
            "--reviewed-source",
            tip,
            "--reviewed-delivery",
            head,
        )
        self.flow(*args[:-1], "a" * 40, code=2)
        self.delivery_pr.write_text(json.dumps({**combined, "baseRefName": "other"}))
        self.flow(*args, code=2)
        self.delivery_pr.write_text(json.dumps({**combined, "headRefOid": merge}))
        self.flow(*args[:-1], merge, code=2)
        self.delivery_pr.write_text(json.dumps(combined))
        self.assertIn("tracker status is unchanged", self.flow(*args))
        self.source_pr.write_text(json.dumps({**source, "headRefOid": "a" * 40}))
        self.assertIn(A, self.flow("start", B, code=2))
        self.source_pr.write_text(json.dumps(source))
        (self.writer / "delivered.txt").write_text("reverted change\n")
        self.git(self.writer, "add", "delivered.txt")
        self.commit(self.writer, "revert delivered change")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.assertIn(A, self.flow("start", B, code=2))
        (self.writer / "delivered.txt").write_text("reviewed change\n")
        self.git(self.writer, "add", "delivered.txt")
        self.commit(self.writer, "restore delivered change")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.flow("start", B)

    def test_alternate_closeout_rechecks_the_reviewed_change_before_finish(self):
        self.flow("start", A)
        (self.repo / "delivered.txt").write_text("reviewed change\n")
        self.git(self.repo, "add", "delivered.txt")
        tip = self.commit(self.repo, "reviewed source")
        self.git(self.repo, "switch", "-c", "combined")
        head = self.commit(self.repo, "combined review")
        self.git(self.repo, "switch", A)
        (self.writer / "delivered.txt").write_text("reviewed change\n")
        self.git(self.writer, "add", "delivered.txt")
        merge = self.commit(self.writer, "combined landing")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.source_pr.write_text(
            json.dumps(
                {
                    "state": "CLOSED",
                    "baseRefName": "main",
                    "isCrossRepository": False,
                    "headRefName": A,
                    "headRefOid": tip,
                }
            )
        )
        self.delivery_pr.write_text(
            json.dumps(
                {
                    "state": "MERGED",
                    "baseRefName": "main",
                    "isCrossRepository": False,
                    "headRefName": "combined",
                    "headRefOid": head,
                    "mergeCommit": {"oid": merge},
                }
            )
        )
        self.flow(
            "record-combined",
            A,
            "--source-pr",
            "83",
            "--delivery-pr",
            "84",
            "--reviewed-source",
            tip,
            "--reviewed-delivery",
            head,
        )
        self.assertIn("Verified PR #84", self.flow("closeout", "84"))
        saved = json.loads(
            self.git(self.repo, "config", "--local", "--get", "workflow.ticketFlow")
        )
        self.assertEqual(saved["tip"], tip)
        self.assertEqual(saved["reviewed_delivery_head"], head)
        proof = json.loads(self.flow("read-github-landing", "84"))
        self.assertEqual(proof["ticketBranch"], A)
        self.assertEqual(
            proof["pullRequest"], {"id": "84", "sourceRef": "refs/heads/combined"}
        )
        (self.writer / "delivered.txt").write_text("reverted change\n")
        self.git(self.writer, "add", "delivered.txt")
        self.commit(self.writer, "revert change")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.git(self.repo, "fetch", "-q", "origin")
        self.assertIn(
            "no longer contains", self.flow("read-github-landing", "84", code=2)
        )
        self.assertIn(
            "no longer contains", self.flow("finish", "--done", "WORK-1", code=2)
        )
        (self.writer / "delivered.txt").write_text("reviewed change\n")
        self.git(self.writer, "add", "delivered.txt")
        self.commit(self.writer, "restore change")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.assertIn("WORK-1 closed", self.flow("finish", "--done", "WORK-1"))

    def review_two_changes(self):
        self.flow("start", A)
        (self.repo / "first.txt").write_text("one\n")
        self.git(self.repo, "add", "first.txt")
        self.commit(self.repo, "first reviewed change")
        (self.repo / "second.txt").write_text("two\n")
        self.git(self.repo, "add", "second.txt")
        return self.commit(self.repo, "second reviewed change")

    def test_read_only_github_landing_uses_the_exact_saved_squash(self):
        tip = self.review_two_changes()
        base = self.git(self.writer, "rev-parse", "HEAD")
        (self.writer / "first.txt").write_text("one\n")
        (self.writer / "second.txt").write_text("two\n")
        self.git(self.writer, "add", "first.txt", "second.txt")
        merge = self.commit(self.writer, "both changes squashed together")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.record_pr("MERGED", tip, merge)
        self.flow("closeout", "7")
        saved = self.git(self.repo, "config", "--local", "--get", "workflow.ticketFlow")
        proof = json.loads(self.flow("read-github-landing", "7"))
        self.assertEqual(proof["baseSha"], base)
        self.assertEqual(proof["reviewedSha"], tip)
        self.assertEqual(proof["landedSha"], merge)
        self.assertEqual(
            saved,
            self.git(self.repo, "config", "--local", "--get", "workflow.ticketFlow"),
        )
        self.assertIn("exact merged PR", self.flow("read-github-landing", "8", code=2))
        self.commit(self.writer, "unrelated source update")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.assertIn("git fetch origin", self.flow("read-github-landing", "7", code=2))
        self.git(self.repo, "fetch", "-q", "origin")
        self.assertEqual(json.loads(self.flow("read-github-landing", "7")), proof)

    def test_read_only_github_landing_rejects_ambiguous_rebase_base(self):
        tip = self.review_two_changes()
        (self.writer / "first.txt").write_text("one\n")
        self.git(self.writer, "add", "first.txt")
        self.commit(self.writer, "first change replayed separately")
        (self.writer / "second.txt").write_text("two\n")
        self.git(self.writer, "add", "second.txt")
        merge = self.commit(self.writer, "second change replayed separately")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.record_pr("MERGED", tip, merge)
        self.flow("closeout", "7")
        self.assertIn(
            "exact landing base", self.flow("read-github-landing", "7", code=2)
        )

    def test_start_resumes_existing_remote_branch_instead_of_replacing_its_base(self):
        self.git(self.writer, "switch", "-c", A)
        self.commit(self.writer, "remote work")
        self.git(self.writer, "push", "-q", str(self.remote), A)
        self.assertIn("already exists on origin", self.flow("start", A, code=2))
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")

    def test_finish_requires_the_original_scoped_ticket_to_read_back_done(self):
        spec = importlib.util.spec_from_file_location("workflow_finish_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from integrations.contracts import LogicalState

        identity = module.Identity("local_tracker", "fixture", "item-1")
        record = {
            "primary": {
                "tracker": "local_tracker",
                "scope": "fixture",
                "item": "item-1",
            },
            "related": [],
        }
        ticket = module.Ticket(A)
        item = SimpleNamespace(id="item-1", state=LogicalState.IN_PROGRESS)
        with (
            patch.object(
                module, "association_options", return_value=({}, {"enabled": True})
            ),
            patch.object(module, "branch_associations", return_value=[record]),
            patch.object(module, "tracker_identity", return_value=identity),
            patch("integrations.adapters.tracker_adapter", return_value=object()),
            patch(
                "policy.parent_completion.check_parent_completion",
                return_value=SimpleNamespace(is_denied=lambda: False),
            ),
            patch(
                "integrations.tracker_bindings.read_tracker_item", return_value=item
            ) as read,
        ):
            with self.assertRaisesRegex(module.Refusal, "Read back WORK-1 as Done"):
                module.verify_tracker_done(self.repo, ticket)
            read.return_value = SimpleNamespace(id="item-1", state=LogicalState.DONE)
            module.verify_tracker_done(self.repo, ticket)
            read.return_value = SimpleNamespace(id="other", state=LogicalState.DONE)
            with self.assertRaisesRegex(module.Refusal, "Read back WORK-1 as Done"):
                module.verify_tracker_done(self.repo, ticket)
        with (
            patch.object(module, "association_options", return_value=({}, {})),
            patch.object(module, "branch_associations", return_value=[record]),
            self.assertRaisesRegex(module.Refusal, "Restore the saved tracker"),
        ):
            module.verify_tracker_done(self.repo, ticket)
        with (
            patch.object(
                module, "association_options", return_value=({}, {"enabled": True})
            ),
            patch.object(module, "branch_associations", return_value=[]),
            patch.object(module, "tracker_identity", return_value=identity),
            self.assertRaisesRegex(module.Refusal, "saved scoped association"),
        ):
            module.verify_tracker_done(self.repo, ticket)

    def test_receipt_verifier_requires_matching_ticket_and_both_scopes(self):
        spec = importlib.util.spec_from_file_location("workflow_receipt_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        identity = module.Identity("local_tracker", "fixture", "item-1")
        ticket = module.Ticket(A, merge="b" * 40, tip="a" * 40)
        verifier = {
            "command": "/usr/bin/node",
            "args": ["cli.js", "project", "verify-delivery"],
            "associationTracker": "local_tracker",
            "associationScope": "fixture",
            "provider": "local",
            "scope": "/fixture",
        }
        result = {
            "ok": True,
            "value": {
                "kind": "delivery-verified",
                "id": "item-1",
                "receiptRevision": "sha256:" + "a" * 64,
                "inputDigest": "sha256:" + "e" * 64,
                "provider": "local",
                "scope": "/fixture",
                "reviewedSha": "a" * 40,
                "landedSha": "b" * 40,
            },
        }
        with patch.object(
            module, "run", return_value=SimpleNamespace(stdout=json.dumps(result))
        ) as invoke:
            module.verify_delivery_receipt(
                self.repo, ticket, identity, {"receiptVerifier": verifier}
            )
            self.assertEqual(invoke.call_args.args[-2:], ("--id", "item-1"))
            module.verify_delivery_receipt(
                self.repo,
                ticket,
                identity,
                {"receiptVerifier": verifier},
                "sha256:" + "a" * 64,
                "sha256:" + "e" * 64,
            )
            with self.assertRaisesRegex(module.Refusal, "delivery receipt"):
                module.verify_delivery_receipt(
                    self.repo,
                    ticket,
                    identity,
                    {"receiptVerifier": verifier},
                    "sha256:" + "a" * 64,
                    "sha256:" + "f" * 64,
                )
            with self.assertRaisesRegex(module.Refusal, "delivery receipt"):
                module.verify_delivery_receipt(
                    self.repo,
                    ticket,
                    identity,
                    {"receiptVerifier": verifier},
                    "sha256:" + "c" * 64,
                )
            module.verify_delivery_receipt(
                self.repo,
                ticket,
                identity,
                {"receiptVerifier": verifier},
                "sha256:" + "a" * 64,
            )
            for change in (
                {"id": "WORK-1"},
                {"scope": "/other"},
                {"provider": "azure_devops"},
                {"receiptRevision": "invalid"},
                {"reviewedSha": "c" * 40},
                {"landedSha": "d" * 40},
            ):
                invoke.return_value = SimpleNamespace(
                    stdout=json.dumps(
                        {**result, "value": {**result["value"], **change}}
                    )
                )
                with self.assertRaisesRegex(module.Refusal, "delivery receipt"):
                    module.verify_delivery_receipt(
                        self.repo, ticket, identity, {"receiptVerifier": verifier}
                    )
        with self.assertRaisesRegex(module.Refusal, "saved tracker association"):
            module.verify_delivery_receipt(
                self.repo,
                ticket,
                module.Identity("local_tracker", "other", "item-1"),
                {"receiptVerifier": verifier},
            )
        alternate = module.replace(ticket, reviewed_delivery_head="c" * 40)
        with patch.object(
            module,
            "run",
            return_value=SimpleNamespace(
                stdout=json.dumps(
                    {**result, "value": {**result["value"], "reviewedSha": "c" * 40}}
                )
            ),
        ):
            module.verify_delivery_receipt(
                self.repo, alternate, identity, {"receiptVerifier": verifier}
            )

    def test_completion_uses_exact_snapshot_and_recovers_a_lost_response(self):
        spec = importlib.util.spec_from_file_location("workflow_complete_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        ticket = module.Ticket(A, merge="b" * 40, tip="a" * 40)
        identity = module.Identity("local_tracker", "fixture", "item-1")
        record = {"primary": module.asdict(identity), "related": []}
        verifier = {
            "associationTracker": "local_tracker",
            "associationScope": "fixture",
        }
        options = {
            "enabled": True,
            "receiptVerifier": verifier,
            "completionCommand": {"command": "/usr/bin/node", "args": ["cli.js"]},
        }
        proof = {
            "id": identity.item,
            "reviewedSha": ticket.tip,
            "landedSha": ticket.merge,
            "review": "sha256:" + "d" * 64,
            "verification": "sha256:" + "e" * 64,
            "baseSha": "f" * 40,
            "destination": "main",
        }
        path = self.repo / "delivery-input.json"
        path.write_text(json.dumps(proof))

        def invoke(_repo, *args):
            self.assertEqual(json.loads(Path(args[-3]).read_text()), proof)
            self.assertEqual(args[-2:], ("--approve-digest", "sha256:" + "c" * 64))
            raise module.Refusal("response lost")

        from integrations.contracts import LogicalState

        with (
            patch.object(module, "association_options", return_value=({}, options)),
            patch("integrations.adapters.tracker_adapter"),
            patch(
                "integrations.tracker_bindings.read_tracker_item",
                return_value=SimpleNamespace(
                    id="item-1", state=LogicalState.IN_PROGRESS
                ),
            ),
            patch.object(module, "tracker_identity", return_value=identity),
            patch.object(module, "branch_associations", return_value=[record]),
            patch(
                "policy.parent_completion.check_parent_completion",
                return_value=SimpleNamespace(is_denied=lambda: False),
            ),
            patch.object(module, "run", side_effect=invoke) as command,
            patch.object(module, "verify_tracker_done") as readback,
        ):
            module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            self.assertEqual(command.call_count, 1)
            readback.assert_called_once_with(
                self.repo, ticket, "sha256:" + "c" * 64, module.delivery_input(path)[2]
            )
            readback.reset_mock()
            command.side_effect = None
            module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            readback.assert_called_once_with(
                self.repo, ticket, "sha256:" + "c" * 64, module.delivery_input(path)[2]
            )
            readback.side_effect = module.Refusal("delivery receipt mismatch")
            with self.assertRaisesRegex(module.Refusal, "delivery receipt mismatch"):
                module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            command.side_effect = invoke
            with self.assertRaisesRegex(module.Refusal, "outcome is unconfirmed"):
                module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            self.assertEqual(command.call_count, 4)
            path.write_text(json.dumps({**proof, "landedSha": "d" * 40}))
            with self.assertRaisesRegex(module.Refusal, "does not match"):
                module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            self.assertEqual(command.call_count, 4)

    def test_completion_never_rewrites_a_done_ticket_or_retries_unconfirmed_delivery(
        self,
    ):
        spec = importlib.util.spec_from_file_location(
            "workflow_complete_refusal_test", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from integrations.contracts import LogicalState

        ticket = module.Ticket(A, merge="b" * 40, tip="a" * 40)
        identity = module.Identity("local_tracker", "fixture", "item-1")
        options = {
            "enabled": True,
            "receiptVerifier": {
                "associationTracker": "local_tracker",
                "associationScope": "fixture",
            },
            "completionCommand": {"command": "/usr/bin/node", "args": []},
        }
        record = {"primary": module.asdict(identity), "related": []}
        path = self.repo / "delivery-input.json"
        path.write_text(
            json.dumps(
                {
                    "id": identity.item,
                    "reviewedSha": ticket.tip,
                    "landedSha": ticket.merge,
                    "review": "sha256:" + "d" * 64,
                    "verification": "sha256:" + "e" * 64,
                    "baseSha": "f" * 40,
                    "destination": "main",
                }
            )
        )
        with (
            patch.object(module, "association_options", return_value=({}, options)),
            patch.object(module, "tracker_identity", return_value=identity),
            patch.object(module, "branch_associations", return_value=[record]),
            patch("integrations.adapters.tracker_adapter"),
            patch("integrations.tracker_bindings.read_tracker_item") as read,
            patch(
                "policy.parent_completion.check_parent_completion",
                return_value=SimpleNamespace(is_denied=lambda: False),
            ),
            patch.object(
                module, "run", side_effect=module.Refusal("connection lost")
            ) as command,
            patch.object(
                module, "verify_tracker_done", side_effect=module.Refusal("unavailable")
            ),
        ):
            read.return_value = SimpleNamespace(id="item-1", state=LogicalState.DONE)
            with self.assertRaisesRegex(module.Refusal, "not In Progress"):
                module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            command.assert_not_called()
            read.return_value = SimpleNamespace(
                id="item-1", state=LogicalState.IN_PROGRESS
            )
            with self.assertRaisesRegex(module.Refusal, "outcome is unconfirmed"):
                module.complete_delivery(self.repo, ticket, path, "sha256:" + "c" * 64)
            self.assertEqual(command.call_count, 1)

    def test_finish_runs_configured_completion_only_when_readback_is_not_done(self):
        spec = importlib.util.spec_from_file_location(
            "workflow_finish_completion_test", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        ticket = module.Ticket(A, merge="b" * 40, tip="a" * 40)
        options = {
            "enabled": True,
            "receiptVerifier": {"command": "/verifier"},
            "completionCommand": {"command": "/closeout"},
        }
        with (
            patch.object(module, "active", return_value=ticket),
            patch.object(module, "source_branch", return_value="main"),
            patch.object(module, "checkout_for", return_value=self.repo),
            patch.object(module, "refresh", return_value="c" * 40),
            patch.object(module, "git", return_value=ticket.tip),
            patch.object(module, "ancestor", return_value=True),
            patch.object(module, "association_options", return_value=({}, options)),
            patch.object(module, "verify_tracker_done") as readback,
            patch.object(module, "complete_delivery") as complete,
            patch.object(module, "close_session"),
            patch.object(module, "on_branch"),
            patch.object(module, "synchronized"),
            patch.object(module, "clean") as ensure_clean,
            patch.object(module, "save") as save,
        ):
            proof = self.repo / "proof.json"
            digest = "sha256:" + "c" * 64
            proof.write_text(
                json.dumps(
                    {
                        "id": "item-1",
                        "review": "sha256:" + "d" * 64,
                        "verification": "sha256:" + "e" * 64,
                        "reviewedSha": ticket.tip,
                        "landedSha": ticket.merge,
                        "baseSha": "f" * 40,
                        "destination": "main",
                    }
                )
            )
            with self.assertRaisesRegex(module.Refusal, "Could not read"):
                module.finish(self.repo, "WORK-1", self.repo / "missing.json", digest)
            readback.side_effect = module.Refusal("not done")
            finished = module.finish(self.repo, "WORK-1", proof, digest)
            self.assertIn("WORK-1 closed", finished)
            self.assertIn("main is current", finished)
            self.assertIn(f"Offer cleanup of {A}", finished)
            complete.assert_called_once_with(self.repo, ticket, proof, digest)
            complete.reset_mock()
            readback.side_effect = None
            self.assertIn(
                "WORK-1 closed", module.finish(self.repo, "WORK-1", proof, digest)
            )
            complete.assert_not_called()
            readback.assert_called_with(
                self.repo, ticket, digest, module.delivery_input(proof)[2]
            )
            ensure_clean.side_effect = module.Refusal("dirty checkout")
            save.reset_mock()
            with self.assertRaisesRegex(module.Refusal, "dirty checkout"):
                module.finish(self.repo, "WORK-1", proof, digest)
            save.assert_not_called()
            ensure_clean.side_effect = None
            readback.side_effect = module.Refusal("delivery receipt mismatch")
            complete.side_effect = module.Refusal("not In Progress")
            with self.assertRaisesRegex(module.Refusal, "not In Progress"):
                module.finish(self.repo, "WORK-1", proof, digest)
            with self.assertRaisesRegex(module.Refusal, "both the delivery input"):
                module.finish(self.repo, "WORK-1", proof, None)

    def test_only_a_verified_current_tip_can_close_out_and_start_next(self):
        (self.repo / ".harness").mkdir()
        (self.repo / ".harness" / "settings.json").write_text("{}")
        self.git(self.repo, "add", "-f", ".harness/settings.json")
        self.commit(self.repo, "enable harness fixture")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.writer, "pull", "-q", "--ff-only", str(self.remote), "main")
        self.flow("start", A)
        tip = self.commit(self.repo, "ticket implementation")
        merge = self.commit(self.writer, "squash result")
        self.record_pr("OPEN", tip, merge)
        self.assertIn("must be merged", self.flow("closeout", "7", code=2))
        self.record_pr("MERGED", merge, merge)
        self.assertIn("current tip", self.flow("closeout", "7", code=2))
        self.record_pr("MERGED", tip, merge, base="other")
        self.assertIn("must be merged", self.flow("closeout", "7", code=2))
        self.record_pr("MERGED", tip, merge)
        self.assertIn("missing from refreshed main", self.flow("closeout", "7", code=2))
        self.assertIn(A, self.flow("start", B, code=2))
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.assertIn("Mark WORK-1 Done", self.flow("closeout", "7"))
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), merge)
        self.assertIn(A, self.flow("start", B, code=2))
        self.flow("finish", "--done", "WORK-2", code=2)
        self.assertIn("next ticket", self.flow("finish", "--done", "WORK-1"))
        self.assertEqual((self.root / "session").read_text(), "closed")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")
        self.pr.write_text(f"[{self.pr.read_text()}]")
        self.flow("start", B)
        self.assertEqual(self.git(self.repo, "rev-parse", A), tip)

    def test_linked_worktree_refreshes_main_and_closes_its_own_session(self):
        self.flow("start", A)
        main_checkout = self.root / "main checkout"
        self.git(self.repo, "worktree", "add", "-q", str(main_checkout), "main")
        self.git(
            self.repo,
            "config",
            "--local",
            "core.excludesFile",
            str(self.root / "ignore"),
        )
        (self.root / "ignore").write_text(".harness/\n")
        (self.repo / ".harness").mkdir()
        (self.repo / ".harness" / "settings.json").write_text("{}")
        tip = self.commit(self.repo, "ticket implementation")
        merge = self.commit(self.writer, "squash result")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.record_pr("MERGED", tip, merge)
        self.assertIn(str(main_checkout), self.flow("closeout", "7"))
        self.assertEqual(self.git(main_checkout, "rev-parse", "HEAD"), merge)
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), A)
        self.assertIn(
            str(main_checkout),
            self.flow("finish", "--done", "WORK-1", cwd=main_checkout),
        )
        self.assertEqual((self.root / "session").read_text(), "closed")
        self.assertEqual(self.git(main_checkout, "branch", "--show-current"), "main")

    def configured_local_tracker(self, *, shared=False, storage_format="json"):
        from scripts.integrations.local_tracker import (
            LOCAL_TRACKER_BINDINGS,
            LocalTrackerStore,
        )

        local = {"projectRoot": str(self.repo), "storageFormat": storage_format}
        if storage_format == "markdown":
            local["toolkitExecutable"] = os.environ["AGILE_BACKLOG_TOOLKIT_EXECUTABLE"]
        store = LocalTrackerStore(local)
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{category}/{key}-{slug}",
            "tracker": {
                "adapter": "local_tracker",
                **local,
                "ticketFlow": {
                    "enabled": True,
                    **(
                        {"shareAssociations": True, "associationRepository": "fixture"}
                        if shared
                        else {}
                    ),
                },
                "connection": {
                    "command": sys.executable,
                    "args": [
                        str(
                            SCRIPT.parents[1] / "integrations" / "run_local_tracker.py"
                        ),
                        "--project-root",
                        str(self.repo),
                        "--storage-format",
                        storage_format,
                        *(
                            ["--toolkit-executable", local["toolkitExecutable"]]
                            if storage_format == "markdown"
                            else []
                        ),
                    ],
                },
                "bindings": dict(LOCAL_TRACKER_BINDINGS),
            },
            "scm": {"adapter": "github"},
        }
        directory = self.repo / ".codex-workflows"
        directory.mkdir()
        (directory / "integrations.json").write_text(json.dumps(config))
        (self.repo / ".git" / "info" / "exclude").write_text(
            "/.codex-workflows/\n/.local-tracker/\n"
        )
        return store, config, directory / "integrations.json"

    def prior_trial(self, storage_format="json"):
        store, config, settings = self.configured_local_tracker(
            storage_format=storage_format
        )
        story = store.create_work_item("user_story", "Prior trial", "Original evidence")
        name = f"feature/{story.key}-abandoned-trial"
        self.flow("start", name)
        tip = self.commit(self.repo, "Prior trial implementation")
        archive = self.root / "private-archive"
        archive.mkdir(mode=0o700)
        return store, config, settings, story, name, tip, archive

    def preserve_trial(self, archive):
        preview = json.loads(self.flow("archive-trial", "--preview"))
        path = archive / "preview.json"
        path.write_text(json.dumps(preview))
        preserved = archive / "board"
        (self.repo / preview["snapshot"]["trackerRoot"]).rename(preserved)
        (self.repo / ".codex-workflows").rename(archive / "settings")
        args = (
            "archive-trial",
            "--apply",
            "--snapshot",
            str(path),
            "--approve-digest",
            preview["approvalDigest"],
            "--archived-tracker",
            str(preserved),
        )
        return preview, args, preserved

    def test_explicit_trial_archive_recovers_real_branch_start_and_native_receipt(self):
        self.check_trial_archive_and_start()

    @unittest.skipUnless(
        Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")).is_file(),
        "Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE to the released toolkit",
    )
    def test_explicit_trial_archive_recovers_real_markdown_native_start_receipt(self):
        self.check_trial_archive_and_start("markdown")

    def check_trial_archive_and_start(self, storage_format="json"):
        from hashlib import sha256

        from scripts.integrations.discovery import mapping_presets
        from scripts.integrations.gateway import handle_call
        from scripts.integrations.local_tracker import LocalTrackerStore

        store, config, settings, prior, name, tip, archive = self.prior_trial(
            storage_format
        )
        config["tracker"]["mappings"] = mapping_presets("local_tracker")
        settings.write_text(json.dumps(config))
        later = store.create_work_item(
            "user_story", "Later story used as negative proof", ""
        )
        replay = f"feature/{prior.key}-replay-trial"
        self.git(self.repo, "branch", replay, tip)
        self.git(self.repo, "switch", "-q", "main")
        before = self.git(
            self.repo, "config", "--local", "--get", "workflow.ticketFlow"
        )
        # Missing/unfinished state is still protected in ordinary Start, without abandonment approval.
        self.assertIn(
            "archive-trial", self.flow("start", f"feature/{later.key}-next", code=2)
        )
        self.assertEqual(
            self.git(self.repo, "config", "--local", "--get", "workflow.ticketFlow"),
            before,
        )
        preview, args, preserved = self.preserve_trial(archive)
        self.assertEqual(preview["snapshot"]["branches"][name], tip)
        receipt = json.loads(self.flow(*args))
        self.assertEqual(receipt["kind"], "trial-archive-confirmed")
        rename = next(
            row for row in receipt["archivedBranches"] if row["branch"] == name
        )
        self.assertEqual(
            {row["branch"] for row in receipt["archivedBranches"]}, {name, replay}
        )
        self.assertTrue(
            all(
                self.git(self.repo, "rev-parse", row["archive"]) == tip
                for row in receipt["archivedBranches"]
            )
        )
        self.assertEqual(self.git(self.repo, "rev-parse", rename["archive"]), tip)
        self.assertNotIn(
            name,
            self.git(self.repo, "branch", "--format=%(refname:short)").splitlines(),
        )
        self.assertEqual(receipt, json.loads(self.flow(*args)))
        status = json.loads(self.flow("archive-trial", "--status"))
        self.assertEqual(status["activeRecords"], [])
        self.assertEqual(status["ticketBranches"], [])
        archived = LocalTrackerStore(
            {**store.config, "projectRoot": str(archive), "root": "board"}
        )
        self.assertEqual(archived.get_work_item(prior.id).state.value, "backlog")
        self.assertEqual(
            archived.get_work_item(prior.id).description, "Original evidence"
        )

        # A new board may reuse native numeric IDs: old commits and bindings must not be revived.
        shutil.copytree(archive / "settings", self.repo / ".codex-workflows")
        fresh = LocalTrackerStore(store.config)
        story = fresh.create_work_item("user_story", "New trial", "Ready criteria")
        task = fresh.create_work_item("task", "Task", "Delivery", story.id)
        revisions = {
            kind: "sha256:" + sha256(content.encode()).hexdigest()
            for kind, content in (
                ("requirements", "REQ-1: implement the requirement"),
                ("implementation-plan", "Plan"),
                ("tech-spec", "Specification"),
            )
        }
        for kind, content in (
            ("requirements", "REQ-1: implement the requirement"),
            ("implementation-plan", "Plan"),
            ("tech-spec", "Specification"),
        ):
            fresh.publish_artifact(story.id, kind, kind, content, revisions[kind])
        # Track a real existing target so the candidate file-inventory guard is exercised.
        (self.repo / "work.txt").write_text("Existing target")
        self.git(self.repo, "add", "work.txt")
        self.commit(self.repo, "Fixture file baseline")
        self.git(self.repo, "push", "-q", "origin", "main")
        target = f"feature/{story.key}-next-trial"
        self.assertIn("Registered", self.flow("start", target))
        ready = handle_call(
            "tracker_preview_story_ready",
            {
                "ref": story.id,
                "revisions": revisions,
                "files": [{"path": "work.txt", "action": "modify"}],
                "coverage": [{"requirement": "REQ-1", "task": task.id}],
            },
            project_root=self.repo,
        )
        handle_call(
            "tracker_commit_story_ready",
            {"snapshot": ready["snapshot"], "approvalDigest": ready["approvalDigest"]},
            project_root=self.repo,
        )
        start = handle_call(
            "tracker_preview_story_start",
            {"ref": story.id, "readyRevision": ready["approvalDigest"]},
            project_root=self.repo,
        )
        decision = {"plan": start["plan"], "approvalDigest": start["approvalDigest"]}
        confirmed = handle_call(
            "tracker_commit_story_start", decision, project_root=self.repo
        )
        self.assertEqual(
            confirmed,
            handle_call("tracker_commit_story_start", decision, project_root=self.repo),
        )
        self.assertEqual(fresh.get_work_item(story.id).state.value, "in_progress")
        self.assertEqual(
            len(fresh.list_artifacts(story.id, "workflow-start-checkpoint")), 1
        )
        self.assertEqual(receipt, json.loads(self.flow(*args)))
        self.assertEqual(self.flow("key").strip(), story.key)
        self.assertEqual(self.git(self.repo, "rev-parse", rename["archive"]), tip)

    def test_trial_archive_refuses_new_unapproved_ticket_branch(self):
        _, _, _, _, name, tip, archive = self.prior_trial()
        _, args, _ = self.preserve_trial(archive)
        self.git(self.repo, "branch", "feature/STORY-9999-new-work", tip)
        self.assertIn("new ticket branch", self.flow(*args, code=2))
        self.assertEqual(self.git(self.repo, "rev-parse", name), tip)
        self.assertFalse((archive / "cwp-trial-apply-intent.json").exists())

    def test_trial_archive_new_checkout_empty_state(self):
        archive = self.root / "empty-state"
        archive.mkdir(mode=0o700)
        preview = json.loads(self.flow("archive-trial", "--preview"))
        self.assertIsNone(preview["snapshot"]["trackerRoot"])
        path = archive / "preview.json"
        path.write_text(json.dumps(preview))
        args = (
            "archive-trial",
            "--apply",
            "--snapshot",
            str(path),
            "--approve-digest",
            preview["approvalDigest"],
        )
        receipt = json.loads(self.flow(*args))
        self.assertEqual(receipt["archivedBranches"], [])
        self.assertEqual(receipt, json.loads(self.flow(*args)))
        self.assertEqual(
            json.loads(self.flow("archive-trial", "--status"))["activeRecords"], []
        )

    def test_trial_archive_rejects_open_pr_and_remote_unmerged_work(self):
        _, _, _, _, name, tip, _ = self.prior_trial()
        self.open_prs.write_text(
            json.dumps([{"headRefName": name, "url": "https://example.invalid/pr/1"}])
        )
        self.assertIn(
            "open pull request", self.flow("archive-trial", "--preview", code=2)
        )
        self.open_prs.write_text("[]")
        self.git(self.repo, "push", "-q", "origin", name)
        self.assertIn(
            "also exists on origin", self.flow("archive-trial", "--preview", code=2)
        )
        self.assertEqual(self.git(self.repo, "rev-parse", name), tip)

    def test_trial_archive_rejects_missing_old_board_item_or_binding_mismatch(self):
        from scripts.integrations.local_tracker import LocalTrackerStore

        store, _, _, prior, name, tip, archive = self.prior_trial()
        store.root.rename(archive / "old-board")
        LocalTrackerStore({"projectRoot": str(self.repo)})
        self.assertIn(
            "not proof of abandonment", self.flow("archive-trial", "--preview", code=2)
        )
        self.git(self.repo, "config", "workflow.ticketFlowLastGood", "null")
        self.assertIn(
            "bindings disagree", self.flow("archive-trial", "--preview", code=2)
        )
        self.assertEqual(self.git(self.repo, "rev-parse", name), tip)

    def test_trial_archive_rejects_wrong_approval_and_changed_preservation_before_rename(
        self,
    ):
        _, _, _, _, name, tip, archive = self.prior_trial()
        _, args, preserved = self.preserve_trial(archive)
        wrong = tuple(
            "sha256:" + "0" * 64 if arg.startswith("sha256:") else arg for arg in args
        )
        self.assertIn("snapshot or repository changed", self.flow(*wrong, code=2))
        (preserved / "changed.txt").write_text("Changed after preview")
        self.assertIn("byte-for-byte", self.flow(*args, code=2))
        self.assertEqual(self.git(self.repo, "rev-parse", name), tip)
        self.assertFalse((archive / "cwp-trial-apply-intent.json").exists())

    def test_trial_archive_recovers_interruption_after_ref_rename_and_partial_config_clear(
        self,
    ):
        _, _, _, _, name, tip, archive = self.prior_trial()
        preview, args, _ = self.preserve_trial(archive)
        # Inject a genuine process interruption at the existing Git config boundary,
        # after native intent and archive-branch rename, before all keys are cleared.
        real_git = shutil.which("git")
        self.stub(
            "git",
            f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
if sys.argv[1:] == ['config', '--local', '--unset-all', 'workflow.ticketFlowLastGood']:
    os._exit(91)
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
""",
        )
        self.flow(*args, code=2)
        intent = json.loads((archive / "cwp-trial-apply-intent.json").read_text())
        self.assertFalse((archive / "cwp-trial-apply-receipt.json").exists())
        rename = intent["archivedBranches"][0]
        self.assertEqual(rename["branch"], name)
        self.assertEqual(self.git(self.repo, "rev-parse", rename["archive"]), tip)
        (self.bin / "git").unlink()
        confirmed = json.loads(self.flow(*args))
        self.assertEqual(confirmed, intent)
        self.assertEqual(json.loads(self.flow(*args)), confirmed)
        self.assertEqual(
            json.loads(self.flow("archive-trial", "--status"))["activeRecords"], []
        )

    def test_start_binds_a_story_using_the_configured_tracker(self):
        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        story = store.create_work_item("user_story", "Story", "", feature.id)
        unrelated = store.create_work_item("feature", "Other", "")
        name = f"feature/{feature.key}-example"
        self.assertIn(
            "direct child", self.flow("start", name, "--ticket", unrelated.key, code=2)
        )
        output = self.flow("start", name, "--ticket", story.key)
        self.assertIn(f"/start-ticket {story.key}", output)
        self.assertEqual(store.get_work_item(story.id).state, "backlog")
        self.assertEqual(self.flow("key").strip(), story.key)
        record = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlow")
        )
        self.assertEqual(record["work_item"], story.key)
        registry = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketAssociations")
        )
        association = registry["associations"][0]
        self.assertEqual(association["branch"], f"refs/heads/{name}")
        self.assertEqual(association["primary"]["item"], feature.id)
        self.assertEqual(association["related"][0]["item"], story.id)
        config["tracker"]["scope"] = "different-tracker"
        config["tracker"]["connection"]["command"] = "no-read-expected"
        settings.write_text(json.dumps(config))
        self.flow("resume")
        self.assertEqual(
            registry,
            json.loads(
                self.git(self.repo, "config", "--get", "workflow.ticketAssociations")
            ),
        )

    def test_resume_requires_explicit_primary_when_scoped_claim_is_missing(self):
        store, config, settings = self.configured_local_tracker()
        hint = store.create_work_item("feature", "Branch name hint", "")
        chosen = store.create_work_item("feature", "Explicit primary", "")
        name = f"feature/{hint.key}-example"
        self.git(self.repo, "switch", "-q", "-c", name)
        self.assertIn("--primary", self.flow("resume", code=2))
        listing = self.git(self.repo, "config", "--local", "--list").lower()
        self.assertNotIn("workflow.ticketassociations=", listing)
        self.assertNotIn("workflow.ticketflow=", listing)
        self.flow("resume", "--primary", chosen.key)
        self.assertEqual(self.flow("key").strip(), chosen.key)
        recorded = json.loads(
            self.git(
                self.repo, "config", "--local", "--get", "workflow.ticketAssociations"
            )
        )
        self.assertEqual(recorded["associations"][0]["primary"]["item"], chosen.id)
        self.assertIn(
            "different recorded association",
            self.flow("resume", "--primary", hint.key, code=2),
        )
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        config["tracker"]["scope"] = "different-tracker"
        config["tracker"]["connection"]["command"] = "no-read-expected"
        settings.write_text(json.dumps(config))
        self.flow("resume")
        self.assertEqual(self.flow("key").strip(), chosen.key)

    def test_reconciling_warn_mode_archived_primary_preserves_protected_evidence(self):
        store, config, settings = self.configured_local_tracker(shared=True)
        config["tracker"]["ticketFlow"]["oneTicketMode"] = "warn"
        settings.write_text(json.dumps(config))
        hint = store.create_work_item("feature", "Legacy primary", "")
        chosen = store.create_work_item("feature", "Explicit primary", "")
        name = f"feature/{hint.key}-example"
        self.git(self.repo, "switch", "-q", "-c", name)
        self.git(self.repo, "config", "--local", "user.name", "Fixture")
        self.git(
            self.repo, "config", "--local", "user.email", "fixture@example.invalid"
        )
        revision = self.git(self.repo, "rev-parse", "HEAD")
        legacy = {"branch": name, "primary_key": hint.key, "merge": "", "tip": ""}
        other = json.dumps(
            {"branch": B, "primary_key": "WORK-2", "merge": "", "tip": ""}
        )
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", other)

        def set_archive(record):
            return self.git(
                self.repo,
                "config",
                "--local",
                "workflow.ticketFlowRecords",
                json.dumps({name: record}),
            )

        for evidence in (
            {"work_item": "STORY-1"},
            {"merge": revision, "tip": revision},
        ):
            with self.subTest(evidence=evidence):
                archived = {**legacy, **evidence}
                set_archive(archived)
                self.assertIn(
                    "saved child or delivery evidence",
                    self.flow("resume", "--primary", chosen.key, code=2),
                )
                self.assertEqual(
                    self.git(
                        self.repo, "config", "--local", "--get", "workflow.ticketFlow"
                    ),
                    other,
                )
                self.assertEqual(
                    json.loads(
                        self.git(
                            self.repo,
                            "config",
                            "--local",
                            "--get",
                            "workflow.ticketFlowRecords",
                        )
                    )[name],
                    archived,
                )
                self.assertEqual(
                    self.git(
                        self.repo,
                        "ls-remote",
                        "--refs",
                        "origin",
                        "refs/heads/workflow-ticket-associations",
                    ),
                    "",
                )
                self.assertNotIn(
                    "workflow.ticketassociations=",
                    self.git(self.repo, "config", "--local", "--list").lower(),
                )

        set_archive(legacy)
        self.flow("resume", "--primary", chosen.key)
        self.assertEqual(self.flow("key").strip(), chosen.key)
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        set_archive(legacy)
        self.flow("resume")
        self.assertEqual(self.flow("key").strip(), chosen.key)

    def test_shared_claim_rereads_after_conflicts_and_a_lost_push_response(self):
        spec = importlib.util.spec_from_file_location("workflow_ticket_flow", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from ticket_flow_associations import (
            SHARED,
            Association,
            Identity,
            claim_shared,
            read_shared,
        )

        self.git(self.writer, "remote", "add", "origin", str(self.remote))
        for checkout in (self.repo, self.writer):
            self.git(checkout, "config", "--local", "user.name", "Fixture")
            self.git(
                checkout, "config", "--local", "user.email", "fixture@example.invalid"
            )

        def invoke(checkout, *args, input=None):
            return module.run(checkout, "git", *args, input=input).stdout.strip()

        def send(checkout, *args):
            try:
                invoke(checkout, *args)
            except module.Refusal as error:
                return str(error)
            return None

        def local(*args, **kwargs):
            return invoke(self.repo, *args, **kwargs)

        def remote(*args, **kwargs):
            return invoke(self.writer, *args, **kwargs)

        first = Identity("local_tracker", "scope", "WORK-1")
        second = Identity("local_tracker", "scope", "WORK-2")
        primary = Association("fixture", f"refs/heads/{A}", "refs/heads/main", first)
        independent = Association(
            "fixture", f"refs/heads/{B}", "refs/heads/main", second
        )
        attempts = []

        def race(*args):
            attempts.append(args)
            if len(attempts) == 1:
                claim_shared(
                    remote,
                    lambda *push: send(self.writer, *push),
                    read_shared(remote),
                    independent,
                )
                return send(self.repo, *args)
            self.assertIsNone(send(self.repo, *args))
            return "Push connection closed after receiving objects."

        records = claim_shared(local, race, read_shared(local), primary)
        self.assertEqual(records, read_shared(local).records)
        self.assertEqual(set(records), {primary, independent})
        self.assertEqual(len(attempts), 2)
        for args in attempts:
            self.assertEqual(args[:2], ("push", "origin"))
            self.assertRegex(args[2], rf"^[0-9a-f]+:{SHARED}$")

        third = Identity("local_tracker", "scope", "WORK-3")
        winner = Association(
            "fixture", "refs/heads/feature/WORK-3-winner", "refs/heads/main", third
        )
        loser = Association(
            "fixture", "refs/heads/feature/WORK-3-loser", "refs/heads/main", third
        )

        def lose_race(*args):
            claim_shared(
                remote,
                lambda *push: send(self.writer, *push),
                read_shared(remote),
                winner,
            )
            return send(self.repo, *args)

        with self.assertRaisesRegex(ValueError, "already associated.*winner"):
            claim_shared(local, lose_race, read_shared(local), loser)
        self.assertEqual(
            set(read_shared(local).records), {primary, independent, winner}
        )

        pushes = []
        with self.assertRaisesRegex(ValueError, "publication.*retry"):
            claim_shared(
                local,
                lambda *args: pushes.append(args) or "Remote read-only.",
                read_shared(local),
                Association(
                    "fixture",
                    "refs/heads/feature/WORK-4-new",
                    "refs/heads/main",
                    Identity("local_tracker", "scope", "WORK-4"),
                ),
            )
        self.assertEqual(len(pushes), 3)
        self.assertEqual(
            set(read_shared(local).records), {primary, independent, winner}
        )

    def test_interrupted_shared_claim_restores_related_and_scoped_primary(self):
        store, config, settings = self.configured_local_tracker(shared=True)
        primary = store.create_work_item("feature", "Primary", "")
        child = store.create_work_item("user_story", "Child", "", primary.id)
        name = f"feature/{primary.key}-primary"
        self.git(self.repo, "config", "--local", "user.name", "Fixture")
        self.git(
            self.repo, "config", "--local", "user.email", "fixture@example.invalid"
        )
        self.flow("start", name, "--related", child.key)
        registry_key = "workflow.ticketAssociations"
        first_registry = self.git(self.repo, "config", "--local", "--get", registry_key)
        self.git(
            self.repo,
            "config",
            "--local",
            registry_key,
            '{"version":1,"associations":[]}',
        )
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        config["tracker"].update(scope="changed")
        config["tracker"]["connection"]["command"] = "no-read-expected"
        settings.write_text(json.dumps(config))
        self.flow("resume")
        self.assertEqual(
            self.git(self.repo, "config", "--local", "--get", registry_key),
            first_registry,
        )
        self.assertEqual(self.flow("key").strip(), primary.key)
        config["tracker"].pop("scope")
        config["tracker"]["connection"]["command"] = sys.executable
        settings.write_text(json.dumps(config))
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        self.git(self.repo, "switch", "-q", "main")
        self.flow("start", f"feature/{child.key}-independent")
        registered = json.loads(
            self.git(self.repo, "config", "--local", "--get", registry_key)
        )
        self.assertEqual(
            {record["primary"]["item"] for record in registered["associations"]},
            {primary.id, child.id},
        )

    def test_start_without_naming_rule_uses_explicit_primary_and_selected_child(self):
        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        story = store.create_work_item("user_story", "Story", "", feature.id)
        config["branchTemplate"] = ""
        settings.write_text(json.dumps(config))
        name = "accessibility-updates"
        self.assertIn("--primary", self.flow("start", name, code=2))
        self.flow("match-branch-name", name, code=2)
        self.flow("start", name, "--primary", feature.key, "--ticket", story.key)
        self.assertEqual(self.flow("branch-key", name).strip(), feature.key)
        self.assertEqual(self.flow("key").strip(), story.key)
        self.flow("pause", "--next", "Continue the Story")
        self.assertIn(
            "paused", self.flow("start", "other-ticket", "--primary", story.key, code=2)
        )
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        self.assertIn("Continue the Story", self.flow("resume"))
        self.assertEqual(self.flow("key").strip(), story.key)

    def test_removing_naming_rule_preserves_existing_scoped_association(self):
        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        name = f"feature/{feature.key}-example"
        self.flow("start", name)
        key = "workflow.ticketAssociations"
        old = json.loads(self.git(self.repo, "config", "--local", "--get", key))
        old["associations"][0].pop("primary_key")
        self.git(self.repo, "config", "--local", key, json.dumps(old))
        self.git(self.repo, "config", "--local", "workflow.ticketFlow", "null")
        config["branchTemplate"] = ""
        settings.write_text(json.dumps(config))
        self.flow("resume")
        self.assertEqual(self.flow("key").strip(), feature.key)
        self.assertEqual(
            json.loads(self.git(self.repo, "config", "--local", "--get", key)), old
        )

    def test_branch_warning_still_requires_verified_identity(self):
        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        name = "accessibility-updates"
        self.assertIn(
            "convention", self.flow("start", name, "--primary", feature.key, code=2)
        )
        config["tracker"]["ticketFlow"]["branchMode"] = "warn"
        settings.write_text(json.dumps(config))
        self.assertIn("--primary", self.flow("start", name, code=2))
        output = self.flow("start", name, "--primary", feature.key)
        self.assertIn("Warning:", output)
        self.assertEqual(self.flow("key").strip(), feature.key)
        config["tracker"]["ticketFlow"]["branchMode"] = "block"
        settings.write_text(json.dumps(config))
        self.flow("check-branch", name)

    def test_pr_title_rule_can_warn_or_be_removed(self):
        _, config, settings = self.configured_local_tracker()
        options = config["tracker"]["ticketFlow"]
        options["prTitleTemplate"] = "{key}: {title}"
        settings.write_text(json.dumps(config))
        args = ("check-pr-title", "--key", "WORK-1", "--title", "Descriptive title")
        self.assertIn("convention", self.flow(*args, code=2))
        options["prTitleMode"] = "warn"
        settings.write_text(json.dumps(config))
        self.assertIn("Warning:", self.flow(*args))
        options["prTitleTemplate"] = ""
        settings.write_text(json.dumps(config))
        self.assertNotIn("Warning:", self.flow(*args))

    def test_story_start_uses_selected_scoped_identity_instead_of_name(self):
        scripts = str(SCRIPT.parents[1])
        sys.path.insert(0, scripts)
        self.addCleanup(sys.path.remove, scripts)
        from scripts.integrations.adapters import tracker_adapter
        from scripts.integrations.config import load_config
        from scripts.integrations.contracts import IntegrationError
        from scripts.integrations.story_ready import _branch

        store, config, settings = self.configured_local_tracker()
        feature = store.create_work_item("feature", "Feature", "")
        story = store.create_work_item("user_story", "Selected", "", feature.id)
        other = store.create_work_item("user_story", "Related", "", feature.id)
        name = f"feature/{feature.key}-example"
        self.flow("start", name, "--ticket", story.key, "--related", other.key)
        loaded = load_config(self.repo)
        self.assertEqual(
            _branch(loaded, story.key, story.id, tracker_adapter(loaded.tracker)), name
        )
        with self.assertRaisesRegex(IntegrationError, "selected Story"):
            _branch(loaded, other.key, other.id, tracker_adapter(loaded.tracker))
        config["tracker"]["scope"] = "another-project"
        settings.write_text(json.dumps(config))
        changed = load_config(self.repo)
        with self.assertRaisesRegex(IntegrationError, "configured tracker differs"):
            _branch(changed, story.key, story.id, tracker_adapter(changed.tracker))

    def test_selecting_a_story_preserves_the_branch_and_cannot_be_replaced(self):
        self.flow("start", A)
        spec = importlib.util.spec_from_file_location("workflow_ticket_flow", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        with patch.object(module, "associated_ticket", return_value="STORY-1"):
            self.assertIn("STORY-1", module.select_ticket(self.repo, "STORY-1"))
            with self.assertRaises(module.Refusal):
                module.select_ticket(self.repo, "STORY-2")
        self.assertEqual(module.current(self.repo).key, "STORY-1")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), A)

    def test_verified_delivery_closes_the_selected_story_not_its_parent(self):
        self.flow("start", A)
        current = json.loads(
            self.git(self.repo, "config", "--get", "workflow.ticketFlow")
        )
        self.git(
            self.repo,
            "config",
            "workflow.ticketFlow",
            json.dumps({**current, "work_item": "STORY-1"}),
        )
        tip = self.commit(self.repo, "story implementation")
        merge = self.commit(self.writer, "story delivery")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.record_pr("MERGED", tip, merge)
        self.assertIn("Mark STORY-1 Done", self.flow("closeout", "7"))
        self.flow("finish", "--done", "WORK-1", code=2)
        self.assertIn("STORY-1 closed", self.flow("finish", "--done", "STORY-1"))

    def test_merge_guard_accepts_only_the_active_branch(self):
        self.flow("start", A)
        self.record_pr("OPEN", self.git(self.repo, "rev-parse", A), "")
        self.flow("guard-merge", "7")
        self.record_pr("OPEN", self.git(self.repo, "rev-parse", A), "", base="other")
        self.assertIn(A, self.flow("guard-merge", "8", code=2))
        self.assertIn("PR number", self.flow("guard-merge", code=2))
