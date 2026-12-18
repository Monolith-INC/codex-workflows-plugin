---
name: codex_workflows
description: "Provider-neutral workflow orchestration, integration contracts, and enforced hook policies."
---

# Workflow orchestration

The orchestrator discovers and invokes skills, validates their input/output contracts, retries transient failures, and runs Actor-Critic reflection. It returns instructions and plans; it is not an MCP client or provider proxy.

The separate `workflow-integrations` MCP gateway owns provider transport. Tracker adapters implement work-item retrieval, creation, hierarchy, state transitions, and durable artifact publication. SCM adapters implement pull requests and review threads. Core workflows depend only on those generic contracts.

Bootstrap selects a tracker (Linear, Azure DevOps Boards, or local tracker), an SCM (GitHub or Azure Repos), provider mappings, and optional branch and pull request naming conventions. Hooks enforce the selected branch convention, one mapped work item per worktree, `in_progress` state before writes, artifact prerequisites, and completion evidence. Provider failures fail closed. `/skip-tracker` pauses only tracker-backed enforcement; SCM workflows and protected-branch Git safety remain active until `/resume-tracker` restores tracking.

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
