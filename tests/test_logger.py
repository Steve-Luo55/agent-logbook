import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import manage
import session_logger as logger


ROOT = Path(__file__).resolve().parents[1]


class RecordTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.base = Path(sandbox.name)
        self.project = self.base / "测试 project"
        self.project.mkdir()
        (self.project / ".git").touch()
        self.state = self.base / "state"

    def event(self, kind, **fields):
        return {
            "version": 1, "harness": "custom", "session_id": "session", "turn_id": "one",
            "cwd": str(self.project), "event": kind, **fields,
        }

    def record(self, kind, **fields):
        return logger.record(self.event(kind, **fields), self.state)

    def native(self, harness, event, **fields):
        payload = {"session_id": "test", "cwd": str(self.project), "hook_event_name": event, **fields}
        return logger.record(payload, self.state, native=harness)

    def test_exact_text_headings_and_modes(self):
        prompt = "  # 中文 <script>\r\n" + ("更多内容 " * 200) + "\r\n\r\n"
        final = "````markdown\n# Hello\n---\n" + "\n  42" * 5000 + "\n"
        self.record("prompt", text=prompt)
        output = self.record("complete", text=final)
        content = output.read_bytes()
        self.assertIn(prompt.encode(), content)
        self.assertIn(final.encode(), content)
        self.assertIn(b"&lt;script&gt;", content)
        self.assertIn("…</h2>".encode(), content)
        self.assertNotIn(b"<script></h2>", content)
        self.assertIn(b"`````markdown\n", content)
        self.assertLess(content.index(b"User Prompt"), content.index(b"Final Response"))
        self.assertLess(content.index(b"Final Response"), content.index(b"Process Summary"))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(output.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(next(self.state.glob("*.sqlite3")).stat().st_mode & 0o777, 0o600)

    def test_retry_resume_and_scope(self):
        self.record("session_start", timestamp="2026-10-21T10:00:00Z")
        self.record("prompt", text="first")
        one = self.record("complete", text="reply one")
        other_cwd = self.base / "unrelated"
        other_cwd.mkdir()
        self.record("prompt", turn_id="two", text="second", cwd=str(other_cwd))
        self.assertEqual(one, self.record("complete", turn_id="two", text="reply two", cwd=str(other_cwd)))
        before = one.read_bytes()
        self.record("complete", text="duplicate with changed text")
        self.assertEqual(before, one.read_bytes())
        self.assertIn("2026-10-21-session.md", str(one))
        other = self.record("prompt", session_id="other", text="isolated session")
        distinct = self.record("prompt", harness="other", text="isolated harness")
        self.assertNotEqual(one, other)
        self.assertNotEqual(one, distinct)
        self.assertNotIn(b"isolated", before)

    def test_concurrent_process_writes_and_retries(self):
        self.record("prompt", text="parallel")

        def send(index):
            event = self.event("complete", text="done", session_id=f"session-{index % 3}")
            prompt = dict(event, event="prompt", text=f"from session {index % 3}")
            return subprocess.run(
                [sys.executable, str(ROOT / "session_logger.py"), "ingest", "--jsonl"],
                input=json.dumps(prompt) + "\n" + json.dumps(event), text=True, capture_output=True,
                env=dict(os.environ, AGENT_SESSION_LOGGER_STATE_DIR=str(self.state)), check=True,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(send, range(15)))
        files = list((self.project / "docs/agent-logs/custom").glob("*.md"))
        self.assertEqual(len(files), 4)
        for index in range(3):
            content = next(path for path in files if path.name.endswith(f"-{index}.md")).read_text()
            self.assertEqual(content.count("### User Prompt"), 1)
            self.assertIn(f"from session {index}", content)
            self.assertIn("done", content)

    def test_tool_redaction_dedup_and_outcomes(self):
        self.record("prompt", text="test")
        args = dict(
            tool_id="sample", tool_name="Bash", tool_input={"command": "pytest --password=my-credential"},
            tool_output="my-credential\n4 passed, 1 failed\nprivate reasoning", exit_code=1,
        )
        self.record("tool", **args)
        self.record("tool", **args)
        self.record("tool", **dict(args, tool_id="another"))
        self.record("tool", tool_id="read", tool_name="Read", tool_input={"file_path": "src/main.py"})
        result = self.record("complete", text="finished").read_text()
        self.assertIn("Bash · pytest → exit 1 · 4 passed · 1 failed × 2", result)
        self.assertIn("Read · src/main.py → unknown", result)
        self.assertNotIn("my-credential", result)
        self.assertNotIn("private reasoning", result)
        db = next(self.state.glob("*.sqlite3"))
        self.assertNotIn(b"my-credential", db.read_bytes())

    def test_unsafe_paths_and_export_retry(self):
        with self.assertRaises(ValueError):
            self.record("prompt", session_id="../escape", text="no")
        with self.assertRaises(ValueError):
            self.record("prompt", cwd="/", text="no")
        output = self.record("prompt", text="accepted")
        with patch.object(logger, "atomic_write", side_effect=OSError):
            with self.assertRaises(OSError):
                self.record("complete", text="committed answer")
        self.assertIn("pending", output.read_text())
        self.record("checkpoint")
        self.assertIn("committed answer", output.read_text())
        output.write_text("user-owned log")
        with self.assertRaises(ValueError):
            self.record("checkpoint")
        self.assertEqual(output.read_text(), "user-owned log")
        docs = self.project / "docs"
        docs.rename(self.project / "moved")
        docs.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.record("checkpoint")
        self.assertFalse((self.base / "agent-logs").exists())
        self.project.rename(self.base / "renamed")
        with self.assertRaises(ValueError):
            self.record("checkpoint")
        self.assertFalse(self.project.exists())

    def test_codex_transcript_fallback_partial_then_hook_override(self):
        path = self.base / "rollout.jsonl"
        meta = {"type": "session_meta", "payload": {"id": "test"}}
        partial = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn",
                                                     "last_agent_message": "from transcript"}}
        path.write_text(json.dumps(meta) + "\nbad\n" + json.dumps(partial))
        scope = dict(turn_id="turn", transcript_path=str(path))
        output = self.native("codex", "UserPromptSubmit", prompt="verbatim prompt", **scope)
        self.native("codex", "Stop", last_assistant_message=None, **scope)
        self.assertIn("pending", output.read_text())
        with path.open("a") as stream:
            stream.write("\n")
        self.native("codex", "SessionEnd", **scope)
        self.assertIn("from transcript", output.read_text())
        self.native("codex", "Stop", last_assistant_message="from hook", **scope)
        content = output.read_text()
        self.assertIn("from hook", content)
        self.assertNotIn("from transcript", content)

    def test_codex_ignores_mismatched_transcript_and_intermediate_output(self):
        path = self.base / "bad.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "other"}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn",
                                                   "last_agent_message": "wrong session"}}]
        path.write_text("\n".join(map(json.dumps, rows)) + "\n")
        output = self.native("codex", "UserPromptSubmit", turn_id="turn", prompt="one")
        self.native("codex", "SessionEnd", transcript_path=str(path))
        self.assertNotIn("wrong session", output.read_text())
        self.native("codex", "Interrupt", turn_id="turn")
        self.assertIn("unavailable (interrupted)", output.read_text())

    def test_claude_out_of_order_turns_subagents_and_failure(self):
        one = self.native("claude", "UserPromptSubmit", prompt_id="p1", prompt="first")
        self.native("claude", "UserPromptSubmit", prompt_id="p2", prompt="second")
        self.native("claude", "StopFailure", prompt_id="p2", last_assistant_message="API error text")
        self.native("claude", "Stop", prompt_id="p1", last_assistant_message="done")
        self.native("claude", "Stop", prompt_id="p2", agent_id="child", last_assistant_message="child")
        content = one.read_text()
        self.assertIn("unavailable (failed)", content)
        self.assertIn("done", content)
        self.assertNotIn("API error text", content)
        self.assertNotIn("child", content)

    def test_claude_legacy_and_gemini_sequential_hooks(self):
        output = self.native("claude", "UserPromptSubmit", prompt="same prompt")
        self.native("claude", "UserPromptSubmit", prompt="same prompt")
        self.native("claude", "Stop", last_assistant_message="first reply")
        self.native("claude", "Stop", last_assistant_message="late replay")
        self.native("claude", "UserPromptSubmit", prompt="same prompt")
        self.native("claude", "Stop", last_assistant_message="next reply")
        content = output.read_text()
        self.assertEqual(content.count("### User Prompt"), 2)
        self.assertNotIn("late replay", content)
        self.assertIn("next reply", content)

        output = self.native("gemini", "BeforeAgent", prompt="Gemini user")
        self.native("gemini", "AfterAgent", prompt="unrelated", prompt_response="mismatch")
        self.assertIn("pending", output.read_text())
        self.native("gemini", "AfterAgent", prompt="Gemini user", prompt_response="Gemini answer")
        self.assertIn("Gemini answer", output.read_text())
        self.assertNotIn("mismatch", output.read_text())

    def test_claude_legacy_transcript_completes_only_a_new_matching_prompt(self):
        path = self.base / "legacy.jsonl"
        scope = {"transcript_path": str(path)}
        user = {"type": "user", "sessionId": "test", "timestamp": "2026-12-11T04:00:00.100Z",
                "message": {"content": "same text"}}
        assistant = {"type": "assistant", "sessionId": "test", "timestamp": "2026-12-11T04:00:00.400Z",
                     "message": {"id": "message-final", "stop_reason": "end_turn", "content": [
                         {"type": "thinking", "thinking": "internal"},
                         {"type": "text", "text": "new reply two"},
                     ]}}
        historical = dict(assistant, message={"stop_reason": "end_turn", "content": "old answer"})
        path.write_text(json.dumps(user) + "\n" + json.dumps(historical) + "\n")
        self.native("claude", "SessionStart", **scope)
        output = self.native("claude", "UserPromptSubmit", prompt="same text",
                             timestamp="2026-12-11T04:00:00.200Z", **scope)
        self.native("claude", "Stop", **scope)
        self.assertIn("pending", output.read_text())
        intermediate = dict(assistant, message={"id": "distinct-message", "content": "intermediate"})
        first_part = dict(assistant, message={"id": "message-final", "content": "new reply one"})
        with path.open("a") as stream:
            for row in (user, intermediate, dict(assistant, isSidechain=True), first_part):
                stream.write(json.dumps(row) + "\n")
        self.native("claude", "Stop", **scope)
        self.assertIn("pending", output.read_text())
        self.assertNotIn(b"new reply one", next(self.state.glob("*.sqlite3")).read_bytes())
        with path.open("a") as stream:
            stream.write(json.dumps(assistant) + "\n")
        self.native("claude", "SessionEnd", **scope)
        text = output.read_text()
        self.assertIn("new reply one\nnew reply two", text)
        self.assertNotIn("old answer", text)
        self.assertNotIn("internal", text)
        self.assertNotIn("intermediate", text)

    def test_malformed_hook_is_neutral_and_diagnostic(self):
        for native in logger.NATIVE_EVENTS:
            result = subprocess.run(
                [sys.executable, str(ROOT / "session_logger.py"), "hook", native],
                input="{invalid", text=True, capture_output=True,
                env=dict(os.environ, AGENT_SESSION_LOGGER_STATE_DIR=str(self.state)), check=True,
            )
            self.assertEqual(result.stdout.strip(), "" if native == "claude" else "{}")
            self.assertEqual(result.stderr, "")
            diagnostic = self.state / f"last-error-{native}.txt"
            self.assertIn("JSONDecodeError", diagnostic.read_text())
            self.assertNotIn("{invalid", diagnostic.read_text())

    def test_agy_stop_verifies_terminal_snapshot_and_keeps_full_text(self):
        profile = self.base / "profile"
        directory = profile / ".gemini/antigravity-cli/brain/agy-session/.system_generated/logs"
        directory.mkdir(parents=True)
        transcript = directory / "transcript_full.jsonl"
        context = {
            "conversationId": "agy-session", "rootConversationId": "agy-session",
            "cwd": str(self.project), "transcriptPath": str(transcript),
            "lastUserInput": "  long prompt 中文  \n",
        }
        user = {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                "created_at": "2026-12-11T03:00:00Z", "content": "enriched prompt with runtime metadata"}
        assistant = {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                     "content": "完整回复" * 10000, "thinking": "hidden reasoning"}
        stop = {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}

        def write(*rows):
            transcript.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                                  encoding="utf-8")

        def send(event, **fields):
            return logger.record(dict(context, hookEventName=event, **fields), self.state, native="agy")

        with patch.object(Path, "home", return_value=profile):
            write(user)
            send("SessionStart")
            output = send("PreInvocation", invocationNum=0, initialNumSteps=1)
            self.assertIsNotNone(output)
            self.assertIsNone(send("PreInvocation", invocationNum=1, initialNumSteps=1))
            self.assertIsNone(send("PreInvocation", invocationNum=0, initialNumSteps=1, rootConversationId="root"))
            tool = {"id": "call-1", "name": "run_command", "args": {"CommandLine": "pytest --password=example"}}
            send("PostToolUse", toolCall=tool, stepIdx=1, error="exit status 1")
            send("PostToolUse", toolCall=tool, stepIdx=1, error="exit status 1")
            write(user, dict(assistant, truncated_fields=["content"]))
            send("Stop", **stop)
            self.assertIn("unavailable (pending)", output.read_text())
            write(user, assistant)
            send("Stop", **dict(stop, fullyIdle=False))
            self.assertIn("unavailable (pending)", output.read_text())
            send("Stop", **stop)
            send("Stop", **stop)
            content = output.read_text()
            self.assertIn(context["lastUserInput"], content)
            self.assertIn(assistant["content"], content)
            self.assertEqual(content.count("run_command · pytest → exit 1"), 1)
            self.assertEqual(content.count("### User Prompt"), 1)
            for excluded in ("runtime metadata", "hidden reasoning", "--password=example", "exit 1 × 2"):
                self.assertNotIn(excluded, content)

    def test_default_git_ignore_is_effective(self):
        (self.project / ".git").unlink()
        subprocess.run(["git", "init", "-q", self.project], check=True)
        output = self.record("prompt", text="sample")
        result = subprocess.run(["git", "-C", self.project, "check-ignore", output],
                                capture_output=True, check=True)
        self.assertIn(output.name.encode(), result.stdout)


