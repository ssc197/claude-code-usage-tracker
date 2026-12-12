# Claude Code Usage Tracker

[![Tests](https://github.com/ssc197/claude-code-usage-tracker/actions/workflows/tests.yml/badge.svg)](https://github.com/ssc197/claude-code-usage-tracker/actions/workflows/tests.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Claude Code](https://img.shields.io/badge/Claude_Code-skill_%2B_hook-6B4FBB.svg)](https://docs.anthropic.com/en/docs/claude-code)

Track Claude Code token usage and cost per session: models, input/output and cache tokens, subagents, and skill invocations. It is local-first and has no dependencies beyond the Python standard library.

A `SessionEnd` hook reads each session's local transcript and records the session in machine-readable JSONL and human-readable Markdown, and a `/usage-stats` skill answers questions from that data. Cost is Claude Code's own client-side estimate, captured only when you enable it.

It helps you understand model, token, cache, cost, project, branch, subagent, and skill-invocation usage without uploading your prompts, transcripts, or source code.

> [!NOTE]
> This is an independent community project and is not affiliated with or endorsed by Anthropic.

## Features

- Automatic capture when a Claude Code session ends
- One Markdown report per session plus an aggregate dashboard
- Input, output, cache-write, and cache-read token breakdowns
- An aggregate `USAGE.md` with overall totals and per-model, subagent, skill, and recent-session tables
- Daily, weekly, monthly, per-project, and per-branch answers from `/usage-stats`, which reads `usage.jsonl`
- Best-effort subagent usage and subagent-type attribution
- Skill invocation counts without misleading per-skill cost attribution
- Compatible with Superpowers and other Claude Code skills and plugins
- Optional capture of Claude Code's client-side estimated session cost
- Defensive transcript parsing, deduplication, locking, and idempotent writes
- Cross-platform installer for macOS, Linux, and Windows
- No third-party Python dependencies

## Table of contents

- [Why use it?](#why-use-it)
- [Quick start](#quick-start)
- [What it creates](#what-it-creates)
- [Data captured](#data-captured)
- [How it works](#how-it-works)
- [Usage](#usage)
- [Superpowers compatibility](#superpowers-compatibility)
- [Optional cost capture](#optional-cost-capture)
- [Accuracy and limitations](#accuracy-and-limitations)
- [Privacy](#privacy)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)

## Why use it?

Claude Code exposes useful usage information during a session, but it does not provide a durable local history organized around your work. This tracker helps answer questions such as:

- Which Claude models did I use?
- How many input/output/cache tokens did each session consume?
- Which sessions were the most expensive?
- How much usage came from subagents?
- What did I work on in a session?
- What is my daily/weekly/monthly usage?
- How much did a particular project consume?

## Quick start

### macOS and Linux

```bash
git clone https://github.com/ssc197/claude-code-usage-tracker.git
cd claude-code-usage-tracker
python3 install.py
```

### Windows

```powershell
git clone https://github.com/ssc197/claude-code-usage-tracker.git
cd claude-code-usage-tracker
py install.py
```

Restart Claude Code after installation. Tracking then runs automatically at the end of each session. Use `/usage-stats` inside Claude Code to explore the collected data.

## What it creates

By default, data is written to:

```text
~/.claude/usage-tracker/
├── usage.jsonl
├── USAGE.md
└── sessions/
    ├── 2026-09-10-<session-id>.md
    └── ...
```

`usage.jsonl` is the machine-readable source of truth. `USAGE.md` is the aggregate dashboard. `sessions/*.md` contains one human-readable file per completed Claude Code session.

## Data captured

The tracker can capture:

- Session ID
- Start/end timestamp when available
- Project / working directory
- Git branch
- Claude model(s) observed in the transcript
- Input tokens
- Output tokens
- Cache creation tokens
- Cache read tokens
- Subagent usage (best effort, identified by the transcript's `isSidechain` flag)
- Lines added / removed, from Claude Code's status-line data, **when optional status-line capture is enabled**
- Session end reason
- Claude Code client-side estimated cost, **when optional status-line capture is enabled**

## How it works

```mermaid
flowchart TD
    A[Claude Code session] --> B[SessionEnd hook]
    B --> C[Defensive transcript parser]
    C --> D[usage.jsonl]
    C --> E[Session Markdown]
    D --> F[USAGE.md dashboard]
    D --> G["/usage-stats skill"]
```

The installer copies the tracker and skill into your local Claude Code configuration and registers a `SessionEnd` hook. When a session ends, the tracker reads usage metadata from that session's local transcript, deduplicates repeated records, and updates the JSONL and Markdown reports.

## Accuracy and limitations

Claude Code's `SessionEnd` hook does not contain token or cost totals. The tracker therefore reads the session transcript referenced by the hook and aggregates `message.usage` records.

Claude Code transcripts are an implementation detail and their schema can evolve. This tracker deliberately uses defensive parsing and stores the tracker version with each record.

Transcript assistant records may be repeated for a single API response — Claude Code writes one record per content block, each carrying a usage payload. The tracker counts each response once by message ID (falling back to request ID), keeping the largest value of each token field across its records rather than summing them. `Skill` calls are read from every record, since each record holds a different content block, and a repeated tool-call ID is counted once.

Subagent (Task) usage is recorded in two possible places, and the tracker handles both:

- A child transcript per subagent at `<transcript dir>/<session id>/subagents/agent-<agent id>.jsonl`, whose records carry `isSidechain: true`, `agentId`, and `attributionAgent` (the subagent type). This is what Claude Code 2.1.267 writes.
- Records inside the main transcript flagged `isSidechain: true`.

Either way the tokens belong to the session that spawned the work, so they are counted once in the session totals and reported separately as a subagent share — not added on top. Only directories named after *this* session are searched: the transcript directory is shared by every session in a project, so a search there would bill other sessions' subagents to this one.

Subagent totals remain best-effort rather than invoice-grade billing data, because this layout is an implementation detail and can change.

Assistant records whose model is `<synthetic>` (locally generated errors and interruptions) are ignored so they do not appear as a phantom model.

`SessionEnd` can fire more than once for the same session, for example on `/clear` and again on exit. The tracker keeps one record per session ID. The later record normally wins, but a transcript only grows within a session, so a later run that measures *less* (the transcript was rotated, cleared or is unreadable) does not overwrite the fuller measurement, and a cost captured earlier is preserved either way.

Writes to `usage.jsonl` are serialised with a lock file, because several sessions can end at the same moment and the file is rewritten in place. If the lock cannot be taken, or the file cannot be replaced (on Windows, while another process has it open, after a few short retries), the record is appended instead, because a lost record would be gone for good. The next write for that session merges all of its rows, in file order, with the new record into one row. Until then the report counts each session once, using its last row. Lines the tracker cannot parse are preserved rather than dropped by the rewrite.

If no readable transcript is found, usage is recorded as **unavailable** rather than as zero.

### Cost

Claude Code exposes `cost.total_cost_usd` to status-line scripts. That number is a client-side estimate and may differ from your actual bill.

Because `SessionEnd` does not expose this field, cost capture is optional. See **Optional cost capture** below.

The tracker intentionally does not hard-code model prices. Hard-coded prices become stale and can produce misleading reports.

Because cost is captured per session rather than per model, the by-model cost column in `USAGE.md` only attributes sessions that used a single model. Cost from multi-model sessions is reported separately as unattributed, so the column reads as a lower bound instead of a silently incomplete total.

## Requirements

- Claude Code
- Python 3.9+
- macOS, Linux, or Windows with Python available

No third-party Python packages are required.

## Install

Clone this repository:

```bash
git clone https://github.com/ssc197/claude-code-usage-tracker.git
cd claude-code-usage-tracker
python3 install.py
```

On Windows:

```powershell
py install.py
```

The installer:

1. Copies the skill to `~/.claude/skills/usage-stats/`
2. Copies tracker scripts to `~/.claude/usage-tracker/bin/`
3. Adds a `SessionEnd` hook to `~/.claude/settings.json`
4. Creates a backup before modifying existing settings

Restart Claude Code after installation.

## Usage

Tracking happens automatically when a Claude Code session ends.

Inside Claude Code, invoke:

```text
/usage-stats
```

Examples:

```text
/usage-stats today
/usage-stats week
/usage-stats month
/usage-stats models
/usage-stats expensive
/usage-stats project
```

The skill instructs Claude to read the generated usage data and answer the requested usage question.

You can also rebuild the aggregate report manually:

```bash
python ~/.claude/usage-tracker/bin/report.py
```

## Superpowers compatibility

Claude Code Usage Tracker is compatible with Superpowers and other Claude Code skills and plugins. It runs as a `SessionEnd` hook, so it does not replace or interfere with their commands, hooks, agents, or workflows.

When the transcript provides the relevant metadata, the tracker records:

- Skill invocation names and counts, including Superpowers skills
- Subagent usage totals
- Token breakdowns by subagent type, including custom plugin agents

Skill invocation counts are reported separately from cost. A skill call shows when its instructions entered the conversation, but it does not provide a reliable boundary for assigning later tokens or cost to that individual skill.

## Optional cost capture

For users who want Claude Code's own session cost estimate, enable the status-line capture:

```bash
python3 install.py --enable-cost-capture
```

This installs a status-line command that both:

1. Saves the latest `cost.total_cost_usd` snapshot per session.
2. Prints a compact status line.

Example:

```text
[Opus] $4.82 | 42m | ctx 67%
```

**Note:** Claude Code supports one configured status-line command. Enabling this option may replace an existing custom status line. The installer backs up your settings first, and saves the displaced status line to `~/.claude/usage-tracker/previous-statusline.json` so `uninstall.py` can restore it.

If you already have a custom status-line script, integrate this repository's `statusline_capture.py` logic into it rather than replacing your existing script.

The status line is rendered very frequently, so the capture script writes a trimmed snapshot only when something it stores actually changed, and never more often than every 5 seconds unless the estimated cost or the changed-line counts moved (elapsed time and context percentage tick on every render, so they wait for the next write). Override that floor with `CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL` (seconds; `0` disables throttling). Cumulative counters are never lowered by a later render, so a render that omits `cost` cannot erase a cost that was already captured.

## Environment variables

| Variable | Effect |
|---|---|
| `CLAUDE_USAGE_TRACKER_HOME` | Store data somewhere other than `~/.claude/usage-tracker` |
| `CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL` | Minimum seconds between status-line snapshot writes (default `5`) |

## Privacy

Everything is local by default.

The tracker does **not** upload prompts, source code, transcripts, tokens, or usage data anywhere.

The generated per-session Markdown intentionally stores usage metadata rather than full conversation text.

The tracker must read local Claude Code transcripts to calculate usage, but it writes only usage metadata to its reports. Review the code before installation if your environment has additional security or compliance requirements.

## Example session file

```markdown
# Claude Code Session

- Session: `abc123`
- Project: `my-app`
- Branch: `feature/analytics`
- End reason: `other`
- Estimated cost: `$4.82` (Claude Code client-side estimate)

## Token usage

| Model | Input | Output | Cache write | Cache read |
|---|---:|---:|---:|---:|
| claude-opus-* | 21,002 | 9,881 | 340,000 | 2,480,000 |
| claude-sonnet-* | 4,320 | 1,110 | 24,000 | 210,000 |

## Totals

- Input: 25,322
- Output: 10,991
- Cache write: 364,000
- Cache read: 2,690,000
- API usage events: 18

## Subagents

- Subagent API usage events: 6
- Subagent input: 4,320
- Subagent output: 1,110
- Subagent cache read: 210,000
- Separate subagent transcript files: 0

_Subagent usage is included in the totals above, not additional to them._
```

## Uninstall

```bash
python3 uninstall.py
```

This removes the installed skill and tracker hook. Existing usage history is preserved unless you delete `~/.claude/usage-tracker/` manually.

## Development

The project uses only the Python standard library. Run the complete test suite with:

```bash
python -m unittest discover -s tests -v
```

The GitHub Actions workflow runs the suite on Ubuntu, macOS, and Windows with Python 3.9 and 3.13.

### Repository layout

```text
claude-code-usage-tracker/
├── skill/usage-stats/SKILL.md   # Claude Code skill instructions
├── tracker/                     # Capture, parsing, and reporting code
├── tests/                       # Unit tests and synthetic fixtures
├── install.py                   # Cross-platform installer
├── uninstall.py                 # Safe uninstaller
└── .github/workflows/tests.yml  # Continuous integration
```

## Contributing

Issues and pull requests are welcome.

Useful contribution areas:

- More robust transcript compatibility
- Better subagent attribution
- Windows testing
- Cost-provider integrations
- Visualization/reporting
- Tests against anonymized transcript fixtures

Please do not include private Claude transcripts in issues or pull requests.

Before opening a pull request, run the full test suite and add synthetic fixtures for transcript-parser changes. See [CONTRIBUTING.md](CONTRIBUTING.md) for the compatibility and privacy requirements.

## License

MIT
