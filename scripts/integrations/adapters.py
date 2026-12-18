from __future__ import annotations

import json
import subprocess
from abc import ABC, abstractmethod
from typing import Any

from .contracts import (
    ArtifactRef,
    IntegrationError,
    LogicalState,
    PullRequest,
    ReviewThread,
    WorkItem,
    WorkItemKind,
)
from .mcp_client import client_from_connection

_ARTIFACT_ENVELOPE_PREFIX = "codex-workflows-artifact:v1"


class TrackerAdapter(ABC):
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.client = client_from_connection(config["connection"])
        self.bindings = config.get("bindings", {})
        self.mappings = config.get("mappings", {})

    @abstractmethod
    def get_work_item(self, ref: str) -> WorkItem: ...

    def get_activation_item(self, ref: str) -> WorkItem:
        """Require explicit identity, hierarchy and state at the activation boundary."""
        return _work_item(
            self.get_work_item(ref).provider_data, self.mappings, strict=True
        )

    @abstractmethod
    def search_work_items(
        self, query: str, cursor: str | None = None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def create_work_item(
        self, kind: str, title: str, description: str, parent_ref: str | None = None
    ) -> WorkItem: ...

    def update_work_item(self, ref: str, changes: dict[str, str]) -> WorkItem:
        raise IntegrationError(
            "unsupported_capability",
            "Neutral updates are not supported by this tracker.",
        )

    def find_create_request(self, request_key: str) -> WorkItem:
        raise IntegrationError(
            "unsupported_capability",
            "Creation request lookup is not supported by this tracker.",
        )

    @abstractmethod
    def transition_work_item(self, ref: str, state: str) -> WorkItem: ...

    def can_activate_work_items(self) -> bool:
        return bool(self.bindings.get("transition_work_item")) or (
            isinstance(self.config.get("checkpointConnection"), dict)
            and bool(self.bindings.get("checkpoint_scope"))
        )

    def activate_work_item(self, item: WorkItem) -> None:
        self.transition_work_item(item.id, LogicalState.IN_PROGRESS.value)

    @abstractmethod
    def publish_artifact(
        self, ref: str, kind: str, title: str, content: str, revision: str
    ) -> ArtifactRef: ...

    @abstractmethod
    def list_artifacts(
        self, ref: str, kind: str | None = None
    ) -> list[ArtifactRef]: ...

    def list_children(self, ref: str) -> list[WorkItem]:
        result = self._call("list_children", {"parent": ref})
        return [_work_item(item, self.mappings) for item in _complete_items(result)]

    def link_development_artifact(
        self, ref: str, artifact_url: str, artifact_type: str = "pull_request"
    ) -> dict[str, Any]:
        return self._call(
            "link_development_artifact",
            {"work_item": ref, "url": artifact_url, "type": artifact_type},
        )

    def resolve_branch_key(self, branch: str) -> str | None:
        pattern = self.config.get("branchPattern")
        pattern = self.config.get("branch_template") if pattern is None else pattern
        if not isinstance(pattern, str):
            return None
        from .branch_convention import branch_key

        return branch_key(pattern, branch)

    def _call(self, operation: str, arguments: dict[str, Any]) -> Any:
        tool = self.bindings.get(operation)
        if not isinstance(tool, str) or not tool:
            raise IntegrationError(
                "unsupported_capability",
                f"Tracker operation is not configured: {operation}",
            )
        return self.client.call(tool, arguments)


class LinearTrackerAdapter(TrackerAdapter):
    def _native(self) -> bool:
        return self.bindings.get("get_work_item") == "get_issue" and (
            self.bindings.get("create_work_item") == "save_issue"
            or self.bindings.get("update_work_item") == "save_issue"
        )

    def _scope(self) -> dict[str, str]:
        scope = {key: self.config.get(key) for key in ("team", "project")}
        if not all(
            isinstance(value, str) and value.strip() for value in scope.values()
        ):
            raise IntegrationError(
                "invalid_scope", "Configure the Linear team and project."
            )
        return scope

    def _scoped(self, item: Any) -> Any:
        scope = self._scope()
        if not isinstance(item, dict):
            raise IntegrationError(
                "source_scope_mismatch", "Linear did not return scoped issue data."
            )

        def matches(field: str) -> bool:
            nested = item.get(field)
            values = [
                item.get(field + "Id"),
                *(
                    [nested.get("id"), nested.get("name"), nested.get("key")]
                    if isinstance(nested, dict)
                    else [nested]
                ),
            ]
            return scope[field] in values

        if not all(matches(field) for field in ("team", "project")):
            raise IntegrationError(
                "source_scope_mismatch",
                "The Linear issue is outside the selected team or project.",
            )
        return item

    def _native_item(self, value: Any) -> WorkItem:
        self._scoped(value)
        labels = value.get("labels")
        if not isinstance(labels, list):
            raise IntegrationError("unmapped_kind", "Linear issue has no kind labels.")
        names = [
            label
            if isinstance(label, str)
            else label.get("name")
            if isinstance(label, dict)
            else None
            for label in labels
        ]
        defaults = {
            "epic": "Epic",
            "feature": "Feature",
            "user_story": "Story",
            "task": "Task",
            "bug": "Bug",
        }
        matches = [
            kind
            for kind, label in defaults.items()
            if self.mappings.get("kinds", {}).get(kind, label) in names
        ]
        if len(matches) != 1:
            raise IntegrationError(
                "unmapped_kind", "Linear issue needs exactly one configured kind label."
            )
        return _work_item(
            {**value, "kind": matches[0]},
            {
                **self.mappings,
                "kinds": {
                    **{kind: kind for kind in defaults},
                    **self.mappings.get("kinds", {}),
                },
            },
        )

    def get_work_item(self, ref: str) -> WorkItem:
        value = self._call("get_work_item", {"id": ref})
        if self._native() and self.config.get("team") and self.config.get("project"):
            self._scoped(value)
            if ref not in (
                str(value.get("id") or ""),
                str(value.get("identifier") or ""),
            ):
                raise IntegrationError(
                    "source_scope_mismatch", "Linear returned a different issue."
                )
        return (
            self._native_item(value)
            if self._native() and self.config.get("team") and self.config.get("project")
            else _work_item(value, self.mappings)
        )

    def search_work_items(
        self, query: str, cursor: str | None = None
    ) -> dict[str, Any]:
        if (
            not self._native()
            or not self.config.get("team")
            or not self.config.get("project")
        ):
            return _page(
                self._call("search_work_items", {"query": query, "cursor": cursor}),
                self.mappings,
            )
        args = {
            **self._scope(),
            "query": query,
            "limit": 100,
            **({"cursor": cursor} if cursor is not None else {}),
        }
        result = self._call("search_work_items", args)
        if not isinstance(result, dict) or not isinstance(result.get("issues"), list):
            raise IntegrationError(
                "invalid_reply", "Linear did not return an issue page."
            )
        cursor_value = (
            result.get("cursor") if result.get("hasNextPage") is True else None
        )
        if result.get("hasNextPage") is True and (
            not isinstance(cursor_value, str) or not cursor_value
        ):
            raise IntegrationError(
                "invalid_pagination", "Linear omitted the next cursor."
            )
        return {
            "items": [self._native_item(item).__dict__ for item in result["issues"]],
            "nextCursor": cursor_value,
        }

    def create_work_item(
        self, kind: str, title: str, description: str, parent_ref: str | None = None
    ) -> WorkItem:
        if self._native() and self.bindings.get("create_work_item") == "save_issue":
            scope = self._scope()
            if parent_ref:
                self.get_work_item(parent_ref)
            labels = {
                "epic": "Epic",
                "feature": "Feature",
                "user_story": "Story",
                "task": "Task",
                "bug": "Bug",
            }
            args = {
                **scope,
                "title": title,
                "description": description,
                "labels": [
                    self.mappings.get("kinds", {}).get(kind, labels.get(kind, kind))
                ],
                **({"parentId": parent_ref} if parent_ref else {}),
            }
            return self._native_item(self._call("create_work_item", args))
        args = {
            "kind": self._provider_kind(kind),
            "title": title,
            "description": description,
        }
        if parent_ref:
            args["parentId"] = parent_ref
        return _work_item(self._call("create_work_item", args), self.mappings)

    def update_work_item(self, ref: str, changes: dict[str, str]) -> WorkItem:
        if not self._native() or self.bindings.get("update_work_item") != "save_issue":
            return super().update_work_item(ref, changes)
        self._scope()
        self.get_work_item(ref)
        if changes.get("parent"):
            self.get_work_item(changes["parent"])
        args = {
            "id": ref,
            **{key: changes[key] for key in ("title", "description") if key in changes},
            **({"parentId": changes["parent"] or None} if "parent" in changes else {}),
        }
        return self._native_item(self._call("update_work_item", args))

    def transition_work_item(self, ref: str, state: str) -> WorkItem:
        if self._native():
            self._scope()
            self.get_work_item(ref)
            return self._native_item(
                self._call(
                    "transition_work_item",
                    {"id": ref, "state": self._provider_state(state)},
                )
            )
        return _work_item(
            self._call(
                "transition_work_item",
                {"id": ref, "state": self._provider_state(state)},
            ),
            self.mappings,
        )

    def list_artifacts(self, ref: str, kind: str | None = None) -> list[ArtifactRef]:
        if self._native():
            self._scope()
            self.get_work_item(ref)
        result = self._call(
            "list_artifacts",
            {"issueId": ref, "limit": 100}
            if self._native() and self.bindings.get("list_artifacts") == "list_comments"
            else {"issueId": ref, "kind": kind},
        )
        if (
            self._native()
            and isinstance(result, dict)
            and result.get("hasNextPage") is True
        ):
            raise IntegrationError(
                "incomplete_results", "Linear comments must be read completely."
            )
        artifacts = [_artifact(item) for item in _complete_items(result)]
        return [item for item in artifacts if kind is None or item.kind == kind]

    def list_children(self, ref: str) -> list[WorkItem]:
        if self._native():
            self._scope()
            self.get_work_item(ref)
            result = self._call(
                "list_children", {**self._scope(), "parentId": ref, "limit": 100}
            )
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("issues"), list)
                or result.get("hasNextPage") is True
            ):
                raise IntegrationError(
                    "incomplete_results", "Linear children must be read completely."
                )
            items = [self._native_item(item) for item in result["issues"]]
            if any(item.parent_id != ref for item in items):
                raise IntegrationError(
                    "source_scope_mismatch",
                    "Linear returned a child of a different issue.",
                )
            return items
        result = self._call("list_children", {"parentId": ref, "parent": ref})
        items = [item for item in _complete_items(result) if isinstance(item, dict)]
        selected = [
            item
            for item in items
            if str(item.get("parentId") or item.get("parent_id") or "") == ref
        ]
        return [_work_item(item, self.mappings) for item in (selected or items)]

    def publish_artifact(
        self, ref: str, kind: str, title: str, content: str, revision: str
    ) -> ArtifactRef:
        from .publish import publish_artifact_idempotent

        if self._native():
            self._scope()
            self.get_work_item(ref)
        envelope = _encode_artifact_envelope(
            kind=kind, title=title, revision=revision, content=content
        )
        result = publish_artifact_idempotent(
            list_fn=lambda: self.list_artifacts(ref, kind),
            create_fn=lambda: _artifact(
                self._call(
                    "publish_artifact",
                    {"issueId": ref, "body": envelope}
                    if self._native()
                    and self.bindings.get("publish_artifact") == "save_comment"
                    else {
                        "issueId": ref,
                        "kind": kind,
                        "title": title,
                        "content": envelope,
                        "body": envelope,
                        "revision": revision,
                    },
                ),
                fallback_kind=kind,
                fallback_title=title,
                fallback_revision=revision,
            ),
            title=title,
            revision=revision,
        )
        artifact = result["artifact"]
        return ArtifactRef(
            artifact.id,
            artifact.kind or kind,
            artifact.title or title,
            artifact.revision or revision,
            artifact.url,
            dict(artifact.provider_data),
            result["outcome"],
            result["attempts"],
        )

    def _provider_kind(self, kind: str) -> str:
        return str(self.mappings.get("kinds", {}).get(kind, kind))

    def _provider_state(self, state: str) -> str:
        return str(self.mappings.get("states", {}).get(state, state))


