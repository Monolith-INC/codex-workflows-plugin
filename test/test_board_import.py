import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.board_import import apply_import, preview_import
from scripts.integrations.contracts import (
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from scripts.integrations.local_tracker import LocalTrackerStore
from scripts.integrations.markdown_tracker import complete

TOOLKIT = Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", ""))


@unittest.skipUnless(
    TOOLKIT.is_file(), "Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE to the released toolkit"
)
class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        self.store = LocalTrackerStore(
            {
                "projectRoot": str(self.project),
                "storageFormat": "markdown",
                "toolkitExecutable": str(TOOLKIT),
            }
        )

    def write(self, name, data):
        path = self.project / name
        path.write_text(data)
        return path

    def test_mixed_sources_preview_merge_and_stale(self):
        self.write(
            "story.json",
            json.dumps(
                {
                    "id": "12",
                    "kind": "user_story",
                    "title": "Story",
                    "description": "## Definition of Done\n- [x] Imported only",
                    "state": "done",
                    "createdAt": "2020-01-01",
                }
            ),
        )
        self.write(
            "task.md",
            '---\ntitle: Task\nwork_item_type: task\nsource_id: "13"\nparent_id: "12"\n---\n# Task\nSource details\n',
        )
        manifest = {
            "scope": "test",
            "items": [{"file": "task.md"}, {"file": "story.json"}],
        }
        before = tuple(self.store.root.rglob("*.md"))
        preview = preview_import(self.store, self.project, manifest)
        self.assertEqual(before, tuple(self.store.root.rglob("*.md")))
        self.assertFalse(preview["unresolved"])
        self.assertEqual(
            ["STORY-0001", "TASK-0002"], [item["key"] for item in preview["items"]]
        )
        result = apply_import(
            self.store, self.project, manifest, preview["approval_digest"]
        )
        self.assertEqual(2, len(result["applied"]))
        notes = self.store.markdown_snapshot()
        story_path, story, contents = next(
            note for note in notes if note[1]["kind"] == "user_story"
        )
        self.assertFalse(complete(contents))
        self.assertEqual("2020-01-01", story["createdAt"])
        self.assertEqual(
            "STORY-0001",
            next(note[1]["parentId"] for note in notes if note[1]["kind"] == "task"),
        )
        story_path.write_text(contents + "\nLocal edits survive.\n")
        self.write(
            "story.json",
            json.dumps(
                {
                    "id": "12",
                    "kind": "user_story",
                    "title": "Story changed",
                    "description": "New source",
                }
            ),
        )
        preview = preview_import(self.store, self.project, manifest, ("story.json",))
        self.write(
            "story.json",
            json.dumps({"id": "12", "kind": "user_story", "title": "Changed again"}),
        )
        with self.assertRaises(IntegrationError):
            apply_import(
                self.store,
                self.project,
                manifest,
                preview["approval_digest"],
                ("story.json",),
            )
        preview = preview_import(self.store, self.project, manifest, ("story.json",))
        apply_import(
            self.store,
            self.project,
            manifest,
            preview["approval_digest"],
            ("story.json",),
        )
        self.assertIn("Local edits survive.", story_path.read_text())

    def test_missing_parent_and_source_are_unresolved(self):
        self.write(
            "task.json", json.dumps({"id": "1", "kind": "task", "title": "Orphan"})
        )
        result = preview_import(
            self.store,
            self.project,
            {"scope": "s", "items": [{"file": "task.json"}, {"file": "missing.md"}]},
        )
        self.assertEqual(2, len(result["unresolved"]))
        self.assertEqual((), result["items"])

    def test_provider_scope_and_resolved_bug(self):
        config = self.project / ".codex-workflows" / "integrations.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{key}",
                    "scm": {"adapter": "github"},
                    "tracker": {
                        "adapter": "local_tracker",
                        "importSources": {
                            "org/project": {
                                "adapter": "azure_devops",
                                "scope": "org/project",
                                "project": "P",
                            }
                        },
                    },
                }
            )
        )
        item = WorkItem(
            "5",
            "5",
            "Bug",
            WorkItemKind.BUG,
            LogicalState.DONE,
            provider_data={
                "fields": {
                    "System.TeamProject": "P",
                    "System.State": "Resolved",
                    "System.WorkItemType": "Bug",
                }
            },
        )
        with patch("scripts.integrations.board_import.tracker_adapter") as factory:
            factory.return_value.get_work_item.return_value = item
            preview = preview_import(
                self.store,
                self.project,
                {"scope": "org/project", "items": [{"tracker": "5"}]},
            )
            self.assertEqual("in_progress", preview["items"][0]["state"])
            bad = preview_import(
                self.store,
                self.project,
                {"scope": "wrong", "items": [{"tracker": "5"}]},
            )
            self.assertTrue(bad["unresolved"])
            self.assertEqual(1, factory.call_count)

    def test_azure_missing_project_is_unresolved(self):
        config = self.project / ".codex-workflows" / "integrations.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{key}",
                    "scm": {"adapter": "github"},
                    "tracker": {
                        "adapter": "local_tracker",
                        "importSources": {
                            "org/project": {
                                "adapter": "azure_devops",
                                "scope": "org/project",
                                "project": "P",
                            }
                        },
                    },
                }
            )
        )
        item = WorkItem(
            "5",
            "5",
            "Bug",
            WorkItemKind.BUG,
            LogicalState.IN_PROGRESS,
            provider_data={"fields": {"System.WorkItemType": "Bug"}},
        )
        manifest = {"scope": "org/project", "items": [{"tracker": "5"}]}
        with patch("scripts.integrations.board_import.tracker_adapter") as factory:
            factory.return_value.get_work_item.return_value = item
            preview = preview_import(self.store, self.project, manifest)
            self.assertEqual((), preview["items"])
            self.assertEqual(1, len(preview["unresolved"]))
            apply_import(self.store, self.project, manifest, preview["approval_digest"])
            self.assertEqual((), self.store.markdown_snapshot())

    def test_remote_attachment_is_linked_and_not_returned_as_base64(self):
        config = self.project / ".codex-workflows" / "integrations.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "branchTemplate": "{key}",
                    "scm": {"adapter": "github"},
                    "tracker": {
                        "adapter": "local_tracker",
                        "importSources": {
                            "org/project": {
                                "adapter": "azure_devops",
                                "scope": "org/project",
                                "project": "P",
                            }
                        },
                    },
                }
            )
        )
        raw = b"attachment payload"
        encoded = base64.b64encode(raw).decode()
        item = WorkItem(
            "5",
            "5",
            "Bug",
            WorkItemKind.BUG,
            LogicalState.IN_PROGRESS,
            provider_data={
                "fields": {
                    "System.TeamProject": "P",
                    "System.State": "Active",
                    "System.WorkItemType": "Bug",
                },
                "relations": [
                    {
                        "rel": "AttachedFile",
                        "url": "https://example.test/a",
                        "attributes": {"name": "evidence.txt"},
                    }
                ],
            },
        )
        manifest = {"scope": "org/project", "items": [{"tracker": "5"}]}
        with patch("scripts.integrations.board_import.tracker_adapter") as factory:
            factory.return_value.get_work_item.return_value = item
            factory.return_value._call.return_value = {"content_base64": encoded}
            preview = preview_import(self.store, self.project, manifest)
            apply_import(self.store, self.project, manifest, preview["approval_digest"])
            path, record, doc = self.store.markdown_snapshot()[0]
            attachment = record["import_attachments"][0]
            self.assertEqual(raw, (self.store.root / attachment["path"]).read_bytes())
            self.assertIn("../artifacts/", doc)
            self.assertNotIn(encoded, json.dumps(self.store.search_work_items("")))
            self.assertNotIn(encoded, doc)
            self.assertEqual("https://example.test/a", attachment["source"])

    def test_attachment_is_not_written_when_shape_fails(self):
        self.write(
            "story.json",
            json.dumps({"id": "1", "kind": "user_story", "title": "Story"}),
        )
        self.write("attachment.txt", "evidence")
        manifest = {
            "scope": "s",
            "items": [{"file": "story.json", "attachments": ["attachment.txt"]}],
        }
        preview = preview_import(self.store, self.project, manifest)
        with (
            patch.object(
                self.store,
                "prepare_markdown",
                side_effect=IntegrationError("failure", "shape failed"),
            ),
            self.assertRaises(IntegrationError),
        ):
            apply_import(self.store, self.project, manifest, preview["approval_digest"])
        self.assertEqual([], list(self.store.artifacts_root.iterdir()))
        self.assertEqual((), self.store.markdown_snapshot())

    def test_attachment_symlink_outside_board_fails_without_writing(self):
        self.write(
            "story.json",
            json.dumps({"id": "1", "kind": "user_story", "title": "Story"}),
        )
        self.write("attachment.txt", "evidence")
        manifest = {
            "scope": "s",
            "items": [{"file": "story.json", "attachments": ["attachment.txt"]}],
        }
        preview = preview_import(self.store, self.project, manifest)
        self.store.artifacts_root.rename(self.store.root / "saved-artifacts")
        outside = self.project / "outside"
        outside.mkdir()
        self.store.artifacts_root.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(IntegrationError):
            apply_import(self.store, self.project, manifest, preview["approval_digest"])
        self.assertEqual([], list(outside.iterdir()))

    def test_structured_source_frontmatter_is_preserved_as_provenance(self):
        content = "---\ntitle: Story\nwork_item_type: user_story\ntags:\n  - nested\n---\nText\n"
        self.write("structured.md", content)
        manifest = {"scope": "s", "items": [{"file": "structured.md"}]}
        preview = preview_import(self.store, self.project, manifest)
        self.assertEqual(1, len(preview["items"]))
        self.assertFalse(preview["unresolved"])
        apply_import(self.store, self.project, manifest, preview["approval_digest"])
        document = self.store.markdown_snapshot()[0][2]
        self.assertIn("> tags:", document)
        self.assertIn(">   - nested", document)

    def test_unsafe_or_ambiguous_frontmatter_is_unresolved(self):
        for header in (
            "title: Story\ntitle: Other",
            "title: &name Story\ntags: *name",
            "title: !!python/object/apply:os.system ['no']",
            "title: [ambiguous]",
        ):
            with self.subTest(header=header):
                self.write(
                    "bad.md", f"---\n{header}\nwork_item_type: user_story\n---\nText\n"
                )
                preview = preview_import(
                    self.store,
                    self.project,
                    {"scope": "s", "items": [{"file": "bad.md"}]},
                )
                self.assertEqual((), preview["items"])
                self.assertTrue(preview["unresolved"])

    def test_local_change_after_preview_rejects_apply(self):
        self.write(
            "story.json",
            json.dumps({"id": "1", "kind": "user_story", "title": "Story"}),
        )
        manifest = {"scope": "s", "items": [{"file": "story.json"}]}
        preview = preview_import(self.store, self.project, manifest)
        apply_import(self.store, self.project, manifest, preview["approval_digest"])
        self.write(
            "story.json",
            json.dumps({"id": "1", "kind": "user_story", "title": "Updated"}),
        )
        preview = preview_import(self.store, self.project, manifest, ("story.json",))
        path = self.store.markdown_snapshot()[0][0]
        path.write_text(path.read_text() + "\nLocal change.\n")
        with self.assertRaises(IntegrationError):
            apply_import(
                self.store,
                self.project,
                manifest,
                preview["approval_digest"],
                ("story.json",),
            )
        self.assertIn("Local change.", path.read_text())
