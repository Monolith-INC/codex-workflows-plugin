"""Manage the release-owned MCP registrations for one project host."""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import accumulate, islice
from pathlib import Path
from tempfile import NamedTemporaryFile

from .bootstrap import (
    MCP_HOSTS,
    _render_codex_mcp_server,
    default_install_dir,
    mcp_receipt_name,
    owned_mcp_servers,
)

CONFIG_PATHS = {
    "claude": Path(".mcp.json"),
    "codex": Path(".codex/config.toml"),
    "cursor": Path(".cursor/mcp.json"),
}
OPERATIONS = ("install", "adopt", "verify", "repair", "upgrade", "uninstall")
ABSENT = object()


@dataclass(frozen=True)
class Conflict:
    reason: str


@dataclass(frozen=True)
class Registration:
    runtime: str | None
    config: object


@dataclass(frozen=True)
class Snapshot:
    path: Path
    content: bytes | None

    @property
    def text(self) -> str:
        return "" if self.content is None else self.content.decode("utf-8")


def _same_or_missing(actual: object, expected: object) -> bool:
    """A repair may restore missing values, but may not replace a present edit."""
    match actual, expected:
        case value, _ if value is ABSENT:
            return True
        case dict() as present, dict() as managed:
            return present.keys() <= managed.keys() and all(
                _same_or_missing(value, managed[key]) for key, value in present.items()
            )
        case _:
            return actual == expected


def _codex_approval_metadata_matches(actual: object, expected: object) -> bool:
    """Accept only supported host-managed approval leaves; never change them."""
    match actual, expected:
        case dict() as present, dict() as managed:
            tools = present.get("tools")
            return (
                isinstance(tools, dict)
                and bool(tools)
                and {key: value for key, value in present.items() if key != "tools"}
                == managed
                and all(
                    isinstance(policy, dict)
                    and policy.keys() == {"approval_mode"}
                    and policy["approval_mode"]
                    in ("auto", "prompt", "writes", "approve")
                    for policy in tools.values()
                )
            )
        case _:
            return False


def _plan_registration(
    operation: str,
    name: str,
    current: Registration,
    requested: Registration,
    recorded_config: dict | None,
    *,
    host: str | None = None,
) -> Registration | Conflict:
    match operation, current.runtime, current.config:
        case "install", None, actual if actual is ABSENT:
            return requested
        case "adopt", None, actual if actual == requested.config:
            return requested
        case "uninstall", None, actual if actual is ABSENT:
            return current
        case _, None, _:
            return Conflict(
                f"{name} is unmanaged. Install an absent entry or adopt an exact match."
            )
        case "upgrade", _, actual if (
            actual == recorded_config or actual == requested.config
        ):
            return requested
        case "upgrade", _, actual if host == "codex" and (
            _codex_approval_metadata_matches(actual, recorded_config)
            or _codex_approval_metadata_matches(actual, requested.config)
        ):
            return Registration(
                requested.runtime, {**requested.config, "tools": actual["tools"]}
            )
        case "install" | "adopt", runtime, _ if runtime != requested.runtime:
            return Conflict(
                f"{name} is owned at a different runtime path. Uninstall it before changing paths."
            )
        case "install" | "adopt" | "verify", _, actual if actual == recorded_config:
            return current
        case "install" | "verify", _, actual if (
            host == "codex"
            and _codex_approval_metadata_matches(actual, recorded_config)
        ):
            return current
        case "install" | "adopt" | "verify", _, _:
            return Conflict(
                f"{name} differs from its owned definition. Run repair to restore missing values."
            )
        case "repair", runtime, actual if _same_or_missing(actual, recorded_config):
            return Registration(runtime, recorded_config)
        case "uninstall", _, actual if _same_or_missing(actual, recorded_config):
            return Registration(None, ABSENT)
        case _:
            return Conflict(
                f"{name} contains edited values. Review and reconcile it before retrying."
            )


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON contains duplicate keys.")
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON value: {value}.")


def _json_int(value: str) -> int | float:
    return -0.0 if value == "-0" else int(value)


def _json_float(value: str) -> float:
    number = float(value)
    message = "Cannot preserve JSON number without changing its value."
    try:
        # Compare decimal values before and after JSON serialization.
        if math.isfinite(number) and Decimal(value) == Decimal(repr(number)):
            return number
    except InvalidOperation as exc:
        raise ValueError(message) from exc
    raise ValueError(message)


def _read_object(content: str) -> dict:
    data = json.loads(
        content,
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
        parse_int=_json_int,
        parse_float=_json_float,
    )
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data


def _read_toml(content: str) -> dict:
    try:
        import tomllib as toml
    except ModuleNotFoundError:
        try:
            import tomli as toml
        except ModuleNotFoundError as exc:
            raise ValueError(
                "Codex MCP lifecycle needs Python 3.11+ or tomli."
            ) from exc
    return toml.loads(content)


