#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from common import (
    TRACKER_VERSION,
    FileLock,
    compact_session_id,
    dump_json,
    loads_strict,
    safe_filename,
    earliest_iso,
    ensure_dirs,
    fmt_int,
    latest_iso,
    normalise_branch,
    opt_int,
    project_name,
    read_git_branch,
    read_json,
    read_stdin_json,
    safe_float,
    safe_int,
)


TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

# Claude Code writes assistant records with this model id for locally
# generated errors and interruptions. They carry no real usage and would
# otherwise show up as a phantom model in every report.
SYNTHETIC_MODELS = {"<synthetic>", "synthetic"}

# Fields that describe measured usage. They travel together: a later, less
# informed SessionEnd must not replace a measured set with an empty one.
USAGE_FIELDS = (
    "models",
    "tokens",
    "api_events",
    "subagent_models",
    "subagent_tokens",
    "subagent_events",
    "subagent_transcript_files",
    "subagent_agent_types",
    "skills_invoked",
    "unparseable_transcript_lines",
    "transcript_available",
    "last_activity_at",
    "claude_code_version",
    "git_branch",
)

CARRY_FORWARD_FIELDS = (
    "estimated_cost_usd",
    "duration_ms",
    "lines_added",
    "lines_removed",
)


def zero_tokens() -> Dict[str, int]:
    return {field: 0 for field in TOKEN_FIELDS}


