---
name: start-ticket
description: Start a configured tracker work item and plan its specification artifacts.
---

# Start ticket

Before using a tracker operation, call `workflow_tracking_status`. If tracking is
paused, report that this skill is unavailable until `/resume-tracker` restores the
configured provider.

When setup is missing, invoke the existing bootstrap workflow and preserve the
current branch and work. If configuration recovery or tracker access fails,
explain the actual failure and offer retry or repair. Keep the selected tracker
and its association; switch providers only when the person chooses that change.
After recovery, resume the same work item rather than creating a replacement.

When returning to a paused branch, use `ticket-flow.py resume` before continuing
with Start. Resume restores the selected child from the pause checkpoint.
If the branch tip changed, review the new commit and pass its exact SHA with
`--accept-tip` after approval. If the tracker is unavailable or its scope differs,
keep the checkpoint pending. Repair the saved tracker connection, then retry
resume and continue the saved next action.

If native branch Start or resume reports unfinished prior work, inspect the
exact saved binding, branch tip, associated tracker item and pull-request or
closeout evidence before stopping. Finish or resume genuinely unfinished work
through its native workflow; do not fabricate completion, discard commits or
disable the single-ticket guard. When a previously authorized local trial reset
has an exact native `ticket-flow.py archive-trial --preview` snapshot and its
preserved original board, recover by applying that same snapshot and approved
digest with `archive-trial --apply --snapshot FILE --approve-digest DIGEST
--archived-tracker DIRECTORY`. Read back the owner receipt and retry the same
Start or resume. A lost archival response is resolved by retrying the exact
approved operation, never by removing Git records manually. Do not treat a
missing old Story as abandonment evidence or archive the newly prepared Story
to repair an older association. If the proof of a prior abandoned trial is
missing, report the exact conflict and request only the missing decision or
original evidence, preserving both bodies of work.

Fetch the selected work item through the configured tracker adapter.

If the selected item is Done, inspect its completion evidence before proceeding.
Determine whether Done was recorded in error or completed work has returned; ask
the person only if the available evidence does not establish the distinction.

- For an erroneous Done, select `action: correct`. This restores the same item
  ID to `in_progress`, records the reason durably, and preserves completion evidence.
- For work that returned after verified completion, select `action: recur`. Leave
  the original item Done and create one linked Backlog item with a title.

Use the configured JSON local tracker. Call `tracker_preview_done_action` with
`action`, `originalId`, a stable unique `operationId` for this decision, and
the `reason`. For recurrence, include `title` and optionally `description`.
Present the returned `snapshot` and `approvalDigest` for tracker-write approval
under project rules. After approval, call `tracker_commit_done_action` with the
unchanged `snapshot` and `approvalDigest`. Confirm the result before continuing.
If the response is lost, retry the exact same snapshot and digest with the same
operation ID. Do not change the payload or create a new operation. Reconcile
conflicts or unconfirmed results.

These actions require the atomic JSON local tracker capability. If unavailable,
preserve the original item and report the recovery needed. Do not substitute
separate artifact, transition, or create calls. Normal project Start and
implementation approvals still apply to the corrected or new item.

For unfinished work, reuse the verified ticket-flow association on the current
branch. A configured naming convention can suggest a primary ticket. If the
branch name does not identify it, supply `--primary TICKET` when starting the
branch. Use `--ticket CHILD` to select a direct child. The branch does not need
a ticket ID when the project has removed its naming convention.

If native `ticket-flow.py start` requests the configured source branch, check
its exact revision and the current checkout first. On a clean unrelated
qualification branch at the same source tip, switch to the configured source
and retry native Start. Preserve existing work and resolve conflicting files or
divergent commits before switching; do not bypass the guard by creating a
branch manually just to invoke resume. When the reported paths are generated
artifacts, delegate only the obstruction to their owning plugin's supported
setup or repair operation. Use the exact reported paths, native receipt and
accepted storage settings to distinguish a machine-local registration receipt
from authored documents. A document's accepted Git disposition must be known;
its generated name or folder is not proof that it is private. Preserve tracked
files and unrelated untracked work; do not silently commit, blanket-ignore or
delete them. If policy is genuinely unresolved, obtain only that missing
decision. After the owner confirms repair, recheck the working tree and return
control to this native Start skill: retry the same ticket-flow operation, never
ask UPF to perform the transition or replace the existing work item.

