import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.discovery import mapping_presets
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS, LocalTrackerStore
from scripts.integrations.run_local_tracker import handle_call as provider_call
from scripts.integrations.story_ready import digest, ready_checkpoint_request


class LocalStoryCheckpointTest(unittest.TestCase):
    storage_format = "json"
    toolkit = ""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "lib").mkdir()
        (self.root / "lib/work.ts").write_text("// Existing target.\n")
        self.tracker = {
            "adapter": "local_tracker",
            "projectRoot": str(self.root),
            "storageFormat": self.storage_format,
        }
        if self.storage_format == "markdown":
            self.tracker["toolkitExecutable"] = self.toolkit
        self.store = LocalTrackerStore(self.tracker)
        self.story = self.store.create_work_item("user_story", "Story", "Criteria")
        task = self.store.create_work_item("task", "Task", "", self.story.id)
        revisions = {}
        for kind, content in (
            ("requirements", "REQ-1: implement the requirement"),
            ("implementation-plan", "Plan"),
            ("tech-spec", "Specification " + "x" * 50000),
        ):
            revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            self.store.publish_artifact(self.story.id, kind, kind, content, revision)
            revisions[kind] = revision
        config = self.root / ".codex-workflows" / "integrations.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{category}/{key}-{slug}",
                    "tracker": {
                        **self.tracker,
                        "connection": {
                            "command": sys.executable,
                            "args": [
                                str(
                                    Path(__file__).resolve().parents[1]
                                    / "scripts/integrations/run_local_tracker.py"
                                ),
                                "--project-root",
                                str(self.root),
                                "--storage-format",
                                self.storage_format,
                                *(
                                    ["--toolkit-executable", self.toolkit]
                                    if self.storage_format == "markdown"
                                    else []
                                ),
                            ],
                        },
                        "bindings": LOCAL_TRACKER_BINDINGS,
                        "mappings": mapping_presets("local_tracker"),
                    },
                    "scm": {
                        "adapter": "github",
                        "connection": {"command": "true", "args": []},
                    },
                }
            )
        )
        self.ready_args = {
            "ref": self.story.id,
            "revisions": revisions,
            "files": [{"path": "lib/work.ts", "action": "modify"}],
            "coverage": [{"requirement": "REQ-1", "task": task.id}],
        }

    def call(self, name, args):
        return handle_call(name, args, project_root=self.root)

    def ready_preview(self):
        return self.call("tracker_preview_story_ready", self.ready_args)

    def commit_ready(self, preview):
        return self.call(
            "tracker_commit_story_ready",
            {
                "snapshot": preview["snapshot"],
                "approvalDigest": preview["approvalDigest"],
            },
        )

    def test_gateway_ready_and_branch_bound_start_with_large_spec_and_replay(self):
        preview = self.ready_preview()
        ready = self.commit_ready(preview)
        self.assertEqual(ready, self.commit_ready(preview))
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "ready")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        branch = f"user-story/{self.story.key}-story"
        subprocess.run(
            ["git", "-C", str(self.root), "checkout", "-qb", branch], check=True
        )
        exact_ready = {"ref": self.story.id, "readyRevision": preview["approvalDigest"]}
        ready_evidence = self.call("tracker_verify_story_ready", exact_ready)
        plan = self.call("tracker_preview_story_start", exact_ready)
        args = {"plan": plan["plan"], "approvalDigest": plan["approvalDigest"]}
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "symbolic-ref",
                "HEAD",
                "refs/heads/user-story/OTHER-story",
            ],
            check=True,
        )
        with self.assertRaises(IntegrationError):
            self.call("tracker_commit_story_start", args)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "ready")
        self.assertEqual(
            self.call("tracker_verify_story_ready", exact_ready), ready_evidence
        )
        self.assertEqual(
            self.store.list_artifacts(self.story.id, "workflow-start-checkpoint"), []
        )
        # Repair only the Git branch obstruction; the existing native Ready
        # receipt and original Start approval remain authoritative.
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "symbolic-ref",
                "HEAD",
                f"refs/heads/{branch}",
            ],
            check=True,
        )
        self.assertEqual(
            self.call("tracker_verify_story_ready", exact_ready), ready_evidence
        )
        self.assertEqual(self.call("tracker_preview_story_start", exact_ready), plan)
        result = self.call("tracker_commit_story_start", args)
        self.assertEqual(result, self.call("tracker_commit_story_start", args))
        self.assertEqual(result["branch"], branch)
        self.assertEqual(
            self.store.get_work_item(self.story.id).state.value, "in_progress"
        )
        self.assertEqual(
            len(self.store.list_artifacts(self.story.id, "workflow-start-checkpoint")),
            1,
        )

    def test_second_ready_receipt_with_lower_revision_is_current(self):
        first = self.ready_preview()
        self.commit_ready(first)
        candidate = self.ready_preview()
        for number in range(1000):
            files = [{"path": f"lib/work-{number}.ts", "action": "modify"}]
            snapshot = {**candidate["snapshot"], "files": files}
            if digest(snapshot) < first["approvalDigest"]:
                (self.root / files[0]["path"]).write_text("// Existing target.\n")
                self.ready_args = {**self.ready_args, "files": files}
                break
        else:
            self.fail("Could not construct a lower Ready revision")
        second = self.ready_preview()
        self.assertLess(second["approvalDigest"], first["approvalDigest"])
        self.commit_ready(second)
        self.assertEqual(
            self.commit_ready(second)["approvalDigest"], second["approvalDigest"]
        )
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        branch = f"user-story/{self.story.key}-story"
        subprocess.run(
            ["git", "-C", str(self.root), "checkout", "-qb", branch], check=True
        )
        plan = self.call(
            "tracker_preview_story_start",
            {"ref": self.story.id, "readyRevision": second["approvalDigest"]},
        )
        result = self.call(
            "tracker_commit_story_start",
            {"plan": plan["plan"], "approvalDigest": plan["approvalDigest"]},
        )
        self.assertEqual(result["readyRevision"], second["approvalDigest"])

    def test_changed_approval_and_evidence_are_rejected(self):
        preview = self.ready_preview()
        with self.assertRaises(IntegrationError):
            self.commit_ready({**preview, "approvalDigest": "sha256:" + "0" * 64})
        self.store.update_work_item(self.story.id, {"description": "changed"})
        with self.assertRaises(IntegrationError):
            self.commit_ready(preview)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "backlog")
        self.assertEqual(
            self.store.list_artifacts(self.story.id, "workflow-ready-checkpoint"), []
        )

    def test_provider_denies_missing_or_mismatched_grant(self):
        preview = self.ready_preview()
        scope = self.store.checkpoint_scope()
        request = ready_checkpoint_request(
            preview["snapshot"], preview["approvalDigest"], scope["scope"]
        )
        for grant in (
            None,
            json.dumps({"destination": "wrong", "requestDigest": digest(request)}),
            json.dumps(
                {
                    "destination": scope["destination"],
                    "requestDigest": digest({**request, "ref": "wrong"}),
                }
            ),
        ):
            env = {} if grant is None else {"CWP_LOCAL_STORY_CHECKPOINT_GRANT": grant}
            with (
                self.subTest(grant=grant is not None),
                patch.dict(os.environ, env, clear=True),
                self.assertRaises(IntegrationError),
            ):
                provider_call(
                    "commit_story_checkpoint", {"request": request}, self.store
                )
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "backlog")

    def test_interrupted_ready_transaction_recovers_on_read_and_replay(self):
        from scripts.integrations import board_files

        preview = self.ready_preview()
        scope = self.store.checkpoint_scope()
        request = ready_checkpoint_request(
            preview["snapshot"], preview["approvalDigest"], scope["scope"]
        )
        original = board_files.apply_edits

        def interrupted(root, edits):
            original(root, edits[:1])
            raise RuntimeError("interrupted")

        with (
            patch.object(board_files, "apply_edits", interrupted),
            self.assertRaises(RuntimeError),
        ):
            self.store.commit_story_checkpoint(request)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "ready")
        self.assertEqual(self.commit_ready(preview)["kind"], "story-ready-confirmed")
        self.assertEqual(
            len(self.store.list_artifacts(self.story.id, "workflow-ready-checkpoint")),
            1,
        )

    def test_ordinary_provider_writes_cannot_forge_story_checkpoints(self):
        for kind in (
            "workflow-ready-checkpoint",
            "workflow-start-checkpoint",
            "workflow-delivery-checkpoint",
        ):
            with self.subTest(kind=kind), self.assertRaises(IntegrationError):
                self.store.publish_artifact(
                    self.story.id, kind, "forged", "{}", "revision"
                )
        with self.assertRaises(IntegrationError):
            self.store.transition_work_item(self.story.id, "ready")
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "backlog")

    def test_mismatched_bundled_transport_is_rejected_before_preview(self):
        config = self.root / ".codex-workflows" / "integrations.json"
        value = json.loads(config.read_text())
        value["tracker"]["root"] = ".different-board"
        config.write_text(json.dumps(value))
        with self.assertRaises(IntegrationError):
            self.ready_preview()
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "backlog")

    def test_locked_start_rechecks_selection(self):
        from scripts.integrations.story_ready import start_request

        preview = self.ready_preview()
        self.commit_ready(preview)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        branch = f"user-story/{self.story.key}-story"
        subprocess.run(
            ["git", "-C", str(self.root), "checkout", "-qb", branch], check=True
        )
        start = self.call(
            "tracker_preview_story_start",
            {"ref": self.story.id, "readyRevision": preview["approvalDigest"]},
        )
        request = start_request(start["plan"], start["approvalDigest"])
        other = self.store.create_work_item("user_story", "Other", "Criteria")
        with (
            patch(
                "scripts.integrations.story_ready.scoped_branch_item",
                return_value=other,
            ),
            self.assertRaises(IntegrationError),
        ):
            self.store.commit_story_checkpoint(request)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "ready")
        self.assertEqual(
            self.store.list_artifacts(self.story.id, "workflow-start-checkpoint"), []
        )

    def test_changed_scope_is_rejected(self):
        preview = self.ready_preview()
        config = self.root / ".codex-workflows" / "integrations.json"
        value = json.loads(config.read_text())
        value["tracker"]["root"] = ".another-tracker"
        config.write_text(json.dumps(value))
        with self.assertRaises(IntegrationError):
            self.commit_ready(preview)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "backlog")


