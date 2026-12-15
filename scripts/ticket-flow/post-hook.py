#!/usr/bin/env python3
"""Report ticket closeout steps after a successful merge command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from integrations.config import load_config  # noqa: E402
from integrations.contracts import IntegrationError  # noqa: E402


def main() -> int:
    try:
        event = json.load(sys.stdin)
        project = Path(
            os.environ.get("CODEX_PROJECT_ROOT") or event.get("cwd") or os.getcwd()
        )
        config = load_config(project)
        options = config.tracker.get("ticketFlow")
        if not isinstance(options, dict) or options.get("enabled") is not True:
            return 0
        payload = {**event, "cwd": str(project)}
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("codex-workflow.py")),
                "post",
            ],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "CODEX_PROJECT_ROOT": str(project)},
            timeout=10,
        )
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        return result.returncode
    except IntegrationError as error:
        if error.code == "not_configured":
            return 0
        sys.stderr.write(f"Ticket-flow closeout reminder unavailable: {error}\n")
        return 2
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ) as error:
        sys.stderr.write(f"Ticket-flow closeout reminder unavailable: {error}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
