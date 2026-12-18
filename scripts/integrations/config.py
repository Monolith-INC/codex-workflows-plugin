from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from .branch_convention import valid_branch_template, valid_title_template
from .contracts import IntegrationError

CONFIG_RELATIVE_PATH = ".codex-workflows/integrations.json"


def valid_association_repository(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,159}", value))
        and "//" not in value
        and ".." not in value
    )


@dataclass(frozen=True)
class IntegrationConfig:
    schema_version: int
    tracker: dict[str, Any]
    scm: dict[str, Any]
    branch_template: str
    project_root: Path

    @property
    def tracking_mode(self) -> str:
        return str(self.tracker.get("trackingMode") or "enforced")

    @property
    def tracking_enabled(self) -> bool:
        return self.tracking_mode == "enforced"

    @property
    def configured(self) -> bool:
        return bool(self.tracker.get("adapter")) and bool(self.scm.get("adapter"))


def config_path(project_root: Path) -> Path:
    return project_root / CONFIG_RELATIVE_PATH


def load_config(project_root: Path | None = None) -> IntegrationConfig:
    root = (project_root or _discover_project_root()).resolve()
    explicit = os.environ.get("CODEX_WORKFLOWS_CONFIG", "").strip()
    path = Path(explicit).expanduser() if explicit else config_path(root)
    if not path.is_file() and not path.with_name(path.name + ".last-good").is_file():
        raise IntegrationError(
            "not_configured",
            f"Integration setup is missing at {path}. Run bootstrap with a tracker and SCM selection.",
        )
    raw = _recoverable_config(path)
    tracker = raw["tracker"]
    scm = raw["scm"]
    branch_template = raw["branchTemplate"]
    if branch_template == "" or "branchPattern" not in tracker:
        tracker = {**tracker, "branchPattern": branch_template}
    tracker = {**tracker, "projectRoot": str(root)}
    tracking = raw.get("tracking")
    if isinstance(tracking, dict) and tracking.get("mode") in {"enforced", "skipped"}:
        tracker = {**tracker, "trackingMode": str(tracking["mode"])}
    return IntegrationConfig(1, tracker, scm, branch_template, root)


