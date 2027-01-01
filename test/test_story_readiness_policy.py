import json
import unittest
from hashlib import sha256

from scripts.integrations.contracts import (
    ArtifactRef,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from scripts.policy.story_readiness import (
    coverage_decision,
    inventory_decision,
    ready_prerequisites_decision,
    required_artifacts_decision,
)


class StoryReadinessCoverageTests(unittest.TestCase):
    def test_ready_requires_complete_coherent_snapshot(self):
        story = WorkItem(
            "S-1", "S-1", "Story", WorkItemKind.USER_STORY, LogicalState.BACKLOG
        )
        task = WorkItem(
            "T-1",
            "T-1",
            "Task",
            WorkItemKind.TASK,
            LogicalState.BACKLOG,
            parent_id="S-1",
        )
        contents = {
            "requirements": "REQ-1: Work",
            "implementation-plan": "Plan",
            "tech-spec": "Spec",
        }
        revisions = {
            kind: "sha256:" + sha256(content.encode()).hexdigest()
            for kind, content in contents.items()
        }
        artifacts = tuple(
            ArtifactRef(
                kind, kind, kind, revisions[kind], provider_data={"content": content}
            )
            for kind, content in contents.items()
        )
        files = (("lib/work.ts", "modify"),)
        links = (("REQ-1", "T-1"),)
        self.assertTrue(
            ready_prerequisites_decision(
                story, artifacts, (task,), revisions, files, links
            ).allowed
        )
        self.assertFalse(
            ready_prerequisites_decision(
                story, artifacts, (task,), revisions, (), links
            ).allowed
        )
        self.assertFalse(
            ready_prerequisites_decision(
                story, artifacts, (task,), revisions, files, ()
            ).allowed
        )
        active = WorkItem(**{**story.__dict__, "state": LogicalState.IN_PROGRESS})
        self.assertFalse(
            ready_prerequisites_decision(
                active, artifacts, (task,), revisions, files, links
            ).allowed
        )
        content = json.dumps({"id": story.id, "originId": story.id})
        activity = ArtifactRef(
            "activity",
            "workflow-activation-checkpoint",
            "Activity",
            "sha256:" + "a" * 64,
            provider_data={"content": content},
        )
        self.assertTrue(
            ready_prerequisites_decision(
                active, (*artifacts, activity), (task,), revisions, files, links
            ).allowed
        )
        marker = ArtifactRef(
            "ready", "workflow-ready-checkpoint", "Ready", "sha256:" + "b" * 64
        )
        started = ArtifactRef(
            "start", "workflow-start-checkpoint", "Start", marker.revision
        )
        self.assertFalse(
            ready_prerequisites_decision(
                active,
                (*artifacts, activity, marker, started),
                (task,),
                revisions,
                files,
                links,
            ).allowed
        )

    def test_inventory_rejects_unconfined_or_duplicate_paths(self):
        self.assertTrue(inventory_decision((("lib/count.ts", "create"),)).allowed)
        self.assertFalse(inventory_decision(()).allowed)
        for path in (
            "../secret",
            "/absolute",
            "dir/./file",
            ".git/config",
            "C:\\secret",
            "dir\\..\\file",
            "line\nbreak",
            "lib/count.ts — update display",
        ):
            self.assertFalse(inventory_decision(((path, "modify"),)).allowed, path)
        self.assertFalse(
            inventory_decision((("lib/a", "create"), ("lib//a", "modify"))).allowed
        )
        self.assertFalse(inventory_decision((("lib/a", "unknown"),)).allowed)

    def test_exact_specification_revisions_and_contents(self):
        kinds = ("requirements", "implementation-plan", "tech-spec")
        revision = "sha256:" + sha256(b"content").hexdigest()
        artifacts = tuple(
            ArtifactRef(
                kind, kind, kind, revision, provider_data={"content": "content"}
            )
            for kind in kinds
        )
        revisions = {kind: revision for kind in kinds}
        self.assertTrue(required_artifacts_decision(artifacts, revisions).allowed)
        self.assertFalse(required_artifacts_decision(artifacts[:-1], revisions).allowed)
        self.assertFalse(
            required_artifacts_decision((*artifacts, artifacts[0]), revisions).allowed
        )
        self.assertFalse(
            required_artifacts_decision(
                artifacts, {**revisions, "requirements": "sha256:stale"}
            ).allowed
        )
        changed = ArtifactRef(
            "requirements",
            "requirements",
            "requirements",
            revision,
            provider_data={"content": "changed"},
        )
        self.assertFalse(
            required_artifacts_decision((changed, *artifacts[1:]), revisions).allowed
        )
        empty_revision = "sha256:" + sha256(b"").hexdigest()
        empty = ArtifactRef(
            "plan",
            "implementation-plan",
            "plan",
            empty_revision,
            provider_data={"content": ""},
        )
        self.assertFalse(
            required_artifacts_decision(
                (artifacts[0], empty, artifacts[2]),
                {**revisions, "implementation-plan": empty_revision},
            ).allowed
        )

    def test_exact_coverage_and_stale_or_foreign_inputs(self):
        task = WorkItem(
            "T-1",
            "T-1",
            "Task",
            WorkItemKind.TASK,
            LogicalState.BACKLOG,
            parent_id="S-1",
        )

        def check(text, children, links):
            return coverage_decision("S-1", text, children, links).allowed

        self.assertTrue(
            check(
                "REQ-1: First\nREQ-2: Second",
                (task,),
                (("REQ-1", "T-1"), ("REQ-2", "T-1")),
            )
        )
        self.assertFalse(
            check("REQ-1: First\nREQ-2: Second", (task,), (("REQ-1", "T-1"),))
        )
        self.assertFalse(
            check("REQ-1: First\nREQ-1: Duplicate", (task,), (("REQ-1", "T-1"),))
        )
        self.assertFalse(check("REQ-1: First", (task,), (("REQ-1", "foreign"),)))
        self.assertFalse(check("REQ-1: First", (task, task), (("REQ-1", "T-1"),)))
        self.assertFalse(check("REQ-1: First", (), (("REQ-1", "T-1"),)))

    def test_explicit_operational_roles_are_not_product_coverage(self):
        from dataclasses import replace

        delivery = WorkItem(
            "T-1",
            "T-1",
            "Task",
            WorkItemKind.TASK,
            LogicalState.BACKLOG,
            parent_id="S-1",
        )

        def operational(id, role, state=LogicalState.BACKLOG):
            return replace(
                delivery,
                id=id,
                title="Localized or renamed",
                description=f"---\nwork_item_type: Task\ntask_role: {role}\n---\nActual workflow work.",
                state=state,
            )

        staging = operational("T-2", "staging")
        review = operational("T-3", "review")
        breakdown = operational("T-4", "breakdown", LogicalState.DONE)
        links = (("REQ-1", "T-1"),)
        children = (delivery, staging, review, breakdown)

        def check(rows, edges=links):
            return coverage_decision("S-1", "REQ-1: First", rows, edges).allowed

        self.assertTrue(check(children))
        # Native ABT YAML commonly serializes role values as quoted strings.
        self.assertTrue(
            check(
                (
                    operational("T-1", '"delivery"'),
                    operational("T-2", "'staging'"),
                    operational("T-3", '"review"'),
                    operational("T-4", '"breakdown"', LogicalState.DONE),
                )
            )
        )
        self.assertFalse(
            check(
                (
                    delivery,
                    replace(staging, description='---\ntask_role: ["staging"]\n---'),
                    review,
                    breakdown,
                )
            )
        )
        self.assertFalse(check(children, (*links, ("REQ-1", "T-4"))))
        self.assertFalse(
            check((*children, replace(delivery, id="T-5", title="Staging")))
        )
        self.assertFalse(
            check(
                (delivery, replace(staging, description="Staging"), review, breakdown)
            )
        )
        self.assertFalse(
            check((delivery, operational("T-2", "unknown"), review, breakdown))
        )
        self.assertFalse(
            check(
                (
                    delivery,
                    replace(
                        staging,
                        description="---\ntask_role: staging\ntask_role: delivery\n---",
                    ),
                    review,
                    breakdown,
                )
            )
        )
        self.assertFalse(
            check(
                (
                    delivery,
                    staging,
                    review,
                    replace(breakdown, state=LogicalState.BACKLOG),
                )
            )
        )
        self.assertFalse(
            check((delivery, replace(staging, parent_id="OTHER"), review, breakdown))
        )
        self.assertFalse(check((staging, review, breakdown), (("REQ-1", "T-2"),)))
