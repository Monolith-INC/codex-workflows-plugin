#!/usr/bin/env python3
"""Enforce an approved per-branch implementation file inventory (AGE-151).

Stores the approved file inventory under <git-common-dir>/workflow-file-inventory.json
so linked worktrees share the same guard without polluting the working tree.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

INVENTORY_FILENAME = "workflow-file-inventory.json"
ALWAYS_ALLOWED_PREFIXES = ("docs/work-items/", "docs/plans/")
KNOWN_ROOT_FILES = frozenset(
    {"LICENSE", "NOTICE", "Makefile", "Dockerfile", "CHANGELOG", "README"}
)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")


def _git_common_dir(cwd: Path) -> Path:
    out = subprocess.check_output(
        [
            "git",
            "-C",
            str(cwd),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        text=True,
    ).strip()
    return Path(out)


def _normalize_rel(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _looks_like_path(candidate: str) -> bool:
    if (
        not candidate
        or candidate in (".", "..")
        or " " in candidate
        or candidate.startswith("-")
    ):
        return False
    return "/" in candidate or "." in candidate or candidate in KNOWN_ROOT_FILES


def parse_inventory_from_plan(markdown: str) -> tuple[str, ...]:
    """Extract backtick-quoted file paths from a Markdown plan's File Inventory section."""
    lines = markdown.replace("\r\n", "\n").splitlines()
    in_section = False
    section_level = 2
    paths: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        heading = re.match(r"^(#{2,4})\s+(.+)$", stripped)
        if heading:
            level = len(heading.group(1))
            if not in_section and re.search(
                r"\bFile Inventory\b", heading.group(2), re.IGNORECASE
            ):
                in_section = True
                section_level = level
                continue
            if in_section and level <= section_level:
                break
        if not in_section:
            continue
        if not (
            re.match(r"^\s*[-*]\s+", line)
            or re.match(r"^\s*\d+\.\s+", line)
            or stripped.startswith("|")
        ):
            continue
        for raw in _BACKTICK_RE.findall(line):
            candidate = _normalize_rel(raw)
            if _looks_like_path(candidate) and candidate not in seen:
                seen.add(candidate)
                paths.append(candidate)
    return tuple(paths)


def _inventory_file(cwd: Path) -> Path:
    return _git_common_dir(cwd) / INVENTORY_FILENAME


