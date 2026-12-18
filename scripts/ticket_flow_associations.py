"""Persist scoped branch associations for the ticket-flow entry point."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

REGISTRY = "workflow.ticketAssociations"
SHARED = "refs/heads/workflow-ticket-associations"
DOCUMENT = "associations.json"
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True, order=True)
class Identity:
    tracker: str
    scope: str
    item: str


@dataclass(frozen=True)
class Association:
    repository: str
    branch: str
    source: str
    primary: Identity
    related: tuple[Identity, ...] = ()
    primary_key: str = ""


def label(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 512
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("An association identifier is missing or invalid.")
    return value


def identity(value: object) -> Identity:
    match value:
        case {"tracker": tracker, "scope": scope, "item": item}:
            return Identity(label(tracker), label(scope), label(item))
        case _:
            raise ValueError("An association lacks its scoped tracker identity.")


def valid_branch_ref(value: str) -> bool:
    name = value.removeprefix("refs/heads/")
    parts = name.split("/")
    return (
        value.startswith("refs/heads/")
        and bool(name)
        and not name.endswith(".")
        and ".." not in name
        and "@{" not in name
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in parts
        )
        and not any(
            ord(char) < 32 or ord(char) == 127 or char in " ~^:?*[\\" for char in name
        )
    )


def association(value: object) -> Association:
    match value:
        case {
            "repository": repository,
            "branch": str(branch),
            "source": source,
            "primary": primary,
            "related": list(related),
            **optional,
        } if valid_branch_ref(branch):
            record = Association(
                label(repository),
                branch,
                label(source),
                identity(primary),
                tuple(map(identity, related)),
                optional.get("primary_key", ""),
            )
            if not isinstance(record.primary_key, str) or (
                record.primary_key
                and not re.fullmatch(r"(?:[A-Z][A-Z0-9]*-)?[0-9]+", record.primary_key)
            ):
                raise ValueError("The recorded primary ticket key is invalid.")
            if record.primary in record.related or len(set(record.related)) != len(
                record.related
            ):
                raise ValueError("An association repeats a tracker identity.")
            return record
        case _:
            raise ValueError("A branch association is unreadable.")


def registry(raw: str) -> tuple[Association, ...]:
    match json.loads(raw):
        case {"version": 1, "associations": list(records)}:
            rows = tuple(map(association, records))
            if len({(row.repository, row.branch) for row in rows}) != len(rows) or len(
                {(row.repository, row.primary) for row in rows}
            ) != len(rows):
                raise ValueError("The registry contains conflicting branch claims.")
            return rows
        case _:
            raise ValueError(
                "The branch association registry has an unsupported format."
            )


def association_fields(record: Association) -> dict:
    # Existing registry and pause records omit the reconciled key.
    return {
        key: value
        for key, value in asdict(record).items()
        if key != "primary_key" or record.primary_key
    }


def encode(records: tuple[Association, ...]) -> str:
    ordered = sorted(records, key=lambda record: (record.repository, record.branch))
    return (
        json.dumps(
            {"version": 1, "associations": list(map(association_fields, ordered))},
            sort_keys=True,
        )
        + "\n"
    )


def find(
    records: tuple[Association, ...], repository: str, branch: str
) -> Association | None:
    return next(
        (
            row
            for row in records
            if (row.repository, row.branch) == (repository, branch)
        ),
        None,
    )


def combine(
    records: tuple[Association, ...], proposed: Association
) -> tuple[Association, ...]:
    current = find(records, proposed.repository, proposed.branch)
    if current is not None and (
        (current.primary, current.source) != (proposed.primary, proposed.source)
        or (
            current.primary_key
            and proposed.primary_key
            and current.primary_key != proposed.primary_key
        )
    ):
        raise ValueError(
            "This branch has a different recorded association. Reconcile it before continuing."
        )
    conflict = next(
        (
            row.branch
            for row in records
            if row.repository == proposed.repository
            and row.primary == proposed.primary
            and row.branch != proposed.branch
        ),
        None,
    )
    if conflict is not None:
        raise ValueError(f"The scoped ticket is already associated with {conflict}.")
    related = (set(proposed.related) | (set(current.related) if current else set())) - {
        proposed.primary
    }
    merged = replace(
        proposed,
        related=tuple(sorted(related)),
        primary_key=(current.primary_key if current else "") or proposed.primary_key,
    )
    return (*(row for row in records if row != current), merged)


Git = Callable[..., str]


@dataclass(frozen=True)
class Shared:
    commit: str | None
    records: tuple[Association, ...]


def read_shared(git: Git) -> Shared:
    advertised = git("ls-remote", "--refs", "origin", SHARED)
    if not advertised:
        return Shared(None, ())
    match advertised.split():
        case [commit, ref] if ref == SHARED and SHA.fullmatch(commit):
            git("fetch", "--no-tags", "--no-write-fetch-head", "origin", commit)
            return Shared(commit, registry(git("show", f"{commit}:{DOCUMENT}")))
        case _:
            raise ValueError("Could not verify the shared branch association ref.")


def shared_commit(git: Git, snapshot: Shared, records: tuple[Association, ...]) -> str:
    blob = git("hash-object", "-w", "--stdin", input=encode(records))
    tree = git("mktree", input=f"100644 blob {blob}\t{DOCUMENT}\n")
    parent = ("-p", snapshot.commit) if snapshot.commit else ()
    return git("commit-tree", tree, *parent, "-m", "Record ticket branch associations")


def claim_shared(
    git: Git,
    push: Callable[..., str | None],
    snapshot: Shared,
    proposed: Association,
    attempts: int = 3,
) -> tuple[Association, ...]:
    """Retry a still-valid change after reading the remote ref again."""
    updated = combine(snapshot.records, proposed)
    if encode(snapshot.records) == encode(updated):
        return snapshot.records
    if attempts == 0:
        raise ValueError(
            "Shared association publication could not be verified. Check access and retry."
        )
    commit = shared_commit(git, snapshot, updated)
    match push("push", "origin", f"{commit}:{SHARED}"):
        case None:
            return updated
        case _:
            return claim_shared(git, push, read_shared(git), proposed, attempts - 1)
