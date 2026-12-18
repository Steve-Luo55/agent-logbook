#!/usr/bin/env python3
"""Install Agent Logbook hooks and optional local MCP tools."""

import argparse
from functools import partial
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import zipfile

from session_logger import NATIVE_EVENTS, VERSION, atomic_write, file_lock, safe_dir, timestamp


CONFIG = {
    "agy": (None, ".gemini/config", "hooks.json"),
    "codex": ("CODEX_HOME", ".codex", "hooks.json"),
    "claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json"),
    "gemini": ("GEMINI_CLI_HOME", ".gemini", "settings.json"),
}
NAME = "agent-logbook"
OWNED_SCRIPT = NAME + ".pyz"
LEGACY_SCRIPT = "agent-session-logger.py"
AGY_GROUP = "agent-session-logger"
SCRIPT_HEADER = "# Managed runtime for agent-session-logger."
HEADER = b"#!/usr/bin/env python3\n# Managed runtime for agent-logbook.\n"
MODERN_CLAUDE_EVENTS = {"PostToolUseFailure", "StopFailure", "Interrupt"}


def bundle():
    """Build the same self-contained executable from source, a wheel or a zipapp."""
    archive = getattr(__loader__, "archive", None)
    if archive:
        return Path(archive).read_bytes()
    stream = io.BytesIO()
    stream.write(HEADER)
    with zipfile.ZipFile(stream, "w") as output:
        for name in ("manage.py", "session_logger.py", "logbook_mcp.py"):
            output.writestr(zipfile.ZipInfo(name), Path(__file__).with_name(name).read_bytes())
        output.writestr(zipfile.ZipInfo("__main__.py"), "import manage\nraise SystemExit(manage.main())\n")
    return stream.getvalue()


def command(script, *args):
    # A uvx/pipx virtualenv can be removed after setup. The runtime needs only stdlib.
    executable = getattr(sys, "_base_executable", None) or sys.executable
    if sys.prefix != sys.base_prefix:
        executable = os.path.realpath(executable)
    return [executable, "-I", "-S", str(script), *args]


def json_config(path):
    if path.is_symlink():
        raise ValueError("Refusing to edit symlinked configuration")
    original = path.read_text(encoding="utf-8") if path.exists() else None
    config = json.loads(original if original is not None else "{}")
    if not isinstance(config, dict):
        raise ValueError("Expected a configuration object")
    return config, original


