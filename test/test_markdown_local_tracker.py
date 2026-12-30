import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts.integrations.contracts import IntegrationError
from scripts.integrations.gateway import handle_call
from scripts.integrations.local_tracker import (
    LOCAL_TRACKER_BINDINGS,
    LocalTrackerStore,
    _publish_markdown,
)
from scripts.integrations.markdown_record import encode_header
from scripts.integrations.markdown_tracker import (
    complete,
    completion_verified,
    read_record,
    shape,
    split_frontmatter,
)
from test.test_write_spec_handoff import PLAN, invoke

TOOLKIT = os.environ.get("AGILE_BACKLOG_TOOLKIT_EXECUTABLE", "")


def edited(document, **changes):
    _, body = split_frontmatter(document)
    return (
        "---\n" + encode_header({**read_record(document), **changes}) + "---\n" + body
    )


def create_concurrently(directory):
    store = LocalTrackerStore(
        {
            "projectRoot": directory,
            "storageFormat": "markdown",
            "toolkitExecutable": TOOLKIT,
        }
    )
    return store.create_work_item("user_story", "Concurrent", "").key


class MarkdownPolicyTests(unittest.TestCase):
    def test_only_visible_local_checklist_counts(self):
        for body in (
            "> - [x] source",
            "```text\n- [x] example\n```",
            "<!--\n- [x] hidden\n-->",
            "<pre>\n- [x] example\n</pre>",
            "- [ ] pending",
            "- [x] @TODO",
            "    - [x] code",
        ):
            self.assertFalse(complete("## Definition of Done\n\n" + body + "\n"))
        self.assertTrue(complete("## Definition of Done\n\n- [x] Evidence reviewed\n"))
        self.assertFalse(
            complete(
                "## Definition of Done\n\n- [x] One\n\n## Definition of Done\n\n- [x] Two\n"
            )
        )