def clean_label(value: Any) -> str:
    """Normalise an untrusted label (agent type, skill name) to "unknown".

    Only a real, non-empty string is accepted. Anything else (an int, a list,
    an empty string, `False`) falls back to "unknown" rather than being
    `str()`-coerced into a one-off bucket like `"42"` or `"['a', 'b']"`, which
    would fragment the aggregate report without conveying anything real.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "unknown"


def iter_jsonl(path: Path, stats: Optional[Dict[str, int]] = None) -> Iterable[Dict[str, Any]]:
    """Yield dict records from a JSONL file, counting what could not be parsed."""
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    if stats is not None:
        stats["opened"] = stats.get("opened", 0) + 1
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = loads_strict(line)
            except (json.JSONDecodeError, ValueError):
                if stats is not None:
                    stats["unparseable"] = stats.get("unparseable", 0) + 1
                continue
            if isinstance(obj, dict):
                yield obj
            elif stats is not None:
                stats["unparseable"] = stats.get("unparseable", 0) + 1


def transcript_files(main_path: Path) -> List[Tuple[Path, str]]:
    """Locate the session transcript plus any session-scoped child transcripts.

    Current Claude Code versions keep subagent (Task) turns inside the main
    transcript, flagged `isSidechain: true`, so this usually returns a single
    file. Only directories named after *this* session are searched: the
    transcript directory itself is shared by every session in a project, so a
    sibling `subagents/` folder there would bill other sessions' tokens to this
    one.
    """
    result: List[Tuple[Path, str]] = []
    seen = set()

    if main_path.exists():
        result.append((main_path, "main"))
        try:
            seen.add(main_path.resolve())
        except OSError:
            seen.add(main_path)

    session_dir = main_path.parent / main_path.stem
    for directory in (session_dir / "subagents", session_dir / "sidechains"):
        if not directory.is_dir():
            continue
        for child in sorted(directory.rglob("*.jsonl")):
            try:
                resolved = child.resolve()
            except OSError:
                resolved = child
            if resolved in seen:
                continue
            seen.add(resolved)
            result.append((child, "subagent"))
    return result


def extract_usage(files: List[Tuple[Path, str]]) -> Dict[str, Any]:
    by_model: Dict[str, Dict[str, int]] = defaultdict(zero_tokens)
    by_model_subagent: Dict[str, Dict[str, int]] = defaultdict(zero_tokens)
    by_agent_type: Dict[str, Dict[str, int]] = defaultdict(zero_tokens)
    skill_events: List[Tuple[str, Optional[str]]] = []
    timestamps: List[str] = []
    branches: List[str] = []
    cwds: List[str] = []
    versions: List[str] = []
    stats: Dict[str, int] = {"opened": 0, "unparseable": 0}
    subagent_files = 0

    # Deduplication spans every file: Claude Code writes one assistant record
    # per content block of the same API response (same `message.id`, different
    # `apiBlockIndex`) with the usage payload repeated on each, and a sidechain
    # turn can also appear in both the main transcript and a separate child
    # transcript. Either way it is one API response and must be counted once.
    # The usage on those records can differ while a response streams, so each
    # field keeps its largest value across the records (never a sum).
    dedup: Dict[str, Dict[str, Any]] = {}

    # Tool calls are read from every record, not only the one kept for usage:
    # each record carries its own content block, so a `Skill` call is often in
    # a later record than the first. A repeated tool_use id is one call.
    seen_tool_uses = set()

    for index, (path, source) in enumerate(files):
        if source == "subagent":
            subagent_files += 1
        fallback_counter = 0

        for obj in iter_jsonl(path, stats):
            ts = obj.get("timestamp")
            if isinstance(ts, str):
                timestamps.append(ts)
            branch = normalise_branch(obj.get("gitBranch"))
            if branch:
                branches.append(branch)
            if isinstance(obj.get("cwd"), str) and obj["cwd"]:
                cwds.append(obj["cwd"])
            if isinstance(obj.get("version"), str) and obj["version"]:
                versions.append(obj["version"])

            if obj.get("type") != "assistant":
                continue
            message = obj.get("message")
            if not isinstance(message, dict):
                continue

            message_id = message.get("id")
            _collect_skill_calls(obj, message, index, seen_tool_uses, skill_events)

            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue

            request_id = obj.get("requestId") or obj.get("request_id")
            if message_id:
                # Message ids are globally unique, so this also collapses a
                # response that appears in both the main transcript and a
                # separate child transcript.
                key = f"message:{message_id}"
            elif request_id:
                # Without a message id, only collapse within one file: two
                # distinct responses in different files can share a request id,
                # and merging them would silently undercount.
                key = f"file{index}:request:{request_id}"
            else:
                fallback_counter += 1
                key = f"file{index}:line{fallback_counter}"

            # Subagent turns live in the main transcript in current Claude Code
            # versions; `isSidechain` is how they are distinguished. Separate
            # child files (older layouts) count as subagent usage too.
            #
            # First occurrence wins: the main transcript is scanned first, so a
            # main-chain response that is also copied into a child file stays
            # main-chain and keeps the main file's usage payload.
            if key not in dedup:
                dedup[key] = {
                    "obj": obj,
                    "subagent": bool(obj.get("isSidechain")) or source == "subagent",
                    "usage": {field: safe_int(usage.get(field)) for field in TOKEN_FIELDS},
                }
            else:
                kept = dedup[key]["usage"]
                for field in TOKEN_FIELDS:
                    kept[field] = max(kept[field], safe_int(usage.get(field)))

    total_events = 0
    subagent_events = 0
    for entry in dedup.values():
        obj = entry["obj"]
        message = obj.get("message") or {}
        usage = entry["usage"]

        model = str(message.get("model") or obj.get("model") or "unknown")
        if model in SYNTHETIC_MODELS:
            continue

        bucket = by_model[model]
        for field in TOKEN_FIELDS:
            bucket[field] += safe_int(usage.get(field))
        total_events += 1

        if entry["subagent"]:
            sub_bucket = by_model_subagent[model]
            for field in TOKEN_FIELDS:
                sub_bucket[field] += safe_int(usage.get(field))
            subagent_events += 1

            # `attributionAgent` names the subagent type (e.g. "general-purpose",
            # or a custom agent from a plugin like Superpowers) and is written
            # on subagent assistant records. Absent on other Claude Code
            # versions, hence "unknown" rather than dropping the tokens.
            agent_type = clean_label(obj.get("attributionAgent"))
            type_bucket = by_agent_type[agent_type]
            for field in TOKEN_FIELDS:
                type_bucket[field] += safe_int(usage.get(field))

    totals = zero_tokens()
    for values in by_model.values():
        for field in TOKEN_FIELDS:
            totals[field] += values[field]

    subagent_totals = zero_tokens()
    for values in by_model_subagent.values():
        for field in TOKEN_FIELDS:
            subagent_totals[field] += values[field]

    return {
        "by_model": dict(sorted(by_model.items())),
        "totals": totals,
        "api_events": total_events,
        "subagent_by_model": dict(sorted(by_model_subagent.items())),
        "subagent_by_agent_type": dict(sorted(by_agent_type.items())),
        "subagent_totals": subagent_totals,
        "subagent_events": subagent_events,
        "subagent_transcript_files": subagent_files,
        "skill_events": skill_events,
        "transcript_files_read": stats["opened"],
        "unparseable_lines": stats["unparseable"],
        "timestamps": timestamps,
        "branches": branches,
        "cwds": cwds,
        "versions": versions,
    }


def _collect_skill_calls(
    obj: Dict[str, Any],
    message: Dict[str, Any],
    file_index: int,
    seen: set,
    events: List[Tuple[str, Optional[str]]],
) -> None:
    """Log `Skill` tool calls found in one assistant record.

    Skill invocations are logged (name + when), never costed: a `Skill`
    tool_use block marks where a skill's instructions were loaded, not where
    its "work" ends and ordinary conversation resumes, so there is no honest
    boundary to attribute tokens against. See CONTRIBUTING.md.
    """
    content = message.get("content")
    if not isinstance(content, list):
        return
    message_id = message.get("id")
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        if str(block.get("name") or "") != "Skill":
            continue
        skill_input = block.get("input")
        skill_name = skill_input.get("skill") if isinstance(skill_input, dict) else None

        tool_id = block.get("id")
        if isinstance(tool_id, str) and tool_id:
            key: Any = ("tool", tool_id)
        elif message_id:
            # No tool_use id: the same call repeated on another block record of
            # the same message looks identical, so compare its content.
            try:
                key = ("message", str(message_id), json.dumps(skill_input, sort_keys=True))
            except (TypeError, ValueError):
                key = ("message", str(message_id), repr(skill_input))
        else:
            key = None  # nothing to match on; count every occurrence
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        events.append((clean_label(skill_name), obj.get("timestamp")))


def summarise_skill_events(events: List[Tuple[str, Optional[str]]]) -> Dict[str, Dict[str, Any]]:
    """Roll up (skill name, timestamp) pairs into a count + first-seen per skill."""
    by_skill: Dict[str, List[Optional[str]]] = defaultdict(list)
    for name, ts in events:
        by_skill[name].append(ts)

    summary: Dict[str, Dict[str, Any]] = {}
    for name, stamps in sorted(by_skill.items()):
        summary[name] = {
            "count": len(stamps),
            "first_seen": earliest_iso([s for s in stamps if s]),
        }
    return summary


def read_cost_snapshot(session_id: str) -> Optional[Dict[str, Any]]:
    if not session_id:
        return None
    path = ensure_dirs() / "snapshots" / f"{safe_filename(session_id)}.json"
    data = read_json(path)
    return data if isinstance(data, dict) else None


def has_measured_usage(record: Dict[str, Any]) -> bool:
    return bool(record.get("transcript_available", True)) and safe_int(record.get("api_events")) > 0


def merge_records(old: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """Combine an existing record with a newer one for the same session.

    The newer record usually wins (the transcript only grows), but it is not
    automatically better informed: if the transcript has since been rotated or
    cleared, the newer record measures nothing. Measured usage must never be
    overwritten with an unmeasured zero, and a cost captured earlier must
    survive.
    """
    merged = dict(new)

    for field in CARRY_FORWARD_FIELDS:
        if merged.get(field) is None and old.get(field) is not None:
            merged[field] = old[field]

    # A transcript only grows within a session, so a smaller measurement means
    # the newer run saw less of it (rotated, cleared, or unreadable) rather
    # than that usage shrank. Keep the fuller measurement either way.
    old_events = safe_int(old.get("api_events"))
    new_events = safe_int(new.get("api_events"))
    if has_measured_usage(old) and (not has_measured_usage(new) or new_events < old_events):
        for field in USAGE_FIELDS:
            if field in old:
                merged[field] = old[field]
        # Legacy records predate this flag; absence means "measured".
        merged["transcript_available"] = old.get("transcript_available", True)
        merged["usage_measured_at"] = old.get("ended_at")

    started = earliest_iso([old.get("started_at"), merged.get("started_at")])
    if started:
        merged["started_at"] = started

    return merged


# On Windows the rename fails while another process (an editor, a sync
# client, a virus scanner) has the file open. Such holds are usually brief.
REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4)


def _write_lines(path: Path, lines: List[str]) -> None:
    """Rewrite `path` atomically; raise OSError if it cannot be replaced."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        for delay in REPLACE_RETRY_DELAYS + (None,):
            try:
                os.replace(str(tmp), str(path))
                break
            except OSError:
                if delay is None:
                    raise
                time.sleep(delay)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    """Make the rename durable where the platform supports it."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fingerprint(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


def _append_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def upsert_jsonl(path: Path, record: Dict[str, Any]) -> None:
    """Keep one record per session id, replacing any earlier record.

    `SessionEnd` can fire more than once for the same session (for example on
    `/clear` and again on exit). Skipping the later record would keep the
    earlier, less complete one; this replaces it in place instead.

    The rewrite is serialised with a lock file, because several sessions can
    end at the same moment and an unsynchronised read-modify-write drops
    records. If the lock cannot be taken, or the file cannot be replaced
    (on Windows while another process has it open), the record is appended
    instead — a duplicate is collapsed on the next write, whereas a lost
    record is gone for good. Lines that this tracker cannot parse are preserved
    verbatim rather than silently dropped by the rewrite.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = dump_json(record)
    session_id = record.get("session_id")

    with FileLock(path) as lock:
        if not lock.acquired or not path.exists():
            _append_line(path, line)
            return

        for _ in range(3):
            before = _fingerprint(path)
            try:
                raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                break

            # Every earlier row for this session (a lock-less append can leave
            # more than one) is folded through merge_records in file order, then
            # the new record, and the result takes the first row's place. A
            # later row may be the fuller one or the one holding a captured cost.
            output: List[str] = []
            previous: List[Dict[str, Any]] = []
            slot: Optional[int] = None
            for raw in raw_lines:
                if not raw.strip():
                    continue
                try:
                    obj = loads_strict(raw)
                except (json.JSONDecodeError, ValueError):
                    output.append(raw)  # not ours to delete
                    continue
                if not isinstance(obj, dict):
                    output.append(raw)
                    continue
                if session_id is not None and obj.get("session_id") == session_id:
                    if slot is None:
                        slot = len(output)
                        output.append(line)
                    previous.append(obj)
                else:
                    output.append(raw)

            if slot is None:
                output.append(line)
            else:
                merged = previous[0]
                for later in previous[1:] + [record]:
                    merged = merge_records(merged, later)
                try:
                    output[slot] = dump_json(merged)
                except ValueError:
                    pass  # merge produced unwritable values; keep the new record

            # Someone without the lock may have appended between the read and
            # here (the append fallback). Retry rather than dropping their line.
            if _fingerprint(path) != before:
                continue

            try:
                _write_lines(path, output)
            except OSError:
                break  # append below, so the record is never lost
            return

        _append_line(path, line)