def save_config(path, config, original):
    if config == json.loads(original if original is not None else "{}"):
        return None
    backup = None
    if original is not None:
        label = timestamp().replace(":", "").replace("+", "_")
        backup = path.with_name(f"{path.name}.agent-session-logger-backup-{label}")
        atomic_write(backup, original)
    atomic_write(path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return backup


def run_client(harness, home, *args, lookup=False):
    env = dict(os.environ)
    if harness == "codex":
        env["CODEX_HOME"] = str(home)
    elif home != Path.home() / ".claude" or os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = str(home)
    cmd = [harness, "mcp", *args]
    try:
        proc = subprocess.run(cmd, cwd=home, env=env, capture_output=True, timeout=25, text=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot run {harness} mcp. Check the CLI on PATH.") from exc
    if proc.returncode:
        if lookup and "No MCP server named" in proc.stderr:
            return None
        raise ValueError(f"{harness} mcp {args[0]} failed. Check this CLI's MCP configuration.")
    return proc.stdout


def plan_mcp(action, harness, home, config, script, requested):
    """Validate ownership before writing. Defer external changes until the runtime exists."""
    if action == "install" and not requested:
        return "", None
    current = None
    if harness == "codex":
        path = home / "config.toml"
        if path.is_symlink():
            raise ValueError("Refusing symlinked MCP configuration")
        if requested or (path.exists() and NAME in path.read_text(encoding="utf-8")):
            reply = run_client(harness, home, "get", NAME, "--json", lookup=True)
            if reply:
                entry = json.loads(reply)
                if not isinstance(entry, dict) or not isinstance(entry.get("transport"), dict):
                    raise ValueError("Unexpected Codex MCP description. Existing configuration kept.")
                current = entry["transport"]
    else:
        if harness == "gemini":
            settings = config
        else:
            if harness == "agy":
                path = home / "mcp_config.json"
            elif home == Path.home() / ".claude" and not os.environ.get("CLAUDE_CONFIG_DIR"):
                path = Path.home() / ".claude.json"
            else:
                path = home / ".claude.json"
            settings, original = json_config(path)
        servers = settings.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("Expected mcpServers to be an object")
        current = servers.get(NAME)
        if NAME in servers and current is None:
            raise ValueError("Invalid existing MCP server definition")
    executable, *args = command(script, "mcp")
    if current is not None and (not isinstance(current, dict) or current.get("args") != args
                                or not isinstance(current.get("command"), str)
                                or not Path(current["command"]).name.startswith("python")):
        if action == "install":
            raise ValueError(f"MCP name '{NAME}' already in use. Existing configuration kept.")
        if (action == "uninstall" and isinstance(current, dict) and isinstance(current.get("args"), list)
                and str(script) in current["args"]):
            raise ValueError("Custom MCP entry still uses this runtime. Remove it before uninstalling.")
        return "external", None
    if action == "status" or (current is not None) == (action == "install"):
        if current and action == "status" and (not script.is_file() or not Path(current["command"]).is_file()):
            return "broken (runtime or Python missing)", None
        return ("registered" if current is not None else "absent"), None
    adding = action == "install"
    if harness == "codex":
        cli = ["add", NAME, "--", executable, *args] if adding else ["remove", NAME]
        apply = partial(run_client, harness, home, *cli)
    elif harness == "claude":
        cli = ["add", "-s", "user", NAME, "--", executable, *args] if adding else ["remove", "-s", "user", NAME]
        apply = partial(run_client, harness, home, *cli)
    else:
        if adding:
            settings.setdefault("mcpServers", {})[NAME] = {"command": executable, "args": args}
        else:
            del servers[NAME]
            if not servers:
                settings.pop("mcpServers")
        apply = None if harness == "gemini" else partial(save_config, path, settings, original)
    return ("registered" if adding else "removed"), apply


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
    return (parts[1:] == command(script, "hook", harness)[1:]
            or parts[1:] == [str(script.with_name(LEGACY_SCRIPT)), "hook", harness])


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
        line = shlex.join(command(script, "hook", harness))
        for event in events:
            handler = {"type": "command", "command": line, "timeout": 10}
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
        handler = {"type": "command", "command": shlex.join(command(script, "hook", "agy")),
                   "timeout": 10}
        config[AGY_GROUP] = {
            event: [{"matcher": "", "hooks": [handler]}] if event == "PostToolUse" else [handler]
            for event in events
        }
    else:
        config.pop(AGY_GROUP, None)


def hook_status(harness, config, script, required, config_path):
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
        return "disabled"
    if not script.is_file() and not script.with_name(LEGACY_SCRIPT).is_file():
        return "broken (runtime missing)"
    if len(events) != len(required):
        return f"partially configured ({len(events)}/{len(required)} events)"
    return f"configured ({config_path})"


def manage(action, harness, home=None, modern_claude=False, mcp=False):
    home = Path(os.path.abspath(Path(home or harness_home(harness)).expanduser()))
    config_path = home / CONFIG[harness][2]
    script = home / OWNED_SCRIPT
    required = configured_events(harness, modern_claude)
    if action != "install" and not home.exists():
        return f"{harness}: disabled"
    safe_dir(home)
    with file_lock(home / ".agent-session-logger.lock"):
        if script.is_symlink():
            raise ValueError("Refusing symlinked runtime")
        config, original = json_config(config_path)
        state, update = plan_mcp(action, harness, home, config, script, mcp)
        note = f" · MCP {state}" if state else ""
        if action == "status":
            return f"{harness}: {hook_status(harness, config, script, required, config_path)}{note}"
        if script.exists():
            with script.open("rb") as handle:
                if handle.read(len(HEADER)) != HEADER:
                    raise ValueError("Runtime path contains a file not owned by this installer")
        if harness == "agy":
            merge_agy_hooks(config, script, required, action == "install")
        else:
            merge_hooks(config, harness, script, required, action == "install")
        if action == "install":
            runtime = bundle()
            if not script.exists() or script.read_bytes() != runtime:
                atomic_write(script, runtime)
        if update:
            update()
        backup = save_config(config_path, config, original)
        if action == "uninstall":
            script.unlink(missing_ok=True)
            legacy = home / LEGACY_SCRIPT
            if legacy.is_file() and not legacy.is_symlink():
                if SCRIPT_HEADER in legacy.read_text(encoding="utf-8").splitlines()[:2]:
                    legacy.unlink()
    if backup:
        note += f" · backup {backup}"
    return f"{harness}: {action} · {config_path}{note}"


def main():
    os.umask(0o077)
    argv = sys.argv[1:]
    if argv and argv[0] == "mcp":
        import logbook_mcp
        return logbook_mcp.main(argv[1:])
    if argv and argv[0] in ("hook", "ingest"):
        import session_logger
        return session_logger.main(argv)
    parser = argparse.ArgumentParser(description=__doc__,
        epilog="Also available: mcp [--project DIR] [--allow-write], ingest [--jsonl], hook HARNESS.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("action", choices=("install", "status", "disable", "uninstall"))
    parser.add_argument("harness", nargs="+", choices=CONFIG)
    parser.add_argument("--mcp", action="store_true", help="Also register project-scoped read-only MCP tools")
    parser.add_argument("--home", type=Path, help="Use this explicit configuration directory for one harness")
    parser.add_argument("--claude-modern", action="store_true",
                        help="Include failure and interrupt hooks for Claude Code 2.1.335+")
    args = parser.parse_args()
    if args.home and len(args.harness) != 1:
        parser.error("--home takes exactly one harness")
    if args.claude_modern and "claude" not in args.harness:
        parser.error("--claude-modern requires the claude harness")
    if args.mcp and args.action != "install":
        parser.error("--mcp is an install option. Other actions include managed MCP entries automatically.")
    code = 0
    for harness in dict.fromkeys(args.harness):
        try:
            print(manage(args.action, harness, args.home, args.claude_modern, args.mcp))
            if args.action == "install":
                print(f"Restart {harness}." + (" Review and trust the logger in /hooks." if harness == "codex" else ""))
        except (OSError, ValueError) as exc:
            print(f"{harness}: {exc}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
