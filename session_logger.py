#!/usr/bin/env python3
# Managed runtime for agent-session-logger.
"""Record local harness events as per-session Markdown on macOS and Linux."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import unicodedata
from uuid import uuid4


VERSION = "0.1.0"
OPT_OUT = ".agent-logbook-off"
NATIVE_EVENTS = {
    "agy": ("SessionStart", "PreInvocation", "PostToolUse", "Stop"),
    "codex": ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "SessionEnd"),
    "claude": ("SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure",
               "Stop", "StopFailure", "Interrupt", "SessionEnd"),
    "gemini": ("SessionStart", "BeforeAgent", "AfterTool", "AfterAgent", "SessionEnd"),
}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,160}\Z")
HARNESS = re.compile(r"[a-z][a-z0-9-]{0,39}\Z")
SENSITIVE = re.compile(
    r"token|secret|password|passwd|authorization|api[_-]?key|bearer|private.key|"
    r"credential|\.env\b|\.ssh\b|sk-[\w-]+|gh[pousr]_[\w]+|AKIA[A-Z0-9]+|https?://[^ /]+@",
    re.IGNORECASE,
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS turns(
    id TEXT PRIMARY KEY, prompt TEXT, started TEXT, final TEXT, ended TEXT,
    status TEXT NOT NULL DEFAULT 'pending', source TEXT
);
CREATE TABLE IF NOT EXISTS tools(
    turn_id TEXT NOT NULL, id TEXT NOT NULL, label TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(turn_id, id)
);
CREATE INDEX IF NOT EXISTS tools_turn ON tools(turn_id);
"""
# A summary records only known operation labels, selected file paths, and structured results.
TEST_ACTION = re.compile(
    r"^\s*(pytest|python3? -m (?:pytest|unittest)|npm (?:run )?test|pnpm (?:run )?test|"
    r"yarn test|cargo test|go test|uv run pytest|bun test|make test)(?=\s|$)"
)
BUILD_ACTION = re.compile(r"^\s*(npm (?:run )?build|pnpm (?:run )?build|cargo build|go build|make)(?=\s|$)")
READ_ACTION = re.compile(r"^\s*(rg|grep|git (?:status|diff|log|show)|ls|pwd|sed|cat)(?=\s|$)")
PATCH_PATH = re.compile(r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$")
FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "read_file", "write_file", "edit_file", "replace"}
SHELL_TOOLS = {"Bash", "exec_command", "run_shell_command", "run_command", "shell"}
STATUSES = {"unknown", "returned", "failed"}
EXIT_LINE = re.compile(r"(?im)^(?:Process exited with code|Exit code)\s*[:=]?\s*(-?\d{1,5})\s*$")
TEST_COUNT = re.compile(r"\b(\d{1,9})\s+(passed|failed|skipped|error(?:s)?)\b", re.I)


def parsed_timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError):
            pass
    return None


def timestamp(value=None):
    return parsed_timestamp(value) or datetime.now(timezone.utc).isoformat(timespec="microseconds")


def data_home():
    override = os.environ.get("AGENT_SESSION_LOGGER_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state").expanduser() / "agent-session-logger"


def safe_dir(path):
    if path.is_symlink():
        raise ValueError("Symlink directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def atomic_write(path, content):
    if path.is_symlink():
        raise ValueError("Symlink destination")
    fd, temporary = tempfile.mkstemp(prefix=".agent-log-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content.encode("utf-8") if isinstance(content, str) else content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def file_lock(path):
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def project_root(cwd):
    if not isinstance(cwd, str):
        raise ValueError("Missing project directory")
    path = Path(cwd)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("Project directory must exist and be absolute")
    path = path.resolve()
    boundaries = {Path.home().resolve(), Path(path.anchor)}
    candidates = []
    for candidate in (path, *path.parents):
        if candidate in boundaries:
            break
        candidates.append(candidate)
    if not candidates:
        raise ValueError("Cannot use the home or filesystem root as the project")
    for markers in ((".git",), ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "AGENTS.md", "CLAUDE.md")):
        for candidate in candidates:
            if any((candidate / marker).exists() for marker in markers):
                return candidate
    return path


def opted_out(root):
    return os.path.lexists(Path(root) / OPT_OUT)


def meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))


def mapping(value):
    return value if isinstance(value, dict) else {}


def text_blocks(value):
    if isinstance(value, str):
        return value
    return "\n".join(
        block["text"] for block in value
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ) if isinstance(value, list) else ""


