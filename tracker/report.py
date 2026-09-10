#!/usr/bin/env python3
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

from common import ensure_dirs, fmt_int, loads_strict, parse_iso, safe_float, safe_int


TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def iter_records(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = loads_strict(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                yield obj


def zero_tokens() -> Dict[str, int]:
    return {field: 0 for field in TOKEN_FIELDS}


def as_dict(value: Any) -> Dict[str, Any]:
    """Tolerate records whose nested fields are the wrong shape."""
    return value if isinstance(value, dict) else {}


def sort_key(record: Dict[str, Any]) -> datetime:
    return parse_iso(record.get("ended_at")) or EPOCH


def dedupe_sessions(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep one row per session id, preferring the last one written.

    The session hook normally rewrites a session's record in place, but its
    lock-free fallback appends, so a duplicate can exist. Counting both would
    double that session's tokens and cost.
    """
    result: List[Dict[str, Any]] = []
    position: Dict[str, int] = {}
    for record in records:
        session_id = record.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            result.append(record)
            continue
        if session_id in position:
            result[position[session_id]] = record
        else:
            position[session_id] = len(result)
            result.append(record)
    return result


def build_report() -> Path:
    home = ensure_dirs()
    records = dedupe_sessions(list(iter_records(home / "usage.jsonl")))

    totals = zero_tokens()
    subagent_totals = zero_tokens()
    by_model: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {**zero_tokens(), "sessions": 0, "cost": 0.0, "cost_sessions": 0}
    )
    by_agent_type: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {**zero_tokens(), "sessions": 0}
    )
    skills: Dict[str, Dict[str, int]] = defaultdict(lambda: {"invocations": 0, "sessions": 0})
    total_cost = 0.0
    cost_sessions = 0
    unallocated_cost = 0.0
    unallocated_sessions = 0
    missing_transcripts = 0

    skipped = 0
    for record in records:
        # One malformed record must not stop the whole report from rebuilding.
        tokens = as_dict(record.get("tokens"))
        for field in TOKEN_FIELDS:
            totals[field] += safe_int(tokens.get(field))

        sub_tokens = as_dict(record.get("subagent_tokens"))
        for field in TOKEN_FIELDS:
            subagent_totals[field] += safe_int(sub_tokens.get(field))

        agent_types = as_dict(record.get("subagent_agent_types"))
        for agent_type, usage in agent_types.items():
            bucket = by_agent_type[str(agent_type)]
            bucket["sessions"] += 1
            for field in TOKEN_FIELDS:
                bucket[field] += safe_int(as_dict(usage).get(field))

        for name, info in as_dict(record.get("skills_invoked")).items():
            entry = skills[str(name)]
            entry["invocations"] += safe_int(as_dict(info).get("count"))
            entry["sessions"] += 1

        if not record.get("transcript_available", True):
            missing_transcripts += 1

        cost = safe_float(record.get("estimated_cost_usd"))
        if cost is not None:
            total_cost += cost
            cost_sessions += 1

        models = as_dict(record.get("models"))
        if not models and record.get("models"):
            skipped += 1
        for model, usage in models.items():
            bucket = by_model[str(model)]
            bucket["sessions"] += 1
            for field in TOKEN_FIELDS:
                bucket[field] += safe_int(as_dict(usage).get(field))

        # Cost is captured per session, not per model, and the tracker does not
        # hard-code prices. Attribute a session's cost to a model only when the
        # session used exactly one model, and report the remainder explicitly so
        # the per-model column can be read as a lower bound rather than as a
        # silently incomplete total.
        if cost is not None:
            if len(models) == 1:
                only_model = str(next(iter(models)))
                by_model[only_model]["cost"] += cost
                by_model[only_model]["cost_sessions"] += 1
            else:
                unallocated_cost += cost
                unallocated_sessions += 1

    lines: List[str] = [
        "# Claude Code Usage",
        "",
        f"_Generated: {datetime.now(timezone.utc).isoformat()}_",
        "",
        "## Overall",
        "",
        f"- Sessions: **{len(records):,}**",
        f"- Input tokens: **{fmt_int(totals['input_tokens'])}**",
        f"- Output tokens: **{fmt_int(totals['output_tokens'])}**",
        f"- Cache creation tokens: **{fmt_int(totals['cache_creation_input_tokens'])}**",
        f"- Cache read tokens: **{fmt_int(totals['cache_read_input_tokens'])}**",
    ]

    if cost_sessions:
        lines.append(
            f"- Captured estimated cost: **${total_cost:.2f}** across "
            f"**{cost_sessions}** of **{len(records)}** session(s)"
        )
    else:
        lines.append("- Captured estimated cost: **Unavailable** (enable optional cost capture)")

    if missing_transcripts:
        lines.append(
            f"- Sessions with no readable transcript: **{missing_transcripts}** "
            "(usage unmeasured, not zero)"
        )
    if skipped:
        lines.append(
            f"- Records with an unexpected `models` shape: **{skipped}** "
            "(tokens counted, per-model breakdown skipped)"
        )

    lines += [
        "",
        "## Subagent usage",
        "",
        f"- Input tokens: **{fmt_int(subagent_totals['input_tokens'])}**",
        f"- Output tokens: **{fmt_int(subagent_totals['output_tokens'])}**",
        f"- Cache creation tokens: **{fmt_int(subagent_totals['cache_creation_input_tokens'])}**",
        f"- Cache read tokens: **{fmt_int(subagent_totals['cache_read_input_tokens'])}**",
        "",
        "_Identified by the transcript's `isSidechain` flag. Included in the overall"
        " totals above, not additional to them._",
        "",
    ]

    if by_agent_type:
        lines += [
            "### By agent type",
            "",
            "| Agent type | Sessions | Input | Output | Cache write | Cache read |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for agent_type, values in sorted(by_agent_type.items()):
            lines.append(
                f"| `{agent_type}` | {int(values['sessions'])} | "
                f"{fmt_int(int(values['input_tokens']))} | "
                f"{fmt_int(int(values['output_tokens']))} | "
                f"{fmt_int(int(values['cache_creation_input_tokens']))} | "
                f"{fmt_int(int(values['cache_read_input_tokens']))} |"
            )
        lines += [
            "",
            "_`unknown` covers subagent turns whose Claude Code version does not write"
            " `attributionAgent`._",
            "",
        ]

    if skills:
        lines += [
            "## Skills invoked",
            "",
            "| Skill | Sessions | Invocations |",
            "|---|---:|---:|",
        ]
        for name, values in sorted(skills.items()):
            lines.append(
                f"| `{name}` | {int(values['sessions'])} | {int(values['invocations'])} |"
            )
        lines += [
            "",
            "_Invocation counts only. Token cost is not attributed to individual"
            " skills — a `Skill` call marks where its instructions were loaded, not"
            " where its work ends, so there is no honest way to bound its cost._",
            "",
        ]

    lines += [
        "## By model",
        "",
        "| Model | Sessions* | Input | Output | Cache write | Cache read | Attributed cost† |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for model, values in sorted(by_model.items()):
        cost_text = (
            f"${values['cost']:.2f}" if values["cost_sessions"] else "—"
        )
        lines.append(
            f"| `{model}` | {int(values['sessions'])} | "
            f"{fmt_int(int(values['input_tokens']))} | "
            f"{fmt_int(int(values['output_tokens']))} | "
            f"{fmt_int(int(values['cache_creation_input_tokens']))} | "
            f"{fmt_int(int(values['cache_read_input_tokens']))} | "
            f"{cost_text} |"
        )

    lines += [
        "",
        "\\* A multi-model session can count once under more than one model.",
        "",
        "† Cost is captured per session, not per model, so it is attributed only for"
        " sessions that used a single model. Treat it as a lower bound.",
    ]
    if unallocated_sessions:
        lines.append("")
        lines.append(
            f"Cost that could not be attributed to a single model: "
            f"**${unallocated_cost:.2f}** across **{unallocated_sessions}** session(s) "
            "that used more than one model, or none."
        )

    lines += [
        "",
        "## Recent sessions",
        "",
        "| Ended | Project | Branch | Models | Input | Output | Cache read | Est. cost |",
        "|---|---|---|---|---:|---:|---:|---:|",
    ]
    for record in sorted(records, key=sort_key, reverse=True)[:25]:
        tokens = as_dict(record.get("tokens"))
        models = ", ".join(str(m) for m in as_dict(record.get("models"))) or "unknown"
        cost = safe_float(record.get("estimated_cost_usd"))
        cost_text = f"${cost:.2f}" if cost is not None else "—"
        if not record.get("transcript_available", True):
            models = "_no transcript_"
        lines.append(
            f"| {str(record.get('ended_at') or '')[:19]} | "
            f"`{record.get('project') or 'unknown'}` | "
            f"`{record.get('git_branch') or '—'}` | "
            f"{models} | "
            f"{fmt_int(safe_int(tokens.get('input_tokens')))} | "
            f"{fmt_int(safe_int(tokens.get('output_tokens')))} | "
            f"{fmt_int(safe_int(tokens.get('cache_read_input_tokens')))} | "
            f"{cost_text} |"
        )

    lines += [
        "",
        "## Accuracy",
        "",
        "- Token totals are derived from local Claude Code transcripts and deduplicated"
        " by message ID (falling back to request ID).",
        "- Subagent totals are best-effort and depend on the `isSidechain` flag being"
        " present in the installed Claude Code version's transcripts.",
        "- Agent-type breakdown depends on `attributionAgent`; sessions from Claude Code"
        " versions that do not write it are counted under `unknown`.",
        "- Skill invocation counts come from `Skill` tool calls in the transcript and are"
        " not weighted by token cost.",
        "- Cost is included only when Claude Code's optional status-line telemetry was"
        " captured.",
        "- Claude Code's local cost is an estimate and may differ from actual billing.",
        "- Missing usage is reported as unavailable, never as zero.",
        "",
    ]

    path = home / "USAGE.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


if __name__ == "__main__":
    print(build_report())
