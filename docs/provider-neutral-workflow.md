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

## Gateway and adapter ownership

```text
Host or client → Codex Workflows gateway → selected tracker adapter
                                          ├─ Local tracker
                                          ├─ Linear
                                          └─ Azure DevOps Boards
                      └→ selected SCM adapter → GitHub or Azure Repos
```

The gateway exposes logical work-item and artifact operations through configured
bindings. The selected adapter maps identities, states, payloads and failures
for its provider. The local tracker also uses an adapter. Tracker and SCM are
selected independently; a tracker adapter does not choose the SCM.

New local setups select Markdown by default, with configured visible root and state folders. Existing JSON configurations remain unchanged. The local provider owns file locking, scoped writes and guarded lifecycle receipts. Markdown requires the Agile Toolkit. Linear's native
create and update path requires a compatible connector, configured mappings,
and explicit `team` and `project` values in the supplied
`--integration-config` JSON. Default Linear bootstrap alone does not set these
values. Supported operations depend on the selected bindings; native Ready,
Start and verified Done are not implied by this setup. Azure Boards uses its
configured organization and project with scoped, revision-checked operations
where available; generic unguarded Azure writes are intentionally refused on
that path. Confirm each installed provider's actual capabilities before use.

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

## Project safeguard choices

Setup can enable ticket-flow safeguards, select the pull-request title pattern,
and choose whether an out-of-scope change blocks or warns. The default is to
block. `.codex-workflows/selected-safeguards.generated.md` records these
choices from `integrations.json`; setup preserves a manually edited record and
asks for reconciliation instead of overwriting it.

Setup also chooses whether unfinished ticket work blocks or warns before a
different ticket starts. `tracker.ticketFlow.oneTicketMode` defaults to `block`.
In `warn` mode, the workflow retains each ticket and pause checkpoint in local
Git configuration and restores the matching record on resume. A dirty checkout
still blocks a branch switch so that uncommitted changes are preserved.

Projects may explicitly allow a small unticketed edit by adding this object to
`tracker.ticketFlow` in their integration configuration:

```json
"smallEdit": { "mode": "allow", "maxBytes": 4096, "paths": ["docs"] }
```

The exception applies to one update patch within the named project-relative
paths, bounded by the configured byte limit. The checkout must be clean, with
no registered active ticket and no configured harness session. Other edits use the ordinary
ticket safeguards. Set `mode` to `block` to disable the exception.

An optional `receiptVerifier` in `tracker.ticketFlow` connects finish to a
trusted verifier. It specifies an absolute `command`, its `args`, the saved
`associationTracker` and `associationScope`, and the verifier's `provider` and
`scope`. The verifier must return the selected ID and exact verified receipt.
Without this option, finish checks the configured tracker state but does not
assert that an external delivery receipt was verified. The receipt must match
the selected ticket, reviewed branch tip and landed merge.

Projects may also configure `completionCommand` with an absolute `command` and
`args` that invoke their existing delivery closeout. It requires `receiptVerifier`.
After PR closeout, run `ticket-flow.py finish --done TICKET --delivery-input FILE
--approve-digest DIGEST` with the exact input and previously approved digest.
The workflow checks the selected tracker association, ticket state, branch tip
and merge before calling the command. It reads back the same ticket and receipt
before finishing. If the command response is lost, it reads back before reporting
an uncertain outcome; it does not automatically repeat a write. When the
completion command is absent, use the project's existing closeout and then run
`finish --done TICKET`.

GitHub delivery previews require the exact merged PR from ticket closeout.
A project that uses a local fixture can set `scm.deliveryFixtureRef` to its
exact ref under `refs/upf-fixture-delivery/`. For that ref, omit `pullRequest`
and use the configured tracker's fixture verifier.

For a reviewed combined delivery, record the exact source and delivery PRs and
revisions with `record-combined` before running `closeout` for the delivery PR.
The source patch must still apply in reverse to the reviewed delivery, landed
merge, and current source branch. This conservative comparison blocks a
reverted or materially changed patch and requires reconciliation when the
change has been rewritten. Finish repeats the comparison before clearing the
ticket.

