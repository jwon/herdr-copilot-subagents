# Herdr Copilot Subagents

A read-only Herdr dashboard and sidebar summary for live and recent GitHub
Copilot CLI subagents.

> **Review status:** This plugin is unreviewed. Do not link, install, or run it in
> an enterprise environment until it has completed the required security and
> software review.

## What it does

The dashboard:

- finds live Copilot panes through `herdr agent list`;
- maps each pane to the Copilot session ID reported by Herdr's official Copilot
  integration;
- incrementally reads that session's local `events.jsonl`;
- displays subagent start, completion, failure, model, elapsed time, tool count,
  token count, and current tool;
- lets you jump back to the parent Copilot pane with `Enter` or `g`.
- reports up to five active subagents as tree rows beneath each parent Copilot
  entry in Herdr's Agents sidebar while the dashboard is running.

It does not install a Copilot plugin or hook, modify Copilot configuration,
invoke models, send prompts, or make network requests.

## Data boundary

The plugin reads only these persisted Copilot event fields:

- `subagent.started`: identity, type, display name, model, and timestamp;
- `subagent.completed`: duration, tool count, token count, and timestamp;
- `subagent.failed`: failure summary and timestamp;
- subagent `tool.execution_start` and `tool.execution_complete`: tool name only.

It deliberately ignores user prompts, assistant messages, tool arguments, and
tool results. Session IDs are validated before they are used to construct paths.

## Requirements

- Herdr 0.7.4 or newer
- GitHub Copilot CLI with persisted `subagent.started`,
  `subagent.completed`, and `subagent.failed` session events
- Herdr's official Copilot integration
- Python 3.9 or newer with the standard `curses` module

No third-party Python packages or build step are required.

## Review

Run the dependency-free checks from the repository root:

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile copilot_subagents.py dashboard.py toggle.py
```

Reviewers should pay particular attention to:

1. local file access under `$COPILOT_HOME/session-state`;
2. subprocess calls to the configured `HERDR_BIN_PATH`;
3. terminal rendering and error truncation;
4. compatibility with future Copilot session-event schema changes.

## Installation after approval

Do not perform these steps before approval.

```bash
herdr plugin install jwon/herdr-copilot-subagents
```

For local development, clone the repository and use `herdr plugin link` with
the checkout path instead.

Then bind the plugin action in `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+u"
type = "plugin_action"
command = "jwon.copilot-subagents.toggle"
description = "open Copilot subagents dashboard"
```

Add a Copilot-specific Agents sidebar layout:

```toml
[ui.sidebar.agents.rows_by_agent]
copilot = [
  ["state_icon", "workspace", "tab"],
  ["agent"],
  ["$subagent_1"],
  ["$subagent_2"],
  ["$subagent_3"],
  ["$subagent_4"],
  ["$subagent_5"],
]
```

Reload Herdr:

```bash
herdr server reload-config
```

## Controls

| Key | Action |
| --- | --- |
| `j` / `Down` | Select next subagent |
| `k` / `Up` | Select previous subagent |
| `Enter` / `g` | Focus the parent Copilot pane |
| `a` | Toggle active-only view |
| `r` | Refresh immediately |
| `q` | Close the dashboard process |

## Known limitations

- Herdr must have a native session ID for the parent Copilot pane.
- The dashboard shows subagents only for Copilot sessions currently represented
  by live Herdr panes.
- Completed and failed history is capped to the 100 most recent entries.
- Copilot's persisted event schema is an implementation interface and may change;
  unknown events and fields are ignored.
- The dashboard observes subagents but cannot focus or steer them because they do
  not own independent terminal panes.
- Sidebar summaries are refreshed while the dashboard process is running. They
  are cleared when it exits and have a five-second TTL in case it crashes.
- Sidebar child rows are visual only; selecting or focusing an individual
  subagent is not supported by Herdr's current agent-list API.
