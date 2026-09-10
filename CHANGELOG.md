# Changelog

## 0.3.0 — subagent agent-type breakdown, skill invocation log

Added for users of subagent-heavy workflows (multi-agent plugins, frameworks like
Superpowers) where the plugin skill/agent name matters, not just the token total.

- **Subagent tokens broken down by agent type**, via the transcript's
  `attributionAgent` field (e.g. `general-purpose`, or a custom agent from a
  plugin). New `subagent_agent_types` field on each record, rendered as "By agent
  type" in both the per-session Markdown and `USAGE.md`. Falls back to `unknown`
  on Claude Code versions that don't write the field, and for any value that
  isn't a real non-empty string (never `str()`-coerced into a one-off bucket).
- **Skill invocations are logged — deliberately not costed.** `Skill` tool calls
  found in the transcript are recorded as `skills_invoked: {name: {count,
  first_seen}}`, rendered as "Skills invoked" in both outputs. This is
  intentionally invocation-count-only: a `Skill` tool_use block marks where its
  instructions were loaded into context, not where its effect on the rest of the
  conversation ends, so there is no honest boundary to bill tokens or cost
  against. Attempting to attribute cost per skill would produce a number that
  looks precise and isn't — CONTRIBUTING.md and the skill's own SKILL.md both
  say not to add one.
- Both fields participate in the existing merge rule: a later, blind `SessionEnd`
  cannot erase them.
- 55 tests, including a fixture built from real subagent attribution and
  duplicate-content-block dedup, and a guard test asserting no per-skill cost
  field is ever produced.

## 0.2.0 — bug fixes

Verified against Claude Code 2.1.267 transcripts.

### Data loss and accuracy

- **Repeated `SessionEnd` no longer discards the later record.** `usage.jsonl` writes
  were skipped when a record for the session id already existed, so when the hook
  fired twice (for example on `/clear` and again on exit) the earlier, less complete
  record won. Records are now replaced in place. A later run that measures *less*
  than the stored one (rotated or unreadable transcript) keeps the fuller
  measurement instead of zeroing it, and a cost captured earlier is preserved.
- **Concurrent session ends no longer drop records.** Rewriting `usage.jsonl` in
  place is now serialised with a lock file; if the lock cannot be taken the record
  is appended rather than lost, and the report collapses any resulting duplicate
  row so a session cannot be counted (or billed) twice.
- **Subagent usage is detected in both layouts.** Claude Code 2.1.267 writes a
  child transcript per subagent at `<session id>/subagents/agent-<agent id>.jsonl`
  (every record flagged `isSidechain: true`); other versions flag sidechain records
  inside the main transcript. The tracker now handles both and attributes the
  tokens separately while still counting them once in the session totals.
  The real bug in the original search was the *project-level* `subagents/`
  candidate: that directory is shared by every session in a project, so it could
  bill another session's subagents to this one. Only session-scoped directories are
  scanned now.
  Measured on a real session: 51 of 122 API usage events and 7.0M of 18.8M
  cache-read tokens came from one subagent — subagent attribution is not a
  rounding error.
- **Missing usage is never reported as zero.** A session whose transcript cannot be
  read is recorded with `transcript_available: false` and rendered as unavailable.
  Transcript lines that fail to parse are counted and surfaced as a warning.
- **Per-model cost is no longer silently incomplete.** Cost is captured per session,
  so it is attributed to a model only for single-model sessions; the remainder is
  reported explicitly as unattributed instead of vanishing.
- **`<synthetic>` model records are ignored** so local errors do not appear as a
  phantom model.
- **Zeros are no longer turned into "unknown."** `safe_int(x) or None` collapsed a
  real `0` (no lines added) into `None`.
- **Timestamps are compared as instants.** Sorting ISO strings ordered
  `2026-09-10T01:00:00+05:30` after `2026-09-10T00:30:00Z`, which is backwards.
  Parsing also handles `Z`, compact `+HHMM` offsets and arbitrary fractional-second
  digits, none of which `datetime.fromisoformat` accepts on Python 3.9/3.10.
- **Non-finite numbers cannot poison the data files.** `json.dumps` will happily
  write bare `Infinity`, which is invalid JSON; reading it back raised
  `OverflowError` and silently dropped the whole session. Such values are now
  rejected on both read and write.
- **Unparseable lines in `usage.jsonl` survive a rewrite** instead of being deleted.
- **Sessions with no session id stay distinct** rather than collapsing onto a single
  `unknown` record and filename.

### Status line

- **Snapshot writes are throttled.** The capture script wrote a full JSON file on
  every render. It now writes only when something it stores changed, and no more
  often than every 5 seconds unless the cost or changed-line counts moved
  (`CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL` overrides the floor).
- **A cost-less render cannot erase a captured cost.** Snapshots are merged and
  cumulative counters are never lowered.
- **The snapshot is trimmed** to the fields the hook needs, and the status line
  still renders if the snapshot cannot be written.

### Installer

- **A user's own hook is no longer hijacked or deleted.** Matching on the substring
  `usage-tracker` also matched, rewrote (on install) and removed (on uninstall) an
  unrelated hook such as `my-usage-tracker-export.sh`. Matching now requires the
  tracker's own script name, and uninstall only removes our hook from an entry it
  shares with a user's.
- **Reinstalling refreshes a stale hook command** instead of returning early and
  leaving a command that points at an interpreter or path that no longer exists.
- **The displaced status line is saved and restored.** Enabling cost capture
  replaced the user's `statusLine` with no way back; it is now saved to
  `previous-statusline.json` (refreshed on every install) and restored by
  `uninstall.py`.
- **Settings are validated before anything is copied**, written atomically, and
  backed up by `uninstall.py` too; an unparseable `settings.json` is reported
  honestly instead of being reported as a clean uninstall.
- **A missing repository file is reported clearly** instead of raising a traceback.

### Skill

- `allowed-tools` is comma-separated, as Claude Code expects.
- Documents the record fields that matter for correct answers, including that
  subagent tokens are already inside the totals and that per-model cost is a
  lower bound.
- Adds `branch` and `subagents` arguments.

### Tests

46 tests covering transcript parsing, sidechain attribution, dedup, the upsert and
merge rules, concurrency, lock ownership, throttling, non-finite handling, report
robustness and timestamp compatibility.