def safe_label(value):
    if not isinstance(value, str) or SENSITIVE.search(value):
        return ""
    return "".join(char if char.isprintable() else " " for char in value)[:160]


def tool_summary(name, arguments, response, status, exit_code):
    name = safe_label(name) or "Tool"
    arguments = mapping(arguments)
    label = name
    shell = arguments.get("command") or arguments.get("cmd")
    test = False
    if name in SHELL_TOOLS and isinstance(shell, str):
        match = TEST_ACTION.match(shell[:300])
        test = bool(match)
        match = match or BUILD_ACTION.match(shell[:300]) or READ_ACTION.match(shell[:300])
        if match:
            label += " · " + match[1]
    if name in FILE_TOOLS:
        path = safe_label(arguments.get("file_path") or arguments.get("path") or arguments.get("notebook_path"))
        if path:
            label += " · " + path
    if name == "apply_patch" and isinstance(shell, str):
        paths = [safe_label(path) for path in PATCH_PATH.findall(shell[:65536])]
        paths = list(dict.fromkeys(path for path in paths if path))
        if paths:
            label += " · " + ", ".join(paths[:3])
    result = status if isinstance(status, str) and status in STATUSES else "unknown"
    if type(exit_code) is int and -32768 <= exit_code <= 32767:
        result = "exit " + str(exit_code)
    output = text_blocks(response)
    if test:
        counts = dict.fromkeys(f"{count} {kind.lower()}" for count, kind in TEST_COUNT.findall(output[:65536]))
        result = " · ".join((result, *list(counts)[:6]))
    return label, result


def identity(harness, session):
    if not isinstance(harness, str) or not HARNESS.fullmatch(harness):
        raise ValueError("Invalid harness name")
    if not isinstance(session, str) or not IDENTIFIER.fullmatch(session):
        raise ValueError("Invalid session ID")
    return hashlib.sha256(f"{harness}/{session}".encode()).hexdigest()


