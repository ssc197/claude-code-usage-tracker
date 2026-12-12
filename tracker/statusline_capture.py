#!/usr/bin/env python3
"""Status-line command that both prints a compact line and snapshots cost.

Claude Code renders the status line very frequently, so this script must stay
cheap: it writes a trimmed snapshot only when something billable actually
changed, and it never lets a snapshot failure stop the status line printing.
"""
from __future__ import annotations

import math
import os
import sys
import time
from typing import Any, Dict, Optional

from common import (
    ensure_dirs,
    read_json,
    read_stdin_json,
    safe_filename,
    safe_float,
    safe_int,
    write_json_atomic,
)

# Cumulative counters: a later render must never lower them (a resumed or
# freshly attached session can report a smaller value for a moment).
MONOTONIC_COST_FIELDS = (
    "total_cost_usd",
    "total_duration_ms",
    "total_api_duration_ms",
    "total_lines_added",
    "total_lines_removed",
)

# Fields worth an immediate write. `total_duration_ms` deliberately is not one:
# it ticks on essentially every render, so treating it as significant would
# defeat the throttle entirely. It still gets refreshed on the next write.
SIGNIFICANT_COST_FIELDS = (
    "total_cost_usd",
    "total_lines_added",
    "total_lines_removed",
)

DEFAULT_MIN_INTERVAL_SECONDS = 5.0


def min_interval() -> float:
    raw = os.environ.get("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL")
    value = safe_float(raw) if raw else None
    return value if value is not None and value >= 0 else DEFAULT_MIN_INTERVAL_SECONDS


def trim(data: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only the fields the session-end hook needs.

    Non-finite numbers are dropped: `json.dumps` would write bare `Infinity`,
    which is invalid JSON and poisons every later read of the snapshot.
    """
    def sub(key: str) -> Dict[str, Any]:
        value = data.get(key)
        return finite_only(value) if isinstance(value, dict) else {}

    return {
        "session_id": str(data.get("session_id") or ""),
        "version": data.get("version"),
        "model": sub("model"),
        "cost": sub("cost"),
        "context_window": sub("context_window"),
        "updated_at": time.time(),
    }


def finite_only(value: Any) -> Any:
    """Recursively drop non-finite floats, at any depth."""
    if isinstance(value, dict):
        return {k: finite_only(v) for k, v in value.items()
                if not (isinstance(v, float) and not math.isfinite(v))}
    if isinstance(value, list):
        return [finite_only(v) for v in value
                if not (isinstance(v, float) and not math.isfinite(v))]
    return value


def significant(cost: Any) -> tuple:
    cost = cost if isinstance(cost, dict) else {}
    return tuple(safe_float(cost.get(field)) for field in SIGNIFICANT_COST_FIELDS)


def merge(previous: Optional[Dict[str, Any]], current: Dict[str, Any]) -> Dict[str, Any]:
    """Merge a new snapshot over the stored one without losing information.

    A render that omits `cost` (or reports a lower cumulative value) must not
    erase a cost that was already captured.
    """
    if not isinstance(previous, dict):
        return current

    merged = dict(current)
    for key in ("version", "model", "context_window"):
        if not merged.get(key) and previous.get(key):
            merged[key] = previous[key]

    # The stored snapshot may predate this version and contain values that
    # cannot be written back out (a bare Infinity, say), so it is sanitised too.
    old_cost = finite_only(previous.get("cost")) if isinstance(previous.get("cost"), dict) else {}
    new_cost = dict(merged.get("cost") or {})
    for key, old_value in old_cost.items():
        if key not in new_cost or new_cost.get(key) is None:
            new_cost[key] = old_value
    for field in MONOTONIC_COST_FIELDS:
        old_number = safe_float(old_cost.get(field))
        new_number = safe_float(new_cost.get(field))
        if old_number is not None and (new_number is None or new_number < old_number):
            new_cost[field] = old_cost[field]
    merged["cost"] = new_cost
    return merged


def changed(previous: Optional[Dict[str, Any]], candidate: Dict[str, Any]) -> bool:
    if not isinstance(previous, dict):
        return True
    for key in ("session_id", "version", "model", "cost", "context_window"):
        if previous.get(key) != candidate.get(key):
            return True
    return False


def maybe_write(data: Dict[str, Any]) -> None:
    session_id = str(data.get("session_id") or "")
    if not session_id:
        return

    path = ensure_dirs() / "snapshots" / f"{safe_filename(session_id)}.json"
    previous = read_json(path)
    previous = previous if isinstance(previous, dict) else None

    candidate = merge(previous, trim(data))

    if not changed(previous, candidate):
        return

    # Even when something changed, do not rewrite more often than the minimum
    # interval unless the captured cost (or line counts) actually moved.
    # Context percentage, model name and elapsed time churn on every render.
    interval = min_interval()
    if previous is not None and interval > 0:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            age = interval + 1
        if age < interval and significant(previous.get("cost")) == significant(candidate.get("cost")):
            return

    write_json_atomic(path, candidate)


def render(data: Dict[str, Any]) -> str:
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
    context = data.get("context_window") if isinstance(data.get("context_window"), dict) else {}

    model_name = model.get("display_name") or model.get("id") or "Claude"
    total_cost = safe_float(cost.get("total_cost_usd"))
    minutes = safe_int(cost.get("total_duration_ms")) // 60000
    pct = safe_float(context.get("used_percentage"))

    cost_text = f"${total_cost:.2f}" if total_cost is not None else "$?"
    pct_text = f"{round(pct)}%" if pct is not None else "?%"
    return f"[{model_name}] {cost_text} | {minutes}m | ctx {pct_text}"


def main() -> int:
    try:
        data = read_stdin_json()
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0

    try:
        maybe_write(data)
    except Exception:
        # The status line must render even if the snapshot cannot be written.
        pass

    try:
        print(render(data))
    except Exception:
        print("[Claude]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
