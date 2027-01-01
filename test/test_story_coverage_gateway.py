import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.discovery import mapping_presets
from scripts.integrations.gateway import TOOLS, handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS, LocalTrackerStore
from scripts.integrations.story_ready import ready_checkpoint_request, tracker_identity


class StoryCoverageGatewayTests(unittest.TestCase):
    def test_ready_mcp_schema_preserves_structured_entries(self):
        schema = next(
            tool["inputSchema"]
            for tool in TOOLS
            if tool["name"] == "tracker_preview_story_ready"
        )
        for field, keys in (
            ("files", {"path", "action"}),
            ("coverage", {"requirement", "task"}),
        ):
            entry = schema["properties"][field]["items"]
            self.assertEqual(entry["type"], "object")
            self.assertEqual(set(entry["required"]), keys)

    def test_assess_progress_uses_live_tracker_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = {
                "adapter": "local_tracker",
                "projectRoot": str(root),
                "root": ".local-tracker",
            }
            store = LocalTrackerStore(tracker)
            story = store.create_work_item("user_story", "Story", "Criteria")
            store.transition_work_item(story.id, "in_progress")
            task = store.create_work_item("task", "Delivery Task", "Criteria", story.id)
            config = root / ".codex-workflows" / "integrations.json"
            config.parent.mkdir()
            config.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            **tracker,
                            "connection": {
                                "command": sys.executable,
                                "args": [
                                    str(
                                        Path(__file__).resolve().parents[1]
                                        / "scripts/integrations/run_local_tracker.py"
                                    ),
                                    "--project-root",
                                    str(root),
                                    "--root",
                                    ".local-tracker",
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
            request = {"ref": story.id, "head": "a" * 40}
            self.assertEqual(
                handle_call(
                    "tracker_assess_story_progress", request, project_root=root
                )["next"],
                "implement-work",
            )
            content = json.dumps(
                {"id": story.id, "revision": "a" * 40, "result": "passed"}
            )
            revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            store.publish_artifact(
                story.id,
                "implementation-verification",
                "verification",
                content,
                revision,
            )
            with self.assertRaisesRegex(IntegrationError, "unfinished Story Tasks"):
                handle_call("tracker_assess_story_progress", request, project_root=root)
            store.transition_work_item(task.id, "in_progress")
            store.transition_work_item(task.id, "done")
            self.assertEqual(
                handle_call(
                    "tracker_assess_story_progress", request, project_root=root
                )["next"],
                "review-story-preflight",
            )
            content = json.dumps(
                {
                    "id": story.id,
                    "revision": "a" * 40,
                    "verification": revision,
                    "decision": "accepted",
                }
            )
            revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            store.publish_artifact(
                story.id, "requirements-review", "review", content, revision
            )
            self.assertEqual(
                handle_call(
                    "tracker_assess_story_progress", request, project_root=root
                )["next"],
                "delivery",
            )

    def test_tracker_identity_ignores_runtime_upgrades_but_detects_tracker_changes(
        self,
    ):
        first = SimpleNamespace(
            tracker={
                "adapter": "local_tracker",
                "root": ".board",
                "connection": {"command": "old"},
            }
        )
        upgraded = SimpleNamespace(
            tracker={**first.tracker, "connection": {"command": "new"}}
        )
        changed = SimpleNamespace(tracker={**first.tracker, "root": ".other"})
        self.assertEqual(tracker_identity(first), tracker_identity(upgraded))
        self.assertNotEqual(tracker_identity(first), tracker_identity(changed))

    def test_reads_exact_requirements_and_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib").mkdir()
            (root / "lib/work.ts").write_text("// Existing target.\n")
            tracker = {
                "adapter": "local_tracker",
                "projectRoot": str(root),
                "root": ".local-tracker",
            }
            store = LocalTrackerStore(tracker)
            story = store.create_work_item("user_story", "Story", "Criteria")
            task = store.create_work_item("task", "Task", "", story.id)
            content = "REQ-1: implement the requirement"
            revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            store.publish_artifact(
                story.id, "requirements", "Requirements", content, revision
            )
            revisions = {"requirements": revision}
            for kind in ("implementation-plan", "tech-spec"):
                text = f"{kind} content"
                spec_revision = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
                store.publish_artifact(story.id, kind, kind, text, spec_revision)
                revisions[kind] = spec_revision
            config = root / ".codex-workflows" / "integrations.json"
            config.parent.mkdir()
            config.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            **tracker,
                            "connection": {
                                "command": sys.executable,
                                "args": [
                                    str(
                                        Path(__file__).resolve().parents[1]
                                        / "scripts/integrations/run_local_tracker.py"
                                    ),
                                    "--project-root",
                                    str(root),
                                    "--root",
                                    ".local-tracker",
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
            request = {
                "ref": story.id,
                "requirementsRevision": revision,
                "coverage": [{"requirement": "REQ-1", "task": task.id}],
            }
            specs = {"ref": story.id, "revisions": revisions}
            ready = {
                **specs,
                "files": [{"path": "lib/work.ts", "action": "modify"}],
                "coverage": [{"requirement": "REQ-1", "task": task.id}],
            }
            preview = handle_call(
                "tracker_preview_story_ready", ready, project_root=root
            )
            self.assertEqual(preview["kind"], "story-ready-preview")
            write = ready_checkpoint_request(
                preview["snapshot"],
                preview["approvalDigest"],
                preview["snapshot"]["providerScope"],
            )
            self.assertEqual(write["ref"], story.id)
            self.assertEqual(write["childIds"], [task.id])
            self.assertEqual(write["checkpoint"]["revision"], preview["approvalDigest"])
            from scripts.integrations.contracts import IntegrationError

            with self.assertRaises(IntegrationError):
                ready_checkpoint_request(
                    {**preview["snapshot"], "title": "changed"},
                    preview["approvalDigest"],
                    preview["snapshot"]["providerScope"],
                )
            self.assertEqual(
                preview,
                handle_call("tracker_preview_story_ready", ready, project_root=root),
            )
            activation = handle_call(
                "tracker_activate_work_item", {"ref": story.id}, project_root=root
            )
            applied = handle_call(
                "tracker_activate_work_item",
                {"ref": story.id, "expectedPlan": activation["planId"]},
                project_root=root,
            )
            self.assertEqual(applied["status"], "activated")
            changed = handle_call(
                "tracker_preview_story_ready", ready, project_root=root
            )
            self.assertNotEqual(preview["approvalDigest"], changed["approvalDigest"])
            (root / "linked").symlink_to(root, target_is_directory=True)

            with self.assertRaises(IntegrationError):
                handle_call(
                    "tracker_preview_story_ready",
                    {**ready, "files": [{"path": "linked/file", "action": "modify"}]},
                    project_root=root,
                )
            self.assertTrue(
                handle_call(
                    "tracker_assess_story_specifications", specs, project_root=root
                )["allowed"]
            )
            self.assertFalse(
                handle_call(
                    "tracker_assess_story_specifications",
                    {**specs, "revisions": {**revisions, "tech-spec": "sha256:stale"}},
                    project_root=root,
                )["allowed"]
            )
            self.assertTrue(
                handle_call(
                    "tracker_assess_story_coverage", request, project_root=root
                )["allowed"]
            )
            self.assertFalse(
                handle_call(
                    "tracker_assess_story_coverage",
                    {**request, "requirementsRevision": "sha256:stale"},
                    project_root=root,
                )["allowed"]
            )
            self.assertFalse(
                handle_call(
                    "tracker_assess_story_coverage",
                    {
                        **request,
                        "coverage": [{"requirement": "REQ-1", "task": "foreign"}],
                    },
                    project_root=root,
                )["allowed"]
            )
