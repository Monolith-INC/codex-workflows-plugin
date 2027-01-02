# Changelog

## 0.5.39

- Resolve the canonical Agile Task template through the native Toolkit command, independent of the CLI installation path.

## 0.5.38

- Validate real implementation-plan file paths against the inventory contract and remove stale Task-selection wording during native planning recovery.
- Read approved publication batches through the native tracker and reconcile only an exact, confirmed incomplete batch; never duplicate an uncertain write.
- Archive explicitly authorized prior qualification trials with verified board and branch evidence, preserving unmerged commits and refusing ambiguous or active work.
- Diagnose clean-workspace obstructions and let the storage owner repair them. Return control to native Start with the same verified Ready evidence; never transfer transition ownership or bypass the guard.

## 0.5.37

- Scope native publication duplicate title checks to the actual work-item parent, allowing standard operational Tasks under different Stories without weakening duplicate detection within a Story.
- Adopt checked native Agile Breakdown acceptance criteria into the managed tracker Definition of Done. Preserve exact accepted descriptions and reject missing or unchecked current completion evidence.
- Keep already refined native Task content in its canonical template instead of introducing empty generic tracker sections; project exact existing checks into the managed view without marking them done.
- Read native Task roles with the same strict YAML parser as publication, including valid quoted scalars and duplicate-key rejection.

## 0.5.36

- Publish an approved work-item batch through the native tracker with exact read-back and replay protection.
- Require exact requirements, technical specification, implementation plan, file inventory and delivery Task coverage before Story Ready. Preserve artifact revision order and recover the completed Breakdown Task.
- Complete native write-spec publication and active Story execution handoffs. Require completed delivery and staging Tasks before local verification, then select native preflight review without requiring a PR.

## 0.5.35

- Promote the qualified native Markdown tracker, exact Story migration, durable checkpoint handling, artifact publication, and guarded active Task completion from dev.1–dev.12.

## 0.5.35-dev.12

- Support guarded completion of an active local Task while requiring its native Definition of Done; preserve exact Backlog reconciliation.

## 0.5.35-dev.11

- Keep native activation scoped to the selected native local provider. Validate exact Task completion under the existing native board lock and Definition of Done policy. Return the stored content on first native artifact publication, as on readback.

## 0.5.35-dev.10

- Initialize the native board installer with the same runtime import root as the gateway. Exercise native guarded activation, failure and lost-ack recovery against the actual owner boundary.

## 0.5.35-dev.9

- Resolve the original Story alias only through a verified native migration receipt and return its canonical continuation reference.

## 0.5.35-dev.8

- Persist native guarded activation with the existing compact grant and checkpoint journal when the selected local provider is CWP. Preserve the native Ready/Start sequence and reject generic activation-receipt publication.

## 0.5.35-dev.7

- Select and upgrade the native local board through CWP, with an explicit migration-bound switch for an active Story. Preserve independent configuration and retire only the old tracker transport. Upgrade exactly owned host MCP registrations without losing Codex tool approval metadata.

## 0.5.35-dev.6

- Add an explicit native Markdown migration preview and digest-approved atomic handover for a single previously started standalone local Story with pending Tasks and a verified completed Breakdown. Preserve original Ready/Start receipts as historical evidence, revalidate their mapped scope with native checkpoint policies, and support exact replay without issuing a new Start.

## 0.5.35-dev.5

- Default new local installer setups to a visible Markdown board; preserve existing tracker choices.
- Store native Markdown work items with strict, versioned YAML frontmatter using packaged PyYAML and descriptive names from one durable numeric sequence. Preserve legacy record reads, original source and accepted Agile documents.
- Reuse native guarded Ready/Start/Delivery, keyed create, update, correction and recurrence paths for Markdown; recover interrupted board writes and protect versioned evidence from link edits.
- Rebind only verified native transport definitions on upgrade. No automatic conversion of a legacy or UPF board.

## 0.5.35-dev.4

- Reuse the compact request-digest grant for configured checkpoint connections that opt in, preserving the complete guarded request on the provider transport.

