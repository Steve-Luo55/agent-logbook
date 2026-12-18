"""Optional native CLI smoke test against a loopback-only model fixture."""

import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4

REPLY = "# Local fixture\n\n```python\n  x = 1\n```\n---"
AGY_REPLY = REPLY + "\n" + "完整文字 " * 1600
FIRST = "# Prompt one\n\nTesting 中文 and four backticks: ````"
SECOND = "Second turn with a different prompt."
ROOT = Path(__file__).resolve().parents[1]
REQUESTS = []
CATALOG = set()
PROBES = []


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body = json.dumps(request)
        for name in ("list_sessions", "read_turn", "search_turns"):
            if name in body:
                CATALOG.add(name)
        if "agent-logbook" in body:
            CATALOG.add("agent-logbook")
        ident = uuid4().hex
        if self.path.endswith("/responses"):
            REQUESTS.append("codex")
            events = [
                {"type": "response.created", "response": {"id": "resp-" + ident}},
                {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
                 "id": "msg-" + ident, "phase": "final_answer", "content": [{"type": "output_text", "text": REPLY}]}},
                {"type": "response.completed", "response": {"id": "resp-" + ident, "usage": {
                    "input_tokens": 0, "input_tokens_details": None, "output_tokens": 0,
                    "output_tokens_details": None, "total_tokens": 0}}},
            ]
            if "Third prompt from another session." in body and "logbook-probe" not in body:
                events[1]["item"] = {"type": "function_call", "namespace": "mcp__agent_logbook",
                                     "name": "list_sessions", "call_id": "logbook-probe",
                                     "arguments": "{}", "id": "fc_" + ident}
            elif "logbook-probe" in body:
                PROBES.extend(e["output"] for e in request["input"] if e.get("type") == "function_call_output"
                              and e.get("call_id") == "logbook-probe")
        elif self.path.split("?")[0] == "/v1/messages":
            REQUESTS.append("claude")
            message = {"type": "message", "id": "msg-" + ident, "role": "assistant", "content": [],
                       "model": request["model"], "stop_reason": None, "stop_sequence": None,
                       "usage": {"input_tokens": 0, "output_tokens": 0}}
            events = [{"type": "message_start", "message": message}]
            for index, block in enumerate(REPLY.split("\n", 1)):
                events += [
                    {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block}},
                    {"type": "content_block_stop", "index": index},
                ]
            events += [{"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 0}}, {"type": "message_stop"}]
        elif ":streamGenerateContent" in self.path:
            agy = "/models/gemini-4-argon:" in self.path
            REQUESTS.append("agy" if agy else "gemini")
            reply = AGY_REPLY if agy else REPLY
            events = [{"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": reply}]},
                        "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 0,
                        "candidatesTokenCount": 0, "totalTokenCount": 0}}]
        else:
            self.send_error(404)
            return
        response = "".join(("event: " + event["type"] + "\n" if "type" in event else "")
                           + "data: " + json.dumps(event) + "\n\n" for event in events)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(response.encode())


def run(argv, project, environment):
    try:
        result = subprocess.run(argv, cwd=project, env=environment, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=50)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{argv[0]} timed out: {str(exc.stderr)[-1500:]} {str(exc.stdout)[-800:]}") from None
    if result.returncode:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {result.stderr[-2400:]} {result.stdout[-600:]}")
    if "list" in argv and "mcp" in argv:
        return result.stdout + result.stderr
    return result.stdout


