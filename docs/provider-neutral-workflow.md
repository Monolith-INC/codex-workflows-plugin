# Provider-neutral workflow implementation

The workflow is intentionally modeled around logical roles rather than vendor
objects. Skills talk about Epics, Features, User Stories, Tasks, Bugs, states,
artifacts, and development links. Adapters translate that contract into Linear,
Azure DevOps Boards, or the repository-local tracker MCP provider.

The key design promise is that a team can change tracker provider without
rewriting the workflow skills. The provider boundary sits behind the
`workflow-integrations` gateway; the orchestrator remains instruction-only.
Agent-host details are a different boundary: host hook payload parsing and
decision formatting live under `scripts/host_adapters/`, while tracker and SCM
provider behavior lives under `scripts/integrations/`.

## Bootstrap checkpoint

1. Select tracker: Linear, Azure DevOps Boards, or local tracker.
2. Select SCM: GitHub or Azure Repos.
3. Discover provider tools and confirm logical kind/state mappings.
4. Choose a branch template preset or `other`; custom templates must include `{key}`.
5. Persist `.codex-workflows/integrations.json` and verify both MCP servers.

When local tracker is selected, bootstrap creates `.local-tracker/` with state
folders for `backlog`, `ready`, `in_progress`, `done`, and `canceled`; records
are committed by default and the user may instead select the managed ignore
policy. Bootstrap also writes a provider connection to
`.codex-workflows/scripts/integrations/run_local_tracker.py` and binds every
required tracker operation to that local MCP server, the same way remote
trackers bind their advertised tools.

Example non-interactive local bootstrap:

```bash
python3 -m scripts.installer.bootstrap \
  /path/to/codex-workflows-plugin-0.5.25.zip \
  --dest /path/to/app \
  --target all-agents \
  --tracker local_tracker \
  --local-tracker-storage committed \
  --scm github \
  --branch-template 'story/{key}-{slug}'
```

The generated tracker root is deliberately small and inspectable:

```text
.local-tracker/
  backlog/
    STORY-0001.json
  ready/
  in_progress/
  done/
  canceled/
  artifacts/
    STORY-0001/
      implementation-plan-001.md
      resolution-report-001.md
```

Every tracker provider, including the repository-local tracker, exposes the
same logical contract through MCP-discovered bindings: work-item lookup, search,
creation, state transition, children, artifact publication/listing, and
development links.

The bootstrap result must answer these questions for later hooks and skills:

- Which tracker adapter owns work-item state?
- Which SCM adapter owns pull requests and review threads?
- Which provider states map to `backlog`, `ready`, `in_progress`, `done`, and
  `canceled`?
- Which provider kinds map to Epic, Feature, User Story, Task, and Bug?
- Which branch template contains the single required `{key}` placeholder?
- Is tracker enforcement currently `enforced` or `skipped`?

## Tracking pause

`/skip-tracker` records `tracking.mode: skipped` without removing the configured
provider. While skipped, tracker gateway operations and tracker-dependent
workflows are unavailable, and tracker-only hook checks are bypassed. SCM
workflows and protected-branch Git safety remain active. `/resume-tracker`
returns the mode to `enforced`; `/tracking-status` shows the current mode and
provider.

Use pause mode for work that should not claim, transition, or publish to a
tracker item:

```text
/skip-tracker
# edit non-ticket release documentation or investigate locally
/tracking-status
/resume-tracker
```

The mode is a pause, not a removal. Bootstrap-discovered provider bindings,
state mappings, and branch templates remain in `.codex-workflows/integrations.json`.

While paused, tracker calls are rejected through the gateway so workflows do
not accidentally write partial artifacts to a stale provider. The pause is
visible through `/tracking-status`, making it explicit when a repository is
running in untracked mode.

## Work checkpoint

1. Resolve the current branch to exactly one tracker work-item key.
2. Preview and apply the selected work item’s activation with
   `tracker_activate_work_item`. Wait for confirmation before implementation.
