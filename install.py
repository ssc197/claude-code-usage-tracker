#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT = Path(__file__).resolve().parent
CLAUDE = Path.home() / ".claude"
INSTALL_HOME = CLAUDE / "usage-tracker"
BIN = INSTALL_HOME / "bin"
SKILL_DST = CLAUDE / "skills" / "usage-stats"
SETTINGS = CLAUDE / "settings.json"

SCRIPTS = ("common.py", "session_end.py", "statusline_capture.py", "report.py")

# Identify our own entries precisely. Matching a looser substring (such as
# "usage-tracker" alone) would rewrite or delete a user's unrelated hook whose
# command happens to contain the same word.
HOOK_MARKER = "usage-tracker"


def is_our_command(command: Any, script: str) -> bool:
    text = str(command or "").replace("\\", "/")
    return HOOK_MARKER in text and script in text


def python_command(script: Path) -> str:
    # Quoted absolute paths work on macOS/Linux and current Claude Code Windows shells.
    return f'"{sys.executable}" "{script}"'


def load_settings() -> Dict[str, Any]:
    if not SETTINGS.exists():
        return {}
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise SystemExit(f"Cannot modify invalid JSON: {SETTINGS}")
    if not isinstance(data, dict):
        raise SystemExit(f"Expected a JSON object in {SETTINGS}; refusing to overwrite it.")
    return data


def validate_settings(settings: Dict[str, Any]) -> None:
    """Check and normalise before anything is copied.

    An explicit `null` means "unset", so it is dropped rather than refused;
    any other unexpected shape aborts the install before files are written.
    """
    if "hooks" in settings:
        if settings["hooks"] is None:
            settings.pop("hooks")
        elif not isinstance(settings["hooks"], dict):
            raise SystemExit(f"Unexpected 'hooks' value in {SETTINGS}; refusing to modify it.")

    hooks = settings.get("hooks")
    if isinstance(hooks, dict) and "SessionEnd" in hooks:
        if hooks["SessionEnd"] is None:
            hooks.pop("SessionEnd")
        elif not isinstance(hooks["SessionEnd"], list):
            raise SystemExit(
                f"Unexpected 'hooks.SessionEnd' value in {SETTINGS}; refusing to modify it."
            )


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


def write_settings(settings: Dict[str, Any]) -> None:
    tmp = SETTINGS.with_name(f"settings.json.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(settings, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(SETTINGS)


def add_session_end_hook(settings: Dict[str, Any]) -> None:
    hooks = settings.setdefault("hooks", {})
    entries: List[Any] = hooks.setdefault("SessionEnd", [])
    command = python_command(BIN / "session_end.py")

    # Reinstalling must refresh the command (the Python interpreter path or the
    # install location may have changed). Returning early on a match would
    # leave a stale command pointing at an interpreter that no longer exists.
    replaced = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        hook_list = entry.get("hooks")
        if not isinstance(hook_list, list):
            continue
        for hook in hook_list:
            if isinstance(hook, dict) and is_our_command(hook.get("command"), "session_end.py"):
                hook["type"] = "command"
                hook["command"] = command
                hook.setdefault("timeout", 20)
                replaced = True

    if replaced:
        return

    entries.append({
        "hooks": [{
            "type": "command",
            "command": command,
            "timeout": 20
        }]
    })


def enable_statusline(settings: Dict[str, Any]) -> None:
    command = python_command(BIN / "statusline_capture.py")

    # Claude Code supports a single statusLine command, so enabling capture
    # displaces whatever the user had. Remember it so uninstall can put it
    # back instead of leaving them with no status line at all. This is
    # refreshed on every install: the user may have set a new status line
    # since the last one was saved.
    existing = settings.get("statusLine")
    if existing is not None and not is_our_command(
        existing.get("command") if isinstance(existing, dict) else existing,
        "statusline_capture.py",
    ):
        saved = INSTALL_HOME / "previous-statusline.json"
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        print(f"Saved your previous status line to {saved} (restored on uninstall).")

    settings["statusLine"] = {
        "type": "command",
        "command": command
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--enable-cost-capture",
        action="store_true",
        help="Install a status-line capture command for Claude Code's client-side estimated cost.",
    )
    args = parser.parse_args()

    skill_src = ROOT / "skill" / "usage-stats"
    tracker_src = ROOT / "tracker"

    missing = [str(p) for p in [skill_src, *(tracker_src / n for n in SCRIPTS)] if not p.exists()]
    if missing:
        raise SystemExit(
            "Cannot install: expected files are missing from the repository:\n  "
            + "\n  ".join(missing)
            + "\nRun this script from a full checkout of the repository."
        )

    # Read and validate settings before copying anything, so a refusal cannot
    # leave a half-installed tree behind.
    settings = load_settings()
    validate_settings(settings)

    CLAUDE.mkdir(parents=True, exist_ok=True)
    BIN.mkdir(parents=True, exist_ok=True)
    SKILL_DST.parent.mkdir(parents=True, exist_ok=True)

    if SKILL_DST.exists():
        shutil.rmtree(SKILL_DST)
    shutil.copytree(skill_src, SKILL_DST)

    for name in SCRIPTS:
        shutil.copy2(tracker_src / name, BIN / name)

    backup_settings()
    add_session_end_hook(settings)

    if args.enable_cost_capture:
        existing = settings.get("statusLine")
        if existing is not None and not is_our_command(
            existing.get("command") if isinstance(existing, dict) else existing,
            "statusline_capture.py",
        ):
            print("Warning: replacing an existing Claude Code statusLine configuration.")
        enable_statusline(settings)

    write_settings(settings)

    (INSTALL_HOME / "sessions").mkdir(parents=True, exist_ok=True)
    (INSTALL_HOME / "snapshots").mkdir(parents=True, exist_ok=True)

    print("Installed Claude Code Usage Tracker.")
    print(f"Skill: {SKILL_DST}")
    print(f"Data:  {INSTALL_HOME}")
    print(f"Hook:  {SETTINGS}")
    if not args.enable_cost_capture:
        print("Cost capture is disabled. Re-run with --enable-cost-capture to enable it.")
    print("Restart Claude Code before testing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
