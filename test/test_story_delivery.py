import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.integrations.config import load_config
from scripts.integrations.contracts import (
    ArtifactRef,
    IntegrationError,
    LogicalState,
    WorkItem,
    WorkItemKind,
)
from scripts.integrations.story_delivery import (
    _evidence,
    assess_story_progress,
    delivery_request,
    preview_delivery,
    resume_story,
)
from scripts.integrations.story_ready import digest


def artifact(kind, payload):
    content = json.dumps(payload, separators=(",", ":"))
    revision = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    return ArtifactRef(kind, kind, kind, revision, provider_data={"content": content})


class DeliveryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tested = artifact(
            "implementation-verification",
            {"id": "S-1", "revision": "a" * 40, "result": "passed"},
        )
        self.review = artifact(
            "requirements-review",
            {
                "id": "S-1",
                "revision": "a" * 40,
                "verification": self.tested.revision,
                "decision": "accepted",
            },
        )
        self.data = {
            "id": "S-1",
            "review": self.review.revision,
            "verification": self.tested.revision,
            "reviewedSha": "a" * 40,
        }

    def test_delivery_requires_exact_current_review_and_verification(self):
        self.assertEqual(len(_evidence((self.tested, self.review), self.data)), 2)
        changed = artifact(
            "requirements-review",
            {
                "id": "S-1",
                "revision": "a" * 40,
                "verification": self.tested.revision,
                "decision": "rejected",
            },
        )
        for artifacts in (
            (self.tested,),
            (self.tested, self.review, changed),
            (self.tested, self.review, self.review),
        ):
            with self.subTest(artifacts=artifacts), self.assertRaises(IntegrationError):
                _evidence(artifacts, self.data)
        with self.assertRaises(IntegrationError):
            _evidence(
                (self.tested, self.review), {**self.data, "reviewedSha": "b" * 40}
            )

    def test_verification_requires_the_current_record_regardless_of_list_order(self):
        superseding_failure = artifact(
            "implementation-verification",
            {
                "id": "S-1",
                "revision": self.data["reviewedSha"],
                "result": "failed",
                "supersedes": self.tested.revision,
            },
        )
        for history in (
            (self.review, self.tested, superseding_failure),
            (superseding_failure, self.tested, self.review),
        ):
            with (
                self.subTest(history=history),
                self.assertRaisesRegex(IntegrationError, "verification.*superseded"),
            ):
                _evidence(history, self.data)
        ambiguous = artifact(
            "implementation-verification",
            {"id": "S-1", "revision": self.data["reviewedSha"], "result": "failed"},
        )
        with self.assertRaisesRegex(IntegrationError, "supersedes field"):
            _evidence((ambiguous, self.review, self.tested), self.data)

    def preview_fixture(self, scm):
        story = WorkItem(
            "S-1",
            "S-1",
            "Story",
            WorkItemKind.USER_STORY,
            LogicalState.IN_PROGRESS,
            description="Current criteria",
        )
        config = SimpleNamespace(
            tracker={"adapter": "local_tracker"},
            scm={"adapter": scm},
            project_root=Path("/fixture"),
        )
        adapter = Mock(config=config.tracker)
        adapter.get_work_item.return_value = story
        adapter.list_children.return_value = ()
        adapter.list_artifacts.return_value = (self.tested, self.review)
        scope = {
            "destination": "local-board",
            "scope": "fixture",
            "receipt": {"kind": "local", "label": "Delivery"},
        }
        adapter._call.side_effect = (scope, {"scope": "fixture"})
        data = {
            **self.data,
            "baseSha": "b" * 40,
            "landedSha": "c" * 40,
            "destination": "refs/heads/main",
            "pullRequest": {"id": "7", "sourceRef": "refs/heads/story/S-1-prove"},
        }
        return adapter, config, data, story, scope

    def test_github_closeout_matches_exact_input_and_selected_tracker_item(self):
        adapter, config, data, story, scope = self.preview_fixture("github")
        adapter._call.side_effect = None
        adapter._call.return_value = scope
        proof = {
            **data,
            "ticketBranch": "story/S-1-prove",
            "ticketTip": data["reviewedSha"],
        }
        with (
            patch("scripts.integrations.story_delivery.subprocess.run") as command,
            patch(
                "scripts.integrations.story_delivery.scoped_branch_item",
                return_value=story,
            ) as selected,
        ):
            command.return_value = SimpleNamespace(
                returncode=0, stdout=json.dumps(proof)
            )
            preview = preview_delivery(adapter, config, data)
            self.assertEqual(
                preview["snapshot"]["landing"], {**proof, "scope": "fixture"}
            )
            self.assertEqual(
                command.call_args.args[0][-2:], ["read-github-landing", "7"]
            )
            selected.assert_called_once_with(
                config.project_root,
                config.tracker,
                proof["ticketBranch"],
                adapter,
                recover=False,
            )
            adapter._call.assert_called_once_with("checkpoint_scope", {})
            for changes in (
                {"baseSha": "d" * 40},
                {"landedSha": "d" * 40},
                {"destination": "refs/heads/other"},
                {"pullRequest": {"id": "7", "sourceRef": "refs/heads/other"}},
            ):
                with self.subTest(changes=changes), self.assertRaises(IntegrationError):
                    preview_delivery(adapter, config, {**data, **changes})
            selected.return_value = replace(story, id="S-2")
            with self.assertRaisesRegex(IntegrationError, "different scoped ticket"):
                preview_delivery(adapter, config, data)

    def test_github_missing_or_null_pr_cannot_use_the_provider(self):
        adapter, config, data, _, scope = self.preview_fixture("github")
        adapter._call.side_effect = None
        adapter._call.return_value = scope
        missing = {key: value for key, value in data.items() if key != "pullRequest"}
        fixture_ref = "refs/upf-fixture-delivery/test"
        for raw in (
            missing,
            {**missing, "pullRequest": None},
            {**missing, "destination": fixture_ref},
        ):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(IntegrationError, "exact verified GitHub"):
                    preview_delivery(adapter, config, raw)
                adapter._call.assert_called_once_with("checkpoint_scope", {})
                adapter._call.reset_mock()

    def test_github_delegates_an_exact_configured_fixture_ref(self):
        adapter, config, data, _, scope = self.preview_fixture("github")
        fixture_ref = "refs/upf-fixture-delivery/test"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / ".codex-workflows" / "integrations.json"
            settings.parent.mkdir()
            settings.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": config.tracker,
                        "scm": {**config.scm, "deliveryFixtureRef": fixture_ref},
                    }
                )
            )
            with patch.dict("os.environ", {"CODEX_WORKFLOWS_CONFIG": str(settings)}):
                config = load_config(root)
            raw = {
                **{key: value for key, value in data.items() if key != "pullRequest"},
                "destination": fixture_ref,
            }
            result = preview_delivery(adapter, config, raw)
            self.assertEqual(result["snapshot"]["landing"], {"scope": "fixture"})
            adapter._call.assert_any_call("verify_delivery", {"input": raw})
            adapter._call.side_effect = None
            adapter._call.return_value = scope
            for refused in (
                {**raw, "destination": fixture_ref + "-other"},
                {**raw, "pullRequest": None},
            ):
                with (
                    self.subTest(refused=refused),
                    self.assertRaisesRegex(IntegrationError, "exact verified GitHub"),
                ):
                    preview_delivery(adapter, config, refused)
            with self.assertRaisesRegex(IntegrationError, "exact verified GitHub"):
                preview_delivery(
                    adapter,
                    replace(
                        config,
                        scm={**config.scm, "deliveryFixtureRef": data["destination"]},
                    ),
                    {**raw, "destination": data["destination"]},
                )

    def test_provider_preview_applies_parent_rules_to_its_snapshot(self):
        adapter, config, data, story, _ = self.preview_fixture("azure_devops")
        child = WorkItem(
            "T-1",
            "T-1",
            "Task",
            WorkItemKind.TASK,
            LogicalState.CANCELED,
            parent_id=story.id,
        )
        review = artifact(
            "parent-acceptance-review",
            {
                "id": story.id,
                "decision": "accepted",
                "acceptanceCriteria": {
                    "descriptionRevision": "sha256:"
                    + hashlib.sha256(story.description.encode()).hexdigest(),
                    "decision": "accepted",
                },
            },
        )
        adapter.list_children.return_value = (child,)
        with self.assertRaisesRegex(IntegrationError, "parent acceptance review"):
            preview_delivery(adapter, config, data)
        adapter.list_artifacts.return_value = (self.tested, self.review, review)
        preview = preview_delivery(adapter, config, data)
        self.assertEqual(
            preview["snapshot"]["children"], [{"id": child.id, "state": "canceled"}]
        )
        self.assertEqual(adapter.get_work_item.call_count, 2)
        self.assertEqual(adapter.list_children.call_count, 2)
        self.assertEqual(adapter.list_artifacts.call_count, 2)
        adapter._call.assert_any_call("verify_delivery", {"input": data})
        adapter.list_children.return_value = (
            replace(child, state=LogicalState.IN_PROGRESS),
        )
        with self.assertRaisesRegex(IntegrationError, "linked task"):
            preview_delivery(adapter, config, data)

    def test_progress_uses_current_verified_review(self):
        class Adapter:
            def __init__(self, rows, children):
                self.config = {"adapter": "local_tracker"}
                self.rows = rows
                self.children = children

            def get_work_item(self, ref):
                return WorkItem(
                    ref, ref, "Story", WorkItemKind.USER_STORY, LogicalState.IN_PROGRESS
                )

            def list_artifacts(self, ref):
                return self.rows

            def list_children(self, _ref):
                return self.children

        done_task = WorkItem(
            "T-1",
            "T-1",
            "Task",
            WorkItemKind.TASK,
            LogicalState.DONE,
            parent_id="S-1",
        )
        review_task = WorkItem(
            "T-2",
            "T-2",
            "Review",
            WorkItemKind.TASK,
            LogicalState.BACKLOG,
            description="---\ntask_role: review\n---\nReview",
            parent_id="S-1",
        )

        def assess(rows, head="a" * 40, children=(done_task, review_task)):
            return assess_story_progress(Adapter(rows, children), "S-1", head)

        self.assertEqual(assess(())["next"], "implement-work")
        with self.assertRaisesRegex(IntegrationError, "unfinished Story Tasks"):
            assess(
                (self.tested,),
                children=(
                    replace(done_task, state=LogicalState.IN_PROGRESS),
                    review_task,
                ),
            )
        self.assertEqual(assess((self.tested,))["next"], "review-story-preflight")
        self.assertEqual(assess((self.tested, self.review))["next"], "delivery")
        with self.assertRaises(IntegrationError):
            assess((self.tested, self.review), "b" * 40)
        rejected = artifact(
            "requirements-review",
            {
                "id": "S-1",
                "revision": "a" * 40,
                "verification": self.tested.revision,
                "decision": "rejected",
            },
        )
        with self.assertRaises(IntegrationError):
            assess((self.tested, rejected))
        with self.assertRaises(IntegrationError):
            assess((self.tested, self.review, self.review))

    def test_resume_requires_verified_receipts_for_each_stage(self):
        from scripts.integrations.story_ready import DEFAULT_CHECKPOINT_KINDS

        kinds = DEFAULT_CHECKPOINT_KINDS
        config = SimpleNamespace(tracker={"checkpointKinds": kinds})

        class Adapter:
            def __init__(self, state, rows):
                self.config = {"adapter": "local_tracker"}
                self.state, self.rows = state, rows

            def get_work_item(self, ref):
                return WorkItem(ref, ref, "Story", WorkItemKind.USER_STORY, self.state)

            def list_artifacts(self, ref):
                return self.rows

        ready = artifact(kinds["ready"], {"id": "S-1"})
        start = ArtifactRef(
            "start",
            kinds["start"],
            "Start",
            ready.revision,
            provider_data={"content": json.dumps({"branch": "story/S-1-test"})},
        )
        done = artifact(kinds["delivery"], {"id": "S-1"})
        self.assertEqual(
            resume_story(Adapter(LogicalState.BACKLOG, ()), config, "S-1", None)[
                "next"
            ],
            "story-readiness",
        )
        with self.assertRaises(IntegrationError):
            resume_story(Adapter(LogicalState.READY, ()), config, "S-1", None)
        with patch("scripts.integrations.story_delivery.verify_story_ready") as verify:
            self.assertEqual(
                resume_story(
                    Adapter(LogicalState.READY, (ready,)), config, "S-1", None
                )["next"],
                "start-ticket",
            )
            verify.assert_called_once()
        with self.assertRaises(IntegrationError):
            resume_story(
                Adapter(LogicalState.IN_PROGRESS, (ready,)), config, "S-1", None
            )
        activation = artifact(kinds["activation"], {"id": "S-1", "originId": "S-1"})
        with patch("scripts.integrations.story_delivery.verify_story_ready") as verify:
            self.assertEqual(
                resume_story(
                    Adapter(LogicalState.IN_PROGRESS, (activation, ready)),
                    config,
                    "S-1",
                    None,
                )["next"],
                "start-ticket",
            )
            verify.assert_called_once()
        with patch(
            "scripts.integrations.story_delivery.verify_story_ready",
            side_effect=IntegrationError("stale", "stale"),
        ):
            self.assertEqual(
                resume_story(
                    Adapter(LogicalState.IN_PROGRESS, (activation, ready)),
                    config,
                    "S-1",
                    None,
                )["next"],
                "story-readiness",
            )
        with patch(
            "scripts.integrations.story_delivery.recover_story_start"
        ) as recover:
            self.assertEqual(
                resume_story(
                    Adapter(LogicalState.IN_PROGRESS, (ready, start)),
                    config,
                    "S-1",
                    None,
                )["next"],
                "implement-work",
            )
            recover.assert_called_once()
        with self.assertRaises(IntegrationError):
            resume_story(Adapter(LogicalState.DONE, ()), config, "S-1", None)
        with patch(
            "scripts.integrations.story_delivery.verify_delivery_receipt"
        ) as verify:
            self.assertEqual(
                resume_story(Adapter(LogicalState.DONE, (done,)), config, "S-1", None)[
                    "step"
                ],
                "done",
            )
            verify.assert_called_once()

    def test_checkpoint_binds_child_states_and_parent_review_set(self):
        parent = {
            "kind": "parent-acceptance-review",
            "title": "Parent",
            "content": "accepted",
            "revision": "sha256:" + "c" * 64,
        }
        snapshot = {
            "state": "in_progress",
            "input": {
                **self.data,
                "baseSha": "b" * 40,
                "landedSha": "a" * 40,
                "destination": "refs/fixture",
            },
            "checkpointKinds": {"delivery": "workflow-delivery-checkpoint"},
            "receipt": {"label": "Delivery"},
            "evidence": [
                {
                    "kind": row.kind,
                    "title": row.title,
                    "revision": row.revision,
                    "content": row.provider_data["content"],
                }
                for row in (self.review, self.tested)
            ],
            "children": [{"id": "T-1", "state": "done"}],
            "parentReviews": [parent],
            "title": "Story",
            "parent": None,
            "descriptionRevision": "sha256:" + "d" * 64,
            "providerScope": None,
        }
        request = delivery_request(snapshot, digest(snapshot))
        self.assertEqual(request["childStates"], [{"id": "T-1", "state": "done"}])
        self.assertEqual(
            request["artifactSets"][0], {"kind": parent["kind"], "artifacts": [parent]}
        )
        with self.assertRaises(IntegrationError):
            delivery_request({**snapshot, "title": "Changed"}, digest(snapshot))
