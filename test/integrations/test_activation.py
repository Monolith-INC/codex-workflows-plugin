import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.activation import plan_activation
from scripts.integrations.adapters import AzureDevOpsTrackerAdapter, tracker_adapter
from scripts.integrations.config import load_config
from scripts.integrations.contracts import IntegrationError
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS, LocalTrackerStore

TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")
PROVIDER = (
    Path(__file__).resolve().parents[2] / "scripts/integrations/run_local_tracker.py"
)
CHAIN = ("epic", "feature", "user_story", "task")


def configure(root, storage):
    provider_args = (
        str(PROVIDER),
        "--project-root",
        str(root),
        "--storage-format",
        storage,
    )
    config = root / ".codex-workflows/integrations.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "branchTemplate": "{category}/{key}-{slug}",
                "scm": {"adapter": "github"},
                "tracker": {
                    "adapter": "local_tracker",
                    "storageFormat": storage,
                    **({"toolkitExecutable": TOOLKIT} if storage == "markdown" else {}),
                    "connection": {
                        "command": sys.executable,
                        "args": [*provider_args, "--toolkit-executable", TOOLKIT]
                        if storage == "markdown"
                        else list(provider_args),
                    },
                    "bindings": LOCAL_TRACKER_BINDINGS,
                },
            }
        ),
        encoding="utf-8",
    )
    return LocalTrackerStore(
        {
            "projectRoot": str(root),
            "storageFormat": storage,
            "toolkitExecutable": TOOLKIT,
        }
    )


def hierarchy(store):
    epic = store.create_work_item("epic", "Epic", "")
    feature = store.create_work_item("feature", "Feature", "", epic.id)
    story = store.create_work_item("user_story", "Story", "", feature.id)
    task = store.create_work_item("task", "Task", "", story.id)
    sibling = store.create_work_item("task", "Sibling", "", story.id)
    return (epic.id, feature.id, story.id, task.id, sibling.id)


def states(store, ids):
    return tuple(store.get_work_item(ref).state.value for ref in ids)