def _server_map(data: dict, key: str) -> dict:
    servers = data.get(key, {})
    if not isinstance(servers, dict):
        raise ValueError(f"{key} must be a table or object.")
    return servers


def _changed_servers(current: dict, plan: dict[str, Registration]) -> dict:
    return {
        **{name: config for name, config in current.items() if name not in plan},
        **{
            name: change.config
            for name, change in plan.items()
            if change.config is not ABSENT
        },
    }


def _section(previous: str, line: str) -> str:
    return line.strip() if line.lstrip().startswith("[") else previous


def _strip_codex_blocks(content: str, previous: dict, names: frozenset[str]) -> str:
    """Remove only generated lines in the selected canonical server tables."""
    lines = content.splitlines(keepends=True)
    headers = {
        f"[mcp_servers.{name}{suffix}]" for name in names for suffix in ("", ".env")
    }
    generated = headers | {
        line
        for name in names
        if name in previous and isinstance(previous[name], dict)
        for line in _render_codex_mcp_server(name, previous[name]).splitlines()
        if line
    }
    scopes = islice(accumulate(lines, _section, initial=""), 1, None)
    return "".join(
        line
        for scope, line in zip(scopes, lines, strict=True)
        if scope not in headers or line.strip() not in generated
    )


def _render_config(
    host: str, content: str, data: dict, before: dict, after: dict
) -> str:
    if before == after:
        return content
    if host != "codex":
        return _json_text({**data, "mcpServers": after})
    names = frozenset(
        name
        for name in before.keys() | after.keys()
        if before.get(name, ABSENT) != after.get(name, ABSENT)
    )
    base = _strip_codex_blocks(content, before, names)
    blocks = "\n\n".join(
        _render_codex_mcp_server(name, after[name])
        for name in sorted(names & after.keys())
    )
    separator = "" if not base else "\n" if base.endswith("\n") else "\n\n"
    rendered = f"{base}{separator}{blocks}\n" if blocks else base
    try:
        parsed = _read_toml(rendered)
    except ValueError as exc:
        raise ValueError(
            "Cannot safely edit the selected TOML registration. Use generated tables."
        ) from exc
    if {"mcp_servers": {}, **parsed} != {**data, "mcp_servers": after}:
        raise ValueError(
            "Cannot safely edit the selected TOML registration. Use generated tables."
        )
    return rendered


def _json_text(data: dict) -> str:
    return json.dumps(data, indent=2, allow_nan=False) + "\n"


def _read_receipt(snapshot: Snapshot, known: dict) -> dict[str, str]:
    if snapshot.content is None:
        return {}
    data = _read_object(snapshot.text)
    servers = data.get("servers")
    if (
        set(data) != {"version", "servers"}
        or type(data.get("version")) is not int
        or data["version"] != 1
        or not isinstance(servers, dict)
        or not servers.keys() <= known.keys()
        or any(
            not isinstance(root, str) or not Path(root).is_absolute()
            for root in servers.values()
        )
    ):
        raise ValueError(f"Invalid MCP ownership receipt: {snapshot.path}.")
    return servers


def _snapshot(project: Path, relative: Path) -> Snapshot:
    path = project / relative
    if any(
        project.joinpath(*relative.parts[:index]).is_symlink()
        for index in range(1, len(relative.parts) + 1)
    ):
        raise ValueError(f"Refusing symlinked MCP path: {path}.")
    if path.exists() and not path.is_file():
        raise ValueError(f"MCP path must be a regular file: {path}.")
    return Snapshot(path, path.read_bytes() if path.is_file() else None)


def _check_snapshot(project: Path, snapshot: Snapshot) -> None:
    if _snapshot(project, snapshot.path.relative_to(project)) != snapshot:
        raise ValueError(f"MCP configuration changed while editing: {snapshot.path}.")