## 0.5.35-dev.3

- Accept canonical local tracker UUID keys throughout native branch resolution and ticket-flow, preserving existing numeric and prefixed keys.

## 0.5.35-dev.2

- Require exact product requirement coverage by delivery Tasks; recognize explicit native operational Task roles without fabricating requirement links.
- Preserve exact Story child identity checks and require Breakdown to be Done.

## 0.5.35-dev.1

- Preserve Codex per-tool approval settings when verifying or repeating install for an already-owned registration. Continue rejecting changed launcher definitions and unknown settings.

## 0.5.34

- Add an opt-in MCP lifecycle command for Codex, Claude Code, and Cursor. Project owners can install, adopt, verify, repair, or uninstall selected registrations without wiring hooks or configuring a tracker or SCM.
- Preserve existing bootstrap behavior and allow each host to adopt matching legacy registrations for separate management.

## 0.5.33

- Protect local JSON Ready and Start writes with separate approvals, exact destination and request checks, receipt verification, and reconciliation on uncertain outcomes.

## 0.5.32

### Local tracker layout continuity

- Preserve verified local JSON checkpoint scope and indexed artifact identities across the canonical capitalized layout migration.
- Reject artifact filename collisions without overwriting existing data.

## 0.5.31

### Ticket lifecycle and tracker adapters

- Preserve scoped branch associations and paused work through interruptions and configuration changes.
- Apply selected safeguards and naming conventions across supported hosts, and verify delivery and completion evidence before closeout.
- Support retry-keyed local tracker creation and sparse updates through the configured adapter. Local scope and file locking protect concurrent changes.
- Require explicit Linear team and project configuration for native writes; supply these through `--integration-config`.
- Keep Azure generic writes guarded; use its scoped, revision-checked operations where supported.

## 0.5.30

### Ticket activation

- Activate the selected ticket and its eligible ancestors through one tracker operation.
- Preview activation before applying it and reconcile missing transitions after an interrupted write.
- Hand off from branch registration to `/start-ticket`. Status-only activation keeps implementation approval separate.

## 0.5.29

### Ticket delivery and recovery

- Added plugin-owned ticket-flow safeguards and host hooks with explicit branch-to-ticket association.
- Added automatic restoration from the last valid integration configuration, retaining invalid input for diagnosis.

## 0.5.28

### Linked Markdown synchronization

- Added Azure revision-guarded updates, read-back, offline replay, and explicit conflict resolution. Linear can refresh and queue local changes.
- Added task adoption by stable source identity and reviewed bulk description formatting.
- Moved provider calls outside the board lock and rechecked local completion evidence before applying or sending Done.

## 0.5.27

### Markdown local tracker

- Added opt-in Markdown board setup with a preview and explicit confirmation. Existing JSON projects retain their storage format.
- Added shared numeric IDs, lane and link reconciliation, and recovery for interrupted board writes.
- Added preview and apply for selected Markdown, JSON, and configured provider imports, with source provenance and attachment preservation.
- The local Definition of Done requires local checklist evidence. Older imports with uncertain provenance stay pending for review.

## 0.5.26

### Stacked feature landing

- Added `/merge-story-stack-into-feature` skill, command, workflow, and binding rules to merge stacked Story branches into the Feature branch oldest→newest with merge commits only (never squash/rebase).
- Hooks deny `git rebase` and force-push while `.codex-workflows/active-stage` (or `CODEX_WORKFLOW_STAGE`) is set to `merge-story-stack-into-feature`.
- Documented the lifecycle gap fill between `reconcile-feature-stack` and `finish-feature-development`.

## 0.5.25

### Local tracker MCP

- Added a repository-local tracker MCP provider so local tracker installs use the same bound provider contract as remote tracker integrations.

## 0.5.24

### Quality gates