For the local tracker, a numeric branch key may resolve to a work-item key with
the same numeric suffix when that suffix is unique across the local board. The
workflow records the full canonical work-item ID. If multiple items share the
number, resolution stops and the full work-item key is required.

## Explicit local trial archive

An abandoned local trial is not a delivered ticket. Before resetting a test
checkout, preview `ticket-flow.py archive-trial --preview` while the original
local board and its ticket associations remain available. The preview binds the
exact Git records, original branch tips, board fingerprint and checkout. Review
and authorize that specific reset; preserve the preview and original board in
one external private archive. After moving the prior workspace files to that
archive, run `ticket-flow.py archive-trial --apply --snapshot FILE
--approve-digest DIGEST --archived-tracker DIRECTORY` from the same checkout.

The owner verifies the preserved board, rechecks remote and checkout safety,
renames exact historical branches into a non-ticket archive namespace (commits
and reflogs remain), and clears only the captured CWP records. It records intent
before changes and returns a read-back receipt with the old/new branch map.
A retry of the same approved operation resumes any interrupted archive or
returns the confirmed receipt. Use `archive-trial --status` to inspect remaining
local ticket records and branch names before declaring a trial reset complete.
Open pull requests, unmerged remote branches, ambiguous records, missing prior
items or changed evidence stop archival. No tracker item is marked Done. Do not
use this exceptional operation as a substitute for normal ticket closeout or
native Start authorization.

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

### Protected Ready and Start on local JSON

For a protected Story lifecycle, Ready and Start are separate approvals. Ready
uses `tracker_preview_story_ready` with the selected Story, exact specification
artifact revisions, file inventory, and requirement coverage. The approval is
for the returned snapshot and digest. Start then uses
`tracker_preview_story_start` with that Story and exact Ready receipt; its
separate approval is bound to the verified current branch. Commit each unchanged
preview with its own approval digest. Continue only after the returned receipt
is read back and confirmed. A failed or uncertain result stays pending for
reconciliation; retry only the same approved input so the gateway can read back
an existing receipt.

The automatic guarded route applies only when the configured tracker is
`local_tracker`, storage is JSON, and its Python connection points to the
bundled `scripts/integrations/run_local_tracker.py`. The gateway reads the
provider's checkpoint scope and binds the write to its exact destination and
scope. Ready carries the selected Story, expected state and hierarchy, current
children, evidence revisions, inventory, coverage, and Ready receipt. Start
carries the same Story, exact Ready receipt, branch, expected state, and guarded
activation/Ready artifact history. The local provider validates these together
and commits the record transition and receipt under its file lock.

The local write requires a one-call grant containing the exact request digest
and destination. The tracker process exposes its guarded Story checkpoint tool
only while that grant is present, and rejects a request whose digest or
destination differs. Ready approval does not authorize Start, and neither
approval authorizes implementation by itself. If the configured connection,
storage format, scope, branch, preview, or receipt does not match, stop and
repair or reconcile the same Story; do not fall back to separate generic
transition or artifact writes, change tracker destinations, or create a
replacement item to bypass the guard. Other providers need their own verified
guarded capability; this local route does not imply support for them.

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

### Preserving local JSON layout identities

A verified migration from the default lowercase JSON layout to `Backlog`,
`Ready`, `Active`, `Done`, `Canceled`, and `Artifacts` may retain its prior
checkpoint scope using `.layout-continuity.json` in the tracker root. It holds
`version: 1`, resolved absolute `project` and `root` paths, `legacyScope` (the
original default-layout scope digest), and `artifactIndexSha256` (the SHA-256
of the exact artifact index bytes). Only that exact project, root, and layout
accept the binding. Invalid bindings fail closed. With no binding the current
layout has its own scope.

The required `.layout-artifact-identities.json` contains `version: 1` and an
`artifacts` object mapping each original `artifacts/<item>/<filename>.md` ID
to the SHA-256 of its complete original file bytes. Include an empty object if
there are no historical artifacts. Indexed files under `Artifacts` are checked
before historical IDs are returned. URLs point to current files, and new
unindexed artifacts use current IDs. Changing the bound index requires an
intentional migration procedure, not a routine edit.

These files do not perform or validate migration: back up and inventory the
board, compare data and verify restoration before removing old data. Literal
historical filesystem paths require a separate resolver.
