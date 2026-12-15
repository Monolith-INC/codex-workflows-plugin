from __future__ import annotations

import unittest
from dataclasses import replace

from scripts.integrations.contracts import (
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from scripts.integrations.sync_children import discover_children


class Connector:
    provider = "linear"
    scope = "team-a"
    project = None

    def __init__(self, children=(), error=None):
        self.items, self.error = children, error

    def children(self, parent):
        if self.error:
            raise self.error
        return self.items

    def validate_ref(self, ref):
        return ref


class ChildrenTest(unittest.TestCase):
    def setUp(self):
        self.parent = WorkItem(
            "parent", "P", "Parent", WorkItemKind.USER_STORY, LogicalState.READY
        )
        self.child = WorkItem(
            "child",
            "C",
            "Child",
            WorkItemKind.TASK,
            LogicalState.READY,
            parent_id="parent",
        )

    def test_adoption_uses_stable_scope_identity_and_parent(self):
        sources, issues = discover_children(
            Connector((self.child,)), self.parent, "STORY-0001"
        )
        self.assertEqual((), issues)
        self.assertEqual(
            ("linear", "team-a", "child", "parent", "STORY-0001"),
            (
                sources[0].provider,
                sources[0].scope,
                sources[0].source_id,
                sources[0].parent,
                sources[0].local_parent,
            ),
        )

    def test_unknown_wrong_parent_and_duplicate_remain_unresolved(self):
        children = (
            replace(self.child, id=""),
            replace(self.child, id="wrong", parent_id="other"),
            self.child,
            self.child,
        )
        sources, issues = discover_children(
            Connector(children), self.parent, "STORY-0001"
        )
        self.assertEqual((), sources)
        self.assertEqual(3, len(issues))
        self.assertTrue(any("stable ID" in issue["message"] for issue in issues))
        self.assertTrue(any("parent" in issue["message"] for issue in issues))
        self.assertTrue(any("Duplicate" in issue["message"] for issue in issues))

    def test_provider_failure_is_recoverable(self):
        sources, issues = discover_children(
            Connector(error=IntegrationError("offline", "Offline")),
            self.parent,
            "STORY-0001",
        )
        self.assertEqual((), sources)
        self.assertIn("Offline", issues[0]["message"])

    def test_adoption_failure_returns_unresolved_and_retry_identity(self):
        from unittest.mock import patch

        from scripts.integrations.sync_children import adopt_children

        class Store:
            def markdown_snapshot(self):
                return ()

        connector = Connector(
            error=IntegrationError("unsupported_capability", "No child binding")
        )
        with (
            patch(
                "scripts.integrations.board_import.preview_sources",
                return_value={"approval_digest": "digest"},
            ),
            patch(
                "scripts.integrations.board_import.apply_sources",
                side_effect=lambda store, sources, issues, digest, **kwargs: {
                    "items": (),
                    "unresolved": issues,
                },
            ),
        ):
            result = adopt_children(Store(), connector, self.parent, "STORY-0001")
        self.assertIn("No child binding", result["unresolved"][0]["message"])
        self.assertEqual(
            {
                "parent_ref": "parent",
                "local_parent": "STORY-0001",
                "provider": "linear",
                "scope": "team-a",
            },
            result["retry"],
        )


if __name__ == "__main__":
    unittest.main()


class AdoptionIntegrationTest(unittest.TestCase):
    def test_adopts_once_and_keeps_local_edits(self):
        import json
        import os
        import tempfile
        from pathlib import Path

        from scripts.integrations.board_import import apply_import, preview_import
        from scripts.integrations.local_tracker import LocalTrackerStore
        from scripts.integrations.sync_children import adopt_children

        toolkit = Path(os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", ""))
        if not toolkit.is_file():
            self.skipTest("Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE")
        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            (project / "parent.json").write_text(
                json.dumps(
                    {
                        "id": "parent",
                        "title": "Parent",
                        "kind": "user_story",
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
            manifest = {"scope": "team-a", "items": [{"file": "parent.json"}]}
            preview = preview_import(store, project, manifest)
            apply_import(store, project, manifest, preview["approval_digest"])
            parent = WorkItem(
                "parent", "P", "Parent", WorkItemKind.USER_STORY, LogicalState.READY
            )
            child = WorkItem(
                "child",
                "C",
                "Child",
                WorkItemKind.TASK,
                LogicalState.READY,
                parent_id="parent",
            )
            connector = Connector((child,))
            connector.provider = "local"
            result = adopt_children(store, connector, parent, "STORY-0001")
            self.assertEqual(("TASK-0002",), result["applied"])
            path, _, content = next(
                note for note in store.markdown_snapshot() if note[1]["kind"] == "task"
            )
            path.write_text(content + "\nLocal note\n")
            second = adopt_children(store, connector, parent, "STORY-0001")
            self.assertEqual((), second["applied"])
            self.assertIn("Local note", path.read_text())
            self.assertEqual(
                1, sum(note[1]["kind"] == "task" for note in store.markdown_snapshot())
            )
