from __future__ import annotations

import json
import math
import os
import random
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

TRACKER_VERSION = "0.3.0"

def tracker_home() -> Path:
    override = os.environ.get("CLAUDE_USAGE_TRACKER_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude" / "usage-tracker"


def ensure_dirs() -> Path:
    home = tracker_home()
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "snapshots").mkdir(parents=True, exist_ok=True)
    return home


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {name}")


def loads_strict(text: str) -> Any:
    """json.loads that refuses NaN/Infinity/-Infinity.

    Files written by older versions (or by anything else) can contain bare
    `Infinity`, which is not valid JSON. Reading it back as a float poisons
    every later write, so such input is rejected at the boundary instead.
    """
    return json.loads(text, parse_constant=_reject_constant)


def read_stdin_json() -> Any:
    """Parse the JSON event Claude Code writes to a hook's stdin.

    Claude Code sends UTF-8, but text-mode stdin decodes with the locale's code
    page on Windows, which garbles non-ASCII paths. The raw bytes are decoded
    as UTF-8 instead (a leading byte order mark is ignored). A stream without
    a byte buffer, such as a replaced test stream, is read as text.
    """
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        text = buffer.read().decode("utf-8-sig")
    else:
        text = sys.stdin.read()
        if text.startswith("\ufeff"):
            text = text[1:]
    return json.loads(text)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return loads_strict(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return default


def dump_json(data: Any, **kwargs: Any) -> str:
    """json.dumps that refuses NaN/Infinity.

    `json.dumps` happily writes bare `Infinity`, which is not valid JSON and
    breaks every other reader of these files (including this tracker's own,
    which then raises OverflowError on int()).
    """
    kwargs.setdefault("sort_keys", True)
    return json.dumps(data, allow_nan=False, **kwargs)


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name: the status line can be rendered by several Claude Code
    # processes at once, and a shared "<name>.tmp" path lets one replace()
    # clobber another mid-write.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(dump_json(data, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except (OSError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


class FileLock:
    """Best-effort cross-platform advisory lock for read-modify-write files.

    `usage.jsonl` is rewritten in place, so two hooks finishing at once (several
    windows closing, or `/clear` racing an exit) could otherwise drop records.
    `acquired` is False if the lock could not be taken in time; callers must
    then fall back to something that is safe without the lock.

    The lock file holds a unique token, and a holder only ever removes a lock
    file that still carries its own token — otherwise a stale reclaim by one
    process would let its owner delete a third process's lock. Reclaiming a
    stale lock is done by renaming it, which exactly one racer can win.
    """

    def __init__(self, target: Path, timeout: float = 5.0, stale_after: float = 120.0) -> None:
        self.path = target.with_name(target.name + ".lock")
        self.timeout = timeout
        self.stale_after = stale_after
        self.acquired = False
        self.token = f"{os.getpid()}:{uuid.uuid4().hex}"

    def _reclaim_if_stale(self) -> bool:
        """Return True if a stale lock was removed and acquisition can retry."""
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return True  # vanished; retry
        # A negative age means the clock or the file's mtime is skewed (laptop
        # resume, container clock, restored backup). Treat a wildly future
        # mtime as stale too, or the lock would never expire.
        if -self.stale_after <= age <= self.stale_after:
            return False
        victim = self.path.with_name(f"{self.path.name}.stale-{uuid.uuid4().hex[:8]}")
        try:
            os.replace(str(self.path), str(victim))
        except OSError:
            return False  # another process won the reclaim
        try:
            victim.unlink()
        except OSError:
            pass
        return True

    def __enter__(self) -> "FileLock":
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, self.token.encode("ascii", "replace"))
                finally:
                    os.close(fd)
                self.acquired = True
                return self
            except FileExistsError:
                if self._reclaim_if_stale():
                    continue
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.01 + random.random() * 0.03)
            except OSError:
                return self

    def __exit__(self, *exc: Any) -> None:
        if not self.acquired:
            return
        self.acquired = False
        try:
            owner = self.path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return
        if owner != self.token:
            return  # someone reclaimed it; not ours to remove
        try:
            self.path.unlink()
        except OSError:
            pass


