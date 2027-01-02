"""Exercise the native gateway with real managed Markdown writes and retries."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import LOCAL_TRACKER_BINDINGS

TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")


class PublicationScopeTests(unittest.TestCase):
    def test_task_template_uses_native_command_not_executable_location(self):
        from scripts.integrations.markdown_tracker import native_task_template

        document = (
            "---\ntype: ticket\nwork_item_type: Task\nprovider: local\nlanguage: en\n---\n"
            "# Task\n\n## 🎯 What\n\nMeaningful work.\n"
        )
        template = "# Task\n\n## 🎯 What\n\n{{WHAT}}\n"
        executable = Path("/unrelated/bin/abt")
        with patch(
            "scripts.integrations.markdown_tracker._call",
            return_value={"ok": True, "template": template},
        ) as call:
            self.assertEqual(native_task_template(executable, document), template)
            call.assert_called_once_with(
                executable,
                {"operation": "template", "item": {"type": "Task", "language": "en"}},
            )

    def test_same_title_allowed_under_different_draft_parents(self):
        from scripts.integrations.work_item_publication import _rows

        stories = [
            {
                "ref": f"story:{i}",
                "requestKey": str(i) * 64,
                "kind": "user_story",
                "title": f"Story {i}",
                "description": "Story",
            }
            for i in (1, 2)
        ]
        tasks = [
            {
                "ref": f"staging:{i}",
                "requestKey": str(i + 2) * 64,
                "kind": "task",
                "title": "Staging",
                "description": "Prepare the Story.",
                "parent": f"story:{i}",
            }
            for i in (1, 2)
        ]
        self.assertEqual(len(_rows([*stories, *tasks])), 4)
        with self.assertRaises(IntegrationError):
            _rows([*stories, tasks[0], {**tasks[1], "parent": "story:1"}])


@unittest.skipUnless(Path(TOOLKIT).is_file(), "Set native Agile Toolkit executable")
class NativePublicationTests(unittest.TestCase):
    def test_native_preview_commit_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".codex-workflows" / "integrations.json"
            config.parent.mkdir()
            provider = (
                Path(__file__).resolve().parent.parent
                / "scripts/integrations/run_local_tracker.py"
            )
            config.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            "adapter": "local_tracker",
                            "storageFormat": "markdown",
                            "toolkitExecutable": TOOLKIT,
                            "connection": {
                                "command": sys.executable,
                                "args": [
                                    str(provider),
                                    "--project-root",
                                    str(root),
                                    "--storage-format",
                                    "markdown",
                                    "--toolkit-executable",
                                    TOOLKIT,
                                ],
                            },
                            "bindings": LOCAL_TRACKER_BINDINGS,
                            "mappings": {
                                "kinds": {
                                    v: v
                                    for v in (
                                        "epic",
                                        "feature",
                                        "user_story",
                                        "task",
                                        "bug",
                                    )
                                },
                                "states": {
                                    v: v
                                    for v in (
                                        "backlog",
                                        "ready",
                                        "in_progress",
                                        "done",
                                        "canceled",
                                    )
                                },
                            },
                        },
                        "scm": {
                            "adapter": "github",
                            "connection": {"command": "true", "args": []},
                        },
                    }
                )
            )

            def call(name, args):
                return handle_call(name, args, project_root=root)

            content = "Specification for the refined title."
            row = {
                "ref": "draft:story",
                "requestKey": "a" * 64,
                "kind": "user_story",
                "title": "Show active and completed task counts",
                "description": "# Show active and completed task counts\n\nOriginal title: Show both task counts.",
                "artifact": {
                    "kind": "draft-spec",
                    "title": "Spec",
                    "content": content,
                    "revision": "sha256:"
                    + hashlib.sha256(content.encode()).hexdigest(),
                },
            }
            requirements = "FR-1: Display the active and completed counts."
            row["additionalArtifacts"] = [
                {
                    "kind": "requirements",
                    "title": "Named requirements",
                    "content": requirements,
                    "revision": "sha256:"
                    + hashlib.sha256(requirements.encode()).hexdigest(),
                }
            ]
            preview = call("tracker_preview_work_item_publication", {"items": [row]})
            self.assertEqual(preview["kind"], "publication-preview")
            self.assertEqual(preview["destination"]["project"], str(root))
            self.assertFalse(call("tracker_search_work_items", {"query": ""})["items"])
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_commit_work_item_publication",
                    {
                        "items": [{**row, "title": "Changed"}],
                        "approvalDigest": preview["approvalDigest"],
                    },
                )
            self.assertFalse(call("tracker_search_work_items", {"query": ""})["items"])
            args = {"items": [row], "approvalDigest": preview["approvalDigest"]}
            with self.assertRaises(IntegrationError) as incomplete:
                call("tracker_read_work_item_publication", args)
            self.assertEqual(incomplete.exception.code, "publication_incomplete")
            self.assertFalse(call("tracker_search_work_items", {"query": ""})["items"])
            receipt = call("tracker_commit_work_item_publication", args)
            # Simulate a lost reply: recovery verifies the exact native batch without
            # invoking commit again or modifying any stored document.
            before = {p: p.read_bytes() for p in root.rglob("*.md")}
            self.assertEqual(receipt, call("tracker_read_work_item_publication", args))
            self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*.md")})
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_read_work_item_publication",
                    {**args, "items": [{**row, "title": "Changed"}]},
                )
            original_config = config.read_text()
            changed = json.loads(original_config)
            changed["tracker"]["root"] = "other-board"
            config.write_text(json.dumps(changed))
            try:
                with self.assertRaises(IntegrationError):
                    call("tracker_read_work_item_publication", args)
            finally:
                config.write_text(original_config)
            self.assertEqual(
                receipt, call("tracker_commit_work_item_publication", args)
            )
            ref = receipt["items"][0]["id"]
            self.assertEqual(
                len(call("tracker_search_work_items", {"query": ""})["items"]), 1
            )
            self.assertEqual(
                call("tracker_get_work_item", {"ref": ref})["description"],
                row["description"],
            )
            self.assertEqual(len(call("tracker_list_artifacts", {"ref": ref})), 2)
            self.assertEqual(
                call("tracker_assess_story_planning", {"ref": ref})["missing"],
                ["implementation-plan", "tech-spec"],
            )
            child = {
                "ref": "draft:task",
                "requestKey": "b" * 64,
                "kind": "task",
                "title": "Test task counts",
                "description": "Run the tests.",
                "parentId": ref,
            }
            task_batch = call(
                "tracker_preview_work_item_publication", {"items": [child]}
            )
            task_args = {
                "items": [child],
                "approvalDigest": task_batch["approvalDigest"],
            }
            result = call("tracker_commit_work_item_publication", task_args)
            self.assertEqual(
                result, call("tracker_commit_work_item_publication", task_args)
            )
            self.assertEqual(len(call("tracker_list_children", {"ref": ref})), 1)
            breakdown = {
                "ref": "draft:breakdown",
                "requestKey": "c" * 64,
                "kind": "task",
                "title": "Breakdown",
                "parentId": ref,
                "description": (
                    "---\ntype: ticket\nwork_item_type: Task\nprovider: local\n"
                    "task_role: breakdown\n---\n\n# Breakdown\n\nState: Done\n\n"
                    "## Result\n\nStory decomposed.\n\n## Work\n\nApproved Tasks.\n\n"
                    "## Verification\n\nChecked all requirements.\n\n"
                    "## Definition of Done\n\n- [x] Confirmed completed decomposition.\n\n"
                    "## Original Description\n\nRecord the approved breakdown.\n"
                ),
            }
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {
                        "items": [
                            {
                                **breakdown,
                                "description": breakdown["description"].replace(
                                    "[x]", "[ ]"
                                ),
                            }
                        ]
                    },
                )
            self.assertEqual(len(call("tracker_list_children", {"ref": ref})), 1)
            done_preview = call(
                "tracker_preview_work_item_publication", {"items": [breakdown]}
            )
            done_args = {
                "items": [breakdown],
                "approvalDigest": done_preview["approvalDigest"],
            }
            finished = call("tracker_commit_work_item_publication", done_args)
            self.assertEqual(
                finished, call("tracker_commit_work_item_publication", done_args)
            )
            done_id = finished["items"][0]["id"]
            self.assertEqual(
                call("tracker_get_work_item", {"ref": done_id})["state"], "done"
            )
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {"items": [{**row, "requestKey": "d" * 64}]},
                )

            # Real ABT enriched Task shape has checked Acceptance Criteria,
            # not a CWP-specific DoD, and preserves the original draft's State.
            native_breakdown = (
                "---\ntype: ticket\nwork_item_type: Task\nprovider: local\n"
                "task_role: breakdown\n---\n\n# Breakdown\n\n"
                "## 🎯 What\n\nRecord the completed breakdown.\n\nState: Done\n\n"
                "## 📋 Expected Behavior\n\nThe plan and selected Tasks exist.\n\n"
                "## ✅ Acceptance Criteria\n\n- [x] Verify the plan.\n"
                "- [x] Verify selected Task paths.\n\n"
                "## 🔧 Technical Notes\n\nRecord breakdown only.\n\n"
                "## 📄 Original Description\n\nState: Done\n"
            )

            # Multiple Stories legitimately have equally named operational Tasks.
            # The native gateway must scope duplicates to the actual parent,
            # including when a new draft parent is not yet published.
            # The visible board must not replace the native Task's actual content
            # with an empty generic Result/Work/Verification template.
            native_delivery = (
                native_breakdown.replace("task_role: breakdown", "task_role: delivery")
                .replace("# Breakdown", "# Test task counts")
                .replace("State: Done", "State: Backlog")
                .replace("- [x]", "- [ ]")
            )
            batch = [
                {
                    "ref": "draft:second-story",
                    "requestKey": "e" * 64,
                    "kind": "user_story",
                    "title": "Show overdue tasks",
                    "description": "# Show overdue tasks",
                },
                {
                    **breakdown,
                    "ref": "draft:second-breakdown",
                    "requestKey": "f" * 64,
                    "description": native_breakdown,
                    "parent": "draft:second-story",
                },
                {
                    **child,
                    "ref": "draft:second-test",
                    "requestKey": "1" * 64,
                    "description": native_delivery,
                    "parent": "draft:second-story",
                },
            ]
            for task in batch[1:]:
                task.pop("parentId")
            for invalid in (
                native_breakdown.replace(
                    "- [x] Verify the plan.", "- [ ] Verify the plan."
                ),
                native_breakdown.replace("State: Done", "State: Backlog", 1),
                native_breakdown.replace(
                    "## ✅ Acceptance Criteria", "## 📄 Original Description", 1
                ),
            ):
                with self.assertRaises(IntegrationError):
                    call(
                        "tracker_preview_work_item_publication",
                        {"items": [batch[0], {**batch[1], "description": invalid}]},
                    )
            second_preview = call(
                "tracker_preview_work_item_publication", {"items": batch}
            )
            second_args = {
                "items": batch,
                "approvalDigest": second_preview["approvalDigest"],
            }
            second_receipt = call("tracker_commit_work_item_publication", second_args)
            self.assertEqual(
                second_receipt,
                call("tracker_commit_work_item_publication", second_args),
            )
            second_story = second_receipt["items"][0]["id"]
            other_children = call("tracker_list_children", {"ref": second_story})
            self.assertEqual(
                {item["title"] for item in other_children},
                {"Breakdown", "Test task counts"},
            )
            self.assertEqual(len(call("tracker_list_children", {"ref": ref})), 2)
            adopted = call(
                "tracker_get_work_item", {"ref": second_receipt["items"][1]["id"]}
            )
            self.assertEqual(adopted["state"], "done")
            self.assertEqual(adopted["description"], native_breakdown)
            delivery = call(
                "tracker_get_work_item", {"ref": second_receipt["items"][2]["id"]}
            )
            self.assertEqual(delivery["state"], "backlog")
            self.assertEqual(delivery["description"], native_delivery)
            paths = list(root.rglob("task-*-test-task-counts.md"))
            self.assertEqual(len(paths), 2)
            board_task = next(
                p
                for p in paths
                if "task-" + delivery["id"].rsplit("-", 1)[-1] in p.name
            )
            document = board_task.read_text()
            self.assertNotIn("@TODO", document)
            self.assertIn("## 🎯 What", document)
            self.assertIn("## Definition of Done\n\n- [ ] Verify the plan.", document)
            self.assertNotIn("## Result\n", document)
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {"items": [{**child, "requestKey": "2" * 64}]},
                )
            with self.assertRaises(IntegrationError):
                call(
                    "tracker_preview_work_item_publication",
                    {
                        "items": [
                            batch[0],
                            batch[1],
                            {
                                **batch[1],
                                "ref": "draft:duplicate",
                                "requestKey": "3" * 64,
                            },
                        ]
                    },
                )

            def publish(kind, content):
                return call(
                    "tracker_publish_artifact",
                    {
                        "ref": ref,
                        "kind": kind,
                        "title": kind,
                        "content": content,
                        "revision": "sha256:"
                        + hashlib.sha256(content.encode()).hexdigest(),
                    },
                )

            task_id = result["items"][0]["id"]
            plan = (
                "## File Inventory\n- modify: lib/counts.dart\n"
                "## Requirement Coverage\n- FR-1: " + task_id + "\n"
            )
            publish("implementation-plan", plan)
            incomplete = call("tracker_assess_story_planning", {"ref": ref})
            self.assertEqual(incomplete["kind"], "story-planning-incomplete")
            self.assertEqual(incomplete["missing"], ["tech-spec"])
            tech = "# Technical specification"
            publish("tech-spec", tech)
            self.assertEqual(
                call("tracker_assess_story_planning", {"ref": ref})["kind"],
                "story-planning-incomplete",
            )

            # Inject an interruption between two native keyed creations. The
            # read-only call proves an incomplete (not unknown) attempt, after
            # validating all extant bytes. Native commit can reconcile the same
            # approved digest without replacing any existing item.
            from scripts.integrations.adapters import tracker_adapter
            from scripts.integrations.config import load_config

            interrupted = [
                {
                    "ref": f"interrupted:{index}",
                    "requestKey": key * 64,
                    "kind": "user_story",
                    "title": f"Interrupted {index}",
                    "description": f"Unchanged description {index}.",
                }
                for index, key in enumerate(("7", "8"), start=1)
            ]
            partial_preview = call(
                "tracker_preview_work_item_publication", {"items": interrupted}
            )
            partial_args = {
                "items": interrupted,
                "approvalDigest": partial_preview["approvalDigest"],
            }
            adapter = tracker_adapter(load_config(root).tracker)
            original_create = adapter.create_work_item

            def interrupt_second(*args, **kwargs):
                if kwargs.get("request_key") == interrupted[1]["requestKey"]:
                    raise IntegrationError(
                        "transport_lost", "Simulated native interruption."
                    )
                return original_create(*args, **kwargs)

            with (
                patch(
                    "scripts.integrations.gateway.tracker_adapter", return_value=adapter
                ),
                patch.object(adapter, "create_work_item", side_effect=interrupt_second),
                self.assertRaises(IntegrationError) as interrupted_call,
            ):
                call("tracker_commit_work_item_publication", partial_args)
            self.assertEqual(interrupted_call.exception.code, "transport_lost")
            existing = call("tracker_search_work_items", {"query": "Interrupted"})[
                "items"
            ]
            self.assertEqual(len(existing), 1)
            before = {p: p.read_bytes() for p in root.rglob("*.md")}
            with self.assertRaises(IntegrationError) as missing:
                call("tracker_read_work_item_publication", partial_args)
            self.assertEqual(missing.exception.code, "publication_incomplete")
            self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*.md")})
            repaired = call("tracker_commit_work_item_publication", partial_args)
            self.assertEqual(repaired["items"][0]["id"], existing[0]["id"])
            self.assertEqual(
                len(
                    call("tracker_search_work_items", {"query": "Interrupted"})["items"]
                ),
                2,
            )
            self.assertEqual(
                repaired, call("tracker_read_work_item_publication", partial_args)
            )
            plan += (
                "\n## Planning Inputs\n- requirements: "
                + row["additionalArtifacts"][0]["revision"]
                + "\n- tech-spec: sha256:"
                + hashlib.sha256(tech.encode()).hexdigest()
                + "\n"
            )
            (root / "lib").mkdir(exist_ok=True)
            (root / "lib/counts.dart").write_text("// Existing product file.\n")
            malformed = plan.replace(
                "lib/counts.dart", "lib/counts.dart — update count display."
            )
            publish("implementation-plan", malformed)
            denied = call("tracker_assess_story_planning", {"ref": ref})
            self.assertEqual(denied["kind"], "story-planning-incomplete", denied)
            self.assertIn("File Inventory", denied["reason"])
            publish(
                "implementation-plan",
                plan.replace("lib/counts.dart", "lib/absent.dart"),
            )
            denied = call("tracker_assess_story_planning", {"ref": ref})
            self.assertEqual(denied["kind"], "story-planning-incomplete", denied)
            self.assertIn("lib/absent.dart", denied["reason"])
            publish("implementation-plan", plan)
            complete = call("tracker_assess_story_planning", {"ref": ref})
            self.assertEqual(complete["kind"], "story-planning-complete", complete)
            self.assertEqual(
                complete["preview"]["snapshot"]["files"],
                [{"path": "lib/counts.dart", "action": "modify"}],
            )
            self.assertEqual(
                complete["preview"]["snapshot"]["coverage"],
                [{"requirement": "FR-1", "task": task_id}],
            )
            self.assertEqual(
                complete, call("tracker_assess_story_planning", {"ref": ref})
            )
            self.assertEqual(
                call("tracker_get_work_item", {"ref": ref})["state"], "backlog"
            )
            # A changed requirements artifact invalidates the same planning result.
            publish("requirements", requirements.replace("active", "remaining"))
            self.assertEqual(
                call("tracker_assess_story_planning", {"ref": ref})["kind"],
                "story-planning-incomplete",
            )
