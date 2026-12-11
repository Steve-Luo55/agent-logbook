#!/usr/bin/env python3
"""Manage user-scope hooks for Agent Session Logger."""

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from session_logger import NATIVE_EVENTS, atomic_write, file_lock, safe_dir, timestamp


CONFIG = {
    "agy": (None, ".gemini/config", "hooks.json"),
    "codex": ("CODEX_HOME", ".codex", "hooks.json"),
    "claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json"),
    "gemini": ("GEMINI_CLI_HOME", ".gemini", "settings.json"),
}
OWNED_SCRIPT = "agent-session-logger.py"
AGY_GROUP = "agent-session-logger"
SCRIPT_HEADER = "# Managed runtime for agent-session-logger."
MODERN_CLAUDE_EVENTS = {"PostToolUseFailure", "StopFailure", "Interrupt"}


def configured_events(harness, modern_claude):
    events = NATIVE_EVENTS[harness]
    if harness == "claude" and not modern_claude:
        return tuple(event for event in events if event not in MODERN_CLAUDE_EVENTS)
    return events


def harness_home(harness):
    variable, default, _ = CONFIG[harness]
    value = os.environ.get(variable) if variable else None
    if harness == "gemini" and value:
        # Gemini's custom home is the parent of the .gemini folder.
        return Path(value).expanduser() / default
    return Path(value).expanduser() if value else Path.home() / default


def ours(handler, harness, script):
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    try:
        parts = shlex.split(handler.get("command") or "")
    except (AttributeError, TypeError, ValueError):
        return False
    return len(parts) == 4 and parts[1:] == [str(script), "hook", harness]


def merge_hooks(config, harness, script, events, install):
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("The existing hooks value must be an object")
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        kept = []
        changed = False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept.append(group)
                continue
            filtered = [handler for handler in group["hooks"] if not ours(handler, harness, script)]
            if len(filtered) == len(group["hooks"]):
                kept.append(group)
                continue
            changed = True
            if filtered:
                kept.append(dict(group, hooks=filtered))
        if changed:
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if install:
        command = shlex.join([sys.executable, str(script), "hook", harness])
        for event in events:
            handler = {"type": "command", "command": command, "timeout": 10}
            if harness == "gemini":
                handler.update(name=f"agent-session-logger-{event}", timeout=10000)
            if harness == "codex" and event == "Interrupt":
                handler["timeout"] = 3
            groups = hooks.setdefault(event, [])
            if not isinstance(groups, list):
                raise ValueError(f"Existing {event} hook must be an array")
            groups.append({"hooks": [handler]})
        config["hooks"] = hooks
    elif not hooks:
        config.pop("hooks", None)


def agy_handlers(event, group):
    entries = group.get(event)
    if not isinstance(entries, list):
        return []
    if event != "PostToolUse":
        return entries
    return [handler for entry in entries if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
            for handler in entry["hooks"]]


def merge_agy_hooks(config, script, events, install):
    group = config.get(AGY_GROUP)
    if AGY_GROUP in config:
        if not isinstance(group, dict) or not any(agy_handlers(event, group) for event in events):
            raise ValueError(f"Existing {AGY_GROUP} group belongs to another hook")
        handlers = [handler for event in events for handler in agy_handlers(event, group)]
        if set(group) - set(events) - {"enabled"} or not all(ours(handler, "agy", script) for handler in handlers):
            raise ValueError(f"Existing {AGY_GROUP} group contains custom hooks")
    if install:
        handler = {"type": "command", "command": shlex.join([sys.executable, str(script), "hook", "agy"]),
                   "timeout": 10}
        config[AGY_GROUP] = {
            event: [{"matcher": "", "hooks": [handler]}] if event == "PostToolUse" else [handler]
            for event in events
        }
    else:
        config.pop(AGY_GROUP, None)


def manage(action, harness, home=None, modern_claude=False):
    home = Path(os.path.abspath(Path(home or harness_home(harness)).expanduser()))
    config_path = home / CONFIG[harness][2]
    script = home / OWNED_SCRIPT
    required = configured_events(harness, modern_claude)
    if action != "install" and not home.exists():
        return f"{harness}: disabled"
    safe_dir(home)
    with file_lock(home / ".agent-session-logger.lock"):
        if config_path.is_symlink() or script.is_symlink():
            raise ValueError("Refusing to edit symlinked configuration or runtime")
        exists = config_path.exists()
        original = config_path.read_text(encoding="utf-8") if exists else "{}"
        config = json.loads(original)
        if not isinstance(config, dict):
            raise ValueError("Expected an object in the configuration file")
        if action == "status":
            if harness == "agy":
                group = config.get(AGY_GROUP, {})
                events = []
                if isinstance(group, dict) and group.get("enabled") is not False:
                    events = [event for event in required
                              if any(ours(handler, harness, script) for handler in agy_handlers(event, group))]
            else:
                hooks = config.get("hooks", {})
                if not isinstance(hooks, dict):
                    raise ValueError("The existing hooks value must be an object")
                events = [
                    event for event in required
                    if any(
                        ours(handler, harness, script)
                        for group in (hooks.get(event) or []) if isinstance(group, dict)
                        for handler in (group.get("hooks") or [])
                    )
                ]
            if not events:
                return f"{harness}: disabled"
            if not script.is_file():
                return f"{harness}: broken (runtime missing)"
            if len(events) != len(required):
                return f"{harness}: partially configured ({len(events)}/{len(required)} events)"
            return f"{harness}: configured ({config_path})"
        if script.exists() and SCRIPT_HEADER not in script.read_text(encoding="utf-8").splitlines()[:2]:
            raise ValueError("Runtime path contains a file not owned by this installer")
        before = json.dumps(config, ensure_ascii=False, sort_keys=True)
        if harness == "agy":
            merge_agy_hooks(config, script, required, action == "install")
        else:
            merge_hooks(config, harness, script, required, action == "install")
        if action == "install":
            runtime = Path(__file__).with_name("session_logger.py").read_text(encoding="utf-8")
            if not script.exists() or script.read_text(encoding="utf-8") != runtime:
                atomic_write(script, runtime)
        backup = None
        if before != json.dumps(config, ensure_ascii=False, sort_keys=True):
            if exists:
                label = timestamp().replace(":", "").replace("+", "_")
                backup = home / f"{config_path.name}.agent-session-logger-backup-{label}"
                atomic_write(backup, original)
            atomic_write(config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        if action == "uninstall":
            script.unlink(missing_ok=True)
    note = f" · backup {backup}" if backup else ""
    return f"{harness}: {action} · {config_path}{note}"


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "disable", "uninstall"))
    parser.add_argument("harness", nargs="+", choices=CONFIG)
    parser.add_argument("--home", type=Path, help="Use this explicit configuration directory for one harness")
    parser.add_argument("--claude-modern", action="store_true",
                        help="Include failure and interrupt hooks for Claude Code 2.1.335+")
    args = parser.parse_args()
    if args.home and len(args.harness) != 1:
        parser.error("--home takes exactly one harness")
    if args.claude_modern and "claude" not in args.harness:
        parser.error("--claude-modern requires the claude harness")
    code = 0
    for harness in dict.fromkeys(args.harness):
        try:
            print(manage(args.action, harness, args.home, args.claude_modern))
        except (OSError, ValueError) as exc:
            print(f"{harness}: {exc}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