@unittest.skipUnless(
    Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")).is_file(),
    "Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE to the released toolkit",
)
class LocalMarkdownStoryCheckpointTest(LocalStoryCheckpointTest):
    storage_format = "markdown"
    toolkit = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")

    def test_keyed_create_replay(self):
        key = "a" * 64
        first = self.store.create_work_item(
            "user_story", "Keyed", "Exact body", request_key=key
        )
        second = self.store.create_work_item(
            "user_story", "Keyed", "Exact body", request_key=key
        )
        self.assertEqual(first.id, second.id)
        self.assertEqual(self.store.find_create_request(key).id, first.id)
        with self.assertRaises(IntegrationError):
            self.store.create_work_item(
                "user_story", "Different", "Exact body", request_key=key
            )

    def test_markdown_guarded_delivery_checks_local_dod_and_exact_snapshot(self):
        from scripts.integrations.config import load_config
        from scripts.integrations.story_delivery import _snapshot, delivery_request
        from scripts.integrations.story_ready import checkpoint_kinds

        preview = self.ready_preview()
        self.commit_ready(preview)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        branch = f"user-story/{self.story.key}-story"
        subprocess.run(
            ["git", "-C", str(self.root), "checkout", "-qb", branch], check=True
        )
        plan = self.call(
            "tracker_preview_story_start",
            {"ref": self.story.id, "readyRevision": preview["approvalDigest"]},
        )
        self.call(
            "tracker_commit_story_start",
            {"plan": plan["plan"], "approvalDigest": plan["approvalDigest"]},
        )
        task = self.store.list_children(self.story.id)[0]
        task_path, _ = self.store._find_record(task.id)

        def reviewed(path):
            path.write_text(
                path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Reviewed local evidence",
                )
            )

        reviewed(task_path)
        self.store.transition_work_item(task.id, "done")
        # Synthetic verification/review evidence exercises the real native store
        # validator. This is not SCM shipping or production review evidence.
        sha = "a" * 40
        verification = json.dumps(
            {"id": self.story.id, "revision": sha, "result": "passed"}
        )
        vr = "sha256:" + hashlib.sha256(verification.encode()).hexdigest()
        review = json.dumps(
            {
                "id": self.story.id,
                "revision": sha,
                "verification": vr,
                "decision": "accepted",
            }
        )
        rr = "sha256:" + hashlib.sha256(review.encode()).hexdigest()
        self.store.publish_artifact(
            self.story.id,
            "implementation-verification",
            "Test evidence",
            verification,
            vr,
        )
        self.store.publish_artifact(
            self.story.id, "requirements-review", "Test review", review, rr
        )
        parent_review = json.dumps(
            {
                "id": self.story.id,
                "decision": "accepted",
                "acceptanceCriteria": {
                    "descriptionRevision": "sha256:"
                    + hashlib.sha256(self.story.description.encode()).hexdigest(),
                    "decision": "accepted",
                },
            }
        )
        self.store.publish_artifact(
            self.story.id,
            "parent-acceptance-review",
            "Synthetic parent review",
            parent_review,
            "sha256:" + hashlib.sha256(parent_review.encode()).hexdigest(),
        )
        scope = self.store.checkpoint_scope()
        proposal = _snapshot(
            {
                "id": self.story.id,
                "review": rr,
                "verification": vr,
                "reviewedSha": sha,
                "baseSha": "b" * 40,
                "landedSha": "c" * 40,
                "destination": "refs/heads/main",
                "pullRequest": {"id": "7", "sourceRef": f"refs/heads/{branch}"},
            },
            self.store.get_work_item(self.story.id),
            tuple(self.store.list_children(self.story.id)),
            tuple(self.store.list_artifacts(self.story.id)),
            scope,
            {
                "projectRevision": digest(str(self.root)),
                "scopeRevision": digest("test-scope"),
                "checkpointKinds": checkpoint_kinds(load_config(self.root)),
                "landing": {"scope": scope["scope"]},
            },
        )
        request = delivery_request(proposal, digest(proposal))
        with self.assertRaises(IntegrationError):
            self.store.commit_delivery(request)
        self.assertEqual(
            self.store.get_work_item(self.story.id).state.value, "in_progress"
        )
        path, _ = self.store._find_record(self.story.id)
        reviewed(path)
        with self.assertRaises(IntegrationError):
            self.store.commit_delivery({**request, "expectedScope": "wrong"})
        result = self.store.commit_delivery(request)
        self.assertEqual(result["id"], self.story.id)
        self.assertEqual(self.store.get_work_item(self.story.id).state.value, "done")
        self.assertEqual(
            len(
                self.store.list_artifacts(self.story.id, "workflow-delivery-checkpoint")
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()
