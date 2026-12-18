import json
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

from scripts.integrations.adapters import _complete_items
from scripts.integrations.contracts import (
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from scripts.integrations.local_tracker import LocalTrackerStore
from scripts.policy.parent_completion import (
    check_parent_completion,
    parent_completion_decision,
)


def digest(text):
    return "sha256:" + sha256(text.encode()).hexdigest()


class ParentCompletionTests(unittest.TestCase):
    def test_partial_or_unreadable_listing_is_not_treated_as_empty(self):
        self.assertEqual(_complete_items({"items": [], "hasMore": False}), [])
        for value in (
            {"items": [], "hasMore": True},
            {"items": [], "nextCursor": "next"},
            {},
        ):
            with self.assertRaises(IntegrationError):
                _complete_items(value)

    def setUp(self):
        self.parent = WorkItem(
            "STORY-0002",
            "STORY-0002",
            "Parent",
            WorkItemKind.USER_STORY,
            LogicalState.IN_PROGRESS,
            description="Current parent criteria",
        )
        self.task = WorkItem(
            "TASK-0003",
            "TASK-0003",
            "Task",
            WorkItemKind.TASK,
            LogicalState.CANCELED,
            parent_id=self.parent.id,
        )
        content = json.dumps(
            {
                "id": self.parent.id,
                "decision": "accepted",
                "acceptanceCriteria": {
                    "descriptionRevision": digest(self.parent.description),
                    "decision": "accepted",
                },
            }
        )
        self.review = ArtifactRef(
            "review",
            "parent-acceptance-review",
            "Review",
            digest(content),
            provider_data={"provider_data": {"content": content}},
        )

    def test_terminal_tasks_need_review_of_current_parent_description(self):
        self.assertTrue(parent_completion_decision(self.parent, (), ()).allowed)
        self.assertFalse(
            parent_completion_decision(self.parent, (self.task,), ()).allowed
        )
        self.assertTrue(
            parent_completion_decision(
                self.parent, (self.task,), (self.review,), self.review.revision
            ).allowed
        )
        changed = WorkItem(**{**self.parent.__dict__, "description": "New criteria"})
        self.assertFalse(
            parent_completion_decision(changed, (self.task,), (self.review,)).allowed
        )
        active = WorkItem(**{**self.task.__dict__, "state": LogicalState.IN_PROGRESS})
        self.assertFalse(
            parent_completion_decision(self.parent, (active,), (self.review,)).allowed
        )
        self.assertFalse(
            parent_completion_decision(
                self.parent, (self.task,), (self.review,), "sha256:stale"
            ).allowed
        )
        foreign = WorkItem(**{**self.task.__dict__, "parent_id": "OTHER"})
        self.assertFalse(
            parent_completion_decision(self.parent, (foreign,), (self.review,)).allowed
        )
        self.assertFalse(
            parent_completion_decision(
                self.parent, (self.task, self.task), (self.review,)
            ).allowed
        )

    def test_local_tracker_uses_its_real_task_and_review_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalTrackerStore(
                {
                    "projectRoot": str(Path(tmp)),
                    "root": ".local-tracker",
                    "adapter": "local_tracker",
                }
            )
            parent = store.create_work_item("user_story", "Parent", "Current criteria")
            task = store.create_work_item("task", "Task", "", parent.id)
            store.transition_work_item(task.id, "canceled")
            content = json.dumps(
                {
                    "id": parent.id,
                    "decision": "accepted",
                    "acceptanceCriteria": {
                        "descriptionRevision": digest(parent.description),
                        "decision": "accepted",
                    },
                }
            )
            store.publish_artifact(
                parent.id,
                "parent-acceptance-review",
                "Review",
                content,
                digest(content),
            )
            self.assertTrue(
                check_parent_completion(store, parent, digest(content)).allowed
            )

    def test_supersession_is_explicit_and_independent_of_listing_order(self):
        content = json.dumps(
            {
                "id": self.parent.id,
                "decision": "rejected",
                "supersedes": self.review.revision,
            }
        )
        newer = ArtifactRef(
            "new",
            "parent-acceptance-review",
            "Review",
            digest(content),
            provider_data={"content": content},
        )
        self.assertFalse(
            parent_completion_decision(
                self.parent, (self.task,), (newer, self.review)
            ).allowed
        )
        competing = ArtifactRef(
            "other",
            "parent-acceptance-review",
            "Review",
            self.review.revision,
            provider_data=self.review.provider_data,
        )
        self.assertFalse(
            parent_completion_decision(
                self.parent, (self.task,), (self.review, competing)
            ).allowed
        )


if __name__ == "__main__":
    unittest.main()
