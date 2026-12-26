"""VOS-09 / FAM-11：CLI 任务生命周期命令契约。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.integrated_app.cli", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_help_json_lists_task_lifecycle_commands():
    proc = _run("help", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    commands = {item["name"]: item for item in payload["commands"]}
    for name in ("jobs", "download", "downloads", "settings", "history"):
        assert name in commands
    actions = {item["name"] for item in commands["jobs"]["commands"]}
    assert {"list", "show", "cancel"} <= actions
    history_actions = {item["name"] for item in commands["history"]["commands"]}
    assert "delete" in history_actions


def test_task_commands_require_server_and_exit_not_ready():
    proc = _run("jobs", "list", "--json")
    assert proc.returncode == 3
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert payload["error_code"] == "NOT_READY"
