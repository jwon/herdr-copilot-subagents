import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from copilot_subagents import (
    DataSourceError,
    EventLogReader,
    build_rows,
    event_log_path,
    format_count,
    format_duration,
    format_sidebar_children,
    parse_timestamp,
    parse_parent_sessions,
    report_sidebar_metadata,
)


def event(event_type, agent_id, timestamp, data):
    return {
        "type": event_type,
        "agentId": agent_id,
        "timestamp": timestamp,
        "data": data,
    }


class ParentSessionTests(unittest.TestCase):
    def test_parse_parent_sessions_filters_non_copilot_and_missing_session_ids(self):
        payload = json.dumps(
            {
                "result": {
                    "agents": [
                        {
                            "agent": "copilot",
                            "agent_session": {"value": "session-1"},
                            "pane_id": "w1:p1",
                            "workspace_id": "w1",
                            "cwd": "/tmp/project",
                            "terminal_title_stripped": "Fix auth",
                            "focused": True,
                        },
                        {
                            "agent": "claude",
                            "agent_session": {"value": "session-2"},
                            "pane_id": "w1:p2",
                        },
                        {"agent": "copilot", "pane_id": "w1:p3"},
                    ]
                }
            }
        )

        parents = parse_parent_sessions(payload)

        self.assertEqual(1, len(parents))
        self.assertEqual("session-1", parents[0].session_id)
        self.assertEqual("Fix auth", parents[0].label)
        self.assertTrue(parents[0].focused)

    def test_parse_parent_sessions_rejects_invalid_json(self):
        with self.assertRaises(DataSourceError):
            parse_parent_sessions("not-json")

    def test_event_log_path_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            event_log_path(Path("/tmp/copilot"), "../session")


class EventLogReaderTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "events.jsonl"

    def tearDown(self):
        self.tempdir.cleanup()

    def append(self, *events):
        with self.path.open("a", encoding="utf-8") as stream:
            for item in events:
                stream.write(json.dumps(item) + "\n")

    def test_tracks_started_tool_activity_and_completion_incrementally(self):
        self.append(
            event(
                "subagent.started",
                "agent-1",
                "2026-07-23T00:00:00Z",
                {
                    "agentName": "explore",
                    "agentDisplayName": "Explore Agent",
                    "agentDescription": "Searches code",
                    "model": "gpt-test",
                    "toolCallId": "agent-1",
                },
            ),
            event(
                "tool.execution_start",
                "agent-1",
                "2026-07-23T00:00:01Z",
                {"toolName": "view", "toolCallId": "tool-1"},
            ),
        )
        reader = EventLogReader("session-1", self.path)

        reader.refresh()

        run = reader.runs["agent-1"]
        self.assertEqual("working", run.status)
        self.assertEqual("view", run.last_tool)
        self.assertEqual(1, run.tool_calls())

        self.append(
            event(
                "tool.execution_complete",
                "agent-1",
                "2026-07-23T00:00:02Z",
                {"toolCallId": "tool-1"},
            ),
            event(
                "subagent.completed",
                "agent-1",
                "2026-07-23T00:00:03Z",
                {
                    "agentName": "explore",
                    "agentDisplayName": "Explore Agent",
                    "model": "gpt-test",
                    "toolCallId": "agent-1",
                    "durationMs": 3000,
                    "totalToolCalls": 1,
                    "totalTokens": 1234,
                },
            ),
        )

        reader.refresh()

        self.assertEqual("completed", run.status)
        self.assertEqual("", run.last_tool)
        self.assertEqual(3000, run.duration_ms)
        self.assertEqual(1234, run.total_tokens)

    def test_tracks_failed_subagent_without_started_event(self):
        self.append(
            event(
                "subagent.failed",
                "agent-2",
                "2026-07-23T00:00:10Z",
                {
                    "agentName": "review",
                    "agentDisplayName": "Review Agent",
                    "toolCallId": "agent-2",
                    "error": "model unavailable",
                    "durationMs": 5000,
                },
            )
        )
        reader = EventLogReader("session-1", self.path)

        reader.refresh()

        run = reader.runs["agent-2"]
        self.assertEqual("failed", run.status)
        self.assertEqual("model unavailable", run.error)
        self.assertEqual(5000, run.duration_ms)
        self.assertIsNotNone(run.started_at)

    def test_ignores_selected_custom_agent_events(self):
        self.append(
            event(
                "subagent.selected",
                "agent-3",
                "2026-07-23T00:00:00Z",
                {"agentName": "review", "agentDisplayName": "Review Agent", "tools": []},
            )
        )
        reader = EventLogReader("session-1", self.path)

        reader.refresh()

        self.assertEqual({}, reader.runs)

    def test_waits_for_complete_json_line(self):
        started = event(
            "subagent.started",
            "agent-4",
            "2026-07-23T00:00:00Z",
            {
                "agentName": "explore",
                "agentDisplayName": "Explore Agent",
                "agentDescription": "Searches code",
                "toolCallId": "agent-4",
            },
        )
        encoded = json.dumps(started)
        self.path.write_text(encoded[:-5], encoding="utf-8")
        reader = EventLogReader("session-1", self.path)

        reader.refresh()
        self.assertEqual({}, reader.runs)

        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(encoded[-5:] + "\n")
        reader.refresh()

        self.assertIn("agent-4", reader.runs)

    def test_truncation_rebuilds_state_from_replacement_log(self):
        self.append(
            event(
                "subagent.started",
                "old-agent",
                "2026-07-23T00:00:00Z",
                {
                    "agentName": "explore",
                    "agentDisplayName": "Explore Agent",
                    "agentDescription": "Searches code",
                    "toolCallId": "old-agent",
                },
            )
        )
        reader = EventLogReader("session-1", self.path)
        reader.refresh()

        replacement = event(
            "subagent.started",
            "new-agent",
            "2026-07-23T00:01:00Z",
            {
                "agentName": "review",
                "agentDisplayName": "Review Agent",
                "agentDescription": "Reviews code",
                "toolCallId": "new-agent",
            },
        )
        self.path.write_text(json.dumps(replacement) + "\n", encoding="utf-8")
        reader.refresh()

        self.assertNotIn("old-agent", reader.runs)
        self.assertIn("new-agent", reader.runs)

    def test_root_tool_event_does_not_change_subagent_tool_count(self):
        self.append(
            event(
                "subagent.started",
                "agent-5",
                "2026-07-23T00:00:00Z",
                {
                    "agentName": "explore",
                    "agentDisplayName": "Explore Agent",
                    "agentDescription": "Searches code",
                    "toolCallId": "agent-5",
                },
            ),
            {
                "type": "tool.execution_start",
                "timestamp": "2026-07-23T00:00:01Z",
                "data": {"toolName": "bash", "toolCallId": "root-tool"},
            },
        )
        reader = EventLogReader("session-1", self.path)

        reader.refresh()

        self.assertEqual(0, reader.runs["agent-5"].tool_calls())
        self.assertEqual("", reader.runs["agent-5"].last_tool)

    def test_prune_finished_keeps_working_and_most_recent_finished(self):
        reader = EventLogReader("session-1", self.path)
        reader.runs["active"] = _run("active", "working", "2026-07-23T00:00:00Z")
        reader.runs["old"] = _run("old", "completed", "2026-07-23T00:01:00Z")
        reader.runs["new"] = _run("new", "failed", "2026-07-23T00:02:00Z")

        reader.prune_finished(1)

        self.assertEqual({"active", "new"}, set(reader.runs))