def _store(
    project: Path, snapshot: Snapshot, content: str, *, requires: Snapshot | None = None
) -> Snapshot:
    if snapshot.text == content:
        return snapshot
    _check_snapshot(project, snapshot)
    mode = (
        stat.S_IMODE(snapshot.path.stat().st_mode)
        if snapshot.content is not None
        else 0o600
    )
    snapshot.path.parent.mkdir(parents=True, exist_ok=True)
    encoded = content.encode("utf-8")
    with NamedTemporaryFile(dir=snapshot.path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(encoded)
            temporary.close()
            staged.chmod(mode)
            _check_snapshot(project, snapshot)
            if requires is not None:
                _check_snapshot(project, requires)
            match snapshot.content:
                case None:
                    try:
                        os.link(staged, snapshot.path)
                    except FileExistsError as exc:
                        raise ValueError(
                            f"MCP configuration changed while editing: {snapshot.path}."
                        ) from exc
                case _:
                    staged.replace(snapshot.path)
        finally:
            staged.unlink(missing_ok=True)
    return Snapshot(snapshot.path, encoded)


def _check_launcher(name: str, registration: Registration) -> None:
    config = registration.config
    if not isinstance(config, dict) or not Path(config["args"][0]).is_file():
        raise ValueError(f"{name} launcher is missing from {registration.runtime}.")
    skills = config["env"].get("ORCHESTRATOR_SKILLS_DIR")
    if skills and not Path(skills).is_dir():
        raise ValueError(f"{name} skills are missing from {registration.runtime}.")


def _plan(
    operation: str,
    project: Path,
    expected: dict,
    before: dict,
    receipt: dict[str, str],
    names: tuple[str, ...],
    runtime: Path,
    *,
    host: str | None = None,
) -> dict[str, Registration] | Conflict:
    plans = {
        name: _plan_registration(
            operation,
            name,
            Registration(receipt.get(name), before.get(name, ABSENT)),
            Registration(str(runtime), expected[name]),
            owned_mcp_servers(Path(receipt[name]), project)[name]
            if name in receipt
            else None,
            host=host,
        )
        for name in names
    }
    conflicts = [
        result.reason for result in plans.values() if isinstance(result, Conflict)
    ]
    if conflicts:
        return Conflict("\n".join(conflicts))
    return {
        name: result
        for name, result in plans.items()
        if isinstance(result, Registration)
    }


def _manage(args: argparse.Namespace, project: Path, runtime: Path) -> None:
    host = args.host[0]
    config = _snapshot(project, CONFIG_PATHS[host])
    receipt_file = _snapshot(
        project,
        default_install_dir(project).relative_to(project) / mcp_receipt_name(host),
    )
    expected = owned_mcp_servers(runtime, project)
    receipt = _read_receipt(receipt_file, expected)
    data, key = (
        (_read_toml(config.text), "mcp_servers")
        if host == "codex"
        else (
            _read_object(config.text) if config.content is not None else {},
            "mcpServers",
        )
    )
    before = _server_map(data, key)
    names = tuple(sorted(set(args.server)))
    plan = _plan(
        args.operation, project, expected, before, receipt, names, runtime, host=host
    )
    if isinstance(plan, Conflict):
        raise ValueError(plan.reason)
    updated = _changed_servers(before, plan)
    revised_receipt = {
        **{name: root for name, root in receipt.items() if name not in plan},
        **{
            name: item.runtime
            for name, item in plan.items()
            if item.runtime is not None
        },
    }
    if args.operation != "uninstall":
        for name, item in plan.items():
            _check_launcher(name, item)
    if args.operation == "adopt":
        # Prove that later removal can preserve the rest of an adopted Codex file.
        _render_config(
            host,
            config.text,
            data,
            before,
            {name: entry for name, entry in before.items() if name not in plan},
        )
    rendered = _render_config(host, config.text, data, before, updated)
    ownership = (
        _json_text({"version": 1, "servers": revised_receipt})
        if revised_receipt != receipt
        else receipt_file.text
    )
    # Publish the host configuration first. If a new receipt write fails, the
    # installed entries stay unmanaged until the user explicitly adopts them.
    stored_config = _store(project, config, rendered)
    stored_receipt = _store(project, receipt_file, ownership, requires=stored_config)
    if revised_receipt.keys() - receipt.keys():
        try:
            _check_snapshot(project, stored_config)
        except (OSError, ValueError):
            # Preserve earlier ownership. An empty receipt grants no ownership.
            previous = (
                _json_text({"version": 1, "servers": receipt})
                if receipt_file.content is None
                else receipt_file.text
            )
            _store(project, stored_receipt, previous)
            raise
    print(f"{args.operation}: {host}: {', '.join(names)} ({config.path})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument(
        "--dest", type=Path, required=True, help="Existing project directory."
    )
    parser.add_argument("--host", choices=MCP_HOSTS, action="append", required=True)
    parser.add_argument(
        "--server",
        choices=tuple(owned_mcp_servers(Path(), Path())),
        action="append",
        required=True,
        help="Repeat to select both servers.",
    )
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        help="Existing CWP release or source directory for install or adopt.",
    )
    args = parser.parse_args()
    if len(args.host) != 1:
        parser.error("Select exactly one host.")
    if args.runtime_dir is not None and args.operation not in (
        "install",
        "adopt",
        "upgrade",
    ):
        parser.error("--runtime-dir applies only to install, adopt and upgrade.")
    try:
        project = args.dest.expanduser().resolve()
        runtime = (
            (args.runtime_dir or Path(__file__).resolve().parents[2])
            .expanduser()
            .resolve()
        )
        from fcntl import LOCK_EX, LOCK_SH, flock

        fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(fd, LOCK_SH if args.operation == "verify" else LOCK_EX)
            _manage(args, project, runtime)
        finally:
            os.close(fd)
    except (ImportError, OSError, ValueError) as exc:
        print(f"MCP lifecycle: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
