"""Ticket flow against disposable Git repositories and stub host boundaries."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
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

    def test_start_pulls_latest_main_and_refuses_another_worktree(self):
        updated = self.commit(self.writer, "remote update")
        self.git(self.writer, "push", "-q", str(self.remote), "main")
        self.flow("start", A)
        self.assertEqual(self.git(self.repo, "rev-parse", A), updated)
        other = self.root / "second checkout"
        self.git(self.repo, "worktree", "add", "-q", str(other), "main")
        self.assertIn(A, self.flow("start", B, cwd=other, code=2))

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
        tip = self.commit(self.repo, "source work")
        self.git(self.repo, "switch", "-c", "combined")
        head = self.commit(self.repo, "later reviewed work")
        self.git(self.repo, "switch", "main")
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
        self.flow("start", B)

    def test_start_resumes_existing_remote_branch_instead_of_replacing_its_base(self):
        self.git(self.writer, "switch", "-c", A)
        self.commit(self.writer, "remote work")
        self.git(self.writer, "push", "-q", str(self.remote), A)
        self.assertIn("already exists on origin", self.flow("start", A, code=2))
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "main")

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

    def test_start_binds_a_story_using_the_configured_tracker(self):
        from scripts.integrations.local_tracker import (
            LOCAL_TRACKER_BINDINGS,
            LocalTrackerStore,
        )

        store = LocalTrackerStore({"projectRoot": str(self.repo)})
        feature = store.create_work_item("feature", "Feature", "")
        story = store.create_work_item("user_story", "Story", "", feature.id)
        unrelated = store.create_work_item("feature", "Other", "")
        config = {
            "schemaVersion": 1,
            "branchTemplate": "{category}/{key}-{slug}",
            "tracker": {
                "adapter": "local_tracker",
                "connection": {
                    "command": sys.executable,
                    "args": [
                        str(
                            SCRIPT.parents[1] / "integrations" / "run_local_tracker.py"
                        ),
                        "--project-root",
                        str(self.repo),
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
