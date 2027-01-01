---
name: write-spec
description: Generate tracker-backed specification artifacts with Actor-Critic review.
---

# Write specification

Before publishing tracker artifacts, call `workflow_tracking_status`. If tracking
is paused, report that this skill is unavailable until `/resume-tracker`.

Use the work-item description, requirements, and implementation context supplied by the tracker adapter. Select logical artifact kinds (RFC, ADR, design doc, technical specification, implementation plan, bugfix specification, or API contract), draft them, and run the shared Actor-Critic critic.

Pass prior critic history explicitly between attempts. The orchestrator keeps
retry/reflection state in memory for the invocation.

For an implementation plan, inspect the actual codebase before review. Provide
an explicit File Inventory of project-relative paths with create, modify, or
delete actions. Each bullet contains only an action and exact path, never an
inline explanation. Confirm modify/delete paths exist and create paths do not.
Put rationale in the plan's milestones. Preserve the existing plan and its task
mapping; refine the same file rather than creating another plan. Replace draft
statements about pending Task selection with the exact existing selected Task
IDs. Check optional values, defaults and cancellation against approved
requirements; do not introduce contradictory behavior.

For Story implementation planning, use the existing registered named requirements
and exact delivery Task IDs. Prepare or reuse the technical specification
(`tech-spec`) before refining the plan. Preserve requirements written by their
native author; do not derive or rewrite product requirements from existing Tasks.
In the refined plan include `## Planning Inputs` with `- requirements: sha256:...`
and `- tech-spec: sha256:...` using the exact verified revisions.
Include `## Requirement Coverage`, with one line
`- FR-1: TASK-0002` for each exact requirement/Task pair (repeat the requirement
for multiple related delivery Tasks). Use the actual identifiers. Operational
Tasks are excluded from this mapping.

After reviewing, publishing and reading back both specifications and the plan,
call `tracker_assess_story_planning` with the exact Story ID. If incomplete,
resolve the reported missing inputs or evidence and retry. A missing requirements
artifact requires the approved requirements author's output: register its exact
bytes as `requirements`, with SHA-256 revision, through the native tracker
publication workflow. Do not fabricate requirements or recreate the Story.
A successful result contains the native Ready preview, not a Ready approval.
Read the returned file inventory and coverage against the actual codebase and
current Tasks. If the preview or your own inspection identifies a concrete
planning defect, correct the existing native specification or plan through the
same Actor-Critic, publish and read back the revised artifact, then reassess.
Do not stop after identifying an internally resolvable defect or ask the user
to correct it. Ask only for a missing decision that would alter approved scope.
Return the verified clean preview to the caller. Do not start implementation.

## Publish and verify

1. When the critic returns `mode: publication_required`, review has succeeded
   but the skill is not complete. Execute the returned `next_action.tool`
   (`tracker_publish_artifact`) with its exact arguments, including content
   and idempotency revision. Do not edit the accepted content or invent a revision.
2. Execute the returned `next_action.verify.tool` (`tracker_list_artifacts`) with
   its exact arguments. Confirm the same artifact kind, title, revision and
   content for the same work item. The local tracker persists the accepted
   artifact in its managed records; do not create a bypass file.
3. Return the verified artifact reference and revision only after read-back
   matches. On a failed or uncertain publication, read back first; if absent,
   resolve the failure and retry the same publication. Do not redraft, create a
   second artifact, or advance the workflow while publication is unverified.

An orchestrator invocation reporting `status: completed` is not a publication
receipt. A critic rejection or template-only response must not publish anything.
