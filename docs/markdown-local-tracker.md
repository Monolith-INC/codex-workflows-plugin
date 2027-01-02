# Markdown local tracker

Markdown is the default for new local setups. The installer suggests the existing visible `AI_Codex/Tickets` root when `AI_Codex` exists, otherwise `Tickets`. It previews the root, lane mapping, Git ignore policy and Toolkit readiness and asks for confirmation before installation. A routine upgrade does not convert an existing JSON board or its configured location.

For noninteractive setup, first run the command below without the confirmation flag to review the preview. Then repeat it with `--confirm-markdown-tracker` to install:

```sh
python3 -m scripts.installer.bootstrap --dest /path/to/project --target all-agents \
  --tracker local_tracker --scm github --local-tracker-format markdown \
  --toolkit-executable /absolute/path/to/agile-backlog-toolkit/bin/agile-backlog-toolkit \
  --local-tracker-root AI_Codex/Tickets --local-tracker-storage committed
```

The new setup defaults to `Backlog`, `Ready`, `Active`, `Done`, and `Canceled` for the logical states `backlog`, `ready`, `in_progress`, `done`, and `canceled`. Existing choices are preserved. Set `--local-tracker-lanes` to a JSON object mapping each of those logical states to a unique, safe folder name to customize them. Use `--local-tracker-storage ignored` to keep the board local. The readiness check sends a shape request to `managed-artifact` and checks the response; it does not verify the Toolkit version.

Install Agile Backlog Toolkit v0.16.4 separately. The provider invokes its `managed-artifact` template, shape and validate operations; it does not install or pin the toolkit. Canonical Task templates are obtained from the native command, independently of the CLI's filesystem location. Markdown mode reads legacy JSON records and creates new records as Markdown. Import legacy JSON before using guarded Markdown mutations. Existing JSON setups keep their native JSON behavior. Epic, Feature, and User Story use the released canonical templates. Task and Bug use the plugin’s supplied managed templates through the Toolkit’s User Story transport while retaining their tracker kinds. A Task requires a User Story or Bug parent. Project-selected templates are not supported.

A Markdown item needs a nonempty, fully checked local `## Definition of Done` checklist before a normal transition to Done. Checklists in quotations, comments, and fenced examples do not count. Edit the item to record the evidence. JSON transitions retain their existing behavior.

Markdown records use versioned structured YAML frontmatter (`tracker_schema: 1`) and one described work-item file. The native provider packages PyYAML 6.0.2 and rejects duplicate, unsafe or unknown managed fields. Legacy `tracker_record` frontmatter remains readable; explicit board reconciliation reshapes it. The native provider holds the correct state and receipts in one recoverable transaction: Ready, Start and Delivery use the same guarded validators as JSON. Artifact and receipt bytes are not rewritten for link repair. Preserve tracker-owned metadata when editing the document. Run the provider with `--reconcile-board` to reconcile title and manual lane edits and repair resolved links. Run it with `--reassign-collision RELATIVE_PATH` to assign a new ID to a selected duplicate. Supply the same `--project-root`, `--root`, `--storage-format markdown`, `--toolkit-executable`, and `--lanes` values used by the installed provider. An incomplete manual move to Done remains pending until the local checklist passes. A journal resumes an interrupted board mutation under the board lock; an external edit that conflicts with a pending mutation requires manual reconciliation.

Older imported records whose source is not isolated remain pending. Separate the source into the Toolkit’s quoted provenance block and review the local checklist before clearing `source_copy_pending` or merging the item. Existing unmarked notes remain untouched until selected for explicit import. Markdown import uses the packaged safe YAML parser and preserves original source frontmatter and body as quoted provenance; malformed, unsafe or ambiguous YAML is reported as unresolved for review.

To run the managed-artifact integration tests, set `AGILE_BACKLOG_TOOLKIT_EXECUTABLE` to the toolkit executable and run `python3 -m unittest test.test_markdown_local_tracker`.

## Controlled import

Use an explicit manifest to select up to 200 local files or remote tracker references. Each item has exactly one `file` (a project-relative Markdown or JSON path) or `tracker` reference. Optional `kind` overrides a file's kind, `attachments` lists project-relative attachment files, and `local_parent` selects an existing board key. For example:

```json
{"scope":"stable-scope","items":[{"file":"notes/story.md","kind":"user_story","attachments":["notes/context.pdf"]},{"tracker":"123","local_parent":"STORY-0001"}]}
```

A remote source must be configured by trusted project configuration: `tracker.importSources["stable-scope"]` must contain an `adapter` of `azure_devops` or `linear` and a matching `scope`. A matching primary remote tracker can also supply the source. Select sources explicitly; the importer does not discover them automatically.