class ActivationGatewayTests(unittest.TestCase):
    def test_each_level_activates_only_itself_and_ancestors(self):
        for level in range(len(CHAIN)):
            with (
                self.subTest(level=CHAIN[level]),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                store = configure(root, "json")
                ids = hierarchy(store)
                result = handle_call(
                    "tracker_transition_work_item",
                    {"ref": ids[level], "state": "in_progress"},
                    project_root=root,
                )
                self.assertEqual(result["id"], ids[level])
                self.assertEqual(
                    states(store, ids),
                    ("in_progress",) * (level + 1) + ("backlog",) * (4 - level),
                )
                self.assertEqual(
                    [a.kind for a in store.list_artifacts(ids[level])],
                    ["workflow-activation-checkpoint"],
                )

    @unittest.skipUnless(
        Path(TOOLKIT).is_file(), "Requires the released Toolkit executable"
    )
    def test_markdown_passes_through_already_active_feature_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "markdown")
            ids = hierarchy(store)
            store.transition_work_item(ids[1], "in_progress")
            feature_before = store.get_work_item(ids[1]).provider_data
            handle_call(
                "tracker_transition_work_item",
                {"ref": ids[3], "state": "in_progress"},
                project_root=root,
            )
            self.assertEqual(states(store, ids), ("in_progress",) * 4 + ("backlog",))
            self.assertEqual(store.get_work_item(ids[1]).provider_data, feature_before)
            self.assertEqual(
                [a.kind for a in store.list_artifacts(ids[2])],
                ["workflow-activation-checkpoint"],
            )

    def test_terminal_ancestor_blocks_before_writing_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "json")
            ids = hierarchy(store)
            store.transition_work_item(ids[1], "done")
            with self.assertRaises(IntegrationError) as raised:
                handle_call(
                    "tracker_transition_work_item",
                    {"ref": ids[3], "state": "in_progress"},
                    project_root=root,
                )
            self.assertEqual(raised.exception.code, "activation_terminal")
            self.assertEqual(
                states(store, ids), ("backlog", "done", "backlog", "backlog", "backlog")
            )

    def test_approved_preview_rejects_a_changed_chain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "json")
            ids = hierarchy(store)
            preview = handle_call(
                "tracker_activate_work_item",
                {"ref": ids[3]},
                project_root=root,
            )
            self.assertEqual(preview["status"], "preview")
            self.assertEqual(states(store, ids), ("backlog",) * 5)
            store.transition_work_item(ids[2], "in_progress")
            with self.assertRaises(IntegrationError) as raised:
                handle_call(
                    "tracker_activate_work_item",
                    {"ref": ids[3], "expectedPlan": preview["planId"]},
                    project_root=root,
                )
            self.assertEqual(raised.exception.code, "activation_plan_changed")
            self.assertEqual(
                states(store, ids),
                ("backlog", "backlog", "in_progress", "backlog", "backlog"),
            )

    def test_approved_reconciliation_writes_only_missing_ancestors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "json")
            ids = hierarchy(store)
            store.transition_work_item(ids[3], "in_progress")
            preview = handle_call(
                "tracker_activate_work_item",
                {"ref": ids[3], "reconcile": True},
                project_root=root,
            )
            result = handle_call(
                "tracker_activate_work_item",
                {"ref": ids[3], "reconcile": True, "expectedPlan": preview["planId"]},
                project_root=root,
            )
            self.assertEqual(result["status"], "activated")
            self.assertEqual(result["changedIds"], [ids[2], ids[1], ids[0]])
            self.assertEqual(states(store, ids), ("in_progress",) * 4 + ("backlog",))
            self.assertEqual(
                [a.kind for a in store.list_artifacts(ids[2])],
                ["workflow-activation-checkpoint"],
            )

    def test_a_failed_target_write_leaves_ancestors_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "json")
            ids = hierarchy(store)
            tracker = tracker_adapter(load_config(root).tracker)
            with patch(
                "scripts.integrations.gateway.tracker_adapter", return_value=tracker
            ):
                preview = handle_call(
                    "tracker_activate_work_item", {"ref": ids[3]}, project_root=root
                )
                with patch(
                    "scripts.integrations.activation_checkpoint._write",
                    side_effect=IntegrationError(
                        "provider_denied", "No permission to activate."
                    ),
                ) as transition:
                    result = handle_call(
                        "tracker_activate_work_item",
                        {"ref": ids[3], "expectedPlan": preview["planId"]},
                        project_root=root,
                    )
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["failedId"], ids[3])
            self.assertEqual(result["confirmedIds"], [])
            self.assertEqual(transition.call_count, 1)
            self.assertEqual(transition.call_args.args[2]["ref"], ids[3])
            self.assertEqual(states(store, ids), ("backlog",) * 5)

    def test_a_lost_ancestor_reply_reconciles_without_rewriting_confirmed_items(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = configure(root, "json")
            ids = hierarchy(store)
            tracker = tracker_adapter(load_config(root).tracker)
            from scripts.integrations.activation_checkpoint import _write

            def lose_feature_reply(config, scope, request):
                result = _write(config, scope, request)
                if request["ref"] == ids[1]:
                    raise IntegrationError(
                        "provider_timeout", "Reply lost after commit."
                    )
                return result

            with patch(
                "scripts.integrations.gateway.tracker_adapter", return_value=tracker
            ):
                preview = handle_call(
                    "tracker_activate_work_item", {"ref": ids[3]}, project_root=root
                )
                with patch(
                    "scripts.integrations.activation_checkpoint._write",
                    side_effect=lose_feature_reply,
                ) as transition:
                    result = handle_call(
                        "tracker_activate_work_item",
                        {"ref": ids[3], "expectedPlan": preview["planId"]},
                        project_root=root,
                    )
                self.assertEqual(result["status"], "activated")
                self.assertEqual(
                    [call.args[2]["ref"] for call in transition.call_args_list],
                    list(reversed(ids[:4])),
                )
                self.assertEqual(
                    states(store, ids), ("in_progress",) * 4 + ("backlog",)
                )
                self.assertTrue(
                    all(len(store.list_artifacts(ref)) == 1 for ref in ids[:4])
                )
                recovery = handle_call(
                    "tracker_activate_work_item",
                    {"ref": ids[3], "reconcile": True},
                    project_root=root,
                )
                with patch(
                    "scripts.integrations.activation_checkpoint._write", wraps=_write
                ) as transition:
                    result = handle_call(
                        "tracker_activate_work_item",
                        {
                            "ref": ids[3],
                            "reconcile": True,
                            "expectedPlan": recovery["planId"],
                        },
                        project_root=root,
                    )
                transition.assert_not_called()
                self.assertEqual(result["status"], "activated")
            store.transition_work_item(ids[3], "done")
            self.assertEqual(
                states(store, ids),
                ("in_progress", "in_progress", "in_progress", "done", "backlog"),
            )


class AzureActivationTests(unittest.TestCase):
    def test_scoped_reads_find_parent_relation_and_writes_test_revision(self):
        tracker = AzureDevOpsTrackerAdapter(
            {
                "adapter": "azure_devops",
                "project": "Example",
                "connection": {"command": "true", "args": []},
                "bindings": {
                    "get_work_item": "wit_work_item",
                    "update_work_item": "wit_work_item_write",
                },
                "mappings": {"states": {"backlog": "New", "in_progress": "Active"}},
            }
        )
        records = {
            1: {
                "id": 1,
                "rev": 10,
                "fields": {
                    "System.TeamProject": "Example",
                    "System.WorkItemType": "Epic",
                    "System.State": "New",
                },
            },
            2: {
                "id": 2,
                "rev": 20,
                "fields": {
                    "System.TeamProject": "Example",
                    "System.WorkItemType": "Feature",
                    "System.State": "New",
                },
                "relations": [
                    {
                        "rel": "System.LinkTypes.Hierarchy-Reverse",
                        "url": "https://dev.azure.com/example/_apis/wit/workItems/1",
                    }
                ],
            },
        }
        writes = []

        def call(tool, args):
            self.assertEqual(args["project"], "Example")
            item = records[args["id"]]
            if tool == "wit_work_item":
                self.assertEqual(args["expand"], "Relations")
                return json.loads(json.dumps(item))
            self.assertEqual(tool, "wit_work_item_write")
            writes.append((args["id"], args["updates"]))
            item["fields"]["System.State"] = "Active"
            item["rev"] += 1
            return {}

        with patch.object(tracker.client, "call", side_effect=call):
            plan = plan_activation(tracker, "2", reconcile=False)
            self.assertEqual([step.id for step in plan.items], ["2", "1"])
            self.assertEqual(writes, [])
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                configure(root, "json")
                with patch(
                    "scripts.integrations.gateway.tracker_adapter", return_value=tracker
                ):
                    result = handle_call(
                        "tracker_transition_work_item",
                        {"ref": "2", "state": "in_progress"},
                        project_root=root,
                    )
        self.assertEqual(result["id"], "2")
        self.assertEqual(result["state"], "in_progress")
        self.assertEqual(
            writes,
            [
                (
                    2,
                    [
                        {"op": "test", "path": "/rev", "value": 20},
                        {
                            "op": "add",
                            "path": "/fields/System.State",
                            "value": "Active",
                        },
                    ],
                ),
                (
                    1,
                    [
                        {"op": "test", "path": "/rev", "value": 10},
                        {
                            "op": "add",
                            "path": "/fields/System.State",
                            "value": "Active",
                        },
                    ],
                ),
            ],
        )