def apply_event(db, event, source):
    kind = event["event"]
    if kind not in {"session_start", "checkpoint", "prompt", "complete", "failed", "interrupted", "tool"}:
        raise ValueError("Unknown event")
    if kind in {"session_start", "checkpoint"}:
        return
    turn = event.get("turn_id")
    if not isinstance(turn, str) or not IDENTIFIER.fullmatch(turn):
        raise ValueError("Invalid turn ID")
    stamp = timestamp(event.get("timestamp"))
    if kind == "tool":
        tool = event.get("tool_id")
        if not isinstance(tool, str) or not tool or len(tool) > 256:
            raise ValueError("Missing tool ID")
        label, result = tool_summary(event.get("tool_name"), event.get("tool_input"),
                                     event.get("tool_output"), event.get("status"), event.get("exit_code"))
        tool_key = hashlib.sha256(tool.encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO tools VALUES (?, ?, ?, ?)", (turn, tool_key, label, result))
        return
    if kind in {"prompt", "complete"} and not isinstance(event.get("text"), str):
        raise ValueError("Missing text")
    db.execute("INSERT OR IGNORE INTO turns(id) VALUES (?)", (turn,))
    if kind == "prompt":
        db.execute("UPDATE turns SET prompt = ?, started = ? WHERE id = ? AND prompt IS NULL",
                   (event["text"], stamp, turn))
    elif kind == "complete":
        db.execute("""UPDATE turns SET final = ?, ended = COALESCE(ended, ?), status = 'complete', source = ?
                      WHERE id = ? AND (final IS NULL OR (source = 'transcript' AND ? <> 'transcript'))
                      AND (? <> 'transcript' OR status = 'pending')""",
                   (event["text"], stamp, source, turn, source, source))
    else:
        db.execute("UPDATE turns SET status = ?, ended = ? WHERE id = ? AND status = 'pending'",
                   (kind, stamp, turn))


def fenced(text):
    # Always add one framing newline so the text can be recovered including any trailing newline.
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return f"{fence}markdown\n{text}\n{fence}"


def heading(prompt):
    title = " ".join(prompt.split())
    width = 0
    for end, char in enumerate(title):
        width += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        if width > 120:
            return html.escape(title[:end].rstrip()) + "…"
    return html.escape(title or "(empty prompt)")


def render(db, harness, session, key):
    if not db.execute("SELECT 1 FROM turns WHERE prompt IS NOT NULL LIMIT 1").fetchone():
        return None
    root = Path(meta(db, "root"))
    if not root.is_dir() or root.resolve() != root:
        raise ValueError("Original project directory is unavailable")
    docs = safe_dir(root / "docs")
    logs = safe_dir(docs / "agent-logs")
    ignore = logs / ".gitignore"
    with file_lock(logs / ".agent-session-logger.lock"):
        if ignore.is_symlink():
            raise ValueError("Symlink ignore file")
        existing = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
        if not existing.splitlines() or existing.splitlines()[-1] != "*":
            atomic_write(ignore, existing.rstrip("\n") + ("\n" if existing else "") + "*\n")
    folder = safe_dir(logs / harness)
    started = meta(db, "started")
    output = folder / f"{started[:10]}-{session}.md"
    marker = f"<!-- agent-session-logger:v1 {key} -->"
    if output.is_symlink():
        raise ValueError("Symlink log")
    if output.exists():
        with output.open(encoding="utf-8") as handle:
            if handle.readline().rstrip("\n") != marker:
                raise ValueError("Existing log belongs to another writer")
    lines = [
        marker, "# Agent Session Log", f"**Project:** {html.escape(' '.join(root.name.split()))}",
        f"**Harness:** {harness}  \n**Session:** {session}  \n**Started:** {started}",
    ]
    query = """SELECT id, prompt, final, status, source, started, ended FROM turns
               WHERE prompt IS NOT NULL ORDER BY started, rowid"""
    for number, (turn, prompt, final, status, source, submitted, ended) in enumerate(db.execute(query), 1):
        lines += [
            "---",
            f'<h2 style="display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere">{number}. {heading(prompt)}</h2>',
            "### User Prompt", fenced(prompt), "### Final Response",
            fenced(final) if final is not None else f"_Final response unavailable ({status})._",
        ]
        details = [f"Status: {status}", f"Submitted: {submitted}"]
        if source:
            details.append(f"Source: {source}")
        if ended:
            details.append(f"Ended: {ended}")
        rows = db.execute("""SELECT label, result, COUNT(*) FROM tools WHERE turn_id = ?
                             GROUP BY label, result ORDER BY MIN(rowid)""", (turn,))
        tools = [f"{label} → {result}" + (f" × {count}" if count > 1 else "") for label, result, count in rows]
        contents = [f"<p><small>{html.escape(' · '.join(details))}</small></p>"]
        if tools:
            contents += ["<ul>", *(f"<li><small>{html.escape(item)}</small></li>" for item in tools), "</ul>"]
        else:
            contents.append("<p><small>No tool records available.</small></p>")
        lines.append("\n".join(["<div>", "<p><small><strong>Process Summary</strong></small></p>", *contents, "</div>"]))
    atomic_write(output, "\n\n".join(lines) + "\n")
    return output


def native_event(db, harness, payload):
    event = payload["hook_event_name"]
    kinds = {
        "SessionStart": "session_start", "SessionEnd": "checkpoint",
        "UserPromptSubmit": "prompt", "BeforeAgent": "prompt",
        "Stop": "complete", "AfterAgent": "complete",
        "PostToolUse": "tool", "PostToolUseFailure": "tool", "AfterTool": "tool",
        "StopFailure": "failed", "Interrupt": "interrupted",
    }
    kind = kinds[event]
    result = {"event": kind, "timestamp": payload.get("timestamp")}
    if kind in {"session_start", "checkpoint"}:
        return result
    turn = payload.get("turn_id" if harness == "codex" else "prompt_id")
    if not turn:
        if harness == "codex":
            return None
        # Older Claude versions and Gemini export a session ID only. A sequential
        # active slot recovers ordinary turns while declining ambiguous replays.
        previous = meta(db, "sequential_turn")
        active = db.execute("SELECT prompt, status FROM turns WHERE id = ?", (previous,)).fetchone()
        if kind == "prompt":
            if active and active[1] == "pending":
                if active[0] == payload.get("prompt"):
                    turn = previous
                else:
                    apply_event(db, {"event": "interrupted", "turn_id": previous}, "hook")
            if not turn:
                turn = uuid4().hex
                set_meta(db, "sequential_turn", turn)
        elif active and active[1] == "pending":
            if harness == "gemini" and kind == "complete" and payload.get("prompt") != active[0]:
                return None
            turn = previous
        else:
            return None
    result["turn_id"] = turn
    if kind == "prompt":
        result["text"] = payload.get("prompt")
    if kind == "complete":
        result["text"] = payload.get("prompt_response" if harness == "gemini" else "last_assistant_message")
        if not isinstance(result["text"], str):
            result["event"] = "checkpoint"
    if kind == "tool":
        name = payload.get("tool_name")
        arguments = payload.get("tool_input")
        response = payload.get("tool_response")
        output = text_blocks(response)
        response_fields = mapping(response)
        failed = event == "PostToolUseFailure" or bool(response_fields.get("error"))
        if harness == "gemini":
            output = text_blocks(response_fields.get("llmContent"))
        if harness == "claude" and name == "Bash" and response_fields:
            output = "\n".join(text_blocks(response_fields.get(field)) for field in ("stdout", "stderr"))
            failed = failed or response_fields.get("interrupted") is True
        if failed:
            status = "failed"
        elif response is not None:
            status = "returned"
        else:
            status = "unknown"
        exit_match = EXIT_LINE.search(output[:2048]) if harness == "codex" and name in SHELL_TOOLS else None
        result.update(tool_id=payload.get("tool_use_id") or uuid4().hex, tool_name=name,
                      tool_input=arguments, tool_output=output, status=status,
                      exit_code=int(exit_match[1]) if exit_match else None)
    return result


def reverse_jsonl(handle):
    """Read a finalized JSONL snapshot from the tail, without loading its history."""
    position = handle.seek(0, os.SEEK_END)
    if not position:
        return
    handle.seek(position - 1)
    if handle.read(1) != b"\n":
        return
    trailing = b""
    while position:
        start = max(0, position - 65536)
        handle.seek(start)
        lines = (handle.read(position - start) + trailing).split(b"\n")
        trailing = lines[0]
        yield from reversed(lines[1:])
        position = start
    yield trailing


def agy_transcript(payload, session):
    value = payload.get("transcriptPath")
    if not isinstance(value, str):
        return None
    path = Path(value).expanduser()
    expected = Path.home() / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs"
    if (path.is_absolute() and path.parent.resolve() == expected.resolve()
            and path.name in {"transcript_full.jsonl", "transcript.jsonl"}):
        return path
    return None


def agy_latest_turn(path, step_limit=None):
    if not path or path.is_symlink() or not path.is_file():
        return None, None
    response = None
    with path.open("rb") as handle:
        for line in reverse_jsonl(handle):
            if not line:
                continue
            try:
                row = mapping(json.loads(line))
            except (ValueError, UnicodeDecodeError):
                break
            index = row.get("step_index")
            if type(index) is not int or (step_limit is not None and index >= step_limit):
                continue
            if row.get("source") == "USER_EXPLICIT" and row.get("type") == "USER_INPUT":
                return row, response
            if response is None and row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
                response = row
    return None, None


def agy_event(db, payload, path):
    event = payload["hookEventName"]
    if event == "SessionStart":
        return {"event": "session_start"}
    if event == "PreInvocation" and payload.get("invocationNum") != 0:
        return None
    if event == "PostToolUse":
        active = meta(db, "agy_active")
        tool = mapping(payload.get("toolCall"))
        index = payload.get("stepIdx")
        if not active or not tool.get("id") or type(index) is not int or index <= active["index"]:
            return None
        entry = db.execute("SELECT prompt FROM turns WHERE id = ?", (active["id"],)).fetchone()
        if not entry or payload.get("lastUserInput") != entry[0]:
            return None
        args = mapping(tool.get("args"))
        error = payload.get("error")
        exit_code = re.fullmatch(r"exit status (-?\d{1,5})", error) if isinstance(error, str) else None
        return {
            "event": "tool", "turn_id": active["id"], "tool_id": tool["id"], "tool_name": tool.get("name"),
            "tool_input": {"command": args.get("CommandLine"), "path": args.get("Path")},
            "status": "failed" if error else "returned", "exit_code": int(exit_code[1]) if exit_code else None,
        }
    prompt = payload.get("lastUserInput")
    if not isinstance(prompt, str):
        return None
    limit = payload.get("initialNumSteps")
    user, response = agy_latest_turn(path, limit if event == "PreInvocation" and type(limit) is int else None)
    if not user or user.get("status") != "DONE" or not isinstance(user.get("created_at"), str):
        return None
    index, stamp = user["step_index"], user.get("created_at")
    turn_id = hashlib.sha256(json.dumps([index, stamp, prompt], ensure_ascii=False).encode()).hexdigest()
    result = {"turn_id": turn_id}
    if event == "PreInvocation":
        set_meta(db, "agy_active", {"id": turn_id, "index": index})
        return dict(result, event="prompt", text=prompt, timestamp=stamp)
    existing = db.execute("SELECT 1 FROM turns WHERE id = ? AND prompt IS NOT NULL", (turn_id,)).fetchone()
    if not existing:
        return None
    reason = payload.get("terminationReason")
    if reason == "USER_CANCELED":
        return dict(result, event="interrupted")
    if payload.get("error") or reason in {"ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS",
                                          "MAX_TOKEN_BUDGET_EXCEEDED"}:
        return dict(result, event="failed")
    if (reason == "NO_TOOL_CALL" and payload.get("fullyIdle") is True and response
            and response.get("status") == "DONE" and not response.get("tool_calls")
            and "content" not in (response.get("truncated_fields") or [])
            and isinstance(response.get("content"), str) and response["content"]):
        return dict(result, event="complete", text=response["content"], timestamp=response.get("created_at"))
    return {"event": "checkpoint"}


def recover_turn(db, turn, final, stamp):
    if not isinstance(turn, str) or not isinstance(final, str) or not final:
        return
    prompt = db.execute("SELECT prompt FROM turns WHERE id = ?", (turn,)).fetchone()
    if prompt and prompt[0] is not None:
        apply_event(db, {"event": "complete", "turn_id": turn, "text": final,
                         "timestamp": stamp}, "transcript")


def codex_transcript_row(db, session, row, reader):
    payload = mapping(row.get("payload"))
    if row.get("type") == "session_meta":
        reader["verified"] = payload.get("id") == session
    if not reader.get("verified") or row.get("type") != "event_msg":
        return
    if payload.get("type") in {"task_complete", "turn_complete"} and not payload.get("error"):
        recover_turn(db, payload.get("turn_id"), payload.get("last_agent_message"), row.get("timestamp"))


def claude_prompt_match(db, row, prompt):
    if row.get("promptId"):
        return row["promptId"]
    active = meta(db, "sequential_turn")
    stamp = parsed_timestamp(row.get("timestamp"))
    if not active or not stamp:
        return None
    # Legacy CLI timestamps input before launching the hook process.
    try:
        upper = (datetime.fromisoformat(stamp) + timedelta(seconds=2)).isoformat(timespec="microseconds")
    except OverflowError:
        return None
    match = db.execute(
        "SELECT 1 FROM turns WHERE id = ? AND prompt = ? AND status = 'pending' AND started <= ?",
        (active, prompt, upper),
    ).fetchone()
    return active if match else None


def claude_transcript_row(db, session, row, reader, position, pending):
    if row.get("sessionId") != session or row.get("isSidechain") or row.get("agentId"):
        return pending
    message = mapping(row.get("message"))
    if row.get("type") == "user" and not row.get("isMeta") and not row.get("isCompactSummary"):
        content = message.get("content")
        if isinstance(content, list) and any(mapping(block).get("type") == "tool_result" for block in content):
            return pending
        prompt = text_blocks(content)
        if prompt:
            reader["prompt_id"] = claude_prompt_match(db, row, prompt)
            return None
    turn = reader.get("prompt_id")
    if row.get("type") != "assistant" or not turn:
        return pending
    reason = message.get("stop_reason")
    if reason is not None and reason != "end_turn":
        return None
    message_id = message.get("id")
    if pending and pending["id"] != message_id:
        pending = None
    text = text_blocks(message.get("content"))
    if text:
        if pending is None:
            pending = {"id": message_id, "position": position, "parts": []}
        pending["parts"].append(text)
    if reason == "end_turn":
        if pending:
            recover_turn(db, turn, "\n".join(pending["parts"]), row.get("timestamp"))
        return None
    return pending if message_id else None


def recover_finals(db, harness, session, value, startup=False):
    if harness not in {"claude", "codex"} or not isinstance(value, str):
        return
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return
    pending = db.execute("SELECT 1 FROM turns WHERE prompt IS NOT NULL AND status = 'pending' LIMIT 1").fetchone()
    if not pending and not startup:
        return
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return
        file_id = [str(path), info.st_dev, info.st_ino]
        reader = meta(db, "transcript", {})
        if reader.get("file") != file_id or reader.get("offset", 0) > info.st_size:
            reader = {"file": file_id, "offset": 0}
            if startup and not pending:
                reader["offset"] = info.st_size
                set_meta(db, "transcript", reader)
                return
        handle.seek(reader["offset"])
        pending_message = None
        while line := handle.readline():
            if not line.endswith(b"\n"):
                break
            position = reader["offset"]
            reader["offset"] = handle.tell()
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(entry, dict):
                if harness == "codex":
                    codex_transcript_row(db, session, entry, reader)
                else:
                    pending_message = claude_transcript_row(db, session, entry, reader, position, pending_message)
        if pending_message:
            # Re-read unfinished text for this response, keeping it out of durable state.
            reader["offset"] = pending_message["position"]
        set_meta(db, "transcript", reader)


def record(event, state=None, native=None):
    """Apply an adapter event or a native payload under a session lock."""
    if not isinstance(event, dict):
        raise ValueError("Expected a JSON object")
    if native == "agy":
        session = event.get("conversationId")
        if (event.get("hookEventName") not in NATIVE_EVENTS["agy"]
                or event.get("rootConversationId", session) != session):
            return None
    else:
        session = event.get("session_id")
    if native and native != "agy" and (event.get("agent_id") or event.get("hook_event_name") not in NATIVE_EVENTS[native]):
        return None
    if not native and (type(event.get("version")) is not int or event["version"] != 1):
        raise ValueError("Unsupported event version")
    harness = native or event.get("harness")
    key = identity(harness, session)
    transcript = agy_transcript(event, session) if native == "agy" else None
    if native == "agy" and transcript is None:
        return None
    # Skip before creating a state directory on the first event. The stored
    # project is checked too in case the session is resumed from another cwd.
    cwd = event.get("cwd")
    if isinstance(cwd, str) and Path(cwd).is_absolute() and Path(cwd).is_dir():
        try:
            current = project_root(cwd)
        except ValueError:
            current = None
        if current and opted_out(current):
            return None
    base = safe_dir(Path(state) if state is not None else data_home())
    with file_lock(base / (key + ".lock")):
        dbpath = base / (key + ".sqlite3")
        if dbpath.is_symlink():
            raise ValueError("Symlink database")
        # Set restrictive permissions at creation, including in callers using this as a library.
        fd = os.open(dbpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(dbpath, timeout=2)) as db:
            db.executescript(SCHEMA)
            source = "hook" if native else "adapter"
            with db:
                root = meta(db, "root")
                if root is None:
                    set_meta(db, "root", str(project_root(event.get("cwd"))))
                    set_meta(db, "started", timestamp(event.get("timestamp")))
                if root is not None and opted_out(root):
                    return None
                if native == "claude" and event["hook_event_name"] in {"SessionStart", "UserPromptSubmit"}:
                    recover_finals(db, harness, session, event.get("transcript_path"),
                                   startup=event["hook_event_name"] == "SessionStart")
                if native == "agy":
                    normalized = agy_event(db, event, transcript)
                else:
                    normalized = native_event(db, harness, event) if native else event
                if normalized:
                    if native == "agy" and normalized["event"] == "complete":
                        source = "transcript"
                    apply_event(db, normalized, source)
                    if native and normalized["event"] == "checkpoint":
                        recover_finals(db, harness, session, event.get("transcript_path"))
            if normalized and normalized["event"] != "tool":
                return render(db, harness, session, key)
    return None


def hook(harness, stream):
    payload = {}
    try:
        payload = json.load(stream)
        record(payload, native=harness)
    except Exception as exc:
        try:
            base = safe_dir(data_home())
            atomic_write(base / f"last-error-{harness}.txt", f"{timestamp()} {type(exc).__name__}\n")
        except Exception:
            pass
    if harness == "agy" and mapping(payload).get("hookEventName") == "Stop":
        print('{"decision":"allow"}')
    elif harness in {"agy", "codex", "gemini"}:
        print("{}")
    return 0


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    hooks = modes.add_parser("hook", help="Read a built-in harness payload from stdin")
    hooks.add_argument("harness", choices=NATIVE_EVENTS)
    ingest = modes.add_parser("ingest", help="Read an event or newline-delimited events from stdin")
    ingest.add_argument("--jsonl", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "hook":
        return hook(args.harness, sys.stdin)
    try:
        events = (json.loads(line) for line in sys.stdin if line.strip()) if args.jsonl else [json.load(sys.stdin)]
        for event in events:
            record(event)
    except Exception as exc:
        print(f"Event ingest failed ({type(exc).__name__}). See the event protocol and project permissions.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
