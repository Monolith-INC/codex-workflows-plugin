"""Provider-neutral decisions for associating work items with a branch."""

from __future__ import annotations

from integrations.contracts import WorkItem


def belongs_to_branch(item: WorkItem, branch_item: WorkItem) -> bool:
    """Accept the branch item or a directly related child by provider identity."""
    return bool(item.id and branch_item.id) and (
        item.id == branch_item.id or item.parent_id == branch_item.id
    )
