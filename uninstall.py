#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


CLAUDE = Path.home() / ".claude"
INSTALL_HOME = CLAUDE / "usage-tracker"
SKILL_DST = CLAUDE / "skills" / "usage-stats"
SETTINGS = CLAUDE / "settings.json"

HOOK_MARKER = "usage-tracker"


def is_our_command(command: Any, script: str) -> bool:
    """Match only this tracker's own scripts.

    A looser match would delete a user's unrelated hook whose command happens
    to contain the word "usage-tracker".
    """
    text = str(command or "").replace("\\", "/")
    return HOOK_MARKER in text and script in text


def backup_settings() -> Optional[Path]:
    """Copy settings.json aside, never overwriting an earlier backup."""
    if not SETTINGS.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for attempt in range(1000):
        suffix = f"-{attempt}" if attempt else ""
        target = SETTINGS.with_name(f"settings.json.backup-{stamp}{suffix}")
        try:
            with SETTINGS.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
        except FileExistsError:
            continue
        shutil.copystat(SETTINGS, target)
        return target
    raise SystemExit(f"Could not create a unique backup of {SETTINGS}; refusing to modify it.")


def write_settings(settings: dict) -> None:
    tmp = SETTINGS.with_name(f"settings.json.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(settings, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(SETTINGS)


def restore_statusline(settings: dict) -> None:
    saved = INSTALL_HOME / "previous-statusline.json"
    if not saved.exists():
        return
    try:
        previous = json.loads(saved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous = None
    # Restore whatever was saved, even a shape we would not have written
    # ourselves: it was the user's configuration, not ours to normalise.
    if previous not in (None, {}, ""):
        settings["statusLine"] = previous
        print("Restored your previous status line.")
    else:
        print(f"Could not read the saved status line at {saved}; left it in place.")
        return
    try:
        saved.unlink()
    except OSError:
        pass


def clean_settings() -> bool:
    """Remove our hook and status line. Returns False if settings were left alone."""
    if not SETTINGS.exists():
        return True

    try:
        settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(f"Warning: {SETTINGS} is not valid JSON. Left unchanged -- remove the")
        print("         usage-tracker SessionEnd hook and statusLine entries by hand.")
        return False

    if not isinstance(settings, dict):
        print(f"Warning: {SETTINGS} does not contain a JSON object. Left unchanged.")
        return False

    backup_settings()

    hooks = settings.get("hooks")
    if isinstance(hooks, dict):
        entries = hooks.get("SessionEnd")
        if isinstance(entries, list):
            kept = []
            for entry in entries:
                hook_list = entry.get("hooks") if isinstance(entry, dict) else None
                if not isinstance(hook_list, list):
                    hook_list = []
                remaining = [
                    hook for hook in hook_list
                    if not (isinstance(hook, dict)
                            and is_our_command(hook.get("command"), "session_end.py"))
                ]
                if not hook_list:
                    kept.append(entry)          # nothing of ours to remove
                elif remaining:
                    # Only drop our hook, never a user's hook sharing the entry.
                    if isinstance(entry, dict):
                        entry["hooks"] = remaining
                    kept.append(entry)
            if kept:
                hooks["SessionEnd"] = kept
            else:
                hooks.pop("SessionEnd", None)
        if not hooks:
            settings.pop("hooks", None)

    status = settings.get("statusLine")
    if isinstance(status, dict) and is_our_command(status.get("command"), "statusline_capture.py"):
        settings.pop("statusLine", None)
        restore_statusline(settings)

    write_settings(settings)
    return True


def main() -> int:
    if SKILL_DST.exists():
        shutil.rmtree(SKILL_DST)

    settings_clean = clean_settings()

    # Preserve historical data; only remove executable scripts.
    bin_dir = INSTALL_HOME / "bin"
    if bin_dir.exists():
        shutil.rmtree(bin_dir)

    if settings_clean:
        print("Uninstalled hooks and skill.")
    else:
        print("Removed the skill and tracker scripts, but left settings.json untouched.")
    print(f"Usage history preserved at: {INSTALL_HOME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