3. Publish specification artifacts through the tracker adapter.
4. Implement and verify on the configured branch.
5. Create/link a pull request through the SCM adapter.
6. Publish resolution and verification artifacts, then request logical `done`.

### Activation and reconciliation

An Epic, Feature, Story, Bug, or Task can be activated directly. Activation
changes the selected item and its eligible Backlog or Ready ancestors. An
already Active ancestor is skipped, and traversal continues to its parent.
Descendants, siblings, and dependency links are outside this operation.
A Done or Canceled ancestor blocks activation before writes. Reopening it
requires a separate decision.

Call `tracker_activate_work_item` with `ref` to preview the ordered plan. Apply
the returned `planId` as `expectedPlan` after the project's authorization. The
gateway rejects changed plans. If a write fails or cannot be confirmed, the
result includes confirmed and pending IDs. Preview again against fresh tracker
state before retrying. An already Active target can use `reconcile: true` to
activate missing ancestors without repeating the target transition. This is
also the manual recovery path for an activation made in an external tracker.

Generic tracker transitions to `in_progress` use the same activation rule.
Activation results identify the originating ticket and never issue approval to
implement a ticket. Project-specific approval receipts remain separate. Each
adapter uses its configured permissions and provider operations. Preflight and
read-back do not make a series of remote writes transactional.

Example branch and item flow:

```text
Branch template: story/{key}-{slug}
Branch:          story/ENG-42-add-login
Tracker item:    ENG-42
State path:      backlog -> in_progress -> done
Artifacts:       implementation-plan.md, verification.md, resolution-report.md
SCM link:        pull request URL stored as a development link
```

Expected durable evidence for a finished tracked item:

| Artifact | Produced by | Purpose |
| --- | --- | --- |
| Implementation/spec artifact | `/write-spec` | Defines accepted scope, approach, and verification before implementation. |
| Pull request link | SCM adapter | Connects tracker state to reviewable code. |
| Review report | `/review-pr` | Captures reviewer decisions and follow-up handling. |
| Resolution report | `/resolve-ticket` | Records what changed, how it was verified, and any residual risk. |

## Feature/story checkpoint

1. Resolve the feature work item and list child stories through the tracker adapter.
2. Publish the feature implementation plan; create the feature branch from the bootstrap template.
3. Implement stories on stacked branches with pull requests targeting the feature branch.
4. Reconcile ancestor updates into descendants before further descendant commits.
5. After stories complete, open the feature→trunk pull request, publish closeout artifacts, and request logical `done`.

The generic hierarchy is:

```text
Epic -> Feature -> User Story -> Task
                  -> Bug        -> Task
```

An Epic records the product or organizational outcome. A Feature groups a
deliverable slice. A User Story captures user-facing behavior. A Task captures
implementation work. Bug keeps compatibility with existing defect workflows
and can own Tasks when the work is corrective rather than planned feature work.

Example local hierarchy:

```text
EPIC-0001 Verified delivery
  FEATURE-0001 Quality gates
    STORY-0001 Add canonical quality runner
      TASK-0001 Configure Ruff and mypy
      TASK-0002 Configure Markdown lint
    STORY-0002 Block releases without quality checks
  FEATURE-0002 Tracker flexibility
    STORY-0003 Add skip/resume tracking mode
    STORY-0004 Add local tracker adapter
```

## Interruption recovery

On restart, rerun bootstrap verification, read the configured work item and its artifacts, inspect the linked pull request, and continue from the first incomplete checkpoint. The orchestrator does not reconstruct local session files. If the gateway, credentials, or mappings are unavailable, hooks fail closed; repair the integration configuration and rerun verification before writing.

## Responsibility Boundaries

The orchestrator discovers skills, invokes them, validates contracts, retries
transient failures, and reflects on drafts. The `workflow-integrations` gateway
performs provider calls through configured tracker and SCM adapters. Remote
tracker adapters call remote MCP servers; the local tracker adapter calls the
project-local MCP server, which owns `.local-tracker/` storage. Core skills only
use the abstract contract.