def render_session_md(record: Dict[str, Any]) -> str:
    cost = safe_float(record.get("estimated_cost_usd"))
    if cost is None:
        cost_text = "Unavailable (cost capture not enabled or no snapshot observed)"
    else:
        cost_text = f"${cost:.4f} (Claude Code client-side estimate)"

    lines = [
        "# Claude Code Session",
        "",
        f"- Session: `{record.get('session_id') or 'unknown'}`",
        f"- Project: `{record.get('project') or 'unknown'}`",
        f"- Working directory: `{record.get('cwd') or 'unknown'}`",
        f"- Branch: `{record.get('git_branch') or 'unknown'}`",
        f"- Started: `{record.get('started_at') or 'unknown'}`",
        f"- Ended: `{record.get('ended_at') or 'unknown'}`",
        f"- End reason: `{record.get('end_reason') or 'unknown'}`",
        f"- Claude Code version: `{record.get('claude_code_version') or 'unknown'}`",
        f"- Estimated cost: {cost_text}",
        "",
    ]

    if not record.get("transcript_available", True):
        lines += [
            "## Token usage",
            "",
            "**Unavailable.** No readable transcript was found for this session, so",
            "token usage could not be measured. This is not the same as zero usage.",
            "",
        ]
        return "\n".join(lines + _md_notes(record))

    lines += [
        "## Token usage",
        "",
        "| Model | Input | Output | Cache write | Cache read |",
        "|---|---:|---:|---:|---:|",
    ]
    models = record.get("models")
    models = models if isinstance(models, dict) else {}
    if models:
        for model, usage in models.items():
            usage = usage if isinstance(usage, dict) else {}
            lines.append(
                f"| `{model}` | {fmt_int(safe_int(usage.get('input_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('output_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('cache_creation_input_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('cache_read_input_tokens')))} |"
            )
    else:
        lines.append("| _no assistant usage records found_ | 0 | 0 | 0 | 0 |")

    totals = record.get("tokens") if isinstance(record.get("tokens"), dict) else {}
    sub_totals = record.get("subagent_tokens") if isinstance(record.get("subagent_tokens"), dict) else {}
    lines += [
        "",
        "## Totals",
        "",
        f"- Input: {fmt_int(safe_int(totals.get('input_tokens')))}",
        f"- Output: {fmt_int(safe_int(totals.get('output_tokens')))}",
        f"- Cache write: {fmt_int(safe_int(totals.get('cache_creation_input_tokens')))}",
        f"- Cache read: {fmt_int(safe_int(totals.get('cache_read_input_tokens')))}",
        f"- API usage events: {safe_int(record.get('api_events'))}",
        "",
        "## Subagents",
        "",
        f"- Subagent API usage events: {safe_int(record.get('subagent_events'))}",
        f"- Subagent input: {fmt_int(safe_int(sub_totals.get('input_tokens')))}",
        f"- Subagent output: {fmt_int(safe_int(sub_totals.get('output_tokens')))}",
        f"- Subagent cache read: {fmt_int(safe_int(sub_totals.get('cache_read_input_tokens')))}",
        f"- Separate subagent transcript files: {safe_int(record.get('subagent_transcript_files'))}",
        "",
        "_Subagent usage is included in the totals above, not additional to them._",
        "",
    ]

    agent_types = record.get("subagent_agent_types")
    agent_types = agent_types if isinstance(agent_types, dict) else {}
    if agent_types:
        lines += [
            "### By agent type",
            "",
            "| Agent type | Input | Output | Cache write | Cache read |",
            "|---|---:|---:|---:|---:|",
        ]
        for agent_type, usage in sorted(agent_types.items()):
            usage = usage if isinstance(usage, dict) else {}
            lines.append(
                f"| `{agent_type}` | {fmt_int(safe_int(usage.get('input_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('output_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('cache_creation_input_tokens')))} | "
                f"{fmt_int(safe_int(usage.get('cache_read_input_tokens')))} |"
            )
        lines.append("")

    skills = record.get("skills_invoked")
    skills = skills if isinstance(skills, dict) else {}
    if skills:
        lines += [
            "## Skills invoked",
            "",
            "| Skill | Count | First invoked |",
            "|---|---:|---|",
        ]
        for name, info in sorted(skills.items()):
            info = info if isinstance(info, dict) else {}
            lines.append(
                f"| `{name}` | {safe_int(info.get('count'))} | "
                f"{info.get('first_seen') or 'unknown'} |"
            )
        lines += [
            "",
            "_Invocation count only — token cost is not attributed to individual"
            " skills. A `Skill` call marks where its instructions were loaded, not"
            " where its work ends, so there is no honest way to bound its cost._",
            "",
        ]

    return "\n".join(lines + _md_notes(record))


