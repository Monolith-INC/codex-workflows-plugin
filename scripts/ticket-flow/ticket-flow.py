#!/usr/bin/env python3
"""Start and close a ticket in this repository, with one active branch per clone."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from integrations.branch_convention import UUID_KEY  # noqa: E402
from ticket_flow import (  # noqa: E402
    COMBINED_STATE,
    PAUSE_RECORDS,
    PAUSE_STATE,
    STATE,
    TICKET_RECORDS,
    local_associations,
    source_branch,
    tracker_scope,
)
from ticket_flow_associations import (  # noqa: E402
    REGISTRY,
    Association,
    Identity,
    association,
    claim_shared,
    combine,
    encode,
    find,
    label,
    read_shared,
    valid_branch_ref,
)


def branch_naming(repo: Path) -> tuple[str, str]:
    from integrations.config import load_config
    from integrations.contracts import IntegrationError

    try:
        config = load_config(repo)
        return config.branch_template, config.tracker.get("ticketFlow", {}).get(
            "branchMode", "block"
        )
    except IntegrationError as error:
        if error.code != "not_configured":
            raise Refusal(f"Cannot recover the branch convention: {error}") from error
        return "{category}/{key}-{slug}", "block"


def convention_key(template: str, name: str) -> str | None:
    from integrations.branch_convention import branch_key

    result = branch_key(template, name)
    return result if result and re.fullmatch(KEY, result) else None


def configured_branch_key(repo: Path, name: str) -> str | None:
    return convention_key(branch_naming(repo)[0], name)


def match_branch_name(repo: Path, name: str) -> str:
    key = configured_branch_key(repo, name)
    if key is None:
        raise Refusal("This branch name does not match an enabled naming convention.")
    return key


def check_branch(repo: Path, name: str) -> str:
    template, mode = branch_naming(repo)
    if (
        not template
        or convention_key(template, name)
        or branch_associations(repo, name)
    ):
        return ""
    if mode != "warn":
        raise Refusal("Use the branch convention selected during workflow setup.")
    print(
        "Warning: branch name does not match the configured convention.",
        file=sys.stderr,
    )
    return ""


def require_branch_key(repo: Path, name: str) -> str:
    records = branch_associations(repo, name)
    match records:
        case [_, _, *_]:
            raise Refusal(
                "Reconcile the conflicting scoped associations for this branch."
            )
        case [record] if key := record.get("primary_key"):
            return key
        case [] if key := configured_branch_key(repo, name):
            return key
    bound = current(repo)
    if bound is not None and bound.branch == name:
        return bound.primary_key or bound.key
    match records:
        case [record]:
            return recover_primary_key(repo, association(record).primary)
    raise Refusal(
        f"{name} has no registered primary ticket. Use ticket-flow.py resume."
    )


def ticket_for(
    repo: Path, name: str, merge: str = "", tip: str = "", item: str = ""
) -> Ticket:
    from integrations.local_identity import numeric_alias

    records = branch_associations(repo, name)
    record = records[0] if len(records) == 1 else {}
    key = record.get("primary_key") or require_branch_key(repo, name)
    primary = record.get("primary", {})
    canonical = (
        primary.get("item", "") if primary.get("tracker") == "local_tracker" else ""
    )
    selected = item or (canonical if numeric_alias(key, canonical) else "")
    return Ticket(name, merge, tip, selected, key)


def origin_branch(repo: Path) -> str:
    return f"refs/remotes/origin/{source_branch(repo)}"


KEY = rf"(?:{UUID_KEY}|(?:[A-Z][A-Z0-9]*-)?[0-9]+)"
BRANCH = re.compile(rf"[a-z][a-z0-9-]*/({KEY})-[a-z0-9]+(?:-[a-z0-9]+)*")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PR_NUMBER = re.compile(r"[1-9][0-9]*")


class Refusal(Exception):
    """A failed command or precondition at the delivery boundary."""


@dataclass(frozen=True)
class Ticket:
    branch: str
    merge: str = ""
    tip: str = ""
    work_item: str = ""
    primary_key: str = ""
    reviewed_delivery_head: str = ""
    delivery_pr: str = ""

    @property
    def key(self) -> str:
        if self.primary_key:
            return self.work_item or self.primary_key
        match BRANCH.fullmatch(self.branch):
            case re.Match() as parsed:
                return self.work_item or parsed.group(1)
            case _:
                raise Refusal("The active branch does not contain a ticket key.")


def run(
    repo: Path,
    *command: str,
    accepted: tuple[int, ...] = (0,),
    input: str | None = None,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command,
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
        input=input,
    )
    if result.returncode not in accepted:
        detail = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"exit {result.returncode}"
        )
        raise Refusal(f"{' '.join(command[:2])} failed: {detail}")
    return result


def git(repo: Path, *args: str) -> str:
    return run(repo, "git", *args).stdout.rstrip("\n")


def github(repo: Path, *args: str) -> object:
    return json.loads(run(repo, "gh", "pr", *args).stdout)


def branch(repo: Path) -> str:
    return git(repo, "branch", "--show-current")


def current(repo: Path, *, recover: bool = True) -> Ticket | None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ticket_flow import read_or_restore_binding

    raw = read_or_restore_binding(repo, recover=recover)
    if raw is None or raw == "null":
        return None
    try:
        record = json.loads(raw)
    except ValueError as error:
        raise Refusal(
            "Run `git config --local --get workflow.ticketFlow` and restore a verified ticket record."
        ) from error
    if not isinstance(record, dict):
        raise Refusal("The active ticket record is unreadable.")
    item = record.get("work_item", "")
    if not isinstance(item, str) or (item and not re.fullmatch(KEY, item)):
        raise Refusal("The active ticket reference is unreadable.")
    primary = record.get("primary_key", "")
    if not isinstance(primary, str) or (primary and not re.fullmatch(KEY, primary)):
        raise Refusal("The original branch ticket reference is unreadable.")
    delivery_head = record.get("reviewed_delivery_head", "")
    if not isinstance(delivery_head, str) or (
        delivery_head and not SHA.fullmatch(delivery_head)
    ):
        raise Refusal("The reviewed delivery reference is unreadable.")
    delivery_pr = record.get("delivery_pr", "")
    if not isinstance(delivery_pr, str) or (
        delivery_pr and not PR_NUMBER.fullmatch(delivery_pr)
    ):
        raise Refusal("The verified pull request reference is unreadable.")
    match record:
        case {"branch": str(name), "merge": str(merge), "tip": str(tip)} if (
            valid_branch_ref(f"refs/heads/{name}")
            and (
                (not merge and not tip) or (SHA.fullmatch(merge) and SHA.fullmatch(tip))
            )
            and (not (delivery_head or delivery_pr) or bool(merge))
        ):
            legacy = BRANCH.fullmatch(name)
            key = (
                primary
                or configured_branch_key(repo, name)
                or (legacy.group(1) if legacy else None)
            )
            if not key:
                raise Refusal("The original branch ticket reference is unavailable.")
            return Ticket(name, merge, tip, item, key, delivery_head, delivery_pr)
        case _:
            raise Refusal(
                "The active ticket record is unreadable. Inspect the ticket status before continuing."
            )


def one_ticket_warn(repo: Path) -> bool:
    return association_options(repo)[1].get("oneTicketMode", "block") == "warn"


def records(repo: Path, key: str) -> dict:
    raw = run(repo, "git", "config", "--local", "--get", key, accepted=(0, 1))
    if raw.returncode == 1:
        return {}
    value = json.loads(raw.stdout)
    if not isinstance(value, dict) or any(
        not isinstance(k, str) or not isinstance(v, dict) for k, v in value.items()
    ):
        raise Refusal(
            f"The saved workflow records in {key} are unreadable. Preserve and reconcile them."
        )
    return value


def saved_ticket(name: str, data: dict) -> Ticket:
    ticket = Ticket(**data)
    if (
        ticket.branch != name
        or not valid_branch_ref(f"refs/heads/{ticket.branch}")
        or not re.fullmatch(KEY, ticket.key)
        or (ticket.work_item and not re.fullmatch(KEY, ticket.work_item))
        or (ticket.primary_key and not re.fullmatch(KEY, ticket.primary_key))
    ):
        raise Refusal("The saved ticket record is invalid. Preserve and reconcile it.")
    if (
        (bool(ticket.merge) != bool(ticket.tip))
        or (ticket.merge and not SHA.fullmatch(ticket.merge))
        or (ticket.tip and not SHA.fullmatch(ticket.tip))
        or (
            ticket.delivery_pr
            and (not ticket.merge or not PR_NUMBER.fullmatch(ticket.delivery_pr))
        )
        or (
            ticket.reviewed_delivery_head
            and (not ticket.merge or not SHA.fullmatch(ticket.reviewed_delivery_head))
        )
    ):
        raise Refusal(
            "The saved ticket delivery record is invalid. Preserve and reconcile it."
        )
    return ticket


def archived_ticket(repo: Path, name: str) -> Ticket | None:
    data = records(repo, TICKET_RECORDS).get(name)
    return saved_ticket(name, data) if data is not None else None


def save(repo: Path, ticket: Ticket | None) -> str:
    if one_ticket_warn(repo):
        active_ticket = current(repo)
        existing = records(repo, TICKET_RECORDS)
        saved = {
            **existing,
            **({active_ticket.branch: asdict(active_ticket)} if active_ticket else {}),
        }
        updated = {
            key: value
            for key, value in saved.items()
            if not (ticket is None and active_ticket and key == active_ticket.branch)
        }
        if ticket is not None:
            updated = {**updated, ticket.branch: asdict(ticket)}
        git(repo, "config", "--local", TICKET_RECORDS, json.dumps(updated))
    value = json.dumps(asdict(ticket) if ticket else None)
    git(repo, "config", "--local", "workflow.ticketFlowLastGood", value)
    return git(repo, "config", "--local", STATE, value)


@contextmanager
def serialized(repo: Path) -> Iterator[None]:
    lock = (
        Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        / "workflow-ticket-flow.lock"
    )
    with lock.open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Refusal(
                "Another checkout is starting or closing a ticket. Wait for it to finish, then retry."
            ) from error
        yield


def clean(repo: Path) -> None:
    changes = git(repo, "status", "--porcelain", "--untracked-files=all").splitlines()
    if changes:
        displayed = "; ".join(changes[:12])
        omitted = f"; {len(changes) - 12} more" if len(changes) > 12 else ""
        raise Refusal(
            f"Preserve or finish the uncommitted work in {repo} before switching branches. "
            f"Conflicting paths: {displayed}{omitted}. "
            "For generated artifacts, reconcile the owning workflow's configured storage policy; "
            "do not silently commit, ignore, or discard other work."
        )


def on_branch(repo: Path, name: str) -> None:
    if branch(repo) != name:
        raise Refusal(f"Switch to {name} first, preserving any existing work.")


def synchronized(repo: Path) -> str:
    head = git(repo, "rev-parse", "HEAD")
    if head != git(repo, "rev-parse", origin_branch(repo)):
        raise Refusal(
            "Local source branch and its origin differ. Reconcile unpushed or divergent commits before continuing."
        )
    return head


def refresh(repo: Path) -> str:
    on_branch(repo, source_branch(repo))
    clean(repo)
    git(repo, "pull", "--ff-only", "origin", source_branch(repo))
    return synchronized(repo)


def pr_record(repo: Path, raw: object) -> tuple[str, str, str] | None:
    match raw:
        case {
            "state": "MERGED",
            "baseRefName": str(base),
            "isCrossRepository": False,
            "headRefName": str(name),
            "headRefOid": str(head),
            "mergeCommit": {"oid": str(merge)},
        } if (
            base == source_branch(repo) and SHA.fullmatch(head) and SHA.fullmatch(merge)
        ):
            return name, head, merge
        case _:
            return None


PR_FIELDS = "state,baseRefName,isCrossRepository,headRefName,headRefOid,mergeCommit"


def ancestor(repo: Path, old: str, new: str) -> bool:
    return (
        run(
            repo, "git", "merge-base", "--is-ancestor", old, new, accepted=(0, 1, 128)
        ).returncode
        == 0
    )


def landed(repo: Path, name: str, tip: str, base: str, raw: object) -> bool:
    match pr_record(repo, raw):
        case (head, sha, merge) if (head, sha) == (name, tip):
            return ancestor(repo, merge, base)
        case _:
            return False


def combined_records(repo: Path) -> dict:
    result = run(
        repo, "git", "config", "--local", "--get", COMBINED_STATE, accepted=(0, 1)
    )
    if result.returncode == 1:
        return {}
    records = json.loads(result.stdout)
    if not isinstance(records, dict):
        raise Refusal(
            "Combined-delivery evidence is unreadable; preserve it and inspect the local record."
        )
    return records


def change_matches(
    repo: Path, tip: str, parent: str, targets: tuple[tuple[str, bool], ...]
) -> bool:
    """Check whether the reviewed patch can be applied or reversed in each tree."""
    try:
        source_base = git(repo, "--no-replace-objects", "merge-base", tip, parent)
        diff = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "diff",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                source_base,
                tip,
                "--",
            ],
            cwd=repo,
            capture_output=True,
            timeout=25,
            check=False,
        )
        if diff.returncode or not diff.stdout:
            return False
        with tempfile.TemporaryDirectory(prefix="codex-workflow-compare-") as directory:

            def matches(target: str, reverse: bool) -> bool:
                env = {
                    **os.environ,
                    "GIT_INDEX_FILE": str(Path(directory) / target),
                    "GIT_NO_REPLACE_OBJECTS": "1",
                }
                tree = subprocess.run(
                    ["git", "read-tree", target],
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    timeout=25,
                    check=False,
                )
                return (
                    tree.returncode == 0
                    and subprocess.run(
                        [
                            "git",
                            "apply",
                            "--cached",
                            *(("--reverse",) if reverse else ()),
                            "--check",
                            "--binary",
                        ],
                        cwd=repo,
                        env=env,
                        input=diff.stdout,
                        capture_output=True,
                        timeout=25,
                        check=False,
                    ).returncode
                    == 0
                )

            return all(matches(target, reverse) for target, reverse in targets)
    except (Refusal, OSError, subprocess.SubprocessError):
        return False


def reviewed_change_present(
    repo: Path, tip: str, head: str, merge: str, base: str
) -> bool:
    """Check the source change against reviewed delivery, landing and current source trees."""
    try:
        parent = git(repo, "--no-replace-objects", "rev-parse", f"{merge}^1")
    except Refusal:
        return False
    return change_matches(
        repo, tip, parent, ((head, True), (merge, True), (base, True))
    )


def combined_delivery(
    repo: Path, name: str, tip: str, base: str, record: object
) -> bool:
    """Verify a reviewed combined delivery against exact source, delivery and merge revisions."""
    if not isinstance(record, dict):
        return False
    source_pr, delivery_pr = record.get("source_pr"), record.get("delivery_pr")
    source_tip, delivery_head, merge = (
        record.get("source_tip"),
        record.get("delivery_head"),
        record.get("merge"),
    )
    if (
        not all(
            isinstance(value, str) and value.isdecimal()
            for value in (source_pr, delivery_pr)
        )
        or not all(
            isinstance(value, str) and SHA.fullmatch(value)
            for value in (source_tip, delivery_head, merge)
        )
        or source_tip != tip
    ):
        return False
    source = github(repo, "view", source_pr, "--json", PR_FIELDS)
    delivery = github(repo, "view", delivery_pr, "--json", PR_FIELDS)
    if not isinstance(source, dict) or not isinstance(delivery, dict):
        return False
    return (
        source.get("state") == "CLOSED"
        and source.get("baseRefName") == source_branch(repo)
        and source.get("isCrossRepository") is False
        and source.get("headRefName") == name
        and source.get("headRefOid") == tip
        and pr_record(repo, delivery)
        == (delivery.get("headRefName"), delivery_head, merge)
        and ancestor(repo, tip, delivery_head)
        and ancestor(repo, merge, base)
        and reviewed_change_present(repo, tip, delivery_head, merge, base)
    )


def record_combined(
    repo: Path,
    name: str,
    source_pr: str,
    delivery_pr: str,
    source_tip: str,
    delivery_head: str,
) -> str:
    """Record a reviewed source and delivery pair; the caller must review their exact differences first."""
    if (
        not known_ticket_branch(repo, name)
        or not source_pr.isdecimal()
        or not delivery_pr.isdecimal()
        or not SHA.fullmatch(source_tip)
        or not SHA.fullmatch(delivery_head)
    ):
        raise Refusal(
            "Supply the branch, PR numbers, and exact reviewed source and delivery revisions."
        )
    tip = git(repo, "rev-parse", f"refs/heads/{name}")
    delivery = github(repo, "view", delivery_pr, "--json", PR_FIELDS)
    match pr_record(repo, delivery):
        case (_, head, merge) if head == delivery_head and tip == source_tip:
            record = {
                "source_pr": source_pr,
                "delivery_pr": delivery_pr,
                "source_tip": tip,
                "delivery_head": head,
                "merge": merge,
            }
            if not combined_delivery(
                repo, name, tip, git(repo, "rev-parse", origin_branch(repo)), record
            ):
                raise Refusal(
                    "The reviewed PRs do not establish this combined delivery on the remote source branch."
                )
            records = combined_records(repo)
            git(
                repo,
                "config",
                "--local",
                COMBINED_STATE,
                json.dumps({**records, name: record}, sort_keys=True),
            )
            return f"Recorded reviewed combined delivery of {name} via PR #{delivery_pr}; tracker status is unchanged."
        case _:
            raise Refusal(
                "The reviewed revisions no longer match the source branch and merged delivery PR."
            )


def known_ticket_branch(repo: Path, name: str) -> bool:
    return bool(configured_branch_key(repo, name) or branch_associations(repo, name))


def no_open_pr(repo: Path) -> None:
    fields = ("--state", "open", "--limit", "100", "--json", "headRefName,url")
    branches = git(
        repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/"
    ).splitlines()
    owned = github(repo, "list", "--author", "@me", *fields)
    records = github(repo, "list", *fields) if branches else []
    if (
        not isinstance(owned, list)
        or not isinstance(records, list)
        or max(len(owned), len(records)) >= 100
    ):
        raise Refusal(
            "Could not check all open pull requests. Resolve that before starting a ticket."
        )
    pending = next(
        (
            row
            for row in (
                *owned,
                *(row for row in records if row["headRefName"] in branches),
            )
            if known_ticket_branch(repo, row["headRefName"])
        ),
        None,
    )
    if pending:
        message = f"Finish {pending['headRefName']} before starting another ticket: {pending['url']}"
        if not one_ticket_warn(repo):
            raise Refusal(message)
        print(f"Warning: {message}", file=sys.stderr)


@dataclass(frozen=True)
class Checkout:
    path: Path
    branch: str


def checkouts(repo: Path) -> tuple[Checkout, ...]:
    def checkout(record: str) -> Checkout | None:
        fields = record.splitlines()
        ref = next(
            (
                field.removeprefix("branch refs/heads/")
                for field in fields
                if field.startswith("branch refs/heads/")
            ),
            None,
        )
        match (fields, ref):
            case ([first, *_], str(name)) if first.startswith("worktree "):
                return Checkout(Path(first.removeprefix("worktree ")), name)
            case _:
                return None

    worktrees = git(
        repo, "-c", "core.quotePath=false", "worktree", "list", "--porcelain"
    )
    return tuple(filter(None, map(checkout, worktrees.split("\n\n"))))


def checkout_for(repo: Path, name: str) -> Path | None:
    return next((item.path for item in checkouts(repo) if item.branch == name), None)


def dirty_ticket_checkout(repo: Path) -> Path | None:
    return next(
        (
            item.path
            for item in checkouts(repo)
            if known_ticket_branch(repo, item.branch)
            and (not item.path.is_dir() or git(item.path, "status", "--porcelain"))
        ),
        None,
    )


def unfinished_branch(repo: Path, base: str) -> str | None:
    def unfinished(row: str) -> bool:
        name, head = row.split("\t", 1)
        if not known_ticket_branch(repo, name) or ancestor(repo, head, base):
            return False
        records = github(
            repo,
            "list",
            "--state",
            "merged",
            "--head",
            name,
            "--limit",
            "100",
            "--json",
            PR_FIELDS,
        )
        return not isinstance(records, list) or not (
            any(landed(repo, name, head, base, item) for item in records)
            or combined_delivery(
                repo, name, head, base, combined_records(repo).get(name)
            )
        )

    refs = git(
        repo,
        "for-each-ref",
        "--format=%(refname:short)%09%(objectname)",
        "refs/heads/",
    )
    return next(
        (row.split("\t", 1)[0] for row in refs.splitlines() if unfinished(row)), None
    )


def require_idle(repo: Path, requested: str) -> None:
    match current(repo):
        case Ticket(name, "") if name == requested and not local_branch_exists(
            repo, name
        ):
            return
        case Ticket(name):
            message = prior_ticket_recovery(repo, name, "starting another ticket")
            if not one_ticket_warn(repo):
                raise Refusal(message)
            print(f"Warning: {message}", file=sys.stderr)


def prior_ticket_recovery(repo: Path, name: str, action: str) -> str:
    tip = run(
        repo, "git", "rev-parse", "--verify", f"refs/heads/{name}", accepted=(0, 128)
    ).stdout.strip()
    return (
        f"Finish {name} before {action}. Prior ticket tip: {tip or 'unavailable'}. "
        "Check its exact native tracker item, `gh pr list --head "
        + name
        + "` and closeout evidence. "
        "If this was an explicitly abandoned local trial, apply its exact approved "
        "ticket-flow.py archive-trial snapshot and preserved local board, then retry. "
        "A missing tracker item or an unmerged branch alone is not abandonment evidence."
    )


def local_branch_exists(repo: Path, name: str) -> bool:
    return (
        run(
            repo,
            "git",
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/heads/{name}",
            accepted=(0, 1),
        ).returncode
        == 0
    )


def remote_branch_exists(repo: Path, name: str) -> bool:
    return (
        run(
            repo,
            "git",
            "ls-remote",
            "--exit-code",
            "--heads",
            "origin",
            f"refs/heads/{name}",
            accepted=(0, 2),
        ).returncode
        == 0
    )


def associated_ticket(repo: Path, name: str, item: str, primary: str = "") -> str:
    """Bind an explicit child to its branch through the configured tracker."""
    if not item:
        return ""
    branch_ticket = primary or ticket_for(repo, name).key
    if item == branch_ticket:
        return item
    if not re.fullmatch(KEY, item):
        raise Refusal("Supply a valid tracker ticket key.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from integrations.adapters import tracker_adapter
    from integrations.config import load_config
    from integrations.tracker_bindings import read_tracker_item
    from ticket_flow import belongs_to_branch

    try:
        config = load_config(repo)
        tracker = tracker_adapter(config.tracker)
        branch_item = read_tracker_item(tracker, branch_ticket)
        selected = read_tracker_item(tracker, item)
        if not belongs_to_branch(selected, branch_item):
            raise Refusal(
                "The selected ticket is not the branch item or its direct child."
            )
        return selected.key
    except RuntimeError as error:
        raise Refusal(f"Could not verify the ticket association: {error}") from error


def association_options(repo: Path) -> tuple[dict, dict]:
    from integrations.config import load_config
    from integrations.contracts import IntegrationError

    try:
        tracker = load_config(repo).tracker
    except IntegrationError as error:
        if error.code == "not_configured":
            return {}, {}
        raise Refusal(
            f"Could not verify branch association settings: {error}"
        ) from error
    options = tracker.get("ticketFlow", {})
    return tracker, options


def validate_pr_title(repo: Path, key: str, title: str) -> str:
    from integrations.branch_convention import title_matches

    _, options = association_options(repo)
    template = options.get("prTitleTemplate")
    if not re.fullmatch(KEY, key):
        raise Refusal("Use the verified ticket key when checking a pull request title.")
    if not title_matches(template, key, title):
        message = (
            f"Pull request title does not match the selected convention for {key}."
        )
        if options.get("prTitleMode") != "warn":
            raise Refusal(message)
        print(f"Warning: {message}", file=sys.stderr)
        return ""
    return "Title matches the selected convention."


def tracker_identity(repo: Path, tracker: dict, ref: str) -> Identity:
    from integrations.adapters import tracker_adapter
    from integrations.tracker_bindings import read_tracker_item

    adapter, scope = tracker_scope(repo, tracker)
    item = read_tracker_item(tracker_adapter(tracker), ref)
    return Identity(adapter, scope, label(item.id))


def recover_primary_key(repo: Path, primary: Identity) -> str:
    from integrations.adapters import tracker_adapter
    from integrations.contracts import IntegrationError
    from integrations.tracker_bindings import read_tracker_item

    tracker, options = association_options(repo)
    try:
        if not options.get("enabled") or tracker_scope(repo, tracker) != (
            primary.tracker,
            primary.scope,
        ):
            raise Refusal(
                "Restore the saved tracker before resolving its primary ticket."
            )
        item = read_tracker_item(tracker_adapter(tracker), primary.item)
    except IntegrationError as error:
        raise Refusal(
            f"Could not recover the saved primary ticket key: {error}"
        ) from error
    if item.id != primary.item or not re.fullmatch(KEY, item.key):
        raise Refusal("The configured tracker did not return the saved primary ticket.")
    return item.key


def remember_association(
    repo: Path,
    name: str,
    related: tuple[str, ...] = (),
    *,
    allow_new: bool = False,
    primary: str = "",
    restoring: Ticket | None = None,
) -> Association | None:
    from integrations.contracts import IntegrationError

    tracker, options = association_options(repo)
    if not options.get("enabled"):
        if primary:
            raise Refusal("Enable ticket flow before reconciling a primary ticket.")
        return None
    remote = git(repo, "remote", "get-url", "origin")
    repository = (
        options.get("associationRepository") or sha256(remote.encode()).hexdigest()
    )
    if options.get("shareAssociations") and not options.get("associationRepository"):
        raise Refusal("Set a repository identity before sharing branch associations.")

    local = local_associations(repo)

    def git_io(*args: str, input: str | None = None) -> str:
        return run(repo, "git", *args, input=input).stdout.strip()

    shared = read_shared(git_io) if options.get("shareAssociations") else None
    branch_ref = f"refs/heads/{name}"
    local_record = find(local, repository, branch_ref)
    shared_record = find(shared.records, repository, branch_ref) if shared else None
    selected = local_record or shared_record
    if selected is None and not (allow_new or primary):
        raise Refusal(
            "No scoped branch association was found. Verify the primary ticket and "
            "reconcile it with ticket-flow.py resume --primary TICKET."
        )
    saved_key = (local_record.primary_key if local_record else "") or (
        shared_record.primary_key if shared_record else ""
    )
    if (
        restoring is not None
        and (restoring.work_item or restoring.merge)
        and (selected is None or (saved_key and saved_key != restoring.primary_key))
    ):
        raise Refusal(
            "Reconcile the saved child or delivery evidence with its original scoped "
            "association before resuming."
        )
    if primary and not re.fullmatch(KEY, primary):
        raise Refusal("Supply a valid tracker ticket key with --primary.")
    try:
        verified_primary = tracker_identity(repo, tracker, primary) if primary else None
        if selected is not None and verified_primary not in (None, selected.primary):
            raise Refusal(
                "This branch has a different recorded association. Reconcile it before continuing."
            )
        seed = primary or configured_branch_key(repo, name)
        if selected is None and not seed:
            raise Refusal("Supply the verified tracker ticket with --primary TICKET.")
        base = selected or Association(
            label(repository),
            branch_ref,
            f"refs/heads/{source_branch(repo)}",
            verified_primary or tracker_identity(repo, tracker, seed),
            primary_key=seed,
        )
        if related and tracker_scope(repo, tracker) != (
            base.primary.tracker,
            base.primary.scope,
        ):
            raise Refusal("Restore the saved tracker before selecting related tickets.")
        checked = tuple(tracker_identity(repo, tracker, ref) for ref in related)
    except IntegrationError as error:
        raise Refusal(f"Could not verify the ticket association: {error}") from error
    proposed = replace(base, related=(*base.related, *checked))
    updated = combine(local, proposed)

    def push(*args: str) -> str | None:
        try:
            git_io(*args)
        except (Refusal, OSError, subprocess.TimeoutExpired) as error:
            return str(error)
        return None

    if shared is not None:
        settled = claim_shared(git_io, push, shared, proposed)
        verified = find(settled, repository, branch_ref)
        assert verified is not None
        updated = combine(updated, verified)
    if encode(local) != encode(updated):
        git(repo, "config", "--local", REGISTRY, encode(updated).rstrip("\n"))
    return find(updated, repository, branch_ref)


def require_work_branch(repo: Path, name: str) -> None:
    if (
        not valid_branch_ref(f"refs/heads/{name}")
        or name.startswith("-")
        or name == source_branch(repo)
    ):
        raise Refusal(
            "Supply a valid ticket branch separate from the protected source branch."
        )


def start(
    repo: Path,
    name: str,
    item: str = "",
    related: tuple[str, ...] = (),
    *,
    primary: str = "",
) -> str:
    require_work_branch(repo, name)
    check_branch(repo, name)
    if not (primary or configured_branch_key(repo, name)):
        raise Refusal("Supply the verified tracker ticket with --primary TICKET.")
    require_resumed(repo, name)
    require_idle(repo, name)
    selected = associated_ticket(repo, name, item, primary)
    if related and not association_options(repo)[1].get("enabled"):
        raise Refusal("Enable ticket flow before adding related branch associations.")
    if local_branch_exists(repo, name):
        raise Refusal(
            f"{name} already exists. Switch to it and run ticket-flow.py resume."
        )
    base = refresh(repo)
    if remote_branch_exists(repo, name):
        raise Refusal(
            f"{name} already exists on origin. Fetch and check out that branch, then run ticket-flow.py resume."
        )
    no_open_pr(repo)
    if pending := dirty_ticket_checkout(repo):
        raise Refusal(
            f"Preserve uncommitted work in {pending} before switching branches."
        )
    if pending := unfinished_branch(repo, base):
        message = (
            f"Unfinished work: {pending}. Resume that ticket before starting another. "
            + prior_ticket_recovery(repo, pending, "starting another ticket")
        )
        if not one_ticket_warn(repo):
            raise Refusal(message)
        print(f"Warning: {message}", file=sys.stderr)
    related_refs = (*related, selected) if selected else related
    remember_association(repo, name, related_refs, allow_new=True, primary=primary)
    # Reserve the ticket before creating its branch. A failed checkout can be
    # retried through start when the reserved branch does not exist yet.
    save(repo, ticket_for(repo, name, item=selected))
    git(repo, "switch", "-c", name, base)
    return f"Registered {name} at {base}. Continue with /start-ticket {selected or ticket_for(repo, name).key} in the existing work session."


def select_ticket(repo: Path, item: str) -> str:
    """Select a related ticket before the active branch is closed out."""
    ticket = active(repo)
    if ticket.merge or ticket.work_item:
        raise Refusal("The branch ticket is already selected or delivery was recorded.")
    selected = associated_ticket(repo, ticket.branch, item)
    if not selected:
        raise Refusal("Supply the ticket to associate with the branch.")
    remember_association(repo, ticket.branch, (selected,))
    save(repo, replace(ticket, work_item=selected))
    return f"Selected {selected} for {ticket.branch}."


def pause_checkpoint(repo: Path, name: str | None = None) -> dict | None:
    record = run(
        repo, "git", "config", "--local", "--get", PAUSE_STATE, accepted=(0, 1)
    )
    latest = None if record.returncode == 1 else json.loads(record.stdout)
    selected = (
        latest
        if name is None or (isinstance(latest, dict) and latest.get("branch") == name)
        else records(repo, PAUSE_RECORDS).get(name)
    )
    if selected is None:
        return None
    match selected:
        case {
            "version": 1,
            "branch": str(branch_name),
            "tip": str(tip),
            "status": status,
        } as data if (
            (name is None or branch_name == name)
            and valid_branch_ref(f"refs/heads/{branch_name}")
            and SHA.fullmatch(tip)
            and status in ("paused", "resumed")
        ):
            return data
        case _:
            raise Refusal(
                "The pause checkpoint is unreadable. Preserve it and reconcile the active session."
            )


def save_pause(repo: Path, checkpoint: dict) -> str:
    prior = records(repo, PAUSE_RECORDS)
    if prior or one_ticket_warn(repo):
        latest = pause_checkpoint(repo)
        saved = {
            **prior,
            **({latest["branch"]: latest} if latest else {}),
            checkpoint["branch"]: checkpoint,
        }
        git(repo, "config", "--local", PAUSE_RECORDS, json.dumps(saved))
    return git(repo, "config", "--local", PAUSE_STATE, json.dumps(checkpoint))


def branch_associations(repo: Path, name: str) -> list[dict]:
    return json.loads(
        encode(
            tuple(
                row
                for row in local_associations(repo)
                if row.branch == f"refs/heads/{name}"
            )
        )
    )["associations"]


def pause(repo: Path, next_action: str, verification: str) -> str:
    ticket = active(repo)
    on_branch(repo, ticket.branch)
    if ticket.merge:
        raise Refusal("Delivery is already verified. Finish closeout before pausing.")
    if pending_pause(repo, ticket.branch) is not None:
        raise Refusal(
            "This session is already paused. Resume it before taking a new checkpoint."
        )
    checkpoint = {
        "version": 1,
        "status": "paused",
        "branch": ticket.branch,
        "tip": git(repo, "rev-parse", "HEAD"),
        "ticket": asdict(ticket),
        "associations": branch_associations(repo, ticket.branch),
        "session": run(repo, "harness", "session", "status").stdout.strip()
        if (repo / ".harness" / "settings.json").is_file()
        else ticket.key,
        "inventory": git(
            repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"
        ).split("\0")[:-1],
        "verification": verification,
        "next_action": label(next_action),
    }
    save_pause(repo, checkpoint)
    return f"Paused {ticket.key} in place on {ticket.branch}. Resume on this branch when ready."


def pending_pause(repo: Path, name: str) -> dict | None:
    checkpoint = pause_checkpoint(repo, name)
    if checkpoint is not None and checkpoint["status"] == "paused":
        return checkpoint
    other = None if one_ticket_warn(repo) else pause_checkpoint(repo)
    if other is not None and other["status"] == "paused":
        raise Refusal(
            f"Resume the paused branch {other['branch']} before starting other work. "
            + prior_ticket_recovery(repo, other["branch"], "starting other work")
        )
    return None


def require_resumed(repo: Path, name: str) -> None:
    if pending_pause(repo, name) is not None:
        raise Refusal(
            f"{name} is paused. Resume it before changing work or delivery state."
        )


def verify_paused_tracker(repo: Path, ticket: Ticket, saved: Association) -> None:
    from integrations.config import load_config
    from integrations.contracts import IntegrationError

    try:
        config = load_config(repo)
        tracker = config.tracker
        if not tracker.get("ticketFlow", {}).get("enabled"):
            raise Refusal(
                "Restore ticket-flow setup for the saved tracker, then retry resume."
            )
        if not config.tracking_enabled:
            raise Refusal(
                "Run /resume-tracker for the saved tracker, then retry resume."
            )
        if tracker_scope(repo, tracker) != (saved.primary.tracker, saved.primary.scope):
            raise Refusal(
                "The configured tracker differs from the paused association. "
                "Restore the saved tracker and retry resume."
            )
        selected = tracker_identity(repo, tracker, ticket.key)
    except IntegrationError as error:
        raise Refusal(
            f"Could not verify paused ticket {ticket.key}: {error} "
            "Retry or repair the saved tracker configuration before resuming."
        ) from error
    eligible = (saved.primary, *saved.related) if ticket.work_item else (saved.primary,)
    if selected not in eligible or (
        saved.primary_key and saved.primary_key != ticket.primary_key
    ):
        raise Refusal(
            "The paused ticket does not match its saved scoped association. "
            "Reconcile it before resuming."
        )


def restore_paused_ticket(repo: Path, name: str, checkpoint: dict) -> Ticket | None:
    recorded = checkpoint.get("associations", [])
    if "associations" in checkpoint and branch_associations(repo, name) != recorded:
        raise Refusal(
            "The paused branch association changed. Reconcile it before resuming."
        )
    match checkpoint.get("ticket"):
        case dict(data):
            ticket = saved_ticket(name, data)
        case None if not recorded and "ticket" not in checkpoint:
            return None
        case _:
            raise Refusal("The pause checkpoint has no readable saved ticket.")
    if ticket.merge:
        raise Refusal(
            "Reconcile the pause checkpoint with the saved delivery before resuming."
        )
    match recorded:
        case []:
            return ticket
        case [row]:
            verify_paused_tracker(repo, ticket, association(row))
            return ticket
        case _:
            raise Refusal(
                "Reconcile the paused branch's scoped association before resuming."
            )


def resume(repo: Path, accepted_tip: str | None = None, primary: str = "") -> str:
    name = branch(repo)
    require_work_branch(repo, name)
    checkpoint = pending_pause(repo, name)
    if checkpoint is not None:
        actual_tip = git(repo, "rev-parse", "HEAD")
        if actual_tip != checkpoint["tip"] and actual_tip != accepted_tip:
            raise Refusal(
                f"{name} changed from {checkpoint['tip']} to {actual_tip} while paused. "
                "Review the current tip before resuming with --accept-tip."
            )
    paused = restore_paused_ticket(repo, name, checkpoint) if checkpoint else None
    bound = current(repo)
    same_branch = bound is not None and bound.branch == name
    warn = not same_branch and one_ticket_warn(repo)
    match bound:
        case Ticket(other) if other != name and not warn:
            raise Refusal(prior_ticket_recovery(repo, other, f"resuming {name}"))
        case Ticket(other) if other != name:
            print(f"Warning: {other} remains unfinished.", file=sys.stderr)
    saved = bound if same_branch else archived_ticket(repo, name) if warn else None
    if paused is not None and saved is not None and paused != saved:
        raise Refusal(
            "The saved ticket changed while paused. Reconcile it before resuming."
        )
    restoring = paused or saved
    claim = remember_association(repo, name, primary=primary, restoring=restoring)
    ticket = restoring or ticket_for(repo, name)
    reconciled = (
        replace(ticket, primary_key=claim.primary_key)
        if (claim and claim.primary_key)
        else ticket
    )
    if reconciled != bound:
        save(repo, reconciled)
    if checkpoint is not None:
        completed = {**checkpoint, "status": "resumed", "resumed_tip": actual_tip}
        save_pause(repo, completed)
        return f"Resumed {name}. Next action: {checkpoint.get('next_action', '')}"
    return f"Active ticket branch: {name}"


def active(repo: Path) -> Ticket:
    ticket = current(repo)
    if ticket is None:
        raise Refusal(
            "No ticket is registered. From its branch, run ticket-flow.py resume."
        )
    return ticket


def guard(repo: Path, name: str, *, small_edit: bool = False) -> str:
    require_resumed(repo, name)
    if small_edit and name != source_branch(repo):
        raise Refusal(
            "A bounded edit without a ticket must use the configured source branch."
        )
    match current(repo):
        case Ticket(other) if other != name:
            raise Refusal(
                f"Finish {other} before working on {name}. Find its PR with gh pr view {other}."
            )
        case Ticket(other, merge) if merge:
            raise Refusal(
                f"Delivery for {other} is verified. Finish its tracker and session closeout from the source branch."
            )
        case Ticket() if small_edit:
            raise Refusal("An active ticket must be used for work on this checkout.")
        case None if not small_edit and (
            run(
                repo,
                "git",
                "show-ref",
                "--verify",
                "--quiet",
                origin_branch(repo),
                accepted=(0, 1),
            ).returncode
            == 0
        ):
            raise Refusal(
                f"Register the existing ticket branch with python3 {Path(__file__)} resume."
            )
        case _:
            return ""


def guard_merge(repo: Path, number: str) -> str:
    match current(repo):
        case None:
            return ""
        case Ticket(name):
            require_resumed(repo, name)
            if not number.isdecimal():
                raise Refusal(
                    f"Merge the active ticket {name} by PR number: gh pr merge <PR>."
                )
            pr = github(
                repo,
                "view",
                number,
                "--json",
                "headRefName,baseRefName,isCrossRepository",
            )
            match pr:
                case {
                    "headRefName": head,
                    "baseRefName": str(base),
                    "isCrossRepository": False,
                } if head == name and base == source_branch(repo):
                    return ""
                case _:
                    raise Refusal(
                        f"PR #{number} does not deliver {name}. Finish the active ticket first."
                    )


def main_checkout(repo: Path) -> Path:
    match checkout_for(repo, source_branch(repo)):
        case Path() as path:
            return path
        case None:
            git(repo, "switch", source_branch(repo))
            return repo


def delivery_pr_record(
    repo: Path, ticket: Ticket, number: str, tip: str
) -> tuple[str, str, str, dict | None]:
    pr = github(repo, "view", number, "--json", PR_FIELDS)
    match pr_record(repo, pr):
        case (name, head, merge) if (name, head) == (ticket.branch, tip):
            return name, head, merge, None
        case (name, head, merge) if (
            isinstance(combined := combined_records(repo).get(ticket.branch), dict)
            and combined.get("delivery_pr") == number
            and combined.get("delivery_head") == head
            and combined.get("merge") == merge
        ):
            return name, head, merge, combined
        case _:
            raise Refusal(
                f"PR #{number} must be merged into the source branch from this repository at the current tip of {ticket.branch}."
            )


def verify_delivery_landing(
    repo: Path, ticket: Ticket, tip: str, merge: str, main: str, combined: dict | None
) -> None:
    if not ancestor(repo, merge, main):
        raise Refusal(
            "The merge is missing from refreshed main. Keep the ticket active and confirm its delivery."
        )
    if combined is not None and not combined_delivery(
        repo, ticket.branch, tip, main, combined
    ):
        raise Refusal(
            "The reviewed alternate delivery no longer contains the ticket's changes."
        )


def closeout(repo: Path, number: str) -> str:
    ticket = active(repo)
    require_resumed(repo, ticket.branch)
    clean(repo)
    if branch(repo) not in (source_branch(repo), ticket.branch):
        raise Refusal(f"Run closeout from {ticket.branch} or the source branch.")
    tip = git(repo, "rev-parse", f"refs/heads/{ticket.branch}")
    _, head, merge, combined = delivery_pr_record(repo, ticket, number, tip)
    default_checkout = main_checkout(repo)
    main = refresh(default_checkout)
    verify_delivery_landing(repo, ticket, tip, merge, main, combined)
    save(
        repo,
        replace(
            ticket,
            merge=merge,
            tip=tip,
            reviewed_delivery_head=head if combined is not None else "",
            delivery_pr=number,
        ),
    )
    return (
        f"Verified PR #{number} on refreshed main in {default_checkout}. "
        f"Mark {ticket.key} Done, then run ticket-flow.py finish --done {ticket.key}."
    )


def landing_base(repo: Path, head: str, merge: str) -> str:
    """Accept the merge parent or a commit that landed the full reviewed patch."""
    parents = git(
        repo, "--no-replace-objects", "rev-list", "--parents", "-n", "1", merge
    )
    match parents.split():
        case [_, base, second] if second == head:
            return base
        case [_, base] if change_matches(
            repo, head, base, ((base, False), (merge, True))
        ):
            return base
        case _:
            raise Refusal("The verified PR could not establish one exact landing base.")


def read_github_landing(repo: Path, number: str) -> str:
    """Read the saved closeout and recheck the same PR against the current origin."""
    ticket = current(repo, recover=False)
    if (
        ticket is None
        or number != ticket.delivery_pr
        or branch(repo) not in (source_branch(repo), ticket.branch)
    ):
        raise Refusal("Run closeout for the selected ticket and exact merged PR first.")
    require_resumed(repo, ticket.branch)
    tip = git(repo, "rev-parse", f"refs/heads/{ticket.branch}")
    name, head, merge, combined = delivery_pr_record(repo, ticket, number, tip)
    if (tip, head, merge) != (
        ticket.tip,
        ticket.reviewed_delivery_head or ticket.tip,
        ticket.merge,
    ):
        raise Refusal(
            "The saved closeout no longer matches the ticket tip or merged PR."
        )
    destination = f"refs/heads/{source_branch(repo)}"
    origin = git(repo, "ls-remote", "--exit-code", "origin", destination).split()
    match origin:
        case [main, ref] if ref == destination and SHA.fullmatch(main):
            require_origin_commit(repo, main)
        case _:
            raise Refusal("The current origin destination could not be verified.")
    verify_delivery_landing(repo, ticket, tip, merge, main, combined)
    return json.dumps(
        {
            "repository": sha256(
                git(repo, "remote", "get-url", "origin").encode()
            ).hexdigest(),
            "pullRequest": {"id": number, "sourceRef": f"refs/heads/{name}"},
            "ticketBranch": ticket.branch,
            "ticketTip": tip,
            "reviewedSha": head,
            "landedSha": merge,
            "destination": destination,
            "baseSha": landing_base(repo, head, merge),
        },
    )


def require_origin_commit(repo: Path, main: str) -> None:
    result = run(
        repo,
        "git",
        "--no-replace-objects",
        "cat-file",
        "-e",
        f"{main}^{{commit}}",
        accepted=(0, 1, 128),
    )
    if result.returncode:
        raise Refusal(
            "The current origin commit is unavailable locally. Run git fetch origin and preview again."
        )


def close_bound_session(repo: Path, ticket: Ticket) -> None:
    if not (repo / ".harness" / "settings.json").is_file():
        return
    status = run(repo, "harness", "session", "status").stdout.strip()
    match status:
        case value if re.fullmatch(
            rf"HS-[A-Z0-9]+: {re.escape(ticket.key)} on {re.escape(ticket.branch)} \((?:active|paused)\)",
            value,
        ):
            run(repo, "harness", "session", "close")
        case value if (
            value == f"no open session on branch {ticket.branch!r} in this checkout"
        ):
            return
        case _:
            raise Refusal(
                f"Could not verify the existing work session for {ticket.branch}: {status}"
            )


def close_session(repo: Path, ticket: Ticket) -> None:
    match checkout_for(repo, ticket.branch):
        case Path() as path:
            clean(path)
            close_bound_session(path, ticket)
            return
    if not (repo / ".harness" / "settings.json").is_file():
        return
    git(repo, "switch", ticket.branch)
    try:
        close_bound_session(repo, ticket)
    finally:
        git(repo, "switch", source_branch(repo))


def verify_delivery_receipt(
    repo: Path,
    ticket: Ticket,
    identity: Identity,
    options: dict,
    approval: str | None = None,
    input_digest: str | None = None,
) -> None:
    verifier = options.get("receiptVerifier")
    if verifier is None:
        return
    if (verifier["associationTracker"], verifier["associationScope"]) != (
        identity.tracker,
        identity.scope,
    ):
        raise Refusal(
            "The receipt verifier is not bound to the saved tracker association."
        )
    result = run(repo, verifier["command"], *verifier["args"], "--id", identity.item)
    match json.loads(result.stdout):
        case {
            "ok": True,
            "value": {
                "kind": "delivery-verified",
                "id": selected,
                "receiptRevision": str(revision),
                "provider": provider,
                "scope": scope,
                "reviewedSha": reviewed,
                "landedSha": landed,
            },
        } if (
            selected == identity.item
            and re.fullmatch(r"sha256:[a-f0-9]{64}", revision)
            and (approval is None or revision == approval)
            and (
                input_digest is None
                or json.loads(result.stdout)["value"].get("inputDigest") == input_digest
            )
            and (provider, scope) == (verifier["provider"], verifier["scope"])
            and bool(ticket.tip)
            and bool(ticket.merge)
            and (reviewed, landed)
            == (ticket.reviewed_delivery_head or ticket.tip, ticket.merge)
        ):
            return
        case _:
            raise Refusal(
                "The selected ticket's scoped delivery receipt could not be verified."
            )


def verify_tracker_done(
    repo: Path,
    ticket: Ticket,
    approval: str | None = None,
    input_digest: str | None = None,
) -> None:
    tracker, options = association_options(repo)
    records = branch_associations(repo, ticket.branch)
    if not options.get("enabled") and records:
        raise Refusal("Restore the saved tracker association before finishing.")
    if not options.get("enabled"):
        return
    from integrations.adapters import tracker_adapter
    from integrations.contracts import IntegrationError, LogicalState
    from integrations.tracker_bindings import read_tracker_item
    from policy.parent_completion import check_parent_completion

    try:
        identity = tracker_identity(repo, tracker, ticket.key)
        scoped = asdict(identity)
        if len(records) != 1 or scoped not in (
            records[0]["primary"],
            *records[0]["related"],
        ):
            raise Refusal(
                "The selected ticket does not match the saved scoped association."
            )
        adapter = tracker_adapter(tracker)
        item = read_tracker_item(adapter, ticket.key)
        if item.id != identity.item or item.state != LogicalState.DONE:
            raise Refusal(f"Read back {ticket.key} as Done before finishing.")
        parent_decision = check_parent_completion(adapter, item)
        if parent_decision.is_denied():
            raise Refusal(
                parent_decision.reason or "Parent completion could not be verified."
            )
        verify_delivery_receipt(repo, ticket, identity, options, approval, input_digest)
    except IntegrationError as error:
        raise Refusal(f"Could not verify the selected ticket state: {error}") from error


def delivery_input(input_path: Path) -> tuple[bytes, dict, str]:
    from scripts.integrations.contracts import IntegrationError
    from scripts.integrations.story_delivery import _input
    from scripts.integrations.story_ready import digest

    try:
        raw = input_path.read_bytes()
        if len(raw) > 1024 * 1024:
            raise Refusal("Delivery input exceeds the size limit.")
        data = json.loads(raw)
        return raw, data, digest(_input(data))
    except (OSError, ValueError, IntegrationError) as error:
        raise Refusal(f"Could not read the exact delivery input: {error}") from error


def complete_delivery(
    repo: Path, ticket: Ticket, input_path: Path, approval: str
) -> None:
    """Run configured delivery once, then read the exact ticket and receipt back."""
    tracker, options = association_options(repo)
    verifier, completion = (
        options.get("receiptVerifier"),
        options.get("completionCommand"),
    )
    if (
        not options.get("enabled")
        or not isinstance(verifier, dict)
        or not isinstance(completion, dict)
    ):
        raise Refusal(
            "Configure the scoped completion command and receipt verifier before automatic closeout."
        )
    from integrations.contracts import IntegrationError

    try:
        identity = tracker_identity(repo, tracker, ticket.key)
    except IntegrationError as error:
        raise Refusal(
            f"Could not verify the selected ticket before delivery: {error}"
        ) from error
    records = branch_associations(repo, ticket.branch)
    if len(records) != 1 or asdict(identity) not in (
        records[0]["primary"],
        *records[0]["related"],
    ):
        raise Refusal(
            "The selected ticket does not match the saved scoped association."
        )
    if (identity.tracker, identity.scope) != (
        verifier["associationTracker"],
        verifier["associationScope"],
    ):
        raise Refusal(
            "The receipt verifier is not bound to the saved tracker association."
        )
    from integrations.adapters import tracker_adapter
    from integrations.contracts import LogicalState
    from integrations.tracker_bindings import read_tracker_item
    from policy.parent_completion import check_parent_completion

    try:
        adapter = tracker_adapter(tracker)
        item = read_tracker_item(adapter, ticket.key)
    except IntegrationError as error:
        raise Refusal(
            f"Could not read the selected ticket before delivery: {error}"
        ) from error
    if item.id != identity.item or item.state != LogicalState.IN_PROGRESS:
        raise Refusal(
            "The selected ticket is not In Progress; reconcile its existing state before delivery."
        )
    raw, data, input_digest = delivery_input(input_path)
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", approval):
        raise Refusal("Supply the approved delivery input and exact approval digest.")
    if not isinstance(data, dict) or (
        data.get("id"),
        data.get("reviewedSha"),
        data.get("landedSha"),
    ) != (identity.item, ticket.reviewed_delivery_head or ticket.tip, ticket.merge):
        raise Refusal(
            "Delivery input does not match the selected ticket, branch tip and verified merge."
        )
    review = data.get("review")
    if not isinstance(review, str):
        raise Refusal("Supply the exact requirements review for parent completion.")
    try:
        parent_decision = check_parent_completion(adapter, item)
    except IntegrationError as error:
        raise Refusal(
            f"Could not verify the parent completion policy: {error}"
        ) from error
    if parent_decision.is_denied():
        raise Refusal(
            parent_decision.reason or "Parent completion could not be verified."
        )
    with tempfile.TemporaryDirectory(prefix="codex-workflow-delivery-") as directory:
        snapshot = Path(directory) / "input.json"
        snapshot.write_bytes(raw)
        try:
            run(
                repo,
                completion["command"],
                *completion["args"],
                "--input",
                str(snapshot),
                "--approve-digest",
                approval,
            )
        except (Refusal, OSError, subprocess.TimeoutExpired) as error:
            try:
                verify_tracker_done(repo, ticket, approval, input_digest)
            except (
                Refusal,
                OSError,
                ValueError,
                subprocess.TimeoutExpired,
            ) as readback_error:
                raise Refusal(
                    f"Delivery outcome is unconfirmed; read the same ticket and receipt before retrying: {error}"
                ) from readback_error
            return
    verify_tracker_done(repo, ticket, approval, input_digest)


def finish(
    repo: Path, done: str, input_path: Path | None = None, approval: str | None = None
) -> str:
    ticket = active(repo)
    if done != ticket.key or not ticket.merge:
        raise Refusal(
            f"Verify delivery with closeout, then mark {ticket.key} Done before finishing."
        )
    default_checkout = checkout_for(repo, source_branch(repo))
    if default_checkout is None:
        raise Refusal("Open the source branch before finishing the ticket.")
    main = refresh(default_checkout)
    if git(repo, "rev-parse", f"refs/heads/{ticket.branch}") != ticket.tip:
        raise Refusal(
            "The ticket branch changed after closeout. Verify the new tip before clearing the ticket."
        )
    if not ancestor(repo, ticket.merge, main):
        raise Refusal(
            "The verified delivery is no longer on the source branch. Investigate before clearing the active ticket."
        )
    if ticket.reviewed_delivery_head and not combined_delivery(
        repo, ticket.branch, ticket.tip, main, combined_records(repo).get(ticket.branch)
    ):
        raise Refusal(
            "The reviewed alternate delivery no longer contains the ticket's changes."
        )
    if (input_path is None) != (approval is None):
        raise Refusal("Supply both the delivery input and its approved digest.")
    if input_path is not None and approval is not None:
        _, options = association_options(repo)
        if (
            not options.get("enabled")
            or not options.get("completionCommand")
            or not options.get("receiptVerifier")
        ):
            raise Refusal(
                "Configure the scoped completion command and receipt verifier before automatic closeout."
            )
        _, _, input_digest = delivery_input(input_path)
        try:
            verify_tracker_done(repo, ticket, approval, input_digest)
        except Refusal:
            complete_delivery(repo, ticket, input_path, approval)
    else:
        verify_tracker_done(repo, ticket)
    # Harness sessions are branch-bound, so close the existing session from its
    # ticket branch after the agent has marked the ticket Done.
    close_session(default_checkout, ticket)
    on_branch(default_checkout, source_branch(repo))
    synchronized(default_checkout)
    clean(default_checkout)
    save(repo, None)
    return (
        f"{ticket.key} closed. {source_branch(repo)} is current in {default_checkout}. "
        f"The next ticket can start there. Offer cleanup of {ticket.branch} under the project's deletion policy."
    )


def archive_trial(repo: Path, args: argparse.Namespace) -> str:
    from trial_archive import (
        ArchiveHost,
        archive_apply,
        archive_preview,
        archive_status,
    )

    host = ArchiveHost(
        git,
        run,
        github,
        branch,
        known_ticket_branch,
        current,
        records,
        pause_checkpoint,
        checkouts,
        association_options,
        branch_naming,
        convention_key,
        ancestor,
    )
    if args.status:
        return archive_status(host, repo)
    if args.preview:
        return archive_preview(host, repo)
    return archive_apply(
        host, repo, args.snapshot, args.approve_digest, args.archived_tracker
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    starter = commands.add_parser("start")
    starter.add_argument("branch")
    starter.add_argument("--ticket", default="", metavar="TICKET")
    starter.add_argument("--primary", default="", metavar="TICKET")
    starter.add_argument("--related", action="append", default=[])
    pausing = commands.add_parser("pause")
    pausing.add_argument("--next", required=True, dest="next_action")
    pausing.add_argument("--verification", default="")
    resuming = commands.add_parser("resume")
    resuming.add_argument("--accept-tip")
    resuming.add_argument(
        "--primary",
        default="",
        metavar="TICKET",
        help="Reconcile a missing scoped branch association.",
    )
    archive = commands.add_parser(
        "archive-trial",
        help="Archive an explicitly approved abandoned local trial without deleting work or changing tracker state.",
    )
    archive_mode = archive.add_mutually_exclusive_group(required=True)
    archive_mode.add_argument("--preview", action="store_true")
    archive_mode.add_argument("--apply", action="store_true")
    archive_mode.add_argument("--status", action="store_true")
    archive.add_argument("--snapshot", type=Path)
    archive.add_argument("--approve-digest")
    archive.add_argument("--archived-tracker", type=Path)
    commands.add_parser("select").add_argument("ticket")
    commands.add_parser("key")
    commands.add_parser("branch-key").add_argument("branch")
    commands.add_parser("match-branch-name").add_argument("branch")
    commands.add_parser("check-branch").add_argument("branch")
    title_check = commands.add_parser("check-pr-title")
    title_check.add_argument("--key", required=True)
    title_check.add_argument("--title", required=True)
    commands.add_parser("closeout").add_argument("pr", type=int)
    commands.add_parser("read-github-landing", help=argparse.SUPPRESS).add_argument(
        "pr", type=int
    )
    finish_parser = commands.add_parser("finish")
    finish_parser.add_argument("--done", required=True, metavar="TICKET")
    finish_parser.add_argument("--delivery-input", type=Path)
    finish_parser.add_argument("--approve-digest")
    combined = commands.add_parser(
        "record-combined",
        help="Record independently reviewed combined delivery evidence.",
    )
    combined.add_argument("branch")
    combined.add_argument("--source-pr", required=True)
    combined.add_argument("--delivery-pr", required=True)
    combined.add_argument("--reviewed-source", required=True, metavar="SHA")
    combined.add_argument("--reviewed-delivery", required=True, metavar="SHA")
    commands.add_parser("guard", help=argparse.SUPPRESS).add_argument("branch")
    commands.add_parser("guard-small-edit", help=argparse.SUPPRESS).add_argument(
        "branch"
    )
    commands.add_parser("guard-merge", help=argparse.SUPPRESS).add_argument(
        "pr", nargs="?", default=""
    )
    args = parser.parse_args()
    if args.action == "archive-trial" and (
        (args.apply and not (args.snapshot and args.approve_digest))
        or (
            not args.apply
            and (args.snapshot or args.approve_digest or args.archived_tracker)
        )
    ):
        archive.error(
            "Apply requires --snapshot and --approve-digest; other modes take no evidence arguments."
        )

    actions: dict[str, Callable[[Path], str]] = {
        "archive-trial": lambda repo: archive_trial(repo, args),
        "start": lambda repo: start(
            repo, args.branch, args.ticket, tuple(args.related), primary=args.primary
        ),
        "pause": lambda repo: pause(repo, args.next_action, args.verification),
        "resume": lambda repo: resume(repo, args.accept_tip, args.primary),
        "select": lambda repo: select_ticket(repo, args.ticket),
        "key": lambda repo: active(repo).key,
        "branch-key": lambda repo: require_branch_key(repo, args.branch),
        "match-branch-name": lambda repo: match_branch_name(repo, args.branch),
        "check-branch": lambda repo: check_branch(repo, args.branch),
        "check-pr-title": lambda repo: validate_pr_title(repo, args.key, args.title),
        "closeout": lambda repo: closeout(repo, str(args.pr)),
        "read-github-landing": lambda repo: read_github_landing(repo, str(args.pr)),
        "finish": lambda repo: finish(
            repo, args.done, args.delivery_input, args.approve_digest
        ),
        "record-combined": lambda repo: record_combined(
            repo,
            args.branch,
            args.source_pr,
            args.delivery_pr,
            args.reviewed_source,
            args.reviewed_delivery,
        ),
        "guard": lambda repo: guard(repo, args.branch),
        "guard-small-edit": lambda repo: guard(repo, args.branch, small_edit=True),
        "guard-merge": lambda repo: guard_merge(repo, args.pr),
    }
    try:
        repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
        if args.action in (
            "branch-key",
            "match-branch-name",
            "check-branch",
            "read-github-landing",
            "check-pr-title",
        ):
            if message := actions[args.action](repo):
                print(message)
            return 0
        if args.action in ("guard", "guard-small-edit", "guard-merge"):
            actions[args.action](repo)
            return 0
        with serialized(repo):
            print(actions[args.action](repo))
        return 0
    except (
        Refusal,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        subprocess.TimeoutExpired,
    ) as error:
        print(f"Blocked: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