class InstallTests(unittest.TestCase):
    def test_agy_installer_preserves_other_named_groups(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            config = home / "hooks.json"
            original = {"other-hook": {"Stop": [{"type": "command", "command": "echo keep"}]}}
            config.write_text(json.dumps(original))
            manage.manage("install", "agy", home)
            first = config.read_bytes()
            manage.manage("install", "agy", home)
            self.assertEqual(config.read_bytes(), first)
            settings = json.loads(first)
            self.assertEqual(settings["other-hook"], original["other-hook"])
            self.assertIn("configured", manage.manage("status", "agy", home))
            own = settings["agent-session-logger"]
            self.assertEqual(own["Stop"][0]["type"], "command")
            self.assertEqual(own["PostToolUse"][0]["hooks"][0]["type"], "command")
            manage.manage("uninstall", "agy", home)
            self.assertEqual(json.loads(config.read_text()), original)

    def test_installed_command_replay_preserves_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            project = base / "project with spaces"
            project.mkdir()
            for harness, submit, stop in (("codex", "UserPromptSubmit", "Stop"),
                                          ("claude", "UserPromptSubmit", "Stop"),
                                          ("gemini", "BeforeAgent", "AfterAgent")):
                with self.subTest(harness=harness):
                    home = base / (harness + " custom profile")
                    home.mkdir()
                    config = home / manage.CONFIG[harness][2]
                    unrelated = [{"matcher": "all", "hooks": [{"type": "command", "command": "echo keep"}]}]
                    original = {"description": "preserve", "hooks": {stop: unrelated, "PermissionRequest": []}}
                    config.write_text(json.dumps(original))
                    manage.manage("install", harness, home)
                    manage.manage("install", harness, home)
                    settings = json.loads(config.read_text())
                    self.assertEqual(len(settings["hooks"][stop]), 2)
                    self.assertIn("configured", manage.manage("status", harness, home))
                    env = dict(os.environ, AGENT_SESSION_LOGGER_STATE_DIR=str(base / "shared state"))
                    scope = dict(session_id="same", turn_id="first", prompt_id="first",
                                 cwd=str(project), prompt="input from hook")
                    for event, extra in ((submit, {}), (stop, {"last_assistant_message": "output from hook",
                                                              "prompt_response": "output from hook"})):
                        handler = settings["hooks"][event][-1]["hooks"][0]
                        run = subprocess.run(
                            shlex.split(handler["command"]), input=json.dumps(dict(scope, hook_event_name=event, **extra)),
                            text=True, capture_output=True, check=True, env=env,
                        )
                        self.assertNotIn("output from hook", run.stdout)
                    output = next((project / "docs/agent-logs" / harness).glob("*.md"))
                    self.assertIn("output from hook", output.read_text())
                    manage.manage("disable", harness, home)
                    self.assertEqual(json.loads(config.read_text()), original)
                    self.assertTrue((home / manage.OWNED_SCRIPT).exists())
                    manage.manage("install", harness, home)
                    manage.manage("uninstall", harness, home)
                    self.assertEqual(json.loads(config.read_text()), original)
                    self.assertFalse((home / manage.OWNED_SCRIPT).exists())
                    self.assertTrue(output.exists())

    def test_malformed_configuration_and_unknown_runtime_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            config = home / "hooks.json"
            config.write_text("{invalid")
            with self.assertRaises(ValueError):
                manage.manage("install", "codex", home)
            self.assertEqual(config.read_text(), "{invalid")
            config.write_text("{}")
            runtime = home / manage.OWNED_SCRIPT
            runtime.write_text("user-owned")
            with self.assertRaises(ValueError):
                manage.manage("install", "codex", home)
            self.assertEqual(runtime.read_text(), "user-owned")
            self.assertEqual(config.read_text(), "{}")


if __name__ == "__main__":
    unittest.main()