- Added `scripts/quality.py` as the canonical check/fix runner for plugin validation, Ruff linting and formatting, mypy, unit tests, and Markdown linting.
- Bootstrapped pinned Python and Node developer toolchains with Ruff, mypy, and `markdownlint-cli2`; CI and tag release now run the canonical quality gate before packaging.
- Added Markdown lint configuration for tracked docs and templates, including MD032 blank-line enforcement, and normalized the documentation baseline.
- Enabled Ruff timezone checks and replaced naive timestamp creation with UTC-aware timestamps in hook payload capture and release packaging.

### Tracking flexibility

- Added `/skip-tracker`, `/resume-tracker`, and `/tracking-status` commands plus `tracking.mode` persistence so teams can pause tracker enforcement without losing provider configuration.
- Bypassed tracker-only hooks and tracker gateway operations while tracking is skipped, while keeping SCM workflows and protected-branch Git safety active.
- Added the repository-local tracker integration with Epic -> Feature -> User Story -> Task roles, state-folder storage under `.local-tracker/`, versioned artifacts, and development links.
- Added bootstrap support for local tracker storage policy (`committed` by default, or managed ignore entry) and released `epic-template.md`.

### Package architecture

- Added neutral `codex-workflows-plugin.json` as the package manifest for release name/version validation.
- Made bootstrap the owner of project-local `.cursor/`, `.claude/`, `.agents/`, `.codex/`, hook, and MCP configuration generation.
- Moved agent-host hook payload adapters into `scripts/host_adapters/`, keeping tracker/SCM provider adapters centralized under `scripts/integrations/`.

## 0.5.23

### Linear MCP compatibility

- Updated Linear tracker discovery to prefer the current `save_issue` and `save_comment` MCP tools for write operations.
- Updated bootstrap defaults so rewiring Linear integrations preserves create, transition, publish, and development-artifact link bindings.
- Added regression coverage for renamed Linear write bindings in discovery and installer defaults.

## 0.5.22

### Documentation and install

- README rewrite with curl install one-liner and Monolith-INC repo slug.
- Release workflow uploads zip and `install.sh` on `v*` tags.

### Quality and CI

- mypy fix in orchestrator handlers.
- Tracked workflow templates in `skills/codex_workflows/resources/templates` for CI.

## 0.5.21

### Provider-neutral workflow

- Replaced provider-specific workflow assumptions with tracker and SCM adapters (Linear, Azure DevOps Boards, GitHub, Azure Repos).
- Added the `workflow-integrations` MCP gateway; the orchestrator stays instruction-only.
- Durable work state and artifacts live on the configured tracker; SCM adapters own PRs and review threads.
- Hooks fail closed when integration configuration or provider access is unavailable.
- Removed local workflow persistence and bypass capabilities.

### Bootstrap and discovery

- Bootstrap wizard confirms logical kind/state mappings and writes `.codex-workflows/integrations.json`.
- Provider capability discovery resolves MCP tool bindings; GitHub uses `gh` instead of MCP discovery.
- Post-install verification checks bindings, mappings, and MCP server wiring.
- Azure org placeholders expand from env/remote at config write and again via `expandvars` at spawn.

### Integrations hardening

- Idempotent artifact publication with `created`/`reused` outcomes, bounded retry, and gateway stderr telemetry.
- Fixture-backed adapter contract tests for Linear, Azure DevOps, GitHub, and Azure Repos.
- MCP client sends required `initialize` params and enforces read deadlines with `select`.
- GitHub PRs map `headRefName`/`baseRefName`; `link_work_item` appends a durable PR-body marker.

### Feature orchestration

- Restored feature workflow markdown resources and finish/reconcile commands.
- Orchestrator handlers for feature-implementation, finish-feature-development, and reconcile-feature-stack emit structured story plans over the same contracts.

## 0.5.20

- `review-pr` dual SCM support: GitHub via `gh` / Azure DevOps via MCP
- First-run SETUP wrote project-local `.codex-workflows/scm-provider.json` (superseded by `integrations.json` in 0.5.21)
- GitHub path requires `-R` from settings; REST fallback is root-comment only
- Azure mechanics use settings `repo` (no origin re-parse during INGEST/ACT)
