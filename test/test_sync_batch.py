import tempfile
import unittest
from pathlib import Path

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.markdown_tracker import (
    linked_description,
    with_linked_description,
)
from scripts.integrations.sync_batch import apply_formatting, preview_formatting


class Board:
    def __init__(self, root):
        self.root = Path(root)
        self.entries = {}
        self.commits = []

    def markdown_transaction(self, callback):
        return callback(self)

    def markdown_snapshot(self):
        return tuple(
            (self.root / name, record, content)
            for name, (record, content) in self.entries.items()
        )

    def prepare_markdown(self, record, existing):
        return existing

    def commit_markdown(self, edits):
        self.commits.append(edits)
        for edit in edits:
            record, _ = self.entries[edit.path]
            self.entries[edit.path] = (record, edit.after)


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.board = Board(self.tmp.name)
        for key in ("STORY-1", "STORY-2"):
            self.board.entries[key] = (
                {
                    "id": key,
                    "key": key,
                    "state": "ready",
                    "description": "old",
                    "sync": {"base": {}},
                    "import_identity": ["linear", "team", key],
                },
                with_linked_description("Local notes\n", "old"),
            )

    def test_reviewed_batch_one_journal_and_preserves_local_notes(self):
        changes = {"STORY-1": "new one", "STORY-2": "new two"}
        preview = preview_formatting(self.board, changes)
        self.assertEqual([], self.board.commits)
        apply_formatting(self.board, changes, preview["approval_digest"])
        self.assertEqual(1, len(self.board.commits))
        self.assertEqual(2, len(self.board.commits[0]))
        self.assertIn("Local notes", self.board.entries["STORY-1"][1])
        self.assertEqual(
            "new one", linked_description(self.board.entries["STORY-1"][1])
        )

    def test_stale_snapshot_or_changed_batch_rejected_without_commit(self):
        changes = {"STORY-1": "new", "STORY-2": "new"}
        digest = preview_formatting(self.board, changes)["approval_digest"]
        record, content = self.board.entries["STORY-2"]
        self.board.entries["STORY-2"] = (record, content + "Local edit")
        with self.assertRaises(IntegrationError):
            apply_formatting(self.board, changes, digest)
        self.assertEqual([], self.board.commits)

    def test_second_snapshot_missing_or_duplicate_never_commits(self):
        changes = {"STORY-1": "new", "STORY-2": "new"}
        digest = preview_formatting(self.board, changes)["approval_digest"]
        snapshot = self.board.markdown_snapshot
        for scenario in ("missing", "duplicate-key", "duplicate-id"):
            calls = []

            def changing_snapshot(calls=calls, scenario=scenario):
                calls.append(True)
                rows = snapshot()
                if len(calls) == 1:
                    return rows
                if scenario == "missing":
                    return rows[:1]
                if scenario == "duplicate-key":
                    return rows + (rows[0],)
                path, record, content = rows[1]
                return (rows[0], (path, {**record, "id": rows[0][1]["id"]}, content))

            self.board.markdown_snapshot = changing_snapshot
            with self.subTest(scenario=scenario), self.assertRaises(IntegrationError):
                apply_formatting(self.board, changes, digest)
            self.board.markdown_snapshot = snapshot
            self.assertEqual([], self.board.commits)

    def test_incomplete_manual_done_rejected_even_when_derived_ready(self):
        changes = {"STORY-1": "new"}
        digest = preview_formatting(self.board, changes)["approval_digest"]
        record, content = self.board.entries["STORY-1"]
        self.board.entries["STORY-1"] = (
            {**record, "completion_pending": True},
            content,
        )
        with self.assertRaises(IntegrationError) as error:
            apply_formatting(self.board, changes, digest)
        self.assertEqual("completion_pending", error.exception.code)
        self.assertEqual([], self.board.commits)

    def test_unlinked_or_pending_intent_is_rejected(self):
        record, content = self.board.entries["STORY-1"]
        self.board.entries["STORY-1"] = (
            {
                **record,
                "sync": {"base": {}, "write_intent": {"changes": {"title": "x"}}},
            },
            content,
        )
        with self.assertRaises(IntegrationError):
            preview_formatting(self.board, {"STORY-1": "new"})


if __name__ == "__main__":
    unittest.main()


class BatchToolkitIntegrationTest(unittest.TestCase):
    def test_real_toolkit_preserves_source_and_metadata(self):
        import json
        import os

        from scripts.integrations.board_files import FileEdit
        from scripts.integrations.board_import import apply_import, preview_import
        from scripts.integrations.local_tracker import LocalTrackerStore

        toolkit = Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", ""))
        if not toolkit.is_file():
            self.skipTest("Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE")
        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            (project / "story.json").write_text(
                json.dumps(
                    {
                        "id": "42",
                        "title": "Story",
                        "kind": "user_story",
                        "description": "Source evidence",
                        "state": "ready",
                    }
                )
            )
            store = LocalTrackerStore(
                {
                    "projectRoot": root,
                    "storageFormat": "markdown",
                    "toolkitExecutable": str(toolkit),
                }
            )
            manifest = {"scope": "team", "items": [{"file": "story.json"}]}
            preview = preview_import(store, project, manifest)
            apply_import(store, project, manifest, preview["approval_digest"])
            path, record, before = store.markdown_snapshot()[0]
            linked = {**record, "description": "old", "sync": {"base": {}}}
            document = store.prepare_markdown(
                linked, with_linked_description(before, "old")
            )
            store.markdown_transaction(
                lambda board: board.commit_markdown(
                    (FileEdit(str(path.relative_to(board.root)), before, document),)
                )
            )
            changes = {record["key"]: "new"}
            digest = preview_formatting(store, changes)["approval_digest"]
            apply_formatting(store, changes, digest)
            _, updated, content = store.markdown_snapshot()[0]
            self.assertEqual("new", updated["description"])
            self.assertEqual("new", linked_description(content))
            self.assertIn("Source evidence", content)
            self.assertEqual(record["import_identity"], updated["import_identity"])
