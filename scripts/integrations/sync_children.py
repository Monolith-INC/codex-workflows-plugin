"""Discover source tasks without holding the local board lock.

The caller passes these pre-read sources to the controlled import planner.  No
local records are changed by discovery and unknown rows remain reviewable.
"""

from __future__ import annotations

from typing import Any

from .board_import import Source, _normalize, _provider_data
from .contracts import IntegrationError


def discover_children(
    connector: Any, parent: Any, local_parent: str
) -> tuple[tuple[Source, ...], tuple[dict[str, str], ...]]:
    """Read children for one verified parent, retaining unavailable selections."""
    try:
        children = connector.children(parent)
    except (IntegrationError, OSError, TimeoutError, ValueError) as error:
        return (), (
            {
                "selection": str(parent.id),
                "message": f"Child discovery pending: {error}",
            },
        )
    outcomes = tuple(
        _child(connector, parent, local_parent, child) for child in children
    )
    sources = tuple(item for item in outcomes if isinstance(item, Source))
    issues = tuple(item for item in outcomes if isinstance(item, dict))
    identities = tuple(item.source_id for item in sources)
    duplicates = frozenset(item for item in identities if identities.count(item) > 1)
    return (
        tuple(item for item in sources if item.source_id not in duplicates),
        issues
        + tuple(
            {"selection": item, "message": "Duplicate source child identity."}
            for item in sorted(duplicates)
        ),
    )


def _child(
    connector: Any, parent: Any, local_parent: str, child: Any
) -> Source | dict[str, str]:
    selection = str(child.id or "")
    try:
        row = _provider_data(child, connector.project)
        if not selection:
            raise ValueError(
                f"Source child has no stable ID: {child.title}. {child.description}"
            )
        connector.validate_ref(selection)
        if str(row.get("parent") or "") != str(parent.id):
            raise ValueError(
                "Source child parent is missing or does not match the current parent."
            )
        source = _normalize(
            selection, row, connector.provider, connector.scope, local_parent
        )
        if source.kind != "task":
            raise ValueError("Source child is not a Task.")
        return source
    except (IntegrationError, ValueError) as error:
        return {"selection": selection or str(parent.id), "message": str(error)}


def adopt_children(
    store: Any, connector: Any, parent: Any, local_parent: str
) -> dict[str, Any]:
    """Adopt pre-read tasks through the import transaction; return retry details."""
    from .board_import import apply_sources, preview_sources

    def verify_parent(board: Any) -> None:
        matches = tuple(
            record
            for _, record, _ in board.markdown_snapshot()
            if record.get("key") == local_parent
        )
        if (
            len(matches) != 1
            or matches[0].get("kind") not in ("user_story", "bug")
            or tuple(matches[0].get("import_identity", ()))
            != (connector.provider, connector.scope, str(parent.id))
        ):
            raise IntegrationError(
                "sync_parent_changed",
                "The local parent no longer matches the source parent.",
            )
        if any(
            tuple(record.get("import_identity", ()))
            == (source.provider, source.scope, source.source_id)
            and record.get("parentId") != local_parent
            for _, record, _ in board.markdown_snapshot()
            for source in sources
        ):
            raise IntegrationError(
                "sync_parent_changed",
                "An existing child has a different local parent; retry and review.",
            )

    sources, issues = discover_children(connector, parent, local_parent)
    records = tuple(record for _, record, _ in store.markdown_snapshot())
    mismatches = frozenset(
        source.source_id
        for source in sources
        if any(
            tuple(record.get("import_identity", ()))
            == (source.provider, source.scope, source.source_id)
            and record.get("parentId") != local_parent
            for record in records
        )
    )
    issues += tuple(
        {
            "selection": item,
            "message": "Existing task is linked to a different local parent; review it.",
        }
        for item in sorted(mismatches)
    )
    sources = tuple(source for source in sources if source.source_id not in mismatches)
    preview = preview_sources(store, sources, issues)
    result = apply_sources(
        store, sources, issues, preview["approval_digest"], guard=verify_parent
    )
    pending = tuple(
        {
            "selection": item["selection"],
            "message": "Existing local task requires review; local edits were preserved.",
        }
        for item in result["items"]
        if item["action"] == "review_merge"
    )
    return {
        **result,
        "unresolved": (*result["unresolved"], *pending),
        "retry": {
            "parent_ref": str(parent.id),
            "local_parent": local_parent,
            "provider": connector.provider,
            "scope": connector.scope,
        },
    }