Pass `--import-manifest PATH` to the local tracker launcher to preview. Review the returned `approval_digest`, then apply the same manifest with `--import-apply-digest DIGEST`. Repeat `--import-merge SELECTION` with a selected file path or tracker ID for merge selections; the same selections must be used for preview and apply. Keep the source files and manifest unchanged between those steps.

## Migrate a previously started local Story

Ordinary import is not workflow recovery. It intentionally does not trust a source Done claim or carry authorization to a different provider scope.

For one already-started standalone local Story with pending Tasks and a verified completed Breakdown, the native owner supports a bounded migration. Keep the selected source provider configured, the original branch checked out and the working tree clean. The target must be a separate, existing visible Markdown board root with no managed records. Existing unmanaged drafts are preserved.

Run the native local tracker launcher using the target Markdown configuration with `--migrate-active-story OLD_ID`. The preview verifies the historical Start through the current native CWP gateway, records the original receipt payloads and source file hashes, allocates native IDs, preserves exact descriptions and linked artifacts, and returns an `approvalDigest`. Review the mapping, branch, file digests and states. Add `--migration-apply-digest DIGEST` only after approving the unchanged preview. The existing native board lock and journal commit the planned files and a scoped migration receipt. Retry the same digest after a lost response. A changed source or target requires a new preview.

The migration receipt is not a new Ready or Start. The original checkpoint bytes remain historical. Verified source Breakdown completion is recorded with its actual native Start evidence; no unverified delivery Task is marked Done. The native recovery path rechecks the target scope, identities, exact artifact bytes, original branch, approved inventory and requirement coverage before resuming the active Story.

The migration does not change the configured provider, Git association registry or original files. Verify the returned target records before switching the project to the new native tracker, reconcile any scoped branch association to the canonical new ID, and retire the old writer. Use the canonical new Story ID for `tracker_resume_story`. Unsupported additional active or completed Tasks, child artifacts, parent hierarchy, prior activation/delivery history or conflicting records block rather than silently discard evidence. The source remains historical, not a second selected writer.

### Select the native provider after migration

The native owner entry point `python3 -m scripts.installer.native_board --project PROJECT --toolkit-executable TOOLKIT` reports absent, upgradeable or verified binding. Add `--apply` only for the accepted setup/upgrade. An existing foreign local writer is not overwritten. After a verified active Story migration, supply its exact `--migration-digest DIGEST` to preview and then apply the provider switch; CWP verifies the new scope and recovers the same Story before and after committing the configuration. The old writer and checkpoint-kind overrides are not carried into native settings. Independent SCM settings are preserved. Native MCP registration upgrade is a separate owner operation retaining approved per-tool settings.

## Linked synchronization

Configure a remote source in `tracker.importSources` with its explicit `scope` and provider adapter. Scope is part of a source identity: provider, scope, and stable source ID must all match. Run the local tracker launcher with the same board options used above, plus `--sync-ref STORY-0001 --sync-scope stable-scope`. Existing imports require `--sync-confirm-baseline` after reviewing the local document and source; confirmation records both baselines without replacing either. The `Linked description` section is the editable local value synchronized with the source. Resolve a reported field conflict with `--sync-resolve description=local` or `description=source` (also supported for `title` and `state`).

Azure writes use revision checks and read-back. Linear changes remain queued when the configured connector cannot perform a revision-guarded write. A source read failure preserves the local record and pending edits. An Azure missing-item response is treated as ambiguous unless the configured optional deleted-item read confirms the same item and project in the recycle bin. Synchronization rechecks the local Definition of Done before applying or sending Done. The provider must expose the native read and write capabilities required for each operation.

To adopt tasks from a linked Story or Bug, use `--sync-children-ref STORY-0001 --sync-scope stable-scope`. The launcher reads the configured provider outside the board lock and uses the controlled import journal for new tasks. A child must have a stable ID and a matching current source parent. Existing local tasks are preserved; unidentified, unavailable, mismatched, or conflicting selections are reported as unresolved. Keep the returned retry information and repeat the command after addressing the issue.

For bulk formatting, prepare a JSON object mapping linked local item keys to the desired full linked descriptions, such as `{"STORY-0001":"Revised description","TASK-0002":"Revised task"}`. Run `--format-manifest PATH` for a preview, review all before and after values and the `approval_digest`, then repeat with `--format-apply-digest DIGEST`. The same selection and unchanged item snapshots are required for apply. The batch stages local descriptions together; run ordinary synchronization on each item to reconcile and send eligible changes. Existing source provenance and local notes are retained. Done items must pass the local completion gate, and an incomplete manual move to Done must be resolved before formatting.
