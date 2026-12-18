import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import logbook_mcp as server
import manage
import session_logger as logger


def rpc(method, **params):
    return {"id": 1, "jsonrpc": "2.0", "method": method, "params": params}


class ServerTest(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.base = Path(base.name).resolve()
        self.project = self.base / "project with spaces"
        self.project.mkdir()
        (self.project / ".git").mkdir()
        self.state = self.base / "private state"
        env = patch.dict(os.environ, HOME=str(self.base), AGENT_SESSION_LOGGER_STATE_DIR=str(self.state))
        env.start()
        self.addCleanup(env.stop)

    def log(self, prompt="中文 prompt", final="reply", session="s1", turn="t1", project=None):
        for event, text in (("prompt", prompt), ("complete", final)):
            output = logger.record(dict(version=1, event=event, session_id=session, turn_id=turn,
                                        harness="custom", cwd=str(project or self.project), text=text))
        return output

    def call(self, name, error=False, **args):
        result = server.dispatch(rpc("tools/call", name=name, arguments=args), self.project, server.READ_TOOLS)
        text = result["result"]["content"][0]["text"]
        self.assertEqual(result["result"]["isError"], error, text)
        return text if error else json.loads(text)

    def test_list_minimizes_disclosure_search_and_read_paginate(self):
        self.log("first 中文", "literal %_* reply")
        self.log("second 中文", "abc123" * 2000, turn="t2")
        sessions = self.call("list_sessions")
        self.assertNotIn("中文", str(sessions))
        self.assertEqual(sessions["items"][0]["turns"], 2)
        self.assertEqual(self.call("search_turns", query="%_*")["items"][0]["turn"], 1)
        first = self.call("search_turns", query="中文", limit=1)
        self.assertEqual(first["items"][0]["turn"], 2)
        next_page = self.call("search_turns", query="中文", offset=first["next_offset"])
        self.assertEqual(next_page["items"][0]["excerpt"], "first 中文")
        self.assertIsNone(next_page["next_offset"])
        data = self.call("read_turn", session="custom/s1", offset=2, length=6)
        self.assertEqual(data["text"], "c123ab")
        self.assertEqual(data["next_offset"], 8)
        self.assertEqual(self.call("read_turn", session="custom/s1", turn=1, field="prompt")["text"], "first 中文")

    def test_other_project_forged_exports_and_symlinks_cannot_leak(self):
        other = self.base / "different"
        other.mkdir()
        foreign = self.log("foreign", "privileged", session="s2", project=other)
        local = self.log()
        self.call("read_turn", session="custom/s2", error=True)
        forged = local.with_name(foreign.name)
        shutil.copyfile(foreign, forged)
        self.call("read_turn", session="custom/s2", error=True)
        self.assertEqual(self.call("search_turns", query="privileged")["items"], [])
        local.write_text("injected content")
        self.assertNotIn("injected", str(self.call("read_turn", session="custom/s1")))
        local.unlink()
        local.symlink_to(foreign)
        self.assertEqual(self.call("list_sessions")["items"], [])
        self.call("read_turn", session="../../different", error=True)
        self.call("read_turn", session="custom/s1", path=str(foreign), error=True)

    def test_no_write_on_lookup_or_invalid_arguments(self):
        self.assertEqual(self.call("list_sessions")["items"], [])
        for args in ({"limit": True}, {"limit": 21}, {"offset": -3}, {"cwd": "/tmp"}):
            self.call("list_sessions", error=True, **args)
        self.call("search_turns", query=" ", error=True)
        self.call("read_turn", session="custom/x", field="private", error=True)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.project / "docs").exists())

    def test_opt_out_hides_history_and_stops_persistence(self):
        marker = self.project / logger.OPT_OUT
        marker.touch()
        self.assertIsNone(self.log())
        self.assertFalse(self.state.exists())
        marker.unlink()
        self.log()
        marker.touch()
        self.assertIsNone(self.log("sensitive prompt", "sensitive answer", turn="next"))
        self.call("list_sessions", error=True)
        self.assertNotIn(b"sensitive", next(self.state.glob("*.sqlite3")).read_bytes())
        result = server.dispatch(rpc("tools/call", name="save_turn", arguments={"prompt": "a", "final": "b"}),
                                 self.project, [server.WRITE_TOOL])
        self.assertTrue(result["result"]["isError"])

    def test_modern_discovery_unknown_version_notifications_and_unknown_tools(self):
        def send(req):
            return server.dispatch(req, self.project, server.READ_TOOLS)
        meta = {server.PREFIX+"protocolVersion": server.MODERN,
                server.PREFIX+"clientInfo": {"name": "client", "version": "1.0"},
                server.PREFIX+"clientCapabilities": {}}
        discovery = send(rpc("server/discover", _meta=meta))["result"]
        self.assertIn(server.MODERN, discovery["supportedVersions"])
        self.assertEqual(send(rpc("tools/list", _meta=meta))["result"]["resultType"], "complete")
        meta[server.PREFIX+"protocolVersion"] = "2099-01-01"
        self.assertEqual(send(rpc("ping", _meta=meta))["error"]["code"], -32022)
        self.assertIsNone(send({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(send(rpc("tools/call", name="save_turn"))["error"]["code"], -32602)
        self.assertEqual(send(rpc("wrong"))["error"]["code"], -32601)
        self.assertEqual(send([])["error"]["code"], -32600)

    def test_zipapp_stdio_isolated_and_opt_in_save(self):
        archive = self.base / "release.pyz"
        archive.write_bytes(manage.bundle())
        (self.project / "json.py").write_text("raise SystemExit('project code executed')")
        (self.project / "manage.py").write_text("raise SystemExit('project code executed')")
        requests = [rpc("initialize", protocolVersion="2025-06-18"),
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    rpc("ping"), rpc("tools/list"),
                    rpc("tools/call", name="save_turn", arguments={"prompt": "example", "final": "test 中文"}),
                    rpc("tools/call", name="list_sessions")]
        for flags in ([], ["--allow-write"]):
            proc = subprocess.run([sys.executable, "-I", "-S", str(archive), "mcp", *flags],
                                  input="bad\n" + "".join(json.dumps(req)+"\n" for req in requests),
                                  cwd=self.project, text=True, capture_output=True, check=True)
            self.assertEqual(proc.stderr, "")
            replies = list(map(json.loads, proc.stdout.splitlines()))
            self.assertEqual(len(replies), 6)
            self.assertEqual(replies[0]["error"]["code"], -32700)
            self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(replies[2]["result"], {})
            self.assertEqual(len(replies[3]["result"]["tools"]), 4 if flags else 3)
            if flags:
                self.assertIn("mcp/", replies[5]["result"]["content"][0]["text"])
                self.assertIn("test 中文", next((self.project / "docs/agent-logs/mcp").glob("*.md")).read_text())
            else:
                self.assertIn("error", replies[4])
                self.assertFalse(self.state.exists())

    def test_installed_bundle_and_mcp_survive_removing_installer_and_virtualenv(self):
        home = self.base / "profile"
        archive = self.base / "download.pyz"
        archive.write_bytes(manage.bundle())
        venv = self.base / "transient"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        subprocess.run([str(venv/"bin/python"), str(archive), "install", "gemini", "--home", str(home), "--mcp"],
                       check=True, capture_output=True)
        archive.unlink()
        shutil.rmtree(venv)
        config = json.loads((home/"settings.json").read_text())
        handler = config["hooks"]["BeforeAgent"][0]["hooks"][0]
        subprocess.run(shlex.split(handler["command"]), text=True, check=True, capture_output=True,
                       input=json.dumps(dict(session_id="s", cwd=str(self.project), hook_event_name="BeforeAgent",
                                             prompt="captured")))
        mcp = config["mcpServers"][manage.NAME]
        output = subprocess.check_output([mcp["command"], *mcp["args"]], cwd=self.project, text=True,
                                         input=json.dumps(rpc("tools/call", name="list_sessions"))+"\n")
        self.assertIn("gemini/s", output)

    def test_mcp_install_conflict_preservation_and_removal(self):
        for harness, filename in (("gemini", "settings.json"), ("agy", "mcp_config.json")):
            home = self.base / harness
            home.mkdir()
            path = home / filename
            servers = {manage.NAME: {"command": "other", "args": []}}
            path.write_text(json.dumps({"mcpServers": servers}))
            with self.assertRaises(ValueError):
                manage.manage("install", harness, home, mcp=True)
            self.assertEqual(json.loads(path.read_text())["mcpServers"], servers)
            self.assertFalse((home/manage.OWNED_SCRIPT).exists())
            original = {"mcpServers": {"other": {"command": "other"}}, "keep": 42}
            path.write_text(json.dumps(original))
            manage.manage("install", harness, home, mcp=True)
            content = path.read_bytes()
            manage.manage("install", harness, home, mcp=True)
            self.assertEqual(content, path.read_bytes())
            self.assertIn("registered", manage.manage("status", harness, home))
            manage.manage("uninstall", harness, home)
            self.assertEqual(json.loads(path.read_text()), original)


if __name__ == "__main__":
    unittest.main()
