#!/usr/bin/env python3
"""Start and close a ticket in this repository, with one active branch per clone."""

import argparse
import fcntl
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ticket_flow import source_branch  # noqa: E402


def origin_branch(repo: Path) -> str:
    return f"refs/remotes/origin/{source_branch(repo)}"


STATE = "workflow.ticketFlow"
COMBINED_STATE = "workflow.combinedDeliveries"
KEY = r"(?:[A-Z][A-Z0-9]*-)?[0-9]+"
BRANCH = re.compile(rf"[a-z][a-z0-9-]*/({KEY})-[a-z0-9]+(?:-[a-z0-9]+)*")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class Refusal(Exception):
    """A failed command or precondition at the delivery boundary."""


@dataclass(frozen=True)
class Ticket:
    branch: str
    merge: str = ""
    tip: str = ""
    work_item: str = ""

    @property
    def key(self) -> str:
        match BRANCH.fullmatch(self.branch):
            case re.Match() as parsed:
                return self.work_item or parsed.group(1)
            case _:
                raise Refusal("The active branch does not contain a ticket key.")


def run(
    repo: Path, *command: str, accepted: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command, cwd=repo, capture_output=True, text=True, timeout=25, check=False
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


def current(repo: Path) -> Ticket | None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ticket_flow import read_or_restore_binding

    raw = read_or_restore_binding(repo)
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
    match record:
        case {"branch": str(name), "merge": "", "tip": ""} if BRANCH.fullmatch(name):
            return Ticket(name, work_item=item)
        case {"branch": str(name), "merge": str(merge), "tip": str(tip)} if (
            BRANCH.fullmatch(name) and SHA.fullmatch(merge) and SHA.fullmatch(tip)
        ):
            return Ticket(name, merge, tip, item)
        case _:
            raise Refusal(
                "The active ticket record is unreadable. Inspect the ticket status before continuing."
            )


def save(repo: Path, ticket: Ticket | None) -> str:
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
    if git(repo, "status", "--porcelain", "--untracked-files=normal"):
        raise Refusal(
            f"Preserve or finish the uncommitted work in {repo} before switching branches."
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
        not BRANCH.fullmatch(name)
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
            if BRANCH.fullmatch(row["headRefName"])
        ),
        None,
    )
    if pending:
        raise Refusal(
            f"Finish {pending['headRefName']} before starting another ticket: {pending['url']}"
        )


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
            if BRANCH.fullmatch(item.branch)
            and (not item.path.is_dir() or git(item.path, "status", "--porcelain"))
        ),
        None,
    )


