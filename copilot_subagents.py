"""Read Copilot subagent lifecycle metadata for a Herdr dashboard."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TERMINAL_STATUSES = {"completed", "failed"}
METADATA_SOURCE = "plugin:jwon.copilot-subagents"
LEGACY_SIDEBAR_TOKEN = "subagents"
SIDEBAR_CHILD_LIMIT = 5
SIDEBAR_CHILD_TOKENS = tuple(
    "subagent_%d" % index for index in range(1, SIDEBAR_CHILD_LIMIT + 1)
)


class DataSourceError(RuntimeError):
    """Raised when Herdr's agent inventory cannot be read."""


@dataclass(frozen=True)
class ParentSession:
    session_id: str
    pane_id: str
    workspace_id: str
    label: str
    cwd: str
    focused: bool


@dataclass
class SubagentRun:
    session_id: str
    agent_id: str
    agent_name: str
    display_name: str
    model: str
    status: str
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    total_tool_calls: Optional[int] = None
    total_tokens: Optional[int] = None
    observed_tool_calls: int = 0
    last_tool: str = ""
    error: str = ""

    def elapsed_ms(self, now: datetime) -> Optional[int]:
        if self.duration_ms is not None:
            return self.duration_ms
        if self.started_at is None:
            return None
        end = self.ended_at or now
        return max(0, int((end - self.started_at).total_seconds() * 1000))

    def tool_calls(self) -> int:
        if self.total_tool_calls is not None:
            return self.total_tool_calls
        return self.observed_tool_calls

    def sort_time(self) -> datetime:
        return self.ended_at or self.started_at or datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class DashboardRow:
    parent: ParentSession
    run: SubagentRun