Call `tracker_activate_work_item` without `expectedPlan` to preview activation of
the ticket and its eligible ancestors. After the project authorizes the start
and the plan, call the same operation with the returned `planId` as
`expectedPlan`. Proceed only after an `activated` result. If the operation is
incomplete, inspect the returned failure, preview the remaining work and
reconcile against current tracker state. Do not report a partial activation as
a successful start.

Activation does not issue a Start approval or grant permission to implement an
ancestor. Apply the project's own implementation gates to the selected ticket
and return the verified tracker state and specification artifact plan.

If required specifications are missing, invoke write-spec and publish resulting artifacts through the integration gateway before implementation writes.

When resuming a published Story for a protected Ready checkpoint, prepare its
missing prerequisites before previewing Ready. Inspect the existing plan and
the repository; if the File Inventory is absent or incomplete, refine that
same plan through write-spec and publish/read back its new exact revision.
Do not recreate the Story or Tasks, or treat a previously published plan as
immutable when it lacks required planning information.

If its child Task with explicit `task_role: breakdown` is not Done, first verify
that breakdown really completed: the existing child Tasks are linked to this
Story and the saved plan accounts for them. For a managed local Markdown Task,
use the verified tracker record's `boardPath` under the configured tracker root
to record those actual results and verification in its visible body and complete
its local Definition of Done. Preserve the YAML identity and original approved
description; do not mark evidence complete that has not been verified. Then
for a Backlog Breakdown call `tracker_transition_work_item` for that same
Task with state `done`, `expectedState: backlog` and `expectedTask` containing
the exact tracker
parent, title and description. Read back Done and the original parent; if the
guard rejects, resolve the actual missing evidence and retry, never bypass it.
No new Tasks, separate breakdown approval, or product edits are required for
reconciling an already approved, completed breakdown. If it was not completed,
resume the native breakdown rather than claiming completion.

When the project requires a protected Ready checkpoint, use the successful
`tracker_assess_story_planning` result when available. Otherwise call
`tracker_preview_story_ready` with the selected Story, exact specification
revisions, file inventory and requirement-to-delivery-Task links. Tasks with an explicit
leading `task_role: staging`, `review` or `breakdown` metadata entry are operational.
Breakdown must already be Done. Unmarked Tasks are delivery Tasks. Do not fabricate
requirement links for operational Tasks or infer roles from titles. Present the returned
snapshot for the project's Ready approval. After approval, call
`tracker_commit_story_ready` with that unchanged snapshot and approval digest.
Confirm the returned receipt before proceeding; a retry with the same snapshot
first reads back a previously committed receipt.

Ready and Start are separate decisions. For Start, call
`tracker_preview_story_start` with the same Story and exact Ready revision.
Present its branch-bound plan for the project's Start approval, then call
`tracker_commit_story_start` with that unchanged plan and approval digest.
Confirm the selected Story and Start receipt before implementation. If either
preview or commit fails, preserve the Story and reconcile the reported evidence
with the owner of the obstruction. After repair, call `tracker_verify_story_ready`
with the same Story and existing Ready revision. Resume this native skill and
retry the same Start preview; a confirmed unchanged Ready receipt needs no new
Ready approval. If the Start commit outcome is uncertain, first call the native
`tracker_recover_story_start` with the exact Story, Ready revision and branch.
If the native owner confirms Start has not taken effect, retry the original
approved Start plan only when its digest is unchanged. Missing or ambiguous
read-back is not proof; preserve the evidence and continue native recovery.
Obtain approval if Start was not yet approved or the plan has changed. Do not
create another ticket, invoke a UPF transition, or infer Start from a repaired
obstruction.
