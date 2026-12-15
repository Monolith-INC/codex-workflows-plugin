"""Digest-reviewed, journaled local description formatting for linked items."""

from __future__ import annotations

from typing import Any

from .board_files import FileEdit
from .board_import import _hash
from .contracts import IntegrationError
from .markdown_tracker import (
    completion_verified,
    linked_description,
    with_linked_description,
)


def _selected(board: Any, changes: dict[str, str]) -> tuple:
    selected = tuple(
        (path, record, content)
        for path, record, content in board.markdown_snapshot()
        if record.get("key") in changes
    )
    keys = tuple(record["key"] for _, record, _ in selected)
    ids = tuple(record.get("id") for _, record, _ in selected)
    if (
        len(selected) != len(changes)
        or set(keys) != set(changes)
        or len(set(keys)) != len(keys)
        or any(not item for item in ids)
        or len(set(ids)) != len(ids)
    ):
        raise IntegrationError(
            "format_invalid_selection",
            "Every selected key must identify one distinct Markdown item.",
        )
    if any(record.get("completion_pending") for _, record, _ in selected):
        raise IntegrationError(
            "completion_pending",
            "Resolve the incomplete manual Done move before formatting.",
        )
    return selected


def _plan(board: Any, changes: dict[str, str]) -> dict[str, Any]:
    if (
        not isinstance(changes, dict)
        or not changes
        or any(
            not isinstance(key, str) or not key or not isinstance(value, str)
            for key, value in changes.items()
        )
    ):
        raise IntegrationError(
            "format_invalid_selection",
            "Provide a nonempty mapping of item keys to descriptions.",
        )
    selected = _selected(board, changes)
    if any(
        not isinstance(record.get("sync"), dict)
        or not isinstance(record["sync"].get("base"), dict)
        or not isinstance(record.get("import_identity"), list)
        or len(record["import_identity"]) != 3
        or record["sync"].get("write_intent")
        or record["sync"].get("conflicts")
        or linked_description(content) is None
        for _, record, content in selected
    ):
        raise IntegrationError(
            "format_not_ready",
            "Every item must be linked and have no pending write or conflict.",
        )
    rows = tuple(
        sorted(
            (
                {
                    "key": record["key"],
                    "path": str(path),
                    "snapshot": _hash(content),
                    "source": tuple(record["import_identity"]),
                    "before": linked_description(content),
                    "after": changes[record["key"]],
                }
                for path, record, content in selected
            ),
            key=lambda row: row["key"],
        )
    )
    report = {"root": str(board.root), "items": rows}
    return {**report, "approval_digest": _hash(report)}


def preview_formatting(store: Any, changes: dict[str, str]) -> dict[str, Any]:
    return store.markdown_transaction(lambda board: _plan(board, changes))


def apply_formatting(
    store: Any, changes: dict[str, str], digest: str
) -> dict[str, Any]:
    def commit(board: Any) -> dict[str, Any]:
        plan = _plan(board, changes)
        if not digest or plan["approval_digest"] != digest:
            raise IntegrationError(
                "format_preview_stale", "Review the current batch before applying."
            )
        selected = _selected(board, changes)

        def edit(entry: tuple) -> FileEdit:
            path, record, before = entry
            expected = next(row for row in plan["items"] if row["key"] == record["key"])
            if _hash(before) != expected["snapshot"] or str(path) != expected["path"]:
                raise IntegrationError(
                    "format_preview_stale",
                    "A selected item changed; review the batch again.",
                )
            updated = {**record, "description": changes[record["key"]]}
            body = with_linked_description(before, updated["description"])
            after = board.prepare_markdown(updated, body)
            if updated["state"] == "done" and not (
                completion_verified(before, record)
                and completion_verified(after, updated)
            ):
                raise IntegrationError(
                    "completion_pending",
                    "Verify the local Definition of Done before formatting a Done item.",
                )
            return FileEdit(str(path.relative_to(board.root)), before, after)

        edits = tuple(map(edit, selected))
        board.commit_markdown(edits)
        return {**plan, "applied": tuple(row["key"] for row in plan["items"])}

    return store.markdown_transaction(commit)