def unfinished_branch(repo: Path, base: str) -> str | None:
    def unfinished(row: str) -> bool:
        name, head = row.split("\t", 1)
        if not BRANCH.fullmatch(name) or ancestor(repo, head, base):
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
            raise Refusal(
                f"Finish {name} before starting another ticket. Check its pull request and closeout status."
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


def associated_ticket(repo: Path, name: str, item: str) -> str:
    """Bind an explicit child to its branch through the configured tracker."""
    if not item or item == Ticket(name).key:
        return item
    if not re.fullmatch(KEY, item):
        raise Refusal("Supply a valid tracker ticket key.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from integrations.adapters import tracker_adapter
    from integrations.config import load_config
    from ticket_flow import belongs_to_branch

    try:
        config = load_config(repo)
        tracker = tracker_adapter(config.tracker)
        branch_item = tracker.get_work_item(Ticket(name).key)
        selected = tracker.get_work_item(item)
        if not belongs_to_branch(selected, branch_item):
            raise Refusal(
                "The selected ticket is not the branch item or its direct child."
            )
        return selected.key
    except RuntimeError as error:
        raise Refusal(f"Could not verify the ticket association: {error}") from error


def start(repo: Path, name: str, item: str = "") -> str:
    if not BRANCH.fullmatch(name):
        raise Refusal("Use <category>/<ticket-key>-<lowercase-slug>.")
    require_idle(repo, name)
    selected = associated_ticket(repo, name, item)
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
    if pending := dirty_ticket_checkout(repo) or unfinished_branch(repo, base):
        raise Refusal(
            f"Unfinished work: {pending}. Resume that ticket before starting another."
        )
    # Reserve the ticket before creating its branch. A failed checkout can be
    # retried through start when the reserved branch does not exist yet.
    save(repo, Ticket(name, work_item=selected))
    git(repo, "switch", "-c", name, base)
    return f"Registered {name} at {base}. Continue with /start-ticket {selected or Ticket(name).key} in the existing work session."


def select_ticket(repo: Path, item: str) -> str:
    """Select a related ticket before the active branch is closed out."""
    ticket = active(repo)
    if ticket.merge or ticket.work_item:
        raise Refusal("The branch ticket is already selected or delivery was recorded.")
    selected = associated_ticket(repo, ticket.branch, item)
    if not selected:
        raise Refusal("Supply the ticket to associate with the branch.")
    save(repo, Ticket(ticket.branch, work_item=selected))
    return f"Selected {selected} for {ticket.branch}."


def resume(repo: Path) -> str:
    name = branch(repo)
    if not BRANCH.fullmatch(name):
        raise Refusal("Switch to the existing ticket branch to resume its work.")
    match current(repo):
        case None:
            save(repo, Ticket(name))
        case Ticket(other) if other != name:
            raise Refusal(f"Finish {other} before resuming {name}.")
    return f"Active ticket branch: {name}"


def active(repo: Path) -> Ticket:
    ticket = current(repo)
    if ticket is None:
        raise Refusal(
            "No ticket is registered. From its branch, run ticket-flow.py resume."
        )
    return ticket


def guard(repo: Path, name: str) -> str:
    match current(repo):
        case Ticket(other) if other != name:
            raise Refusal(
                f"Finish {other} before working on {name}. Find its PR with gh pr view {other}."
            )
        case Ticket(other, merge) if merge:
            raise Refusal(
                f"Delivery for {other} is verified. Finish its tracker and session closeout from the source branch."
            )
        case None if (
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


def closeout(repo: Path, number: str) -> str:
    ticket = active(repo)
    clean(repo)
    here = branch(repo)
    if here not in (source_branch(repo), ticket.branch):
        raise Refusal(f"Run closeout from {ticket.branch} or the source branch.")
    tip = git(repo, "rev-parse", f"refs/heads/{ticket.branch}")
    pr = github(repo, "view", number, "--json", PR_FIELDS)
    match pr_record(repo, pr):
        case (name, head, merge) if (name, head) == (ticket.branch, tip):
            default_checkout = main_checkout(repo)
            main = refresh(default_checkout)
            if not ancestor(repo, merge, main):
                raise Refusal(
                    "The merge is missing from refreshed main. Keep the ticket active and confirm its delivery."
                )
            save(repo, Ticket(ticket.branch, merge, tip, ticket.work_item))
            return (
                f"Verified PR #{number} on refreshed main in {default_checkout}. "
                f"Mark {ticket.key} Done, then run ticket-flow.py finish --done {ticket.key}."
            )
        case _:
            raise Refusal(
                f"PR #{number} must be merged into the source branch from this repository at the current tip of {ticket.branch}."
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


def finish(repo: Path, done: str) -> str:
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
    # Harness sessions are branch-bound, so close the existing session from its
    # ticket branch after the agent has marked the ticket Done.
    close_session(default_checkout, ticket)
    on_branch(default_checkout, source_branch(repo))
    synchronized(default_checkout)
    save(repo, None)
    return f"{ticket.key} closed. Main is current in {default_checkout}. The next ticket can start there."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    starter = commands.add_parser("start")
    starter.add_argument("branch")
    starter.add_argument("--ticket", default="", metavar="TICKET")
    commands.add_parser("resume")
    commands.add_parser("select").add_argument("ticket")
    commands.add_parser("key")
    commands.add_parser("closeout").add_argument("pr", type=int)
    commands.add_parser("finish").add_argument(
        "--done", required=True, metavar="TICKET"
    )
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
    commands.add_parser("guard-merge", help=argparse.SUPPRESS).add_argument(
        "pr", nargs="?", default=""
    )
    args = parser.parse_args()
    actions: dict[str, Callable[[Path], str]] = {
        "start": lambda repo: start(repo, args.branch, args.ticket),
        "resume": resume,
        "select": lambda repo: select_ticket(repo, args.ticket),
        "key": lambda repo: active(repo).key,
        "closeout": lambda repo: closeout(repo, str(args.pr)),
        "finish": lambda repo: finish(repo, args.done),
        "record-combined": lambda repo: record_combined(
            repo,
            args.branch,
            args.source_pr,
            args.delivery_pr,
            args.reviewed_source,
            args.reviewed_delivery,
        ),
        "guard": lambda repo: guard(repo, args.branch),
        "guard-merge": lambda repo: guard_merge(repo, args.pr),
    }
    try:
        repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
        if args.action in ("guard", "guard-merge"):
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
        subprocess.TimeoutExpired,
    ) as error:
        print(f"Blocked: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
