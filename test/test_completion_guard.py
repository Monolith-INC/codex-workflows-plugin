from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scripts.hook_runtime import (
    _evaluate_work_context,
    _selected_ticket,
    evaluate_event,
)
from scripts.policy.events import CanonicalToolEvent


class CompletionGuardTests(TestCase):
    def setUp(self):
        self.event = CanonicalToolEvent(
            client="codex",
            tool_name="tracker_transition_work_item",
            workspace_root="/project",
            branch="feature/FEATURE-1-example",
        )
        self.parent = SimpleNamespace(
            id="FEATURE-1", key="FEATURE-1", parent_id=None, provider_data={}
        )
        self.child = SimpleNamespace(
            id="STORY-1", key="STORY-1", parent_id="FEATURE-1", provider_data={}
        )
        self.unrelated = SimpleNamespace(
            id="STORY-2", key="STORY-2", parent_id="FEATURE-2", provider_data={}
        )
        self.artifacts = {
            "FEATURE-1": [],
            "STORY-1": [
                SimpleNamespace(kind=k)
                for k in ("resolution_report", "verification", "pull_request")
            ],
            "STORY-2": [
                SimpleNamespace(kind=k)
                for k in ("resolution_report", "verification", "pull_request")
            ],
        }
        self.tracker = SimpleNamespace(
            config={},
            list_children=lambda _: (),
            resolve_branch_key=lambda _: "FEATURE-1",
            get_work_item=lambda ref: {
                "FEATURE-1": self.parent,
                "STORY-1": self.child,
                "STORY-2": self.unrelated,
            }[ref],
            list_artifacts=lambda ref: self.artifacts[ref],
        )

    def decision(self, ref, selected=True):
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        with (
            patch("scripts.hook_runtime.load_config", return_value=config),
            patch("scripts.hook_runtime.tracker_adapter", return_value=self.tracker),
            patch("scripts.hook_runtime.scoped_branch_item", return_value=None),
            patch(
                "scripts.hook_runtime._selected_ticket",
                return_value="STORY-1" if selected else None,
            ),
        ):
            return evaluate_event(
                self.event, {"arguments": {"ref": ref, "state": "done"}}
            )

    def test_scoped_binding_enforces_the_exact_selected_item_without_a_name_key(self):
        self.artifacts["FEATURE-1"] = self.artifacts["STORY-1"]
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        event = CanonicalToolEvent(
            client="codex",
            tool_name="tracker_transition_work_item",
            workspace_root="/project",
            branch="any-valid-branch",
        )
        with (
            patch("scripts.hook_runtime.load_config", return_value=config),
            patch("scripts.hook_runtime.tracker_adapter", return_value=self.tracker),
            patch("scripts.hook_runtime.scoped_branch_item", return_value=self.child),
        ):
            self.assertTrue(
                evaluate_event(
                    event, {"tool_input": {"ref": "STORY-1", "state": "done"}}
                ).allowed
            )
            self.assertTrue(
                evaluate_event(
                    event, {"tool_input": {"ref": "FEATURE-1", "state": "done"}}
                ).is_denied()
            )

    def test_child_evidence_is_checked_instead_of_parent(self):
        self.assertTrue(self.decision("STORY-1").allowed)

    def test_child_not_selected_for_branch_is_rejected(self):
        self.assertFalse(self.decision("STORY-1", selected=False).allowed)

    def test_unrelated_item_is_rejected_even_with_evidence(self):
        self.assertFalse(self.decision("STORY-2").allowed)

    def test_child_without_evidence_is_rejected(self):
        self.artifacts["STORY-1"] = []
        self.assertFalse(self.decision("STORY-1").allowed)

    def test_missing_target_is_rejected(self):
        self.assertFalse(self.decision(None).allowed)

    def test_invalid_binding_cannot_complete_parent(self):
        self.artifacts["FEATURE-1"] = self.artifacts["STORY-1"]
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        with (
            patch("scripts.hook_runtime.load_config", return_value=config),
            patch("scripts.hook_runtime.tracker_adapter", return_value=self.tracker),
            patch("scripts.hook_runtime.scoped_branch_item", return_value=None),
            patch("scripts.hook_runtime._selected_ticket", return_value=""),
        ):
            result = evaluate_event(
                self.event, {"arguments": {"ref": "FEATURE-1", "state": "done"}}
            )
        self.assertFalse(result.allowed)

    def test_recovery_error_keeps_the_actionable_reason(self):
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        with (
            patch("scripts.hook_runtime.load_config", return_value=config),
            patch("scripts.hook_runtime.tracker_adapter", return_value=self.tracker),
            patch("scripts.hook_runtime.scoped_branch_item", return_value=None),
            patch(
                "scripts.hook_runtime._selected_ticket",
                side_effect=OSError("retry with the current record"),
            ),
        ):
            result = evaluate_event(
                self.event, {"arguments": {"ref": "STORY-1", "state": "done"}}
            )
        self.assertFalse(result.allowed)
        self.assertIn("retry with the current record", result.reason)

    def test_parent_cannot_close_while_story_is_selected(self):
        self.artifacts["FEATURE-1"] = self.artifacts["STORY-1"]
        self.assertFalse(self.decision("FEATURE-1").allowed)

    def test_parent_still_requires_its_own_evidence(self):
        self.assertFalse(self.decision("FEATURE-1").allowed)


class WorkContextTests(TestCase):
    def setUp(self):
        CompletionGuardTests.setUp(self)

    def test_selected_story_must_be_in_progress(self):
        self.parent.state = SimpleNamespace(value="in_progress")
        self.child.state = SimpleNamespace(value="done")
        config = SimpleNamespace(tracking_enabled=True, tracker={})
        with (
            patch("scripts.hook_runtime.load_config", return_value=config),
            patch("scripts.hook_runtime.tracker_adapter", return_value=self.tracker),
            patch("scripts.hook_runtime.scoped_branch_item", return_value=None),
            patch("scripts.hook_runtime._selected_ticket", return_value="STORY-1"),
        ):
            result = _evaluate_work_context(self.event)
        self.assertFalse(result.allowed)
        self.assertIn("STORY-1", result.reason)


class TicketBindingTests(TestCase):
    def test_invalid_or_other_branch_binding_is_not_treated_as_missing(self):
        event = CanonicalToolEvent(
            client="codex",
            tool_name="Write",
            workspace_root="/project",
            branch="feature/FEATURE-1-example",
        )
        for value in (
            "{invalid",
            '{"branch":"feature/FEATURE-2-other","work_item":"STORY-2"}',
        ):
            with (
                self.subTest(value=value),
                patch(
                    "scripts.hook_runtime.read_or_restore_binding", return_value=value
                ),
            ):
                self.assertEqual(_selected_ticket(event), "")

    def test_unset_binding_is_distinct_from_invalid(self):
        event = CanonicalToolEvent(
            client="codex",
            tool_name="Write",
            workspace_root="/project",
            branch="feature/FEATURE-1-example",
        )
        with patch("scripts.hook_runtime.read_or_restore_binding", return_value=None):
            self.assertIsNone(_selected_ticket(event))


class ParentNormalizationTests(TestCase):
    def test_parent_ids_are_normalized_for_both_provider_shapes(self):
        from scripts.integrations.adapters import _work_item

        for payload in ({"parent_id": "FEATURE-1"}, {"parentId": "FEATURE-1"}):
            with self.subTest(payload=payload):
                self.assertEqual(_work_item(payload, {}).parent_id, "FEATURE-1")