def _validated_config(text: str) -> dict[str, Any]:
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise ValueError("configuration must declare schemaVersion 1")
    if not isinstance(raw.get("tracker"), dict) or not raw["tracker"].get("adapter"):
        raise ValueError("tracker.adapter is required")
    if not isinstance(raw.get("scm"), dict) or not raw["scm"].get("adapter"):
        raise ValueError("scm.adapter is required")
    template = raw.get("branchTemplate")
    if not valid_branch_template(template):
        raise ValueError("branchTemplate must be empty or contain {key}")
    options = raw["tracker"].get("ticketFlow")
    if options is not None:
        if not isinstance(options, dict) or not isinstance(
            options.get("enabled", False), bool
        ):
            raise ValueError("tracker.ticketFlow must contain a boolean enabled value")
        title = options.get("prTitleTemplate")
        if title not in (None, "") and (
            not isinstance(title, str) or not valid_title_template(title)
        ):
            raise ValueError(
                "PR title template must be empty or contain {key} and {title} once."
            )
        if not isinstance(options.get("shareAssociations", False), bool):
            raise ValueError("ticket-flow shareAssociations must be a boolean")
        invalid_mode = next(
            (
                name
                for name in ("scopeMode", "oneTicketMode", "branchMode", "prTitleMode")
                if options.get(name, "block") not in ("block", "warn")
            ),
            None,
        )
        if invalid_mode is not None:
            raise ValueError(f"ticket-flow {invalid_mode} must be block or warn")
        small = options.get("smallEdit", {"mode": "block"})
        if not isinstance(small, dict) or small.get("mode") not in ("block", "allow"):
            raise ValueError("ticket-flow smallEdit must select block or allow")
        if small["mode"] == "allow" and (
            not isinstance(small.get("maxBytes"), int)
            or isinstance(small.get("maxBytes"), bool)
            or not 1 <= small["maxBytes"] <= 8192
            or not isinstance(small.get("paths"), list)
            or not small["paths"]
            or any(
                not isinstance(path, str)
                or not path
                or os.path.isabs(path)
                or ".." in Path(path).parts
                or Path(path) == Path(".")
                for path in small["paths"]
            )
        ):
            raise ValueError(
                "Allowed small edits require relative paths and a byte limit from 1 to 8192"
            )
        verifier = options.get("receiptVerifier")
        if verifier is not None and (
            not isinstance(verifier, dict)
            or not isinstance(verifier.get("command"), str)
            or not os.path.isabs(verifier["command"])
            or not isinstance(verifier.get("args"), list)
            or any(
                not isinstance(arg, str)
                or not arg
                or arg in {"--id", "--project"}
                or arg.startswith(("--id=", "--project="))
                for arg in verifier["args"]
            )
            or any(
                not isinstance(verifier.get(key), str) or not verifier[key].strip()
                for key in (
                    "associationTracker",
                    "associationScope",
                    "provider",
                    "scope",
                )
            )
        ):
            raise ValueError(
                "ticket-flow receiptVerifier requires an absolute command, safe arguments and explicit scoped binding"
            )
        completion = options.get("completionCommand")
        if completion is not None and (
            verifier is None
            or not isinstance(completion, dict)
            or not isinstance(completion.get("command"), str)
            or not os.path.isabs(completion["command"])
            or not isinstance(completion.get("args"), list)
            or any(
                not isinstance(arg, str)
                or not arg
                or arg in {"--input", "--approve-digest", "--project"}
                or arg.startswith(("--input=", "--approve-digest=", "--project="))
                for arg in completion["args"]
            )
        ):
            raise ValueError(
                "ticket-flow completionCommand requires an absolute command, safe arguments and a receiptVerifier"
            )
        repository = options.get("associationRepository")
        if repository is not None and not valid_association_repository(repository):
            raise ValueError(
                "ticket-flow associationRepository must be an explicit repository identifier"
            )
        if options.get("shareAssociations") and repository is None:
            raise ValueError(
                "shared associations require an explicit repository identifier"
            )
        base = options.get("baseBranch", "main")
        if (
            not isinstance(base, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", base)
            or ".." in base
            or "//" in base
            or base.endswith(("/", ".", ".lock"))
        ):
            raise ValueError("ticket-flow baseBranch must be a valid branch name")
        paths = options.get("planPaths", [])
        if not isinstance(paths, list) or any(
            not isinstance(path, str)
            or not path
            or os.path.isabs(path)
            or ".." in Path(path).parts
            or os.pathsep in path
            for path in paths
        ):
            raise ValueError("ticket-flow plan paths must be relative directories")
    return raw


def _atomic_config_write(path: Path, content: str) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to replace a symlink: {path}")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _recoverable_config(path: Path) -> dict[str, Any]:
    backup = path.with_name(path.name + ".last-good")
    content = None
    try:
        content = path.read_text(encoding="utf-8")
        raw = _validated_config(content)
    except (OSError, ValueError, TypeError) as error:
        return _restore_config(path, backup, error, content)
    try:
        if not backup.is_file() or backup.read_text(encoding="utf-8") != content:
            _atomic_config_write(backup, content)
    except OSError as error:
        sys.stderr.write(
            f"Could not save a recovery copy of {path}: {error}. Make its directory writable to enable automatic recovery.\n"
        )
    return raw


def _restore_config(
    path: Path, backup: Path, cause: Exception, original: str | None
) -> dict[str, Any]:
    try:
        if backup.is_symlink():
            raise OSError("the recovery copy is a symlink")
        content = backup.read_text(encoding="utf-8")
        raw = _validated_config(content)
        if path.is_symlink():
            raise OSError("the configuration is a symlink")
        if path.exists():
            if original is None or path.read_text(encoding="utf-8") != original:
                raise OSError("the configuration changed during recovery")
            invalid = path.with_name(f"{path.name}.invalid-{time.time_ns()}")
            fd = os.open(invalid, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(original)
            if path.read_text(encoding="utf-8") != original:
                raise OSError("the configuration changed during recovery")
        elif original is not None:
            raise OSError("the configuration disappeared during recovery")
        _atomic_config_write(path, content)
        return raw
    except (OSError, ValueError, TypeError) as error:
        raise IntegrationError(
            "invalid_config",
            f"Could not recover {path}: {cause}. Restore a valid configuration or rerun bootstrap; recovery copy: {backup} ({error}).",
        ) from error


def policy_markdown(payload: dict[str, Any]) -> str:
    tracker = payload["tracker"]
    policy = tracker.get("ticketFlow", {})
    title_template = policy.get("prTitleTemplate")
    choices = {
        "branchTemplate": payload["branchTemplate"] or "disabled",
        "branchMode": policy.get("branchMode", "block"),
        "prTitleTemplate": (
            "starts with ticket key"
            if title_template is None
            else title_template or "disabled"
        ),
        "prTitleMode": policy.get("prTitleMode", "block"),
        "ticketFlowEnabled": policy.get("enabled", False),
        "scopeMode": policy.get("scopeMode", "block"),
        "oneTicketMode": policy.get("oneTicketMode", "block"),
        "smallEdit": policy.get("smallEdit", {"mode": "block"}),
        "shareAssociations": policy.get("shareAssociations", False),
        "receiptVerifierConfigured": "receiptVerifier" in policy,
        "completionCommandConfigured": "completionCommand" in policy,
        "baseBranch": policy.get("baseBranch", "main"),
    }
    rendered = "\n".join(
        f"    {line}"
        for line in json.dumps(choices, indent=2, sort_keys=True).splitlines()
    )
    body = (
        "# Selected workflow safeguards\n\nGenerated from integrations.json. Change selections through setup.\n\n"
        + rendered
        + "\n"
    )
    return (
        f"<!-- codex-workflows-policy:{sha256(body.encode()).hexdigest()} -->\n{body}"
    )


def check_policy_file(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to replace symlinked safeguard record {path}.")
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    marker, separator, body = text.partition("\n")
    expected = f"<!-- codex-workflows-policy:{sha256(body.encode()).hexdigest()} -->"
    if not separator or marker != expected:
        raise ValueError(
            f"Preserve the modified safeguard record {path} and reconcile it before setup."
        )


def write_config(project_root: Path, payload: dict[str, Any]) -> Path:
    if payload.get("schemaVersion") != 1:
        raise ValueError("configuration schemaVersion must be 1")
    path = config_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    _validated_config(content)
    policy_path = path.with_name("selected-safeguards.generated.md")
    check_policy_file(policy_path)
    _atomic_config_write(path, content)
    _atomic_config_write(path.with_name(path.name + ".last-good"), content)
    _atomic_config_write(policy_path, policy_markdown(payload))
    return path


def set_tracking_mode(project_root: Path, mode: str) -> IntegrationConfig:
    if mode not in {"enforced", "skipped"}:
        raise ValueError("tracking mode must be 'enforced' or 'skipped'")
    path = config_path(project_root)
    load_config(project_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError(
            "invalid_config", f"Could not read integration configuration: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise IntegrationError(
            "invalid_config", "Integration configuration must be a JSON object."
        )
    payload["tracking"] = {"mode": mode}
    write_config(project_root, payload)
    return load_config(project_root)


def _discover_project_root() -> Path:
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return current