def parse_timestamp(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_parent_sessions(payload: str) -> List[ParentSession]:
    try:
        decoded = json.loads(payload)
        agents = decoded["result"]["agents"]
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise DataSourceError("Herdr returned an invalid agent inventory") from exc

    parents = []
    for agent in agents:
        if not isinstance(agent, dict) or str(agent.get("agent", "")).lower() != "copilot":
            continue
        session = agent.get("agent_session")
        session_id = session.get("value") if isinstance(session, dict) else None
        pane_id = agent.get("pane_id")
        if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
            continue
        if not isinstance(pane_id, str) or not pane_id:
            continue

        cwd = agent.get("cwd") if isinstance(agent.get("cwd"), str) else ""
        title = agent.get("terminal_title_stripped") or agent.get("terminal_title")
        if not isinstance(title, str) or not title.strip():
            title = Path(cwd).name if cwd else session_id[:8]
        parents.append(
            ParentSession(
                session_id=session_id,
                pane_id=pane_id,
                workspace_id=str(agent.get("workspace_id") or ""),
                label=title.strip(),
                cwd=cwd,
                focused=bool(agent.get("focused")),
            )
        )
    return parents


def load_parent_sessions(herdr_bin: str) -> List[ParentSession]:
    try:
        result = subprocess.run(
            [herdr_bin, "agent", "list"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DataSourceError("Could not execute herdr agent list") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise DataSourceError("herdr agent list failed: %s" % (detail or result.returncode))
    return parse_parent_sessions(result.stdout)


def copilot_home() -> Path:
    configured = os.environ.get("COPILOT_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".copilot"


def event_log_path(root: Path, session_id: str) -> Path:
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("Invalid Copilot session ID")
    return root / "session-state" / session_id / "events.jsonl"


class EventLogReader:
    """Incrementally reduce one Copilot events.jsonl into subagent runs."""

    def __init__(self, session_id: str, path: Path):
        self.session_id = session_id
        self.path = path
        self.runs: Dict[str, SubagentRun] = {}
        self._offset = 0
        self._identity: Optional[Tuple[int, int]] = None

    def refresh(self) -> None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return

        identity = (stat.st_dev, stat.st_ino)
        if self._identity != identity or stat.st_size < self._offset:
            self.runs.clear()
            self._offset = 0
            self._identity = identity
        if stat.st_size == self._offset:
            return

        with self.path.open("rb") as stream:
            stream.seek(self._offset)
            while True:
                line_start = stream.tell()
                line = stream.readline()
                if not line:
                    self._offset = stream.tell()
                    break
                if not line.endswith(b"\n"):
                    self._offset = line_start
                    break
                self._offset = stream.tell()
                if b'"subagent.' not in line and b'"agentId"' not in line:
                    continue
                self._apply_line(line)

    def prune_finished(self, limit: int) -> None:
        finished = sorted(
            (run for run in self.runs.values() if run.status in TERMINAL_STATUSES),
            key=lambda run: run.sort_time(),
            reverse=True,
        )
        keep = {run.agent_id for run in finished[: max(0, limit)]}
        self.runs = {
            agent_id: run
            for agent_id, run in self.runs.items()
            if run.status == "working" or agent_id in keep
        }

    def _apply_line(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(event, dict):
            return

        event_type = event.get("type")
        agent_id = event.get("agentId")
        data = event.get("data")
        if not isinstance(agent_id, str) or not agent_id or not isinstance(data, dict):
            return

        if event_type == "subagent.started":
            self.runs[agent_id] = SubagentRun(
                session_id=self.session_id,
                agent_id=agent_id,
                agent_name=str(data.get("agentName") or "subagent"),
                display_name=str(data.get("agentDisplayName") or data.get("agentName") or "Subagent"),
                model=str(data.get("model") or ""),
                status="working",
                started_at=parse_timestamp(event.get("timestamp")),
            )
            return

        run = self.runs.get(agent_id)
        if event_type in {"subagent.completed", "subagent.failed"}:
            ended_at = parse_timestamp(event.get("timestamp"))
            if run is None:
                run = SubagentRun(
                    session_id=self.session_id,
                    agent_id=agent_id,
                    agent_name=str(data.get("agentName") or "subagent"),
                    display_name=str(data.get("agentDisplayName") or data.get("agentName") or "Subagent"),
                    model=str(data.get("model") or ""),
                    status="working",
                )
                self.runs[agent_id] = run
            run.status = "completed" if event_type == "subagent.completed" else "failed"
            run.ended_at = ended_at
            run.model = str(data.get("model") or run.model)
            run.duration_ms = _optional_nonnegative_int(data.get("durationMs"))
            run.total_tool_calls = _optional_nonnegative_int(data.get("totalToolCalls"))
            run.total_tokens = _optional_nonnegative_int(data.get("totalTokens"))
            run.error = str(data.get("error") or "")
            if run.started_at is None and ended_at is not None and run.duration_ms is not None:
                run.started_at = datetime.fromtimestamp(
                    ended_at.timestamp() - (run.duration_ms / 1000),
                    tz=timezone.utc,
                )
            return

        if event_type == "tool.execution_start" and run is not None and run.status == "working":
            run.last_tool = str(data.get("toolName") or "")
            run.observed_tool_calls += 1
        elif event_type == "tool.execution_complete" and run is not None and run.status == "working":
            run.last_tool = ""


def _optional_nonnegative_int(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def build_rows(
    parents: Iterable[ParentSession],
    readers: Dict[str, EventLogReader],
    recent_limit: int = 100,
) -> List[DashboardRow]:
    active = []
    finished = []
    for parent in parents:
        reader = readers.get(parent.session_id)
        if reader is None:
            continue
        for run in reader.runs.values():
            row = DashboardRow(parent=parent, run=run)
            if run.status == "working":
                active.append(row)
            elif run.status in TERMINAL_STATUSES:
                finished.append(row)

    active.sort(key=lambda row: row.run.sort_time(), reverse=True)
    finished.sort(key=lambda row: row.run.sort_time(), reverse=True)
    return active + finished[: max(0, recent_limit)]


def format_sidebar_children(
    runs: Iterable[SubagentRun],
) -> List[str]:
    active = sorted(
        (run for run in runs if run.status == "working"),
        key=lambda run: run.sort_time(),
        reverse=True,
    )
    selected = active[:SIDEBAR_CHILD_LIMIT]
    children = []
    for index, run in enumerate(selected):
        connector = "└─" if index == len(selected) - 1 else "├─"
        status = run.status
        if run.last_tool:
            status += ": " + _single_line(run.last_tool)
        children.append(
            "%s %s · %s" % (connector, _single_line(run.display_name), status)
        )
    return [child[:80] for child in children]


def report_sidebar_metadata(
    herdr_bin: str,
    pane_id: str,
    children: Sequence[str],
    ttl_ms: int = 5000,
) -> None:
    args = [
        herdr_bin,
        "pane",
        "report-metadata",
        pane_id,
        "--source",
        METADATA_SOURCE,
        "--agent",
        "copilot",
    ]
    for index, token in enumerate(SIDEBAR_CHILD_TOKENS):
        if index < len(children):
            args.extend(["--token", token + "=" + children[index]])
        else:
            args.extend(["--clear-token", token])
    args.extend(["--clear-token", LEGACY_SIDEBAR_TOKEN])
    if children:
        args.extend(["--ttl-ms", str(ttl_ms)])

    try:
        result = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DataSourceError("Could not update Herdr sidebar metadata") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise DataSourceError(
            "Herdr sidebar metadata update failed: %s" % (detail or result.returncode)
        )


def _single_line(value: str) -> str:
    return " ".join(value.split())


def format_duration(milliseconds: Optional[int]) -> str:
    if milliseconds is None:
        return "-"
    seconds = max(0, milliseconds // 1000)
    if seconds < 60:
        return "%ds" % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return "%dm%02ds" % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return "%dh%02dm" % (hours, minutes)


def format_count(value: Optional[int]) -> str:
    if value is None:
        return "-"
    if value < 1_000:
        return str(value)
    if value < 1_000_000:
        return "%.1fk" % (value / 1_000)
    return "%.1fm" % (value / 1_000_000)