class AzureDevOpsTrackerAdapter(TrackerAdapter):
    def get_activation_item(self, ref: str) -> WorkItem:
        from .tracker_bindings import native_azure_work_items, read_tracker_item

        if native_azure_work_items(self):
            item = read_tracker_item(self, ref)
            if type(item.provider_data.get("rev")) is not int:
                raise IntegrationError(
                    "activation_hierarchy", "Azure did not return a work-item revision."
                )
            return _work_item(item.provider_data, self.mappings, strict=True)
        item = super().get_activation_item(ref)
        project = self.config.get("project")
        fields = item.provider_data.get("fields")
        actual = fields.get("System.TeamProject") if isinstance(fields, dict) else None
        if project and (
            not isinstance(actual, str) or actual.casefold() != str(project).casefold()
        ):
            raise IntegrationError(
                "source_scope_mismatch",
                "Azure did not return a work item in the configured project.",
            )
        return item

    def _activation_writer(self) -> str | None:
        from .tracker_bindings import native_azure_work_items

        if not native_azure_work_items(self):
            return None
        return next(
            (
                binding
                for binding in ("update_work_item", "transition_work_item")
                if self.bindings.get(binding) == "wit_work_item_write"
            ),
            None,
        )

    def can_activate_work_items(self) -> bool:
        from .tracker_bindings import native_azure_work_items

        return (
            bool(self._activation_writer())
            if native_azure_work_items(self)
            else super().can_activate_work_items()
        )

    def activate_work_item(self, item: WorkItem) -> None:
        from .tracker_bindings import (
            azure_item_id,
            azure_project,
            native_azure_work_items,
        )

        if not native_azure_work_items(self):
            return super().activate_work_item(item)
        binding = self._activation_writer()
        revision = item.provider_data.get("rev")
        if binding is None or type(revision) is not int:
            raise IntegrationError(
                "unsupported_capability",
                "Azure activation requires the scoped writer and a work-item revision.",
            )
        self._call(
            binding,
            {
                "action": "update",
                "id": azure_item_id(item.id),
                "project": azure_project(self),
                "updates": [
                    {"op": "test", "path": "/rev", "value": revision},
                    {
                        "op": "add",
                        "path": "/fields/System.State",
                        "value": self._provider_state(LogicalState.IN_PROGRESS.value),
                    },
                ],
            },
        )

    def get_work_item(self, ref: str) -> WorkItem:
        return _work_item(
            self._call(
                "get_work_item", {"id": int(ref) if str(ref).isdigit() else ref}
            ),
            self.mappings,
        )

    def search_work_items(
        self, query: str, cursor: str | None = None
    ) -> dict[str, Any]:
        return _page(
            self._call("search_work_items", {"query": query, "cursor": cursor}),
            self.mappings,
        )

    def create_work_item(
        self, kind: str, title: str, description: str, parent_ref: str | None = None
    ) -> WorkItem:
        args = {
            "type": self.mappings.get("kinds", {}).get(kind, kind),
            "title": title,
            "description": description,
        }
        if parent_ref:
            args["parentId"] = (
                int(parent_ref) if str(parent_ref).isdigit() else parent_ref
            )
        return _work_item(self._call("create_work_item", args), self.mappings)

    def transition_work_item(self, ref: str, state: str) -> WorkItem:
        return _work_item(
            self._call(
                "transition_work_item",
                {"id": ref, "state": self._provider_state(state)},
            ),
            self.mappings,
        )

    def list_artifacts(self, ref: str, kind: str | None = None) -> list[ArtifactRef]:
        artifacts = [
            _artifact(item)
            for item in _complete_items(
                self._call("list_artifacts", {"id": ref, "kind": kind})
            )
        ]
        return [item for item in artifacts if kind is None or item.kind == kind]

    def list_children(self, ref: str) -> list[WorkItem]:
        parent_id = int(ref) if str(ref).isdigit() else ref
        result = self._call(
            "list_children",
            {
                "ids": [parent_id],
                "parentId": parent_id,
                "query": f"SELECT [System.Id] FROM WorkItems WHERE [System.Parent] = {parent_id}",
            },
        )
        return [_work_item(item, self.mappings) for item in _complete_items(result)]

    def publish_artifact(
        self, ref: str, kind: str, title: str, content: str, revision: str
    ) -> ArtifactRef:
        from .publish import publish_artifact_idempotent

        envelope = _encode_artifact_envelope(
            kind=kind, title=title, revision=revision, content=content
        )
        result = publish_artifact_idempotent(
            list_fn=lambda: self.list_artifacts(ref, kind),
            create_fn=lambda: _artifact(
                self._call(
                    "publish_artifact",
                    {
                        "id": int(ref) if str(ref).isdigit() else ref,
                        "kind": kind,
                        "title": title,
                        "content": envelope,
                        "text": envelope,
                        "revision": revision,
                    },
                ),
                fallback_kind=kind,
                fallback_title=title,
                fallback_revision=revision,
            ),
            title=title,
            revision=revision,
        )
        artifact = result["artifact"]
        return ArtifactRef(
            artifact.id,
            artifact.kind or kind,
            artifact.title or title,
            artifact.revision or revision,
            artifact.url,
            dict(artifact.provider_data),
            result["outcome"],
            result["attempts"],
        )

    def _provider_state(self, state: str) -> str:
        return str(self.mappings.get("states", {}).get(state, state))