def _md_notes(record: Dict[str, Any]) -> List[str]:
    notes = [
        "## Notes",
        "",
        "- Token totals are deduplicated by message ID (falling back to request ID).",
        "- Subagent usage is identified by the transcript's `isSidechain` flag and is",
        "  best-effort, because transcript behaviour can vary by Claude Code version.",
        "- Agent type, from `attributionAgent`, is reported as `unknown` on Claude Code",
        "  versions that do not write that field.",
        "- Estimated cost, when present, comes from Claude Code status-line telemetry",
        "  and may differ from actual billing.",
    ]
    bad_lines = safe_int(record.get("unparseable_transcript_lines"))
    if bad_lines:
        notes.append(
            f"- **{bad_lines} transcript line(s) could not be parsed**, so these totals"
            " may be incomplete."
        )
    if record.get("usage_measured_at"):
        notes.append(
            "- Usage figures were measured at "
            f"`{record['usage_measured_at']}`; a later session-end event found no"
            " readable transcript and did not overwrite them."
        )
    notes.append("")
    return notes


def build_record(event: Dict[str, Any]) -> Dict[str, Any]:
    transcript_raw = str(event.get("transcript_path") or "")
    transcript = Path(transcript_raw).expanduser() if transcript_raw else None

    session_id = str(event.get("session_id") or "").strip()
    if not session_id:
        # Never let several unidentified sessions share one identity: they would
        # overwrite each other on upsert and collide in the sessions/ folder.
        stem = transcript.stem if transcript else ""
        session_id = f"unknown-{stem or uuid.uuid4().hex[:12]}"

    files = transcript_files(transcript) if transcript else []
    usage = extract_usage(files)

    snapshot = read_cost_snapshot(session_id) or {}
    cost_data = snapshot.get("cost") if isinstance(snapshot.get("cost"), dict) else {}

    ended_at = datetime.now(timezone.utc).isoformat()
    started_at = earliest_iso(usage["timestamps"])
    last_activity_at = latest_iso(usage["timestamps"])

    cwd = str(event.get("cwd") or "")
    if not cwd and usage["cwds"]:
        cwd = usage["cwds"][-1]

    branch = usage["branches"][-1] if usage["branches"] else None
    if not branch:
        branch = normalise_branch(read_git_branch(cwd))

    version = usage["versions"][-1] if usage["versions"] else snapshot.get("version")
    model_info = snapshot.get("model") if isinstance(snapshot.get("model"), dict) else {}

    return {
        "tracker_version": TRACKER_VERSION,
        "session_id": session_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "last_activity_at": last_activity_at,
        "project": project_name(cwd),
        "cwd": cwd,
        "git_branch": branch,
        "end_reason": event.get("reason"),
        "transcript_available": usage["transcript_files_read"] > 0,
        "unparseable_transcript_lines": usage["unparseable_lines"],
        "models": usage["by_model"],
        "tokens": usage["totals"],
        "api_events": usage["api_events"],
        "subagent_models": usage["subagent_by_model"],
        "subagent_agent_types": usage["subagent_by_agent_type"],
        "subagent_tokens": usage["subagent_totals"],
        "subagent_events": usage["subagent_events"],
        "subagent_transcript_files": usage["subagent_transcript_files"],
        "skills_invoked": summarise_skill_events(usage["skill_events"]),
        "estimated_cost_usd": safe_float(cost_data.get("total_cost_usd")),
        "duration_ms": opt_int(cost_data.get("total_duration_ms")),
        "lines_added": opt_int(cost_data.get("total_lines_added")),
        "lines_removed": opt_int(cost_data.get("total_lines_removed")),
        "claude_code_version": version,
        "last_observed_model": model_info.get("id") or None,
    }


def main() -> int:
    try:
        event = read_stdin_json()
    except Exception:
        return 0
    if not isinstance(event, dict):
        return 0

    try:
        record = build_record(event)
        home = ensure_dirs()
        upsert_jsonl(home / "usage.jsonl", record)

        date_part = str(record["ended_at"])[:10]
        md_name = f"{date_part}-{compact_session_id(record['session_id'])}.md"
        (home / "sessions" / md_name).write_text(
            render_session_md(record), encoding="utf-8"
        )
    except Exception as exc:  # never break the user's session teardown
        print(f"usage-tracker: failed to record session: {exc}", file=sys.stderr)
        return 0

    # Rebuild the aggregate report in-process to avoid shell/platform assumptions.
    try:
        from report import build_report
        build_report()
    except Exception as exc:
        print(f"usage-tracker: failed to rebuild report: {exc}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