def is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def safe_int(value: Any) -> int:
    """Coerce to int, treating anything unusable (incl. inf/NaN) as 0."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(number):
        return 0
    try:
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return 0


def safe_float(value: Any) -> Optional[float]:
    """Coerce to float, returning None for anything unusable or non-finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def opt_int(value: Any) -> Optional[int]:
    """Coerce to int, preserving the difference between absent and zero.

    `safe_int(x) or None` collapses a real 0 (e.g. "no lines added") into
    None, which downstream renders as "unknown". This keeps 0 as 0.
    """
    number = safe_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return None


_ISO_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})"
    r"[Tt ](?P<hour>\d{2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"(?:[.,](?P<frac>\d+))?"
    r"(?P<tz>[Zz]|[+-]\d{2}:?\d{2})?$"
)


def parse_iso(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp into an aware datetime (UTC assumed).

    Python 3.9/3.10's `fromisoformat` only accepts 3- or 6-digit fractional
    seconds and rejects a `Z` suffix, so the string is normalised first. Naive
    values are treated as UTC so sorting and comparison never raise on mixed
    input.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()

    match = _ISO_RE.match(text)
    if match:
        parts = match.groupdict()
        frac = (parts["frac"] or "")[:6].ljust(6, "0")
        tz = parts["tz"] or "+00:00"
        if tz in ("Z", "z"):
            tz = "+00:00"
        elif ":" not in tz:
            tz = f"{tz[:3]}:{tz[3:]}"
        text = (
            f"{parts['date']}T{parts['hour']}:{parts['minute']}:"
            f"{parts['second'] or '00'}.{frac}{tz}"
        )

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def earliest_iso(values) -> Optional[str]:
    """Earliest timestamp from an iterable, compared as instants not strings.

    Lexicographic ordering is wrong as soon as offsets differ:
    "2026-09-10T01:00:00+05:30" sorts after "2026-09-10T00:00:00Z" but
    happens earlier.
    """
    parsed = [(dt, raw) for raw, dt in ((v, parse_iso(v)) for v in values) if dt]
    if not parsed:
        return None
    return min(parsed, key=lambda item: item[0])[1]


def latest_iso(values) -> Optional[str]:
    parsed = [(dt, raw) for raw, dt in ((v, parse_iso(v)) for v in values) if dt]
    if not parsed:
        return None
    return max(parsed, key=lambda item: item[0])[1]


def fmt_int(value: int) -> str:
    return f"{value:,}"


def project_name(cwd: str) -> str:
    if not cwd:
        return "unknown"
    return Path(cwd).name or cwd


def safe_filename(text: str, limit: int = 96) -> str:
    """Filesystem-safe stem for an untrusted id.

    Used by both the snapshot writer and reader, so it must stay stable: a
    change here orphans existing snapshots.
    """
    value = str(text or "unknown")
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in value)
    cleaned = cleaned.lstrip(".") or "unknown"
    return cleaned[:limit]


def compact_session_id(session_id: str) -> str:
    text = session_id or "unknown"
    # Keep filenames tame without collapsing distinct ids onto one another.
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in text)
    return safe[:32]


def read_git_branch(cwd: str) -> Optional[str]:
    """Fallback only: transcripts already carry `gitBranch` per record."""
    import subprocess
    if not cwd:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "branch", "--show-current"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        branch = result.stdout.strip()
        return branch or None
    except Exception:
        return None


def normalise_branch(value: Any) -> Optional[str]:
    """Drop placeholder branch values Claude Code writes for detached HEAD."""
    if not isinstance(value, str):
        return None
    branch = value.strip()
    if not branch or branch in {"HEAD", "unknown"}:
        return None
    return branch
