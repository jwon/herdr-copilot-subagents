#!/usr/bin/env python3
"""Interactive Herdr dashboard for GitHub Copilot CLI subagents."""

from __future__ import annotations

import curses
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from copilot_subagents import (
    DashboardRow,
    DataSourceError,
    EventLogReader,
    build_rows,
    copilot_home,
    event_log_path,
    format_count,
    format_duration,
    format_sidebar_children,
    load_parent_sessions,
    report_sidebar_metadata,
)


POLL_SECONDS = 1.0
RECENT_LIMIT = 100
SIDEBAR_TTL_MS = 5000
SIDEBAR_REFRESH_SECONDS = 2.0


def truncate(value: str, width: int) -> str:
    if width <= 0:
        return ""
    clean = " ".join(value.split())
    if len(clean) <= width:
        return clean
    return clean[: max(0, width - 1)] + ">"


def safe_addstr(window: "curses._CursesWindow", y: int, x: int, text: str, style: int = 0) -> None:
    try:
        window.addstr(y, x, text, style)
    except curses.error:
        pass


class Dashboard:
    def __init__(self, screen: "curses._CursesWindow"):
        self.screen = screen
        self.herdr_bin = os.environ.get("HERDR_BIN_PATH") or "herdr"
        self.copilot_root = copilot_home()
        self.readers: Dict[str, EventLogReader] = {}
        self.rows: List[DashboardRow] = []
        self.selected = 0
        self.selected_key: Optional[Tuple[str, str]] = None
        self.active_only = False
        self.error = ""
        self.metadata_error = ""
        self.reported_metadata: Dict[str, Tuple[Tuple[str, ...], float]] = {}
        self.last_refresh = 0.0

    def run(self) -> None:
        curses.curs_set(0)
        self.screen.keypad(True)
        self.screen.timeout(200)
        self._init_colors()

        try:
            while True:
                now = time.monotonic()
                if now - self.last_refresh >= POLL_SECONDS:
                    self.refresh()
                    self.last_refresh = now
                self.draw()
                key = self.screen.getch()
                if key in (ord("q"), 3):
                    return
                if key in (ord("j"), curses.KEY_DOWN):
                    self._move(1)
                elif key in (ord("k"), curses.KEY_UP):
                    self._move(-1)
                elif key in (ord("g"), 10, 13, curses.KEY_ENTER):
                    self.focus_parent()
                elif key == ord("a"):
                    self.active_only = not self.active_only
                    self._restore_selection()
                elif key == ord("r"):
                    self.refresh()
        finally:
            self._clear_sidebar_metadata()

    def _init_colors(self) -> None:
        if not curses.has_colors():
            return
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_CYAN, -1)
        curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_CYAN)

    def refresh(self) -> None:
        try:
            parents = load_parent_sessions(self.herdr_bin)
            live_ids = {parent.session_id for parent in parents}
            self.readers = {
                session_id: reader
                for session_id, reader in self.readers.items()
                if session_id in live_ids
            }
            for parent in parents:
                reader = self.readers.get(parent.session_id)
                if reader is None:
                    reader = EventLogReader(
                        parent.session_id,
                        event_log_path(self.copilot_root, parent.session_id),
                    )
                    self.readers[parent.session_id] = reader
                reader.refresh()
                reader.prune_finished(RECENT_LIMIT)
            self.rows = build_rows(parents, self.readers, recent_limit=RECENT_LIMIT)
            self._sync_sidebar_metadata(parents)
            self.error = ""
        except (DataSourceError, OSError, ValueError) as exc:
            self.error = str(exc)
        self._restore_selection()

    def _sync_sidebar_metadata(self, parents) -> None:
        monotonic_now = time.monotonic()
        desired = {}
        errors = []
        for parent in parents:
            reader = self.readers.get(parent.session_id)
            runs = reader.runs.values() if reader is not None else ()
            desired[parent.pane_id] = tuple(format_sidebar_children(runs))

        for pane_id, children in desired.items():
            previous = self.reported_metadata.get(pane_id)
            if not children:
                if previous is not None:
                    try:
                        report_sidebar_metadata(self.herdr_bin, pane_id, ())
                    except DataSourceError as exc:
                        errors.append(str(exc))
                    else:
                        self.reported_metadata.pop(pane_id, None)
                continue
            needs_refresh = (
                previous is None
                or previous[0] != children
                or monotonic_now - previous[1] >= SIDEBAR_REFRESH_SECONDS
            )
            if not needs_refresh:
                continue
            try:
                report_sidebar_metadata(
                    self.herdr_bin,
                    pane_id,
                    children,
                    ttl_ms=SIDEBAR_TTL_MS,
                )
            except DataSourceError as exc:
                errors.append(str(exc))
            else:
                self.reported_metadata[pane_id] = (children, monotonic_now)

        for pane_id in set(self.reported_metadata) - set(desired):
            try:
                report_sidebar_metadata(self.herdr_bin, pane_id, ())
            except DataSourceError:
                pass
            self.reported_metadata.pop(pane_id, None)
        self.metadata_error = errors[0] if errors else ""

    def _clear_sidebar_metadata(self) -> None:
        for pane_id in list(self.reported_metadata):
            try:
                report_sidebar_metadata(self.herdr_bin, pane_id, ())
            except DataSourceError:
                pass
        self.reported_metadata.clear()

    def visible_rows(self) -> List[DashboardRow]:
        if self.active_only:
            return [row for row in self.rows if row.run.status == "working"]
        return self.rows

    def _restore_selection(self) -> None:
        visible = self.visible_rows()
        if not visible:
            self.selected = 0
            self.selected_key = None
            return
        if self.selected_key is not None:
            for index, row in enumerate(visible):
                if (row.run.session_id, row.run.agent_id) == self.selected_key:
                    self.selected = index
                    return
        self.selected = min(self.selected, len(visible) - 1)
        row = visible[self.selected]
        self.selected_key = (row.run.session_id, row.run.agent_id)

    def _move(self, delta: int) -> None:
        visible = self.visible_rows()
        if not visible:
            return
        self.selected = (self.selected + delta) % len(visible)
        row = visible[self.selected]
        self.selected_key = (row.run.session_id, row.run.agent_id)

    def focus_parent(self) -> None:
        visible = self.visible_rows()
        if not visible:
            return
        row = visible[self.selected]
        try:
            result = subprocess.run(
                [self.herdr_bin, "agent", "focus", row.parent.pane_id],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.error = "Could not focus parent pane: %s" % exc
            return
        if result.returncode != 0:
            self.error = "Could not focus parent pane"

    def draw(self) -> None:
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        visible = self.visible_rows()
        working = sum(1 for row in self.rows if row.run.status == "working")
        failed = sum(1 for row in self.rows if row.run.status == "failed")
        title = "Copilot subagents | %d working | %d failed | %d shown" % (
            working,
            failed,
            len(visible),
        )
        if self.metadata_error:
            title += " | sidebar sync failed: " + self.metadata_error
        safe_addstr(self.screen, 0, 0, truncate(title, width), curses.A_BOLD)

        if self.error:
            safe_addstr(self.screen, 2, 0, truncate("Error: " + self.error, width), self._color(2))
        elif not visible:
            message = "No active subagents." if self.active_only else "No subagents found for live Copilot panes."
            safe_addstr(self.screen, 2, 0, truncate(message, width))
        else:
            self._draw_table(visible, height, width)

        footer = "j/k move  enter/g focus parent  a active-only:%s  r refresh  q close" % (
            "on" if self.active_only else "off"
        )
        safe_addstr(self.screen, max(0, height - 1), 0, truncate(footer, width), curses.A_DIM)
        self.screen.refresh()

    def _draw_table(self, rows: List[DashboardRow], height: int, width: int) -> None:
        fixed = 9 + 18 + 18 + 9 + 7 + 8 + 7
        parent_width = max(12, width - fixed)
        header = self._format_row(
            "STATUS",
            "AGENT",
            "MODEL",
            "ELAPSED",
            "TOOLS",
            "TOKENS",
            "PARENT",
            parent_width,
        )
        safe_addstr(self.screen, 2, 0, truncate(header, width), curses.A_BOLD | curses.A_UNDERLINE)

        max_rows = max(0, height - 6)
        start = 0
        if self.selected >= max_rows and max_rows > 0:
            start = self.selected - max_rows + 1
        now = datetime.now(timezone.utc)
        for screen_index, row in enumerate(rows[start : start + max_rows], start=3):
            absolute_index = start + screen_index - 3
            run = row.run
            line = self._format_row(
                run.status,
                run.display_name,
                run.model,
                format_duration(run.elapsed_ms(now)),
                str(run.tool_calls()),
                format_count(run.total_tokens),
                row.parent.label,
                parent_width,
            )
            style = self._row_style(run.status, absolute_index == self.selected)
            safe_addstr(self.screen, screen_index, 0, truncate(line, width), style)

        if rows and height >= 3:
            selected = rows[self.selected]
            detail_parts = ["id=" + selected.run.agent_id]
            if selected.run.last_tool:
                detail_parts.append("tool=" + selected.run.last_tool)
            if selected.run.error:
                detail_parts.append("error=" + selected.run.error)
            detail = " | ".join(detail_parts)
            safe_addstr(self.screen, max(0, height - 3), 0, truncate(detail, width), curses.A_DIM)

    @staticmethod
    def _format_row(
        status: str,
        agent: str,
        model: str,
        elapsed: str,
        tools: str,
        tokens: str,
        parent: str,
        parent_width: int,
    ) -> str:
        return "%-9s %-18s %-18s %-9s %7s %8s %-*s" % (
            truncate(status, 9),
            truncate(agent, 18),
            truncate(model, 18),
            truncate(elapsed, 9),
            truncate(tools, 7),
            truncate(tokens, 8),
            parent_width,
            truncate(parent, parent_width),
        )

    def _row_style(self, status: str, selected: bool) -> int:
        if selected:
            return self._color(4) | curses.A_BOLD
        if status == "working":
            return self._color(1)
        if status == "failed":
            return self._color(2)
        return self._color(3)

    @staticmethod
    def _color(pair: int) -> int:
        return curses.color_pair(pair) if curses.has_colors() else 0


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    curses.wrapper(lambda screen: Dashboard(screen).run())


if __name__ == "__main__":
    main()
