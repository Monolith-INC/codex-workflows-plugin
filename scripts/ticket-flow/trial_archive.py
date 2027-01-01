"""Explicit local trial archival: preserve work before clearing native ticket state."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from ticket_flow import (
    COMBINED_STATE,
    INVALID_STATE,
    LAST_GOOD_STATE,
    PAUSE_RECORDS,
    PAUSE_STATE,
    STATE,
    TICKET_RECORDS,
    local_associations,
    source_branch,
    tracker_scope,
)
from ticket_flow_associations import REGISTRY, SHA, Identity, valid_branch_ref


@dataclass(frozen=True)
class ArchiveHost:
    """Use the existing native Git, ticket-flow and scope operations unchanged."""

    git: Callable[..., str]
    run: Callable[..., Any]
    github: Callable[..., Any]
    branch: Callable[..., str]
    known_ticket_branch: Callable[..., bool]
    current: Callable[..., Any]
    records: Callable[..., dict]
    pause_checkpoint: Callable[..., dict | None]
    checkouts: Callable[..., tuple]
    association_options: Callable[..., tuple[dict, dict]]
    branch_naming: Callable[..., tuple[str, str]]
    convention_key: Callable[..., str | None]
    ancestor: Callable[..., bool]


# A local trial reset is an explicit archival operation, not a delivery closeout.
# Its proof lives beside the user's preserved board, not in a new workflow store.
ARCHIVE_KEYS = (
    STATE,
    LAST_GOOD_STATE,
    INVALID_STATE,
    TICKET_RECORDS,
    PAUSE_STATE,
    PAUSE_RECORDS,
    COMBINED_STATE,
    REGISTRY,
)


def archive_records(host: ArchiveHost, repo: Path) -> dict[str, list[str]]:
    def values(key: str) -> list[str]:
        result = host.run(
            repo,
            "git",
            "config",
            "--local",
            "--null",
            "--get-all",
            key,
            accepted=(0, 1),
        )
        return result.stdout.split("\0")[:-1] if result.returncode == 0 else []

    return {key: current for key in ARCHIVE_KEYS if (current := values(key))}


def archive_branches(host: ArchiveHost, repo: Path) -> dict[str, str]:
    return dict(
        row.split("\t", 1)
        for row in host.git(
            repo,
            "for-each-ref",
            "--format=%(refname:short)%09%(objectname)",
            "refs/heads/",
        ).splitlines()
    )


def archive_scope(
    host: ArchiveHost, repo: Path
) -> tuple[dict[str, list[str]], dict[str, str]]:
    state = archive_records(host, repo)
    refs = archive_branches(host, repo)
    if any(len(values) != 1 for key, values in state.items() if key != INVALID_STATE):
        raise ValueError(
            "Multiple copies of a ticket-flow record are ambiguous. Reconcile before archival."
        )
    names = {name for name in refs if host.known_ticket_branch(repo, name)}
    if ticket := host.current(repo, recover=False):
        names.add(ticket.branch)
    if LAST_GOOD_STATE in state:
        backup = json.loads(state[LAST_GOOD_STATE][0])
        if backup is not None:
            names.add(backup["branch"])
    for key in TICKET_RECORDS, PAUSE_RECORDS, COMBINED_STATE:
        names.update(host.records(repo, key))
    if saved := host.pause_checkpoint(repo):
        names.add(saved["branch"])
    names.update(
        row.branch.removeprefix("refs/heads/") for row in local_associations(repo)
    )
    if source_branch(repo) in names or not names <= refs.keys():
        raise ValueError(
            "A previous ticket branch is missing or is the source branch. Reconcile its exact identity before archival."
        )
    return state, {name: refs[name] for name in sorted(names)}


def archive_digest(value: object) -> str:
    return (
        "sha256:"
        + sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def archive_tree_digest(root: Path) -> str:
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError(
            "The preserved local tracker must be an exact, non-linked directory."
        )
    entries: list[tuple[str, int, str]] = []
    for path in (root, *sorted(root.rglob("*"))):
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            fingerprint = "directory"
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as handle:
                checksum = sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    checksum.update(chunk)
                fingerprint = checksum.hexdigest()
        else:
            raise ValueError(
                "The local tracker contains an unsupported linked or special file; preserve it manually."
            )
        entries.append((path.relative_to(root).as_posix(), mode, fingerprint))
    return archive_digest(entries)


def archive_remote_guard(
    host: ArchiveHost, repo: Path, branches: dict[str, str], source: str
) -> None:
    if not branches:
        return
    rows = host.github(
        repo, "list", "--state", "open", "--limit", "100", "--json", "headRefName,url"
    )
    if not isinstance(rows, list) or len(rows) >= 100:
        raise ValueError(
            "Could not verify open pull requests before archival. Retry after repairing GitHub access."
        )
    for row in rows:
        if row["headRefName"] in branches:
            raise ValueError(
                f"Preserve active work on {row['headRefName']}; resolve its open pull request {row['url']} first."
            )

    requested = {f"refs/heads/{name}": name for name in (source, *branches)}
    remote_refs = host.git(repo, "ls-remote", "--heads", "origin", *requested)
    remote_tips = {}
    for row in remote_refs.splitlines():
        tip, ref = row.split("\t", 1)
        if (
            ref not in requested
            or not SHA.fullmatch(tip)
            or requested[ref] in remote_tips
        ):
            raise ValueError(
                "The exact remote branch identities could not be verified."
            )
        remote_tips[requested[ref]] = tip
    if conflict := next(
        (
            name
            for name, tip in branches.items()
            if name in remote_tips
            and (
                source not in remote_tips
                or not host.ancestor(repo, remote_tips[name], remote_tips[source])
                or not host.ancestor(repo, tip, remote_tips[source])
            )
        ),
        None,
    ):
        raise ValueError(
            f"Unmerged ticket {conflict} also exists on origin. Reconcile that delivery before archival."
        )


def verify_archive_board(
    host: ArchiveHost,
    repo: Path,
    tracker: dict,
    root: Path,
    state: dict[str, list[str]],
) -> None:
    from integrations.adapters import tracker_adapter
    from integrations.contracts import IntegrationError
    from integrations.tracker_bindings import read_tracker_item

    active_ticket = host.current(repo, recover=False)
    backup = state.get(LAST_GOOD_STATE, [])
    if backup and json.loads(backup[0]) != (
        json.loads(state[STATE][0]) if STATE in state else None
    ):
        raise ValueError(
            "The active and last-good bindings disagree. Reconcile the original ticket before archival."
        )
    adapter = tracker_adapter(tracker)
    scope = tracker_scope(repo, tracker)
    try:
        native = adapter._call("checkpoint_scope", {})
        if not isinstance(native, dict) or native.get("destination") != root.as_uri():
            raise ValueError(
                "The configured local board differs from the native tracker destination. Restore its exact binding before archival."
            )
        rows = local_associations(repo)
        for row in rows:
            for saved in (row.primary, *row.related):
                item = read_tracker_item(adapter, saved.item)
                if Identity(*scope, item.id) != saved:
                    raise ValueError(
                        f"The prior scoped item {saved.item} could not be verified in its original board."
                    )
        if active_ticket is not None:
            item = read_tracker_item(adapter, active_ticket.key)
            selected = Identity(*scope, item.id)
            matching = tuple(
                row
                for row in rows
                if row.branch == f"refs/heads/{active_ticket.branch}"
            )
            if matching and (
                len(matching) != 1
                or selected not in (matching[0].primary, *matching[0].related)
            ):
                raise ValueError(
                    "The previous active ticket differs from its saved scoped association. Reconcile before archival."
                )
    except IntegrationError as error:
        raise ValueError(
            f"Could not verify prior ticket evidence in its original local board: {error}. Restore the prior board; a missing item is not proof of abandonment."
        ) from error


def archive_preview(host: ArchiveHost, repo: Path) -> str:
    state, branches = archive_scope(host, repo)
    tracker, options = host.association_options(repo)
    if (state or branches) and (
        tracker.get("adapter") != "local_tracker" or options.get("shareAssociations")
    ):
        raise ValueError(
            "Trial archival requires the original configured local tracker and no shared ticket associations. Restore that configuration first."
        )
    source = source_branch(repo)
    base = host.git(repo, "rev-parse", f"refs/heads/{source}") if branches else ""
    if branches:
        archive_remote_guard(host, repo, branches, source)
    tracker_root = None
    tracker_fingerprint = None
    if tracker.get("adapter") == "local_tracker":
        configured = Path(str(tracker.get("root") or ".local-tracker"))
        root = repo / configured
        if (
            root != root.resolve()
            or not root.is_relative_to(repo)
            or root == repo
            or root == repo / ".git"
            or root.is_relative_to(repo / ".git")
        ):
            raise ValueError(
                "The original local board path is not confined to the checkout."
            )
        if root.exists():
            if any(root.glob(".*-board-pending.json")):
                raise ValueError(
                    "Recover the pending local board transaction before archiving the trial."
                )
            if state or branches:
                verify_archive_board(host, repo, tracker, root, state)
            tracker_root = root.relative_to(repo).as_posix()
            tracker_fingerprint = archive_tree_digest(root)
        elif state or branches:
            raise ValueError(
                "Restore the original local board before archiving ticket state."
            )
    if branches and any(
        item.path != repo and item.branch in branches for item in host.checkouts(repo)
    ):
        raise ValueError(
            "A previous ticket is checked out elsewhere. Preserve that work and close its checkout before archival."
        )
    if host.git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Preserve tracked changes before previewing trial archival.")
    remote = host.git(repo, "remote", "get-url", "origin") if branches else ""
    snapshot = {
        "version": 1,
        "project": str(repo),
        "repository": host.git(
            repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
        ),
        "checkout": host.branch(repo),
        "head": host.git(repo, "rev-parse", "HEAD"),
        "source": source,
        "base": base,
        "originDigest": archive_digest(remote),
        "trackerRoot": tracker_root,
        "trackerDestination": (repo / tracker_root).as_uri()
        if tracker_root is not None
        else None,
        "trackerDigest": tracker_fingerprint,
        "records": state,
        "branches": branches,
        "template": host.branch_naming(repo)[0],
    }
    approved = archive_digest(snapshot)
    return json.dumps(
        {
            "kind": "trial-archive-preview",
            "snapshot": snapshot,
            "approvalDigest": approved,
            "archivedBranches": archive_mapping(host, snapshot, approved),
        },
        sort_keys=True,
    )


def archive_mapping(
    host: ArchiveHost, snapshot: dict, approved: str
) -> list[dict[str, str]]:
    rows = [
        {
            "branch": name,
            "archive": f"cwp-archive/retired-{approved[7:19]}-{sha256(name.encode()).hexdigest()[:16]}",
            "tip": tip,
        }
        for name, tip in snapshot["branches"].items()
    ]
    if any(host.convention_key(snapshot["template"], row["archive"]) for row in rows):
        raise ValueError(
            "The archive namespace matches the active naming convention; choose a different naming convention before resetting."
        )
    return rows


def archive_read_json(path: Path) -> dict:
    if path.resolve() != path or not path.is_file():
        raise ValueError(
            "The archival evidence must be an exact regular file, not a link."
        )
    match json.loads(path.read_text(encoding="utf-8")):
        case dict() as value:
            return value
        case _:
            raise ValueError("The approved trial archival evidence is unreadable.")


def archive_write_json(path: Path, value: dict) -> None:
    # Durable external proof precedes any ref/config mutation and makes retries safe.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as out:
        temporary = Path(out.name)
        json.dump(value, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    try:
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def archive_apply(
    host: ArchiveHost, repo: Path, path: Path, approved: str, preserved: Path | None
) -> str:
    if (
        not path.is_absolute()
        or path.resolve() != path
        or path.is_relative_to(repo)
        or not path.is_file()
        or stat.S_IMODE(path.parent.stat().st_mode) & 0o077
    ):
        raise ValueError(
            "Keep the approved archival snapshot in an external private archive."
        )
    proposed = archive_read_json(path)
    snapshot = proposed["snapshot"]
    if (
        proposed["kind"] != "trial-archive-preview"
        or snapshot["version"] != 1
        or proposed["approvalDigest"] != approved
        or archive_digest(snapshot) != approved
        or snapshot["project"] != str(repo)
        or snapshot["repository"]
        != host.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    ):
        raise ValueError(
            "The approved trial archival snapshot or repository changed. Preview the exact prior state again."
        )
    if (
        not isinstance(snapshot["records"], dict)
        or not set(snapshot["records"]) <= set(ARCHIVE_KEYS)
        or any(
            not isinstance(values, list)
            or not values
            or any(not isinstance(raw, str) for raw in values)
            for values in snapshot["records"].values()
        )
        or not isinstance(snapshot["branches"], dict)
        or any(
            not isinstance(name, str)
            or not valid_branch_ref(f"refs/heads/{name}")
            or name.startswith("-")
            or name == snapshot["source"]
            or not isinstance(tip, str)
            or not SHA.fullmatch(tip)
            for name, tip in snapshot["branches"].items()
        )
    ):
        raise ValueError(
            "The approved archival snapshot contains invalid native records or branch identities."
        )
    root = snapshot["trackerRoot"]
    receipt = path.with_name("cwp-trial-apply-receipt.json")
    if root is not None:
        if (
            preserved is None
            or preserved.resolve() != preserved
            or not preserved.is_relative_to(path.parent)
            or Path(root).is_absolute()
            or ".." in Path(root).parts
            or Path(root) == Path(".")
            or ((repo / root).exists() and not receipt.exists())
            or archive_tree_digest(preserved) != snapshot["trackerDigest"]
        ):
            raise ValueError(
                "The original board has not been preserved byte-for-byte outside the checkout. Restore or reconcile the exact archive first."
            )
    elif preserved is not None or snapshot["records"] or snapshot["branches"]:
        raise ValueError(
            "A prior ticket cannot be archived without its exact local board."
        )
    rows = archive_mapping(host, snapshot, approved)
    if proposed.get("archivedBranches") != rows:
        raise ValueError(
            "The displayed archival branch mapping does not match its approved snapshot."
        )
    intent = path.with_name("cwp-trial-apply-intent.json")
    expected = {
        "kind": "trial-archive-confirmed",
        "approvalDigest": approved,
        "archivedBranches": rows,
        "clearedRecords": list(snapshot["records"]),
    }
    if receipt.exists():
        if archive_read_json(receipt) != expected or any(
            archive_branches(host, repo).get(row["archive"]) != row["tip"]
            for row in rows
        ):
            raise ValueError(
                "The prior archival receipt or preserved branch changed; reconcile before retrying."
            )
        return json.dumps(expected, sort_keys=True)
    restarting = intent.exists()
    if restarting and archive_read_json(intent) != expected:
        raise ValueError(
            "A different archival intent is pending. Reconcile it before continuing."
        )
    actual = archive_records(host, repo)
    if any(
        actual.get(key) != value
        for key, value in snapshot["records"].items()
        if not restarting or key in actual
    ) or any(key not in snapshot["records"] for key in actual):
        raise ValueError(
            "The prior workflow records changed after approval; preserve both versions and reconcile."
        )
    refs = archive_branches(host, repo)
    if any(
        name not in snapshot["branches"]
        and host.convention_key(snapshot["template"], name)
        for name in refs
    ):
        raise ValueError(
            "A new ticket branch appeared after approval. Preserve and reconcile it before archival."
        )
    for row in rows:
        old, archived = refs.get(row["branch"]), refs.get(row["archive"])
        if not (
            (old == row["tip"] and archived is None)
            or (restarting and old is None and archived == row["tip"])
        ):
            raise ValueError(
                f"Branch {row['branch']} or its archive changed. Reconcile before retrying the approved operation."
            )
    old_checkout = snapshot["checkout"]
    new_checkout = next(
        (row["archive"] for row in rows if row["branch"] == old_checkout), old_checkout
    )
    if host.git(repo, "rev-parse", "HEAD") != snapshot["head"] or host.branch(
        repo
    ) not in ([old_checkout, new_checkout] if restarting else [old_checkout]):
        raise ValueError(
            "The checkout changed since the approved snapshot. Reconcile before archival."
        )
    if host.git(repo, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError(
            "Preserve all workspace files before applying the approved trial archival."
        )
    if rows and (
        host.git(repo, "rev-parse", f"refs/heads/{snapshot['source']}")
        != snapshot["base"]
        or archive_digest(host.git(repo, "remote", "get-url", "origin"))
        != snapshot["originDigest"]
    ):
        raise ValueError(
            "The source branch or remote changed since the trial archival approval."
        )
    archive_remote_guard(host, repo, snapshot["branches"], snapshot["source"])
    if any(
        item.path != repo
        and item.branch
        in {name for row in rows for name in (row["branch"], row["archive"])}
        for item in host.checkouts(repo)
    ):
        raise ValueError(
            "A ticket has another checkout. Preserve that work and retry archival only when idle."
        )
    if not restarting:
        archive_write_json(intent, expected)
    for row in rows:
        if row["branch"] in archive_branches(host, repo):
            host.git(repo, "branch", "-m", row["branch"], row["archive"])
        if archive_branches(host, repo).get(row["archive"]) != row["tip"]:
            raise ValueError(
                "The archived branch tip could not be confirmed. Preserve the pending intent and retry after reconciliation."
            )
    for key, value in snapshot["records"].items():
        existing = archive_records(host, repo).get(key)
        if existing is not None and existing != value:
            raise ValueError(
                f"The approved record {key} changed during archival; preserve and reconcile it."
            )
        if existing is not None:
            host.git(repo, "config", "--local", "--unset-all", key)
    if archive_records(host, repo):
        raise ValueError(
            "Unexpected workflow records remain. Preserve the pending archival intent and reconcile before continuing."
        )
    archive_write_json(receipt, expected)
    return json.dumps(expected, sort_keys=True)


def archive_status(host: ArchiveHost, repo: Path) -> str:
    state, branches = archive_scope(host, repo)
    return json.dumps(
        {
            "kind": "trial-archive-status",
            "activeRecords": list(state),
            "ticketBranches": list(branches),
        },
        sort_keys=True,
    )