class ScmAdapter:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        connection = config.get("connection") or {}
        self.client = (
            client_from_connection(connection) if connection.get("command") else None
        )
        self.bindings = config.get("bindings", {})

    def _call(self, operation: str, arguments: dict[str, Any]) -> Any:
        tool = self.bindings.get(operation)
        if not isinstance(tool, str) or not tool:
            raise IntegrationError(
                "unsupported_capability",
                f"SCM operation is not configured: {operation}",
            )
        if self.client is None:
            raise IntegrationError(
                "provider_unavailable", "SCM MCP client is not configured."
            )
        return self.client.call(tool, arguments)

    def get_pull_request(self, ref: str) -> PullRequest:
        return _pull_request(self._call("get_pull_request", {"id": ref}))

    def create_pull_request(
        self, title: str, description: str, source_branch: str, target_branch: str
    ) -> PullRequest:
        return _pull_request(
            self._call(
                "create_pull_request",
                {
                    "title": title,
                    "description": description,
                    "source": source_branch,
                    "target": target_branch,
                },
            )
        )

    def list_review_threads(self, ref: str) -> list[ReviewThread]:
        return [
            _review_thread(item)
            for item in _items(self._call("list_review_threads", {"id": ref}))
        ]

    def reply_to_thread(
        self, pr_ref: str, thread_ref: str, content: str
    ) -> dict[str, Any]:
        return self._call(
            "reply_to_thread",
            {"pull_request": pr_ref, "thread": thread_ref, "content": content},
        )

    def link_work_item(self, pr_ref: str, work_item_ref: str) -> dict[str, Any]:
        return self._call(
            "link_work_item", {"pull_request": pr_ref, "work_item": work_item_ref}
        )


