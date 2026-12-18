---
name: resolve-ticket
description: Resolve a tracker work item with a durable resolution and verification artifact.
---

# Resolve ticket

Before reading or changing tracker state, call `workflow_tracking_status`. If
tracking is paused, report that this skill is unavailable until `/resume-tracker`.

Read the work item's specification artifacts and implementation evidence through the tracker and SCM adapters. Produce a resolution report with Problem Recap, Spec Coverage, Implementation Summary, Verification, and Residual Risks. Run Actor-Critic review and publish the accepted resolution_report artifact idempotently.

For a parent with Task children, read the complete child list. Each Task must be
Done or canceled. Review the parent's own current acceptance criteria; a
canceled Task does not establish that those criteria are met. Record a
`parent-acceptance-review` artifact on the same parent with content containing
its `id`, `decision: "accepted"`, and `acceptanceCriteria` with
`descriptionRevision` equal to the SHA-256 digest of the exact current parent
description (prefixed `sha256:`) and `decision: "accepted"`. Set the artifact's
revision to the SHA-256 digest of its exact content. When replacing an earlier
parent acceptance review, include its revision as `supersedes`; preserve the
existing chain and reconcile a fork or incomplete listing before completion.
Re-review when the parent description changes. Read back the selected parent,
Tasks and review before completing it.

For Story delivery, use the current `implementation-verification` and
`requirements-review` artifacts. When replacing either artifact, include the
previous artifact's exact revision in `supersedes` and preserve its history.
Link the review to the exact passing verification for the reviewed commit.
Reconcile conflicting evidence before requesting Done.

Before requesting logical done, ensure the tracker contains specification, resolution, verification, and pull-request artifacts and that the SCM pull request is linked to the work item. Provider state and artifact checks are enforced by hooks.
