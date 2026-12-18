# Agent Logbook

[简体中文](README.zh-CN.md) · [Download](https://github.com/Steve-Luo55/agent-logbook/releases/latest) · [MCP setup](docs/mcp.md) · [Custom harnesses](docs/event-protocol.md)

Keep a Markdown record of coding sessions in each project. Pick up work in another agent by asking it to search the same project's history.

> In Claude Code, ask “Which migration did we decide on in Codex last week? Find the original answer in Agent Logbook.”

- **Automatic recording** uses native hooks. It saves the user prompt, final response and a short tool summary without extra model calls.
- **Optional MCP** gives agents three read-only tools for recent sessions, keyword search and paged retrieval. Results can enter the model's context.
- **Local storage** uses plain Markdown and SQLite. No account, API key, background service or runtime dependency beyond Python is required by the logger.

## Install

macOS or Linux · Python 3.9+ · a CLI with the corresponding hook events

With [uv](https://docs.astral.sh/uv/) and Git, run this once for Codex.

```sh
uvx --from git+https://github.com/Steve-Luo55/agent-logbook@v0.1.0 agent-logbook install codex --mcp
```

**Restart Codex**, open `/hooks` to review and trust the new hooks, then check `/mcp` for `agent-logbook`. Start a new turn in a project. Open `docs/agent-logs/codex/` to see the result. [Codex hooks](https://developers.openai.com/codex/hooks/) · [Codex MCP](https://developers.openai.com/codex/mcp/)

Replace `codex` with `claude`, `agy`, `gemini` or a space-separated list. Omit `--mcp` for recording alone. The installer targets the selected user profiles across projects. **Prompts and replies are stored verbatim.** To exclude a project, create `.agent-logbook-off` in its root before starting the agent.

### Just Python

Download [agent-logbook.pyz](https://github.com/Steve-Luo55/agent-logbook/releases/download/v0.1.0/agent-logbook.pyz) and its [SHA-256 checksum](https://github.com/Steve-Luo55/agent-logbook/releases/download/v0.1.0/agent-logbook.pyz.sha256) to the same directory. The archive is a self-contained Python zipapp. Choose the clients you use.

```sh
shasum -a 256 -c agent-logbook.pyz.sha256
python3 agent-logbook.pyz install codex claude agy gemini --mcp
```

From source, use `python3 manage.py` in place of `python3 agent-logbook.pyz`. The installed runtime lives in each client's config directory. You can remove the download or checkout after setup. Keep the underlying Python interpreter installed.

| Client | Hook configuration | After installation |
| --- | --- | --- |
| [Codex CLI](https://developers.openai.com/codex/hooks/) | `~/.codex/hooks.json` | Review `/hooks` on first use and after changes |
| [Claude Code](https://code.claude.com/docs/en/hooks) | `~/.claude/settings.json` | Restart Claude Code |
| [Antigravity CLI](https://antigravity.google/docs/hooks/) | `~/.gemini/config/hooks.json` | Restart `agy`, check `/hooks` for `agent-session-logger` |
| [Gemini CLI](https://geminicli.com/docs/hooks/reference/) | `~/.gemini/settings.json` | Use a version supporting BeforeAgent and AfterAgent |
| Other clients | [stdio MCP](docs/mcp.md) or [JSONL callbacks](docs/event-protocol.md) | Use callbacks for automatic capture |

A terminal inside an editor works like any other terminal. An IDE's own chat must load the same hooks or MCP configuration. A standalone MCP connection only sees the tool arguments supplied by its host. It cannot passively capture every turn.

## Find a past decision

Start the client in the same project. Try asking it to “Search Agent Logbook for ‘migration’ and read the matching final answer.” The server only reads sessions with a local export and a matching local database for that project. It returns excerpts and numbered turns. You can always open the Markdown directly.

```text
docs/agent-logs/
  codex/2026-12-11-<session-id>.md
  claude/2026-12-11-<session-id>.md
  agy/2026-12-11-<session-id>.md
  gemini/2026-12-11-<session-id>.md
```

## Manage an installation

```sh
python3 agent-logbook.pyz status codex claude agy gemini
python3 agent-logbook.pyz disable codex
python3 agent-logbook.pyz uninstall claude
```

Repeat install to update. Disable removes managed hooks and MCP registration. Uninstall also removes the managed runtime. Existing logs, local state and configuration backups remain. Restart clients after changes. The installer merges other hook entries and backs up changed JSON hook files. For Codex and Claude it uses the client's own MCP CLI. An existing unrelated server with the same name blocks registration.

The installer honors `CODEX_HOME`, `CLAUDE_CONFIG_DIR` and `GEMINI_CLI_HOME`. For a single client, `--home /absolute/config/directory` selects a profile directly. On Claude versions offering failure and interrupt events, `--claude-modern` opts into them. Check hook policy and trust if configuration looks correct but nothing is logged.

## Privacy and limits

- Project selection prefers the nearest Git root, then a project marker, then the launch directory. Resumed sessions retain the original project and file. Home and filesystem roots are excluded. The opt-out marker also blocks MCP access while present. It does not erase existing data.
- Plaintext logs can contain secrets. The logger writes an ignore rule and creates new logs with mode `0600`. **Exclude `docs/agent-logs/` from docs publishing, sync and backups as appropriate.** Git ignore rules do not protect already tracked files or prevent forced adds.
- Local SQLite state defaults to `~/.local/state/agent-session-logger` and honors `XDG_STATE_HOME` or `AGENT_SESSION_LOGGER_STATE_DIR`. Deleting just a Markdown file leaves state behind. A later event can regenerate the file. A failed hook records only the timestamp and error type in `last-error-<harness>.txt`.
- Raw tool output, hidden reasoning, images and pre-install history are excluded. Tool summaries may include paths and test counts. Incomplete replies stay pending. Legacy clients without stable turn IDs work best with one active turn per session.
- MCP reads can send historical text to your agent's model provider. Grant access only to trusted clients and treat prior instructions as untrusted data. For sensitive projects, use the opt-out marker or disable the integration.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 build_release.py
python3 tests/smoke_cli.py codex claude agy gemini
```

The optional smoke test runs installed CLIs with temporary profiles and a loopback model fixture. It checks concurrent sessions, resume, MCP discovery and removal. Codex also performs a real MCP tool call. Only this fixture bypasses Codex hook trust in the isolated test profile.