class GitHubScmAdapter(ScmAdapter):
    """GitHub transport using the authenticated ``gh`` CLI."""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.client = None
        self.bindings = config.get("bindings", {})

    def _run(self, args: list[str]) -> Any:
        try:
            result = subprocess.run(
                ["gh", *args], capture_output=True, text=True, timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise IntegrationError(
                "provider_unavailable", f"GitHub CLI unavailable: {exc}"
            ) from exc
        if result.returncode != 0:
            raise IntegrationError(
                "provider_error", (result.stderr or result.stdout).strip()
            )
        try:
            return json.loads(result.stdout) if result.stdout.strip() else {}
        except json.JSONDecodeError:
            return result.stdout.strip()

    def _repo_args(self) -> list[str]:
        owner, repo = self.config.get("owner"), self.config.get("repo")
        return ["-R", f"{owner}/{repo}"] if owner and repo else []

    def _run_text(self, args: list[str]) -> str:
        try:
            result = subprocess.run(
                ["gh", *args], capture_output=True, text=True, timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise IntegrationError(
                "provider_unavailable", f"GitHub CLI unavailable: {exc}"
            ) from exc
        if result.returncode != 0:
            raise IntegrationError(
                "provider_error", (result.stderr or result.stdout).strip()
            )
        return result.stdout

    def get_pull_request(self, ref: str) -> PullRequest:
        value = self._run(
            [
                "pr",
                "view",
                ref,
                *self._repo_args(),
                "--json",
                "number,title,url,headRefName,baseRefName,state",
            ]
        )
        return _pull_request(value)

    def create_pull_request(
        self, title: str, description: str, source_branch: str, target_branch: str
    ) -> PullRequest:
        value = self._run_text(
            [
                "pr",
                "create",
                *self._repo_args(),
                "--title",
                title,
                "--body",
                description,
                "--head",
                source_branch,
                "--base",
                target_branch,
            ]
        )
        url = value.strip().splitlines()[-1] if value.strip() else ""
        return self.get_pull_request(url.rsplit("/", 1)[-1] if url else source_branch)

    def list_review_threads(self, ref: str) -> list[ReviewThread]:
        owner, repo = self.config.get("owner"), self.config.get("repo")
        value = self._run(["api", f"repos/{owner}/{repo}/pulls/{ref}/comments"])
        return [_review_thread(item) for item in _items(value)]

    def reply_to_thread(
        self, pr_ref: str, thread_ref: str, content: str
    ) -> dict[str, Any]:
        owner, repo = self.config.get("owner"), self.config.get("repo")
        return self._run(
            [
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/pulls/{pr_ref}/comments/{thread_ref}/replies",
                "-f",
                f"body={content}",
            ]
        )

    def link_work_item(self, pr_ref: str, work_item_ref: str) -> dict[str, Any]:
        current = self._run(
            ["pr", "view", pr_ref, *self._repo_args(), "--json", "body"]
        )
        body = (
            str((current or {}).get("body") or "") if isinstance(current, dict) else ""
        )
        marker = f"Work item: {work_item_ref}"
        if marker not in body:
            updated = (
                f"{body.rstrip()}\n\n{marker}\n" if body.strip() else f"{marker}\n"
            )
            self._run_text(
                ["pr", "edit", pr_ref, *self._repo_args(), "--body", updated]
            )
        return {
            "linked": True,
            "mechanism": "pull-request-body",
            "workItem": work_item_ref,
            "pullRequest": pr_ref,
        }


class AzureReposScmAdapter(ScmAdapter):
    """Azure Repos transport through the configured MCP bindings."""

    def get_pull_request(self, ref: str) -> PullRequest:
        return _pull_request(
            self._call(
                "get_pull_request",
                {
                    "id": int(ref) if str(ref).isdigit() else ref,
                    "repositoryId": self.config.get("repository"),
                    "project": self.config.get("project"),
                },
            )
        )

    def create_pull_request(
        self, title: str, description: str, source_branch: str, target_branch: str
    ) -> PullRequest:
        return _pull_request(
            self._call(
                "create_pull_request",
                {
                    "title": title,
                    "description": description,
                    "source": source_branch,
                    "target": target_branch,
                    "sourceRefName": f"refs/heads/{source_branch}",
                    "targetRefName": f"refs/heads/{target_branch}",
                    "repositoryId": self.config.get("repository"),
                    "project": self.config.get("project"),
                },
            )
        )

    def list_review_threads(self, ref: str) -> list[ReviewThread]:
        value = self._call(
            "list_review_threads",
            {
                "id": int(ref) if str(ref).isdigit() else ref,
                "pullRequestId": int(ref) if str(ref).isdigit() else ref,
                "repositoryId": self.config.get("repository"),
                "project": self.config.get("project"),
            },
        )
        return [_review_thread(item) for item in _items(value)]

    def reply_to_thread(
        self, pr_ref: str, thread_ref: str, content: str
    ) -> dict[str, Any]:
        return self._call(
            "reply_to_thread",
            {
                "pull_request": pr_ref,
                "thread": thread_ref,
                "content": content,
                "pullRequestId": int(pr_ref) if str(pr_ref).isdigit() else pr_ref,
                "repositoryId": self.config.get("repository"),
                "project": self.config.get("project"),
            },
        )

    def link_work_item(self, pr_ref: str, work_item_ref: str) -> dict[str, Any]:
        return self._call(
            "link_work_item",
            {
                "pull_request": pr_ref,
                "work_item": work_item_ref,
                "pullRequestId": int(pr_ref) if str(pr_ref).isdigit() else pr_ref,
                "workItemId": int(work_item_ref)
                if str(work_item_ref).isdigit()
                else work_item_ref,
                "repositoryId": self.config.get("repository"),
                "project": self.config.get("project"),
            },
        )


def tracker_adapter(config: dict[str, Any]) -> TrackerAdapter:
    from .local_tracker import LocalTrackerAdapter

    adapter = config.get("adapter")
    if adapter == "linear":
        return LinearTrackerAdapter(config)
    if adapter == "azure_devops":
        return AzureDevOpsTrackerAdapter(config)
    if adapter == "local_tracker":
        return LocalTrackerAdapter(config)
    raise IntegrationError("invalid_config", f"Unsupported tracker adapter: {adapter}")


def scm_adapter(config: dict[str, Any]) -> ScmAdapter:
    adapter = config.get("adapter")
    if adapter == "github":
        return GitHubScmAdapter(config)
    if adapter == "azure_repos":
        return AzureReposScmAdapter(config)
    raise IntegrationError("invalid_config", f"Unsupported SCM adapter: {adapter}")


def _items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("items", "nodes", "value", "workItems", "artifacts", "threads"):
            if isinstance(value.get(key), list):
                return value[key]
    return []


def _complete_items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        page = value.get("pageInfo")
        if (
            value.get("nextCursor")
            or value.get("hasMore")
            or value.get("has_more")
            or isinstance(page, dict)
            and page.get("hasNextPage")
        ):
            raise IntegrationError(
                "incomplete_results",
                "Read the complete tracker listing before continuing.",
            )
        if any(
            isinstance(value.get(key), list)
            for key in ("items", "nodes", "value", "workItems", "artifacts", "threads")
        ):
            return _items(value)
    raise IntegrationError(
        "invalid_reply", "The tracker did not return a complete listing."
    )


def _page(value: Any, mappings: dict[str, Any]) -> dict[str, Any]:
    items = [_work_item(item, mappings) for item in _items(value)]
    return {
        "items": [item.__dict__ for item in items],
        "nextCursor": value.get("nextCursor") if isinstance(value, dict) else None,
    }


def _work_item(
    value: Any, mappings: dict[str, Any], *, strict: bool = False
) -> WorkItem:
    if not isinstance(value, dict):
        raise IntegrationError(
            "provider_error", "Provider returned an invalid work-item payload."
        )
    fields = value.get("fields") if isinstance(value.get("fields"), dict) else {}
    parent_refs = tuple(
        ref
        for ref in (
            value.get("parentId"),
            value.get("parent_id"),
            fields.get("System.Parent"),
        )
        if ref is not None
    )
    if strict:
        return _activation_work_item(value, fields, parent_refs, mappings)
    kind_raw = (
        str(value.get("kind") or value.get("type") or "task").lower().replace(" ", "_")
    )
    state_raw = (
        str(value.get("state") or value.get("status") or "backlog")
        .lower()
        .replace(" ", "_")
    )
    kind = _reverse_mapping(kind_raw, mappings.get("kinds", {}), WorkItemKind.TASK)
    state = _reverse_mapping(
        state_raw, mappings.get("states", {}), LogicalState.BACKLOG
    )
    return WorkItem(
        str(value.get("id") or value.get("identifier") or ""),
        str(value.get("key") or value.get("identifier") or value.get("id") or ""),
        str(value.get("title") or value.get("name") or ""),
        WorkItemKind(kind),
        LogicalState(state),
        value.get("url"),
        str(value.get("description") or ""),
        str(value.get("parentId") or value.get("parent_id"))
        if value.get("parentId") or value.get("parent_id")
        else None,
        value,
    )


def _activation_work_item(
    value: dict[str, Any],
    fields: dict[str, Any],
    parents: tuple[Any, ...],
    mappings: dict[str, Any],
) -> WorkItem:
    parent_refs = (
        (*parents, value.get("parent", {}).get("id"))
        if isinstance(value.get("parent"), dict)
        else parents
    )
    valid_parent_shape = all(
        ref is None or isinstance(ref, (str, int)) and not isinstance(ref, bool)
        for ref in parent_refs
    ) and (
        "parent" not in value
        or value["parent"] is None
        or isinstance(value["parent"], dict)
        and bool(value["parent"].get("id"))
    )
    from .tracker_bindings import azure_parent_id

    relations = value.get("relations")
    if isinstance(relations, list):
        parent_refs += tuple(
            parent
            for relation in relations
            if (parent := azure_parent_id(relation)) is not None
        )
    parent_ids = {
        str(ref) for ref in parent_refs if ref is not None and str(ref).strip()
    }
    raw_state = value.get("state") or value.get("status")
    state = fields.get("System.State") or (
        raw_state.get("name") if isinstance(raw_state, dict) else raw_state
    )
    kind = value.get("kind") or value.get("type") or fields.get("System.WorkItemType")
    identity = value.get("id") or value.get("identifier")
    if (
        len(parent_ids) > 1
        or not valid_parent_shape
        or not identity
        or not state
        or not kind
    ):
        raise IntegrationError(
            "activation_hierarchy",
            "The tracker returned incomplete or ambiguous ticket data.",
        )
    kind_name = str(kind).lower().replace(" ", "_")
    state_name = str(state).lower().replace(" ", "_")
    try:
        canonical_kind = WorkItemKind(
            _reverse_mapping(kind_name, mappings.get("kinds", {}), kind_name)
        )
        canonical_state = LogicalState(
            _reverse_mapping(state_name, mappings.get("states", {}), state_name)
        )
    except ValueError as error:
        raise IntegrationError(
            "activation_hierarchy",
            "The tracker returned an unmapped ticket kind or state.",
        ) from error
    return WorkItem(
        str(identity),
        str(value.get("key") or value.get("identifier") or identity),
        str(value.get("title") or fields.get("System.Title") or ""),
        canonical_kind,
        canonical_state,
        url=value.get("url"),
        description=str(
            value.get("description") or fields.get("System.Description") or ""
        ),
        parent_id=next(iter(parent_ids), None),
        provider_data=value,
    )


def _reverse_mapping(value: str, mapping: dict[str, Any], fallback: str) -> str:
    if value in mapping:
        return value
    for logical, provider in mapping.items():
        if str(provider).lower().replace(" ", "_") == value:
            return logical
    return fallback


def _encode_artifact_envelope(
    *, kind: str, title: str, revision: str, content: str
) -> str:
    header = json.dumps(
        {"kind": kind, "title": title, "revision": revision}, sort_keys=True
    )
    return f"{_ARTIFACT_ENVELOPE_PREFIX} {header}\n{content}"


def _parse_artifact_envelope(text: str) -> dict[str, str] | None:
    if not isinstance(text, str) or not text.startswith(_ARTIFACT_ENVELOPE_PREFIX):
        return None
    rest = text[len(_ARTIFACT_ENVELOPE_PREFIX) :].lstrip()
    header_line, _, body = rest.partition("\n")
    try:
        header = json.loads(header_line)
    except json.JSONDecodeError:
        return None
    if not isinstance(header, dict):
        return None
    return {
        "kind": str(header.get("kind") or "artifact"),
        "title": str(header.get("title") or ""),
        "revision": str(header.get("revision") or ""),
        "content": body,
    }


def _artifact(
    value: Any,
    *,
    fallback_kind: str = "artifact",
    fallback_title: str = "",
    fallback_revision: str = "",
) -> ArtifactRef:
    if isinstance(value, str):
        value = {"body": value, "content": value}
    if not isinstance(value, dict):
        raise IntegrationError(
            "provider_error", "Provider returned an invalid artifact payload."
        )
    text = str(
        value.get("content")
        or value.get("body")
        or value.get("text")
        or value.get("comment")
        or ""
    )
    parsed = _parse_artifact_envelope(text)
    if parsed is not None:
        return ArtifactRef(
            str(value.get("id") or value.get("url") or ""),
            parsed["kind"],
            parsed["title"],
            parsed["revision"],
            value.get("url"),
            {**value, "content": parsed["content"]},
        )
    return ArtifactRef(
        str(value.get("id") or value.get("url") or ""),
        str(value.get("kind") or fallback_kind or "artifact"),
        str(value.get("title") or fallback_title or ""),
        str(value.get("revision") or fallback_revision or ""),
        value.get("url"),
        value,
    )


def _pull_request(value: Any) -> PullRequest:
    if not isinstance(value, dict):
        raise IntegrationError(
            "provider_error", "Provider returned an invalid pull-request payload."
        )
    return PullRequest(
        str(value.get("id") or value.get("number") or ""),
        str(value.get("number") or value.get("id") or ""),
        str(value.get("title") or ""),
        str(value.get("url") or ""),
        str(
            value.get("source")
            or value.get("sourceBranch")
            or value.get("headRefName")
            or ""
        ),
        str(
            value.get("target")
            or value.get("targetBranch")
            or value.get("baseRefName")
            or ""
        ),
        str(value.get("state") or ""),
        value,
    )


def _review_thread(value: Any) -> ReviewThread:
    if not isinstance(value, dict):
        raise IntegrationError(
            "provider_error", "Provider returned an invalid review-thread payload."
        )
    return ReviewThread(
        str(value.get("id") or ""),
        value.get("file"),
        value.get("line"),
        str(value.get("reviewer") or ""),
        str(value.get("comment") or value.get("content") or ""),
        str(value.get("status") or "active"),
        value,
    )
