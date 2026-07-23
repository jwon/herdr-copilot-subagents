#!/usr/bin/env python3
"""Open the Copilot subagent dashboard or focus its existing tab."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


HERDR_BIN = os.environ.get("HERDR_BIN_PATH") or "herdr"
LABEL = "copilot subagents"
HERE = Path(__file__).resolve().parent
DASHBOARD = HERE / "dashboard.py"


def herdr(*args: str) -> str:
    result = subprocess.run(
        [HERDR_BIN, *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError("herdr %s failed: %s" % (" ".join(args), detail or result.returncode))
    return result.stdout


def result_items(payload: str, key: str) -> List[Dict[str, Any]]:
    try:
        decoded = json.loads(payload)
        items = decoded["result"][key]
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Herdr returned invalid %s data" % key) from exc
    return [item for item in items if isinstance(item, dict)]


def find_dashboard_tab() -> Optional[str]:
    for tab in result_items(herdr("tab", "list"), "tabs"):
        if tab.get("label") == LABEL and isinstance(tab.get("tab_id"), str):
            return tab["tab_id"]
    return None


def pane_for_tab(tab_id: str) -> Optional[str]:
    for pane in result_items(herdr("pane", "list"), "panes"):
        if pane.get("tab_id") == tab_id and isinstance(pane.get("pane_id"), str):
            return pane["pane_id"]
    return None


def dashboard_alive(pane_id: str) -> bool:
    try:
        decoded = json.loads(herdr("pane", "process-info", "--pane", pane_id))
        processes = decoded["result"]["process_info"]["foreground_processes"]
    except (KeyError, TypeError, json.JSONDecodeError):
        return False
    for process in processes:
        if not isinstance(process, dict):
            continue
        command = str(process.get("cmdline") or "")
        if str(DASHBOARD) in command:
            return True
    return False


def launch(pane_id: str) -> None:
    herdr("pane", "run", pane_id, sys.executable, str(DASHBOARD))


def main() -> None:
    tab_id = find_dashboard_tab()
    if tab_id:
        herdr("tab", "focus", tab_id)
        pane_id = pane_for_tab(tab_id)
        if pane_id and not dashboard_alive(pane_id):
            launch(pane_id)
        return

    created = json.loads(
        herdr("tab", "create", "--label", LABEL, "--cwd", str(HERE), "--focus")
    )
    try:
        pane_id = created["result"]["root_pane"]["pane_id"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("Herdr did not return the new tab's root pane") from exc
    launch(pane_id)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc))