@unittest.skipUnless(
    Path(TOOLKIT).is_file(),
    "Set AGILE_BACKLOG_TOOLKIT_EXECUTABLE to the released toolkit",
)
class MarkdownGatewayTests(unittest.TestCase):
    def test_gateway_creation_read_search_transition_and_done_gate(self):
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
            created = handle_call(
                "tracker_create_work_item",
                {
                    "kind": "user_story",
                    "title": "Managed story",
                    "description": "A description",
                },
                project_root=root,
            )
            key = created["key"]
            self.assertEqual(
                handle_call("tracker_get_work_item", {"ref": key}, project_root=root)[
                    "title"
                ],
                "Managed story",
            )
            self.assertTrue(
                handle_call(
                    "tracker_search_work_items", {"query": "Managed"}, project_root=root
                )["items"]
            )
            created_artifact = handle_call(
                "tracker_publish_artifact",
                {
                    "ref": key,
                    "kind": "draft-spec",
                    "title": "Spec",
                    "revision": "sha256:" + "a" * 64,
                    "content": "Exact source",
                },
                project_root=root,
            )
            # Gateway already serialized the ArtifactRef: inspect its native
            # wire shape without wrapping provider data a second time.
            self.assertEqual(
                created_artifact["provider_data"]["provider_data"]["content"],
                "Exact source",
            )
            listed = handle_call(
                "tracker_list_artifacts",
                {"ref": key, "kind": "draft-spec"},
                project_root=root,
            )
            self.assertEqual(
                listed[0]["provider_data"]["provider_data"]["content"], "Exact source"
            )
            plan_action = invoke(PLAN, ref=key)["output"]["next_action"]
            verification = plan_action["verify"]
            self.assertEqual(
                handle_call(
                    verification["tool"], verification["arguments"], project_root=root
                ),
                [],
            )
            published_plan = handle_call(
                plan_action["tool"], plan_action["arguments"], project_root=root
            )
            self.assertEqual(published_plan["revision"], verification["revision"])
            # An exact retry must not create a duplicate plan.
            retry = handle_call(
                plan_action["tool"], plan_action["arguments"], project_root=root
            )
            self.assertEqual(retry["id"], published_plan["id"])
            verified = handle_call(
                verification["tool"], verification["arguments"], project_root=root
            )
            self.assertEqual(len(verified), 1)
            self.assertEqual(verified[0]["revision"], verification["revision"])
            self.assertEqual(
                verified[0]["provider_data"]["provider_data"]["content"], PLAN
            )
            task = handle_call(
                "tracker_create_work_item",
                {
                    "kind": "task",
                    "title": "Breakdown",
                    "description": (
                        "---\ntype: ticket\nwork_item_type: Task\n"
                        f'parent_id: "{key}"\n'
                        "task_role: breakdown\n---\n\n# Breakdown\n\n"
                        "Record completion of Story breakdown. State: Done.\n"
                    ),
                    "parentRef": key,
                },
                project_root=root,
            )
            guard = {
                "ref": task["id"],
                "state": "done",
                "expectedState": "backlog",
                "expectedTask": {
                    "parent": key,
                    "title": task["title"],
                    "description": task["description"],
                },
            }
            with self.assertRaises(IntegrationError):
                handle_call("tracker_transition_work_item", guard, project_root=root)
            task_path = next(root.rglob("task-0002-*.md"))
            task_path.write_text(
                task_path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Reviewed task evidence",
                )
            )
            with self.assertRaises(IntegrationError):
                handle_call(
                    "tracker_transition_work_item",
                    {
                        **guard,
                        "expectedTask": {
                            **guard["expectedTask"],
                            "description": "stale",
                        },
                    },
                    project_root=root,
                )
            self.assertEqual(
                handle_call("tracker_transition_work_item", guard, project_root=root)[
                    "state"
                ],
                "done",
            )
            self.assertEqual(
                handle_call("tracker_transition_work_item", guard, project_root=root)[
                    "state"
                ],
                "done",
            )
            recovered_breakdown = handle_call(
                "tracker_get_work_item", {"ref": task["id"]}, project_root=root
            )
            self.assertEqual(recovered_breakdown["state"], "done")
            self.assertEqual(recovered_breakdown["parent_id"], key)
            self.assertEqual(recovered_breakdown["description"], task["description"])
            active = handle_call(
                "tracker_create_work_item",
                {
                    "kind": "task",
                    "title": "Staging",
                    "description": "Verify native environment",
                    "parentRef": key,
                },
                project_root=root,
            )
            active_guard = {
                "ref": active["id"],
                "state": "done",
                "expectedState": "in_progress",
            }
            with self.assertRaises(IntegrationError) as denied:
                handle_call(
                    "tracker_transition_work_item", active_guard, project_root=root
                )
            self.assertEqual(denied.exception.code, "checkpoint_changed")
            # Seed an active native Task in this isolated gateway fixture.
            # Story Ready/Start and activation have separate qualified tests.
            store = LocalTrackerStore(
                {
                    "projectRoot": str(root),
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            store.transition_work_item(active["id"], "in_progress")
            self.assertEqual(
                handle_call(
                    "tracker_get_work_item", {"ref": active["id"]}, project_root=root
                )["state"],
                "in_progress",
            )
            # A correct state guard never substitutes for the native DoD.
            with self.assertRaises(IntegrationError) as denied:
                handle_call(
                    "tracker_transition_work_item", active_guard, project_root=root
                )
            self.assertEqual(denied.exception.code, "completion_pending")
            active_path = next(root.rglob("task-0003-*.md"))
            active_path.write_text(
                active_path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Native smoke test passed",
                )
            )
            with self.assertRaises(IntegrationError) as denied:
                handle_call(
                    "tracker_transition_work_item",
                    {
                        **active_guard,
                        "expectedTask": {
                            "parent": key,
                            "title": "Stale",
                            "description": active["description"],
                        },
                    },
                    project_root=root,
                )
            self.assertEqual(denied.exception.code, "checkpoint_changed")
            self.assertEqual(
                handle_call(
                    "tracker_transition_work_item", active_guard, project_root=root
                )["state"],
                "done",
            )
            # Exact replay returns the confirmed result, not a second transition.
            self.assertEqual(
                handle_call(
                    "tracker_transition_work_item", active_guard, project_root=root
                )["state"],
                "done",
            )
            with self.assertRaises(IntegrationError):
                handle_call(
                    "tracker_transition_work_item",
                    {"ref": key, "state": "done"},
                    project_root=root,
                )
            path = next(root.rglob("user-story-0001-*.md"))
            path.write_text(
                path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Reviewed evidence",
                )
            )
            self.assertEqual(
                handle_call(
                    "tracker_transition_work_item",
                    {"ref": key, "state": "done"},
                    project_root=root,
                )["state"],
                "done",
            )
            self.assertEqual(
                handle_call("tracker_get_work_item", {"ref": key}, project_root=root)[
                    "state"
                ],
                "done",
            )

    def test_roundtrip_preserves_dashes_and_body_metadata_text(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item(
                "user_story", "One --- Two", "Description --- value"
            )
            path = next(Path(directory).rglob("user-story-0001-*.md"))
            path.write_text(
                path.read_text()
                + "\n## Notes\n\ntracker_record: keep this note\n\n  unusual spacing  \n\n## Custom section\n\nLocal authored prose.\n"
            )
            store.transition_work_item(item.key, "canceled")
            updated = next(Path(directory).rglob("user-story-0001-*.md")).read_text()
            self.assertIn("tracker_record: keep this note", updated)
            self.assertIn(
                "  unusual spacing  \n\n## Custom section\n\nLocal authored prose.",
                updated,
            )
            self.assertEqual(
                store.get_work_item(item.key).description, "Description --- value"
            )

    def test_accepts_already_shaped_agile_document_without_nested_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            # Generate a canonical document via the real pinned toolkit (not CWP's approximation).
            import subprocess

            result = subprocess.run(
                [TOOLKIT, "managed-artifact"],
                input=json.dumps(
                    {
                        "operation": "shape",
                        "item": {
                            "id": "9",
                            "type": "User Story",
                            "title": "Accepted story",
                            "state": "backlog",
                            "language": "en",
                            "fields": {"ORIGINAL_DESCRIPTION": "Accepted input"},
                        },
                    }
                ),
                capture_output=True,
                text=True,
                check=True,
            )
            document = json.loads(result.stdout)["document"]
            item = store.create_work_item("user_story", "Accepted story", document)
            path, _ = store._find_record(item.id)
            self.assertEqual(
                split_frontmatter(path.read_text())[1], split_frontmatter(document)[1]
            )
            self.assertEqual(store.get_work_item(item.id).description, document)
            store.transition_work_item(item.id, "canceled")
            self.assertEqual(
                split_frontmatter(store._find_record(item.id)[0].read_text())[1],
                split_frontmatter(document)[1],
            )

    def test_parallel_creates_allocate_distinct_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            with ProcessPoolExecutor(max_workers=2) as executor:
                keys = list(executor.map(create_concurrently, (directory, directory)))
            self.assertEqual(set(keys), {"STORY-0001", "STORY-0002"})

    def test_rejects_intervening_edit_and_target_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Conflict", "")
            path = next(Path(directory).rglob("user-story-0001-*.md"))

            def change(toolkit, record, before):
                result = shape(toolkit, record, before)
                path.write_text(before + "\nExternal edit\n")
                return result

            with (
                patch("scripts.integrations.local_tracker.shape", side_effect=change),
                self.assertRaises(IntegrationError),
            ):
                store.transition_work_item(item.key, "canceled")
            self.assertIn("External edit", path.read_text())
            target = Path(directory) / ".local-tracker" / "canceled" / path.name
            target.write_text("occupied")
            with self.assertRaises(IntegrationError):
                _publish_markdown(path, target, path.read_text(), "replacement")
            self.assertEqual(target.read_text(), "occupied")
            self.assertTrue(path.exists())

    def test_done_rejects_indented_example_dedented_by_toolkit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Indented example", "")
            path = next(Path(directory).rglob("user-story-0001-*.md"))
            before = path.read_text().replace(
                "## Definition of Done\n\n- [ ] @TODO",
                "## Definition of Done\n\n    - [x] Example",
            )
            path.write_text(before)
            self.assertFalse(complete(before))
            self.assertFalse(
                complete(shape(Path(TOOLKIT), dict(item.provider_data), before))
            )
            with self.assertRaises(IntegrationError) as error:
                store.transition_work_item(item.key, "done")
            self.assertEqual(error.exception.code, "completion_pending")
            self.assertEqual(path.read_text(), before)

    def test_done_checks_final_shaped_document(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Final gate", "")
            path = next(Path(directory).rglob("user-story-0001-*.md"))
            path.write_text(
                path.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Evidence",
                )
            )

            def remove_check(toolkit, record, before):
                return shape(toolkit, record, before).replace(
                    "- [x] Evidence", "- [ ] Evidence"
                )

            with (
                patch(
                    "scripts.integrations.local_tracker.shape", side_effect=remove_check
                ),
                self.assertRaises(IntegrationError),
            ):
                store.transition_work_item(item.key, "done")
            self.assertTrue(path.exists())

    def test_legacy_json_and_explicit_unsupported_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            json_store = LocalTrackerStore({"projectRoot": directory})
            json_store.create_work_item("epic", "Legacy", "")
            md_store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            self.assertEqual(md_store.get_work_item("EPIC-0001").title, "Legacy")
            bug = md_store.create_work_item("bug", "Supported bug", "")
            self.assertEqual(bug.kind.value, "bug")
            task = md_store.create_work_item("task", "Child task", "", bug.key)
            self.assertEqual(task.parent_id, bug.key)
            self.assertEqual(len(list(Path(directory).rglob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(Path(TOOLKIT).is_file(), "Set released toolkit launcher")
class BoardReconciliationTests(unittest.TestCase):
    def test_title_reconciliation_updates_only_managed_heading(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Old title", "")
            path = store._find_record(item.key)[0]
            before = edited(path.read_text(), title="New title")
            before += "\n## Authored\n\n  Keep this spacing.  \n"
            path.write_text(before)
            self.assertEqual(store.reconcile_markdown(), [item.key])
            after = store._find_record(item.key)[0].read_text()
            self.assertFalse(path.exists())
            self.assertEqual(
                after.split("---\n", 2)[2],
                before.split("---\n", 2)[2].replace(
                    "# Old title\n", "# New title\n", 1
                ),
            )
            self.assertEqual(store.get_work_item(item.key).title, "New title")

    def test_title_reconciliation_accepts_already_updated_heading(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Old title", "")
            path = store._find_record(item.key)[0]
            before = (
                edited(path.read_text(), title="New title").replace(
                    "# Old title\n", "# New title\n", 1
                )
                + "\n## Authored\n\n  Preserve spacing.  \n"
            )
            path.write_text(before)
            self.assertEqual(store.reconcile_markdown(), [item.key])
            self.assertEqual(
                store._find_record(item.key)[0].read_text().split("---\n", 2)[2],
                before.split("---\n", 2)[2],
            )
            self.assertEqual(store.get_work_item(item.key).title, "New title")

    def test_remote_title_change_preserves_quoted_source_and_authored_content(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Old title", "")
            record = {
                **item.provider_data,
                "source": {"provenance": "file:fixture:42", "text": "Quoted source"},
                "import_identity": ["file", "fixture", "42"],
            }
            before = (
                store.prepare_markdown(record, source=record["source"])
                + "\n## Authored\n\nKeep me.\n"
            )
            after = shape(Path(TOOLKIT), {**record, "title": "Remote title"}, before)
            self.assertEqual(
                after.split("---\n", 2)[2],
                before.split("---\n", 2)[2].replace(
                    "# Old title\n", "# Remote title\n", 1
                ),
            )

    def test_title_reconciliation_rejects_changed_heading_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Old title", "")
            path = store._find_record(item.key)[0]
            before = edited(path.read_text(), title="New title").replace(
                "# Old title\n", "# Authored heading\n", 1
            )
            path.write_text(before)
            with self.assertRaises(IntegrationError) as failure:
                store.reconcile_markdown()
            self.assertEqual(failure.exception.code, "title_merge_conflict")
            self.assertEqual(path.read_text(), before)

    def test_custom_lanes_preserve_notes_and_repair_manual_move(self):
        with tempfile.TemporaryDirectory() as directory:
            lanes = dict(
                zip(
                    ("backlog", "ready", "in_progress", "done", "canceled"),
                    ("Inbox", "Ready", "Doing", "Done", "Canceled"),
                    strict=True,
                )
            )
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                    "lanes": lanes,
                }
            )
            note = store.root / "Inbox" / "Team notes.md"
            note.write_text("Unmanaged note\n")
            item = store.create_work_item("user_story", "Managed", "")
            original = store._find_record(item.key)[0]
            linked = store.root / "Inbox" / "Links.md"
            linked.write_text(f"[item]({original.name})\n")
            moved = store.root / "Ready" / original.name
            original.rename(moved)
            self.assertEqual(store.reconcile_markdown(), [item.key])
            self.assertEqual(store.get_work_item(item.key).state.value, "ready")
            self.assertIn(f"../Ready/{original.name}", linked.read_text())
            self.assertEqual(note.read_text(), "Unmanaged note\n")

    def test_shared_sequence_survives_removed_record_and_reassigns_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            first = store.create_work_item("user_story", "First", "")
            second = store.create_work_item("bug", "Second", "")
            self.assertEqual((first.key, second.key), ("STORY-0001", "BUG-0002"))
            source = store._find_record(first.key)[0]
            duplicate = store.root / "ready" / source.name
            duplicate.write_text(source.read_text())
            with self.assertRaises(IntegrationError):
                store.get_work_item(first.key)
            reassigned = store.reassign_markdown_collision(f"ready/{source.name}")
            self.assertEqual(reassigned.key, "STORY-0003")
            self.assertEqual(store.get_work_item(first.key).title, "First")

    def test_incomplete_manual_done_does_not_block_other_work(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "One --- two", "")
            source = store._find_record(item.key)[0]
            source.rename(store.root / "done" / source.name)
            pending = store.get_work_item(item.key)
            self.assertEqual(pending.state.value, "backlog")
            self.assertTrue(pending.provider_data["completion_pending"])
            self.assertEqual(
                store.create_work_item("bug", "Another", "").key, "BUG-0002"
            )
            with self.assertRaises(IntegrationError) as failure:
                store.reconcile_markdown()
            self.assertEqual(failure.exception.code, "completion_pending")
            done = store.root / "done" / source.name
            done.write_text(
                done.read_text().replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Reviewed",
                )
            )
            self.assertEqual(
                store.transition_work_item(item.key, "done").state.value, "done"
            )
            self.assertNotIn(
                "completion_pending", store.get_work_item(item.key).provider_data
            )

    def test_move_protects_frontmatter_quoted_source_and_attachment(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Links", "")
            path = store._find_record(item.key)[0]
            attachment = store.root / "artifacts" / "evidence.txt"
            attachment.write_bytes(b"binary\x00file")
            before = path.read_text()
            before = edited(before, links=["[[STORY-0001]]"])
            protected = "<!-- abt:preserved-source:start -->\n> [[STORY-0001]]\n> [evidence](../artifacts/evidence.txt)\n<!-- abt:preserved-source:end -->"
            path.write_text(
                before
                + "\n"
                + protected
                + "\n\n[attachment](../artifacts/evidence.txt)\n"
            )
            store.transition_work_item(item.key, "canceled")
            after = (store.root / "canceled" / path.name).read_text()
            self.assertIn(protected, after)
            self.assertEqual(read_record(after)["links"], ["[[STORY-0001]]"])
            self.assertIn("[attachment](../artifacts/evidence.txt)", after)
            self.assertEqual(attachment.read_bytes(), b"binary\x00file")

    def test_old_import_requires_isolated_source_and_checked_local_review(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Imported", "")
            path = store._find_record(item.key)[0]
            document = edited(path.read_text(), source_snapshot="legacy")
            document = document.replace("- [ ] @TODO", "- [x] Reviewed", 1)
            document = document.replace(
                "## Definition of Done\n\n- [ ] @TODO",
                "## Definition of Done\n\n- [x] Local review",
            )
            path.write_text(document)
            with self.assertRaises(IntegrationError):
                store.transition_work_item(item.key, "done")
            path.write_text(
                document
                + "\n<!-- abt:preserved-source:start -->\n**Provenance:** > legacy:42\n\n> Legacy source\n<!-- abt:preserved-source:end -->\n"
            )
            self.assertEqual(
                store.transition_work_item(item.key, "done").state.value, "done"
            )

    def test_stored_done_pending_clears_after_review(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Legacy done", "")
            path = store._find_record(item.key)[0]
            content = edited(path.read_text(), state="done", completion_pending=True)
            done = store.root / "done" / path.name
            done.write_text(content)
            path.unlink()
            self.assertTrue(
                store.get_work_item(item.key).provider_data["completion_pending"]
            )
            done.write_text(
                content.replace(
                    "## Definition of Done\n\n- [ ] @TODO",
                    "## Definition of Done\n\n- [x] Reviewed",
                )
            )
            self.assertNotIn(
                "completion_pending", store.get_work_item(item.key).provider_data
            )
            store.transition_work_item(item.key, "done")
            self.assertNotIn(
                "completion_pending",
                read_record(done.read_text()),
            )

    def test_real_toolkit_source_and_local_check_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Imported", "")
            path = store._find_record(item.key)[0]
            record = dict(item.provider_data)
            record["source"] = {
                "provenance": "file:fixture:42",
                "text": "Imported details",
            }
            record["import_identity"] = ["file", "fixture", "42"]
            document = store.prepare_markdown(record, source=record["source"])
            document = document.replace(
                "## Definition of Done\n\n- [ ] @TODO",
                "## Definition of Done\n\n- [x] Local review",
            )
            path.write_text(document)
            self.assertEqual(
                store.transition_work_item(item.key, "done").state.value, "done"
            )

    def test_journal_recovery_and_rollover(self):
        from dataclasses import asdict

        from scripts.integrations.board_files import FileEdit

        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            store.sequence.write_text("9999\n")
            edits = (
                FileEdit("backlog/recovery.txt", None, "saved"),
                FileEdit(".markdown-board-sequence", "9999\n", "10000\n"),
            )
            store.journal.write_text(json.dumps([asdict(edit) for edit in edits]))
            (store.root / "backlog" / "recovery.txt").write_text("saved")
            self.assertEqual(store.create_work_item("bug", "Next", "").key, "BUG-10001")
            self.assertFalse(store.journal.exists())

    def test_migrate_first_increment_and_keep_legacy_json_with_custom_lanes(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = LocalTrackerStore({"projectRoot": directory})
            legacy.create_work_item("epic", "Legacy", "")
            lanes = dict(
                zip(
                    ("backlog", "ready", "in_progress", "done", "canceled"),
                    ("Inbox", "Ready", "Doing", "Done", "Canceled"),
                    strict=True,
                )
            )
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                    "lanes": lanes,
                }
            )
            first = store.create_work_item("user_story", "Old increment", "")
            self.assertEqual(store.get_work_item("EPIC-0001").title, "Legacy")
            store.sequence.unlink()
            store.version.unlink()
            next_item = store.create_work_item("bug", "Migrated", "")
            self.assertEqual((first.key, next_item.key), ("STORY-0002", "BUG-0003"))
            store.sequence.unlink()
            with self.assertRaises(IntegrationError) as failure:
                store.create_work_item("bug", "Lost sequence", "")
            self.assertEqual(failure.exception.code, "missing_board_sequence")


class ProvenancePolicyTests(unittest.TestCase):
    def test_explicit_pending_blocks_even_isolated_reviewed_source(self):
        document = (
            "---\ntracker_record: {}\n---\n"
            "## Definition of Done\n\n- [x] Reviewed\n\n"
            "<!-- abt:preserved-source:start -->\n"
            "**Provenance:** > file:example:1\n\n> Original\n"
            "<!-- abt:preserved-source:end -->\n"
        )
        self.assertFalse(completion_verified(document, {"source_copy_pending": True}))
        self.assertTrue(completion_verified(document, {"source_copy_pending": False}))

    @unittest.skipUnless(Path(TOOLKIT).is_file(), "Set released toolkit launcher")
    def test_merge_rejects_uncertain_existing_import_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalTrackerStore(
                {
                    "projectRoot": directory,
                    "storageFormat": "markdown",
                    "toolkitExecutable": TOOLKIT,
                }
            )
            item = store.create_work_item("user_story", "Older import", "")
            path = store._find_record(item.key)[0]
            before = edited(path.read_text(), source_snapshot="old source").replace(
                "## Definition of Done\n\n- [ ] @TODO",
                "## Definition of Done\n\n- [x] Copied source check",
            )
            path.write_text(before)
            record = {
                **item.provider_data,
                "source_snapshot": "old source",
                "source": {"provenance": "file:example:1", "text": "Old source"},
            }
            with self.assertRaises(IntegrationError) as failure:
                store.prepare_markdown(record, before, record["source"])
            self.assertEqual(
                failure.exception.code, "import_provenance_review_required"
            )
            self.assertEqual(path.read_text(), before)
            self.assertFalse(completion_verified(before, record))
