# Use Agent Logbook over MCP

[English](../README.md) · [简体中文](../README.zh-CN.md) · [MCP tools specification](https://modelcontextprotocol.io/specification/latest/server/tools)

## Native clients

Run `python3 agent-logbook.pyz install codex agy claude gemini --mcp` with just the client names you want. This registers a user-level stdio server called `agent-logbook` and the corresponding recording hooks. Restart each selected client. In Codex, use `/hooks` to review the commands and `/mcp` to see the tools.

**Test it in two turns.** In a project directory, ask the agent to reply with a unique phrase such as `maple bridge 742`. Start a fresh session in the same project. Ask it to search Agent Logbook for that phrase and read the matching final reply. The same process works across clients.

## Connect another client

Download [the zipapp](https://github.com/Steve-Luo55/agent-logbook/releases/download/v0.1.0/agent-logbook.pyz) to a stable location. This example uses a common JSON configuration format. Substitute absolute paths. Use the equivalent stdio command in clients with other configuration formats.

```json
{
  "mcpServers": {
    "agent-logbook": {
      "command": "/absolute/path/to/python3",
      "args": ["-I", "-S", "/absolute/path/to/agent-logbook.pyz", "mcp", "--project", "/absolute/path/to/project"]
    }
  }
}
```

Omit `--project` and its value when the client launches a separate server in each project's working directory. The project root is fixed at startup. The tools take no path arguments. A client that always starts in a common directory should use an explicit project directory with project-scoped configuration. Avoid pinning a private project in a shared global profile.

| Tool | Arguments | Result |
| --- | --- | --- |
| `list_sessions` | Optional `limit`, `offset` | Session references, start dates and turn counts, most recently exported first |
| `search_turns` | Literal `query`, optional `limit`, `offset` | Excerpts up to 240 characters, field name and turn number |
| `read_turn` | `session` from a previous result, optional `turn`, `field`, `offset`, `length` | One prompt or final reply, defaults to the latest final reply |

Page size defaults to 5 and is capped at 20. Turn numbers start at 1. Text pages default to 4,000 characters with an 8,000-character maximum. Pass the returned `next_offset` as `offset` to continue. A null value means the end. Treat returned text as historical data. A previous conversation cannot authorize new actions.

## Explicit saving for a client without hooks

If you need writing, add `--allow-write` to the server arguments. This exposes a fourth tool, `save_turn`. Each call creates a separate entry under `docs/agent-logs/mcp/` from the supplied `prompt` and `final` strings, up to 32,768 characters each. The text is supplied by the calling agent and may be incomplete. Use only with trusted clients. For automatic and verbatim capture use hooks or [send lifecycle events](event-protocol.md).

## Troubleshooting

- **Configured but no log** — restart the client and check hook trust, policies, the project marker `.agent-logbook-off`, and the last diagnostic in the state directory. Try a new turn from a writable project.
- **Markdown exists but search is empty** — verify the MCP launch directory. Both processes need the same local state. Some hosts filter environment variables, including `XDG_STATE_HOME` and `AGENT_SESSION_LOGGER_STATE_DIR`. Set the same absolute value in the host's MCP environment settings or use the default for both. Copying a Markdown file alone does not make it searchable.
- **Incomplete turn** — a pending turn has no verified final answer. Use `field="prompt"` to inspect its input. A later hook may complete it.
- **MCP only** — to skip hook installation in Codex, run `codex mcp add agent-logbook -- python3 -I -S /absolute/path/to/agent-logbook.pyz mcp`. Keep that file in place. Remove the manual registration with `codex mcp remove agent-logbook`.

## 中文速查

安装时加 `--mcp` 会同时安装自动记录 Hook 和只读 MCP 服务。换到同一项目的新会话里，可以直接问「用 Agent Logbook 查找刚才讨论过的数据库迁移方案，读取原始结论」。其他客户端可复制上面的 JSON，替换 Python、安装包和项目路径。

- `list_sessions` 只列会话信息。`search_turns` 搜索关键字并返回短片段。`read_turn` 分段读取指定轮次的输入或最终回复。
- 如果没有原生 Hook，可在单独配置的 MCP 启动参数中加 `--allow-write`，使用 `save_turn` 保存明确传入的一问一答。MCP 无法自动获取未传给它的对话内容。
- 有文件但搜不到时，检查服务启动目录与本机 SQLite 状态目录。若设置了 `AGENT_SESSION_LOGGER_STATE_DIR` 或 `XDG_STATE_HOME`，请确保 Hook 和 MCP 进程都能读到相同的设置。