def _load_state(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(
            f"Cannot read approved inventory at {path}; preserve and restore it."
        ) from error
    if not isinstance(data, dict) or any(
        not isinstance(branch, str)
        or not isinstance(files, list)
        or any(not isinstance(item, str) for item in files)
        for branch, files in data.items()
    ):
        raise ValueError(
            f"Invalid approved inventory at {path}; preserve and restore it."
        )
    return data


def _save_state(path: Path, state: dict[str, list[str]]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def plan_paths(cwd: Path) -> tuple[str, ...]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from integrations.config import load_config
    from integrations.contracts import IntegrationError

    try:
        options = load_config(cwd).tracker.get("ticketFlow", {})
        return tuple(options.get("planPaths", []))
    except IntegrationError as error:
        if error.code != "not_configured":
            raise ValueError(
                f"Cannot verify project scope settings: {error}"
            ) from error
        return tuple(
            filter(None, os.environ.get("WORKFLOW_PLAN_PATHS", "").split(os.pathsep))
        )


def is_path_allowed(
    rel_path: str, approved: list[str], plan_dirs: tuple[str, ...]
) -> bool:
    norm = _normalize_rel(rel_path)
    if any(
        norm.lower().startswith(prefix.lower().rstrip("/") + "/")
        for prefix in (
            *ALWAYS_ALLOWED_PREFIXES,
            *plan_dirs,
        )
    ):
        return True
    for entry in approved:
        target = _normalize_rel(entry)
        if norm == target or norm.startswith(target + "/"):
            return True
    return False


def cmd_set(cwd: Path, branch: str, *, plan_path: Path | None, files: list[str]) -> int:
    collected: list[str] = []
    if plan_path is not None:
        collected.extend(
            parse_inventory_from_plan(plan_path.read_text(encoding="utf-8"))
        )
    collected.extend(_normalize_rel(f) for f in files if f.strip())
    deduped = sorted(set(collected))
    if not deduped:
        sys.stderr.write(
            "Blocked: file inventory is empty; list at least one file path.\n"
        )
        return 2
    inv_file = _inventory_file(cwd)
    state = _load_state(inv_file)
    state[branch] = deduped
    _save_state(inv_file, state)
    sys.stdout.write(json.dumps({"branch": branch, "files": deduped}, indent=2) + "\n")
    return 0


def cmd_allow(cwd: Path, branch: str, files: list[str]) -> int:
    inv_file = _inventory_file(cwd)
    state = _load_state(inv_file)
    current = set(state.get(branch, []))
    for item in files:
        norm = _normalize_rel(item)
        if norm:
            current.add(norm)
    state[branch] = sorted(current)
    _save_state(inv_file, state)
    sys.stdout.write(
        json.dumps({"branch": branch, "files": state[branch]}, indent=2) + "\n"
    )
    return 0


def cmd_clear(cwd: Path, branch: str) -> int:
    inv_file = _inventory_file(cwd)
    state = _load_state(inv_file)
    if branch in state:
        del state[branch]
        _save_state(inv_file, state)
    return 0


def cmd_check(cwd: Path, branch: str, rel_path: str, *, mode: str = "block") -> int:
    inv_file = _inventory_file(cwd)
    state = _load_state(inv_file)
    if branch not in state:
        return 0
    if is_path_allowed(rel_path, state[branch], plan_paths(cwd)):
        return 0
    norm = _normalize_rel(rel_path)
    command = ("python3", str(Path(__file__)))
    review = shlex.join((*command, "review", "--branch", branch, f"--path={norm}"))
    allow = shlex.join((*command, "allow", "--branch", branch, "--", norm))
    sys.stderr.write(
        f"{'Warning' if mode == 'warn' else 'Blocked'}: {norm!r} is outside the approved file inventory for {branch!r}.\n"
        f"Review the proposed change and current scope with {review}\n"
        f"Explain why this file is needed. Choose an in-scope alternative or, with the requester's approval, expand the inventory with {allow}\n"
    )
    return 0 if mode == "warn" else 2


def cmd_review(cwd: Path, branch: str, proposed: tuple[str, ...] = ()) -> int:
    current = subprocess.check_output(
        ["git", "-C", str(cwd), "branch", "--show-current"], text=True
    ).strip()
    if branch != current:
        raise ValueError(f"Switch to {branch} before reviewing its scope.")
    state = _load_state(_inventory_file(cwd))
    if branch not in state:
        sys.stderr.write(
            "Blocked: no approved inventory is recorded for this branch.\n"
        )
        return 2

    def paths(*args: str) -> tuple[str, ...]:
        return tuple(
            filter(
                None,
                subprocess.check_output(
                    ["git", "-C", str(cwd), *args, "-z"], text=True
                ).split("\0"),
            )
        )

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ticket_flow import source_branch

    has_head = (
        subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    base = source_branch(cwd)
    refs = (f"refs/remotes/origin/{base}", f"refs/heads/{base}")
    available = tuple(
        ref
        for ref in refs
        if subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if has_head and not available:
        raise ValueError(
            f"Cannot verify source branch {base}; fetch or restore it before scope review."
        )
    committed = (
        paths("diff", "--name-only", f"{available[0]}...HEAD") if has_head else ()
    )
    changed = sorted(
        set(
            committed
            + paths("diff", "--name-only")
            + paths("diff", "--cached", "--name-only")
            + paths("ls-files", "--others", "--exclude-standard")
        )
    )
    plan_dirs = plan_paths(cwd)
    inventory = state[branch]
    proposed_paths = sorted(set(map(_normalize_rel, proposed)))
    sys.stdout.write(
        json.dumps(
            {
                "branch": branch,
                "approved": inventory,
                "changed": changed,
                "proposed": proposed_paths,
                "outside": [
                    path
                    for path in changed
                    if not is_path_allowed(path, inventory, plan_dirs)
                ],
                "proposedOutside": [
                    path
                    for path in proposed_paths
                    if not is_path_allowed(path, inventory, plan_dirs)
                ],
            },
            indent=2,
        )
        + "\n"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enforce per-branch implementation file inventories."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_set = sub.add_parser(
        "set", help="Register the approved file inventory for a branch."
    )
    p_set.add_argument("--branch", required=True)
    p_set.add_argument(
        "--plan",
        default=None,
        help="Markdown implementation plan containing a File Inventory section.",
    )
    p_set.add_argument("--files", nargs="*", default=[])

    p_allow = sub.add_parser(
        "allow", help="Add user-approved file paths to the branch inventory."
    )
    p_allow.add_argument("--branch", required=True)
    p_allow.add_argument("files", nargs="+")

    p_clear = sub.add_parser(
        "clear", help="Remove the stored file inventory for a branch."
    )
    p_clear.add_argument("--branch", required=True)

    p_check = sub.add_parser(
        "check",
        help="Check whether a project-relative path is in the branch inventory.",
    )
    p_check.add_argument("--branch", required=True)
    p_check.add_argument("--path", required=True)
    p_check.add_argument("--mode", choices=("block", "warn"), default="block")

    p_review = sub.add_parser(
        "review", help="Show changed files outside the approved inventory."
    )
    p_review.add_argument("--branch", required=True)
    p_review.add_argument(
        "--path",
        action="append",
        default=[],
        help="Include a proposed path before editing.",
    )

    args = parser.parse_args(argv)
    cwd = Path.cwd()
    if args.command == "set":
        return cmd_set(
            cwd,
            args.branch,
            plan_path=Path(args.plan) if args.plan else None,
            files=args.files,
        )
    if args.command == "allow":
        return cmd_allow(cwd, args.branch, args.files)
    if args.command == "clear":
        return cmd_clear(cwd, args.branch)
    if args.command == "check":
        return cmd_check(cwd, args.branch, args.path, mode=args.mode)
    if args.command == "review":
        return cmd_review(cwd, args.branch, tuple(args.path))
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Blocked: {error}", file=sys.stderr)
        raise SystemExit(2) from error
