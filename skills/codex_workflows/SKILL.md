---
name: codex_workflows
description: "Provider-neutral workflow orchestration, integration contracts, and enforced hook policies."
---

# Workflow orchestration

The orchestrator discovers and invokes skills, validates their input/output contracts, retries transient failures, and runs Actor-Critic reflection. It returns instructions and plans; it is not an MCP client or provider proxy.

The separate `workflow-integrations` MCP gateway owns provider transport. Tracker adapters implement work-item retrieval, creation, hierarchy, state transitions, and durable artifact publication. SCM adapters implement pull requests and review threads. Core workflows depend only on those generic contracts.

Bootstrap selects a tracker (Linear, Azure DevOps Boards, or local tracker), an SCM (GitHub or Azure Repos), provider mappings, and optional branch and pull request naming conventions. Hooks enforce the selected branch convention, one mapped work item per worktree, `in_progress` state before writes, artifact prerequisites, and completion evidence. Provider failures fail closed. `/skip-tracker` pauses only tracker-backed enforcement; SCM workflows and protected-branch Git safety remain active until `/resume-tracker` restores tracking.

## Execute an active Story

When the native `tracker_resume_story` result for the current Git HEAD is
`in-progress` with next action `implement-work`, continue the same Story.
This is a logical action, not a request to locate a skill with that name.
Accept the Story reference as the input. Keep the existing branch, approved
Start receipt and implementation authorization; do not repeat unchanged
approval or create a new plan. If native recovery cannot verify Start, use
`start-ticket` to resolve the specific failure before editing.

1. Read the Story, complete child list and linked artifacts with
   `tracker_get_work_item`, `tracker_list_children` and `tracker_list_artifacts`.
   Use the exact approved requirements, technical specification and plan
   identified by the Ready/Start evidence. The successful native Story resume
   has already recovered Start and checked those exact artifacts. Do not
   reopen Ready on an active Story or replace the plan with another format.
2. Follow the plan's explicit Task mapping, dependencies and staging needs.
   Resume the active unfinished Task first. Otherwise select the next
   unfinished Task on the same Story. Reuse actual completion evidence;
   do not count operational staging, review or breakdown as delivery Tasks.
3. Obtain the Task brief from the Task description and its Definition of Done,
   bound requirement IDs and relevant approved plan section, including the
   file inventory and checks. Perform the work inline under the native scope
   and tracking guards, or delegate this bounded brief if authorized.
   Activate the selected Task through the native activation workflow and
   verify its current state before work.
4. Record actual work and verification on the same Task. On the local
   Markdown board, read the native Task's provider `boardPath` under the
   configured board root. Edit only the visible Markdown body: Result,
   Work, Verification, Original Description and the Task's Definition of Done.
   Preserve the YAML identity and exact approved description. Do not use
   `tracker_update_work_item` to store completion evidence in description
   metadata. If that happened, restore the exact original from the native
   pre-update read and repair the visible checklist before retrying Done. Mark Done through the native tracker transition only when
   its checks and Definition of Done pass; read back the original Task state.
   On failure, retain the Task and explain the reason with exact references.
   Resolve or retry the same Task rather than opening a different one.
5. After all delivery and staging Tasks have completed, run the plan's
   required final checks against the exact current changes. Use native
   `commit-prep` and project branch/inventory safeguards to prepare the local
   commit of approved code and tests **before whole-branch preflight**.
   Confirm no approved changed or new file was omitted and no unrelated file
   was included. A tracked diff hash is not evidence of untracked new tests.
   Publish the `implementation-verification` artifact using the native
   gateway with JSON `id`, exact checked commit `revision`, `result`, actual
   checks and limitations. Use the SHA-256 of the exact content as artifact
   revision. Refer to the previous revision in `supersedes` when replacing
   it. Read back the publication and call `tracker_resume_story` with the
   exact current Git HEAD. Report passing checks separately from requirement
   acceptance; do not publish passing verification for unfinished work.
6. Follow the native review handoff: preflight on the complete local branch
   at the verified commit. Postflight is a separate native review against
   an explicitly verified open pull request, not a prerequisite for local
   verification. The Review Toolkit owns its review. Return the actual
   verdict and exact review evidence; publish `requirements-review` on
   the same Story only with actual acceptance, using `id`, exact Git
   `revision`, `verification` artifact revision and `decision`.
   Keep incomplete or inconclusive acceptance explicit. Reconcile the
   review Task with actual evidence; do not substitute a successful
   worker acknowledgement for acceptance. Respect separate delivery and
   publication authorization; never open a PR just to satisfy review.

## Small edits without a ticket

Before invoking an editing tool without a verified ticket, check the configured
`tracker.ticketFlow.smallEdit` policy and describe the file and proposed change.
Ask the requester to use an existing ticket, create a ticket, or continue without
a ticket. Offer the third choice only when policy allows the bounded edit and the
checkout is clean. Reuse Start for an existing ticket. Use the configured backlog
workflow for a new ticket and Start it before editing. For Continue, perform only
the agreed edit to one existing tracked file on the project's source branch.
An eligible edit still goes through the project's other safeguards. The hook
checks eligibility and scope. The requesting conversation records the choice.

For a path outside an approved file inventory, show the affected paths and
explain why the new path is needed. Offer to review the scope before editing.
After the review, use a path in the current scope or obtain approval to update
the inventory. Observe the project's warning or blocking mode.
