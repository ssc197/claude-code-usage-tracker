---
name: usage-stats
description: Analyze local Claude Code session usage, including models, token usage, cache usage, estimated cost when captured, projects, and expensive sessions. Use when the user asks about Claude Code usage, tokens, models, session costs, or usage statistics.
argument-hint: "[today|week|month|models|expensive|project|branch|subagents|agents|skills|session]"
allowed-tools: Read, Grep, Glob, Bash
---

# Claude Code usage statistics

Usage data is stored locally under `~/.claude/usage-tracker/`.

## Workflow

1. Prefer `~/.claude/usage-tracker/USAGE.md` for aggregate questions.
2. Use `~/.claude/usage-tracker/usage.jsonl` when calculations or filtering are needed.
3. Use `~/.claude/usage-tracker/sessions/*.md` for details about a specific session.
4. If aggregate data appears stale, run:

```bash
python "$HOME/.claude/usage-tracker/bin/report.py"
```

5. Answer the user's requested usage question concisely.
6. Clearly label cost as an **estimated Claude Code client-side cost** unless another billing source is explicitly present.
7. Never claim missing cost data is zero. Report it as unavailable.
8. Do not expose transcript contents, prompts, source code, or secrets while reporting usage.

## Arguments

`ended_at` in `usage.jsonl` is a UTC timestamp. For `today`, `week`, and `month`, convert
`ended_at` to the user's local time zone before comparing it with local dates, so sessions
near midnight land on the right day.

Interpret `$ARGUMENTS` as follows:

- `today`: usage for the current local date
- `week`: last 7 calendar days
- `month`: current calendar month
- `models`: breakdown by model
- `expensive`: highest-cost sessions where cost is available; otherwise highest-token sessions
- `project`: breakdown by project
- `branch`: breakdown by `git_branch`
- `subagents`: subagent share of usage, from the `subagent_tokens` / `subagent_events` fields
- `agents`: token breakdown by subagent type, from `subagent_agent_types` (e.g. `general-purpose` vs a plugin's custom agents)
- `skills`: which skills were invoked and how often, from `skills_invoked` — **counts only, not cost** (see below)
- `session <id>`: inspect the matching session file
- no arguments: summarize overall usage

## Metrics

When reporting token usage, keep these categories separate:

- uncached input tokens
- output tokens
- cache creation input tokens
- cache read input tokens

Do not describe context-window token counts as cumulative session token usage.

## Record fields worth knowing

Each line in `usage.jsonl` is one session. Beyond `tokens` and `models`:

- `transcript_available`: when `false`, usage for that session was never measured. Report it as unknown and exclude it from totals rather than treating it as zero.
- `subagent_tokens` / `subagent_models` / `subagent_events`: the subagent (Task) share of the session, from child transcripts and/or `isSidechain` records. These are **included in** `tokens`, so never add them on top. On heavy subagent workflows this can be most of the session, which is worth calling out when it is.
- `subagent_agent_types`: subagent tokens broken down by agent type (from `attributionAgent`, e.g. `general-purpose`, or a custom agent from a plugin). `unknown` means the Claude Code version did not write that field, not that no agent ran.
- `skills_invoked`: `{skill_name: {count, first_seen}}` for `Skill` tool calls seen in the transcript. This is an **invocation count, not a cost**. Never turn it into a per-skill dollar or token figure — a `Skill` call marks where its instructions were loaded into context, not where its effect on the rest of the conversation ends, so there is no boundary to bound its cost against. If asked "which skill cost the most," say this can't be answered from the data and offer the invocation counts and subagent agent-type breakdown instead.
- `git_branch`: may be `null` for detached HEAD or non-repository directories.
- `estimated_cost_usd`: present only when optional cost capture was enabled. `null` means unknown.
- `started_at` / `last_activity_at` are transcript timestamps and can carry non-UTC offsets, so compare them as instants rather than as strings.

In `USAGE.md`, per-model cost covers single-model sessions only; cost from multi-model
sessions is listed separately as unattributed. Do not present per-model cost as complete.