class FormattingTests(unittest.TestCase):
    def test_formats_duration(self):
        self.assertEqual("-", format_duration(None))
        self.assertEqual("59s", format_duration(59_999))
        self.assertEqual("1m01s", format_duration(61_000))
        self.assertEqual("1h01m", format_duration(3_660_000))

    def test_formats_counts(self):
        self.assertEqual("-", format_count(None))
        self.assertEqual("999", format_count(999))
        self.assertEqual("1.2k", format_count(1234))
        self.assertEqual("1.2m", format_count(1_234_567))

    def test_parse_timestamp_handles_utc_naive_and_invalid_values(self):
        self.assertEqual(
            datetime(2026, 7, 23, tzinfo=timezone.utc),
            parse_timestamp("2026-07-23T00:00:00Z"),
        )
        self.assertEqual(
            datetime(2026, 7, 23, tzinfo=timezone.utc),
            parse_timestamp("2026-07-23T00:00:00"),
        )
        self.assertIsNone(parse_timestamp("invalid"))

    def test_terminal_elapsed_time_stays_frozen_without_duration_field(self):
        run = _run("done", "completed", "2026-07-23T00:00:00Z")
        run.started_at = datetime(2026, 7, 22, 23, 59, 55, tzinfo=timezone.utc)

        elapsed = run.elapsed_ms(datetime(2026, 7, 24, tzinfo=timezone.utc))

        self.assertEqual(5000, elapsed)

    def test_build_rows_puts_working_before_recent_finished(self):
        payload = json.dumps(
            {
                "result": {
                    "agents": [
                        {
                            "agent": "copilot",
                            "agent_session": {"value": "session-1"},
                            "pane_id": "w1:p1",
                        }
                    ]
                }
            }
        )
        parent = parse_parent_sessions(payload)[0]
        reader = EventLogReader("session-1", Path("/nonexistent"))
        reader.runs["done"] = _run("done", "completed", "2026-07-23T00:01:00Z")
        reader.runs["active"] = _run("active", "working", "2026-07-23T00:00:00Z")

        rows = build_rows([parent], {"session-1": reader})

        self.assertEqual(["active", "done"], [row.run.agent_id for row in rows])

    def test_sidebar_children_only_include_active_runs(self):
        active = _run("active", "working", "2026-07-23T00:01:50Z")
        active.display_name = "Explore Agent"
        active.last_tool = "view"
        failed = _run("failed", "failed", "2026-07-23T00:01:55Z")
        failed.display_name = "Review Agent"

        children = format_sidebar_children([failed, active])

        self.assertEqual(
            ["└─ Explore Agent · working: view"],
            children,
        )

    def test_sidebar_children_are_empty_without_active_runs(self):
        completed = _run("done", "completed", "2026-07-23T00:01:00Z")

        self.assertEqual([], format_sidebar_children([completed]))

    @patch("copilot_subagents.subprocess.run")
    def test_reports_sidebar_children_with_ttl(self, run):
        run.return_value.returncode = 0

        report_sidebar_metadata(
            "herdr-test",
            "w1:p1",
            ("├─ Explore · working", "└─ Review · completed"),
        )

        args = run.call_args.args[0]
        self.assertEqual("herdr-test", args[0])
        self.assertIn("subagent_1=├─ Explore · working", args)
        self.assertIn("subagent_2=└─ Review · completed", args)
        self.assertEqual(2, args.count("--token"))
        self.assertEqual(4, args.count("--clear-token"))
        self.assertIn("--ttl-ms", args)

    @patch("copilot_subagents.subprocess.run")
    def test_clears_all_sidebar_tokens(self, run):
        run.return_value.returncode = 0

        report_sidebar_metadata("herdr-test", "w1:p1", ())

        args = run.call_args.args[0]
        self.assertEqual(6, args.count("--clear-token"))
        self.assertIn("subagents", args)
        self.assertNotIn("--ttl-ms", args)


def _run(agent_id, status, timestamp):
    from copilot_subagents import SubagentRun

    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    return SubagentRun(
        session_id="session-1",
        agent_id=agent_id,
        agent_name="explore",
        display_name="Explore Agent",
        model="gpt-test",
        status=status,
        started_at=parsed,
        ended_at=parsed if status != "working" else None,
    )


if __name__ == "__main__":
    unittest.main()