def verify(harness, base, url):
    project = base / "project with spaces"
    project.mkdir()
    home = {"gemini": base / ".gemini", "agy": base / ".gemini/config"}.get(harness, base / harness)
    home.mkdir(parents=True)
    db = base / ".local/state/agent-session-logger"
    env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "USER", "LANG") if key in os.environ}
    env.update(HOME=str(base), NO_PROXY="127.0.0.1,localhost",
               no_proxy="127.0.0.1,localhost")
    CATALOG.clear()
    PROBES.clear()
    manager = [sys.executable, str(ROOT / "manage.py")]
    def manage(action, *flags):
        return run([*manager, action, harness, "--home", str(home), *flags], project, env)
    if harness == "codex":
        (home / "config.toml").write_text(
            f'model_provider = "fixture"\nmodel = "gpt-5"\n'
            f'[model_providers.fixture]\nname = "fixture"\nbase_url = "{url}/v1"\nwire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
        )
    manage("install", "--mcp")
    manage("install", "--mcp")
    assert "MCP registered" in manage("status")
    if harness == "codex":
        env.update(CODEX_HOME=str(home))
        command = ["codex", "exec", "--skip-git-repo-check", "--dangerously-bypass-hook-trust", "--json"]
        args = ([*command, FIRST], [*command, "Third prompt from another session."])
    elif harness == "claude":
        env.update(CLAUDE_CONFIG_DIR=str(home), ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="fixture-only",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_TELEMETRY="1",
                   DISABLE_ERROR_REPORTING="1", DISABLE_AUTOUPDATER="1")
        command = ["claude", "-p", "--tools", "", "--model", "claude-haiku-4-5-20251001"]
        first_id, second_id = (str(uuid4()) for _ in range(2))
        args = ([*command, "--session-id", first_id, FIRST],
                [*command, "--session-id", second_id, "Third prompt from another session."])
    elif harness == "gemini":
        env.update(GEMINI_CLI_HOME=str(base), GOOGLE_GEMINI_BASE_URL=url, GEMINI_API_KEY="fixture-only",
                   GEMINI_CLI_TRUST_WORKSPACE="true", GEMINI_TELEMETRY_ENABLED="false")
        settings = home / "settings.json"
        config = json.loads(settings.read_text())
        config["security"] = {"auth": {"selectedType": "gemini-api-key"}}
        settings.write_text(json.dumps(config))
        command = ["gemini", "--output-format", "json", "--model", "gemini-2.5-flash"]
        args = ([*command, "-p", FIRST], [*command, "-p", "Third prompt from another session."])
    else:
        env.update(HOME=str(base), GOOGLE_GEMINI_BASE_URL=url, GEMINI_API_KEY="fixture-only")
        agy_config = base / ".gemini/antigravity-cli"
        agy_config.mkdir()
        (agy_config / "settings.json").write_text(json.dumps({"modelProvider": "gemini"}))
        command = ["agy", "--output-format", "json", "--disable-slash-commands", "--model", "Gemini 4 Argon (Low)"]
        args = ([*command, "-p", FIRST], [*command, "-p", "Third prompt from another session."])
    if harness in {"agy", "gemini"}:
        listing = run([harness, "mcp", "list"], project, env)
        assert "agent-logbook" in listing and ("enabled" if harness == "agy" else "Connected") in listing, listing
    with concurrent.futures.ThreadPoolExecutor() as pool:
        runs = list(pool.map(lambda arg: run(arg, project, env), args))
    if harness == "codex":
        session = next(json.loads(line)["thread_id"] for line in runs[0].splitlines()
                       if json.loads(line).get("type") == "thread.started")
        resume = [*command, "resume", session, SECOND]
    elif harness == "claude":
        resume = [*command, "--resume", first_id, SECOND]
    elif harness == "gemini":
        session = json.loads(runs[0])["session_id"]
        resume = [*command, "--resume", session, "-p", SECOND]
    else:
        session = json.loads(runs[0])["conversation_id"]
        resume = [*command, "--conversation", session, "-p", SECOND]
    run(resume, project, env)
    logs = list((project / f"docs/agent-logs/{harness}").glob("*.md"))
    assert len(logs) == 2, (harness, logs, [p.name for p in db.glob("*")])
    texts = [p.read_text() for p in logs]
    principal = next((text for text in texts if FIRST in text), "")
    reply = AGY_REPLY.strip() if harness == "agy" else REPLY
    assert SECOND in principal and principal.count(reply) == 2, (harness, [len(text) for text in texts])
    assert any("Third prompt from another session." in text and text.count(reply) == 1 for text in texts)
    assert not list(db.glob("last-error-*")), (harness, [p.read_text() for p in db.glob("last-error-*")])
    if harness == "gemini":
        assert "agent-logbook" in CATALOG, CATALOG
    else:
        assert {"read_turn", "search_turns", "list_sessions"} <= CATALOG, CATALOG
    if harness == "codex":
        assert "codex/" in str(PROBES), PROBES
    print(f"{harness}: 2 concurrent sessions + 1 resumed turn and MCP discovery verified", flush=True)
    manage("uninstall")
    assert "MCP absent" in manage("status")


def main():
    available = {"agy", "codex", "claude", "gemini"}
    harnesses = sys.argv[1:] or sorted(available)
    if any(harness not in available for harness in harnesses):
        raise SystemExit("Usage: python3 tests/smoke_cli.py [agy] [codex] [claude] [gemini]")
    with ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server, tempfile.TemporaryDirectory(
        prefix="agent-logger-smoke-"
    ) as directory:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            for harness in dict.fromkeys(harnesses):
                base = Path(directory) / harness
                base.mkdir()
                verify(harness, base, url)
            for harness in dict.fromkeys(harnesses):
                print(f"{harness}: {REQUESTS.count(harness)} requests handled by the local fixture")
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
