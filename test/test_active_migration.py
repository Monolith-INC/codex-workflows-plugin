import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.installer.bootstrap import DEFAULT_MARKDOWN_LANES
from scripts.installer.native_board import select
from scripts.integrations.active_migration import MIGRATION_KIND, apply, preview
from scripts.integrations.contracts import IntegrationError
from scripts.integrations.discovery import mapping_presets
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS, LocalTrackerStore

TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")
PROVIDER = (
    Path(__file__).resolve().parents[1] / "scripts/integrations/run_local_tracker.py"
)


@unittest.skipUnless(Path(TOOLKIT).is_file(), "Use the released Toolkit")
class ActiveMigrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "lib").mkdir()
        (self.root / "lib/work.ts").write_text("// Existing target.\n")
        self.old_ref = "b36e4594-a951-4563-9cab-75d54c63e046"
        self.task_ref = "18f5bc03-7839-4b91-b0ea-287942e94bf2"
        self.breakdown_ref = "b037f4a8-e49c-4af9-a54b-25909142a8ce"
        self.git("init", "-q")
        (self.root / ".gitignore").write_text(
            ".source-board/\nTickets/\n.codex-workflows/\n"
        )
        self.git("add", ".gitignore", "lib/work.ts")
        self.git(
            "-c",
            "user.name=Migration Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        self.branch = f"user-story/{self.old_ref}-story"
        self.git("checkout", "-qb", self.branch)
        self.old = LocalTrackerStore(
            {"projectRoot": str(self.root), "root": ".source-board"}
        )
        self.target = LocalTrackerStore(
            {
                "projectRoot": str(self.root),
                "root": "Tickets",
                "storageFormat": "markdown",
                "toolkitExecutable": TOOLKIT,
                "lanes": DEFAULT_MARKDOWN_LANES,
            }
        )
        self.configure(".source-board", "json")
        story = self.old.create_work_item("user_story", "Story", "Original criteria")
        task = self.old.create_work_item(
            "task", "Delivery", "Delivery description", story.id
        )
        done = self.old.create_work_item(
            "task",
            "Breakdown",
            "---\ntask_role: breakdown\n---\n\n# Breakdown\n\nRecord completion of the story breakdown.",
            story.id,
        )
        # Seed stable historic UUIDs before enforcing genuinely native Ready and Start.
        mapping = {
            story.id: self.old_ref,
            task.id: self.task_ref,
            done.id: self.breakdown_ref,
        }
        for path, record in self.old._records():
            record = {
                **record,
                "id": mapping[record["id"]],
                "key": mapping[record["id"]],
                "parentId": mapping.get(record["parentId"]),
            }
            path.write_text(json.dumps(record))
        self.old.transition_work_item(self.breakdown_ref, "in_progress")
        self.old.transition_work_item(self.breakdown_ref, "done")
        revisions = {}
        for kind, content in (
            ("requirements", "REQ-1: deliver"),
            ("implementation-plan", "Plan"),
            ("tech-spec", "Spec"),
        ):
            revisions[kind] = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            self.old.publish_artifact(
                self.old_ref, kind, kind, content, revisions[kind]
            )
        ready = self.call(
            "tracker_preview_story_ready",
            {
                "ref": self.old_ref,
                "revisions": revisions,
                "files": [{"path": "lib/work.ts", "action": "modify"}],
                "coverage": [{"requirement": "REQ-1", "task": self.task_ref}],
            },
        )
        self.ready_revision = ready["approvalDigest"]
        self.call(
            "tracker_commit_story_ready",
            {"snapshot": ready["snapshot"], "approvalDigest": self.ready_revision},
        )
        start = self.call(
            "tracker_preview_story_start",
            {"ref": self.old_ref, "readyRevision": self.ready_revision},
        )
        self.call(
            "tracker_commit_story_start",
            {"plan": start["plan"], "approvalDigest": start["approvalDigest"]},
        )

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True)

    def configure(self, root, format):
        path = self.root / ".codex-workflows" / "integrations.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{category}/{key}-{slug}",
                    "tracker": {
                        "adapter": "local_tracker",
                        "root": root,
                        "storageFormat": format,
                        **(
                            {"toolkitExecutable": TOOLKIT}
                            if format == "markdown"
                            else {}
                        ),
                        "bindings": LOCAL_TRACKER_BINDINGS,
                        "mappings": mapping_presets("local_tracker"),
                        "connection": {
                            "command": sys.executable,
                            "args": [
                                str(PROVIDER),
                                "--project-root",
                                str(self.root),
                                "--root",
                                root,
                                "--storage-format",
                                format,
                                *(
                                    ["--toolkit-executable", TOOLKIT]
                                    if format == "markdown"
                                    else []
                                ),
                            ],
                        },
                    },
                    "scm": {
                        "adapter": "github",
                        "connection": {"command": "true", "args": []},
                    },
                }
            )
        )

    def call(self, name, args):
        return handle_call(name, args, project_root=self.root)

    def test_native_handover_and_resume(self):
        before = self.target.markdown_snapshot()
        draft = self.target.root / self.target.lanes["ready"] / "unmanaged-draft.md"
        draft.write_text("# Preserve this draft\n")
        initial = preview(self.target, self.old_ref)
        self.assertEqual(initial, preview(self.target, self.old_ref))
        self.assertEqual(self.target.markdown_snapshot(), before)
        with self.assertRaises(IntegrationError):
            apply(self.target, self.old_ref, "sha256:" + "0" * 64)
        self.assertEqual(self.target.markdown_snapshot(), before)
        # Even a byte-only source change invalidates the bound migration.
        source_path, _ = self.old._find_record(self.old_ref)
        original = source_path.read_bytes()
        source_path.write_bytes(original + b"\n")
        with self.assertRaises(IntegrationError):
            apply(self.target, self.old_ref, initial["approvalDigest"])
        source_path.write_bytes(original)
        self.assertEqual(self.target.markdown_snapshot(), before)
        migrated = apply(self.target, self.old_ref, initial["approvalDigest"])
        self.assertEqual(source_path.read_bytes(), original)
        self.assertEqual(draft.read_text(), "# Preserve this draft\n")
        self.assertEqual(
            migrated, apply(self.target, self.old_ref, initial["approvalDigest"])
        )
        self.assertEqual(
            self.old.get_work_item(self.old_ref).state.value, "in_progress"
        )
        self.assertEqual(
            self.target.get_work_item(self.breakdown_ref).state.value, "done"
        )
        self.assertEqual(len(self.target.list_children(migrated["id"])), 2)
        self.assertEqual(self.target.get_work_item(self.old_ref).id, migrated["id"])
        self.assertEqual(
            len(self.target.list_artifacts(migrated["id"], MIGRATION_KIND)), 1
        )
        with self.assertRaises(IntegrationError):
            self.target.publish_artifact(
                migrated["id"], MIGRATION_KIND, "forged", "fake", "1"
            )
        current = self.root / ".codex-workflows/integrations.json"
        source_config = current.read_bytes()
        with self.assertRaises(IntegrationError):
            select(self.root, PROVIDER.parents[2], TOOLKIT, apply=True)
        self.assertEqual(current.read_bytes(), source_config)
        selection = select(
            self.root,
            PROVIDER.parents[2],
            TOOLKIT,
            apply=False,
            migration=initial["approvalDigest"],
        )
        self.assertEqual(selection["state"], "migration-ready")
        self.assertEqual(current.read_bytes(), source_config)
        selected = select(
            self.root,
            PROVIDER.parents[2],
            TOOLKIT,
            apply=True,
            migration=initial["approvalDigest"],
        )
        self.assertEqual(selected["story"]["id"], migrated["id"])
        self.assertNotIn(
            "checkpointConnection", json.loads(current.read_text())["tracker"]
        )
        verified = self.call(
            "tracker_recover_story_start",
            {
                "ref": migrated["id"],
                "readyRevision": self.ready_revision,
                "branch": self.branch,
            },
        )
        self.assertEqual(verified["migrationDigest"], initial["approvalDigest"])
        result = self.call("tracker_resume_story", {"ref": migrated["id"]})
        self.assertEqual(result["next"], "implement-work")
        alias = self.call("tracker_resume_story", {"ref": self.old_ref})
        self.assertEqual(alias["id"], migrated["id"])
        self.assertEqual(alias["previousId"], self.old_ref)
        self.assertEqual(alias["migrationDigest"], initial["approvalDigest"])
        self.git("checkout", "-qb", "user-story/OTHER-story")
        with self.assertRaises(IntegrationError):
            self.call("tracker_resume_story", {"ref": migrated["id"]})
        self.git("checkout", "-q", self.branch)
        self.target.update_work_item(
            self.task_ref, {"description": "Different approved delivery work"}
        )
        with self.assertRaises(IntegrationError):
            self.call("tracker_resume_story", {"ref": migrated["id"]})
