# Agent Logbook

[English](README.md) · [下载单文件版](https://github.com/Steve-Luo55/agent-logbook/releases/latest) · [MCP 接入](docs/mcp.md) · [自定义客户端](docs/event-protocol.md)

在 Codex 做完一半的项目，换到 Claude 或 agy 后，可以直接问「用 Agent Logbook 找到上次讨论数据库迁移的那一轮，读一下最终结论」。

原生 Hook 自动保存用户输入、最终回复和简短的工具摘要。记录过程无需额外模型调用。可选的 MCP 工具让 Agent 在同一个项目里按需查找和读取历史。两者都在本机运行，运行时只需 Python 标准库。

## 一次安装

需要 macOS 或 Linux、Python 3.9+，以及支持对应 Hook 的客户端。装有 uv 和 Git 时可以直接运行这一行。

```sh
uvx --from git+https://github.com/Steve-Luo55/agent-logbook@v0.1.0 agent-logbook install codex agy --mcp
```

把 `codex agy` 换成你使用的一个或多个客户端。去掉 `--mcp` 只安装自动记录。安装会修改所选客户端的用户配置，对加载该配置的各个项目生效。**日志以明文保留输入和回复原文**。需排除的项目请提前在根目录运行 `touch .agent-logbook-off`，标记存在期间也会禁止 MCP 访问该项目。已有记录会保留。

没有 uv 时，下载 [agent-logbook.pyz](https://github.com/Steve-Luo55/agent-logbook/releases/download/v0.1.0/agent-logbook.pyz) 和 [校验文件](https://github.com/Steve-Luo55/agent-logbook/releases/download/v0.1.0/agent-logbook.pyz.sha256) 到同一目录，再运行以下命令。

```sh
shasum -a 256 -c agent-logbook.pyz.sha256
python3 agent-logbook.pyz install codex agy --mcp
```

也可以在源码目录用 `python3 manage.py` 运行同样的命令。安装后可移除下载文件，请保留底层 Python 解释器。

重新启动对应客户端。Codex 首次安装后在 CLI 中输入 `/hooks`，审阅并信任本记录器的 Hook，再用 `/mcp` 查看 `agent-logbook`。Codex 和 Claude 用户级 Hook 在加载对应本机用户配置的项目中生效，包括在 VS Code 集成终端里启动的 CLI。IDE 扩展内的聊天由扩展是否加载这些 Hook 决定。[Codex Hook 文档](https://learn.chatgpt.com/docs/hooks) · [Claude Code Hook 文档](https://code.claude.com/docs/en/hooks)

| Harness | 入口 | 配置目录 |
| --- | --- | --- |
| Google Antigravity CLI | `python3 agent-logbook.pyz install agy` | `~/.gemini/config/hooks.json` |
| Codex CLI | `python3 agent-logbook.pyz install codex` | `$CODEX_HOME/hooks.json` 或 `~/.codex/hooks.json` |
| Claude Code | `python3 agent-logbook.pyz install claude` | `$CLAUDE_CONFIG_DIR/settings.json` 或 `~/.claude/settings.json` |
| Gemini CLI | `python3 agent-logbook.pyz install gemini` | `$GEMINI_CLI_HOME/.gemini/settings.json` 或 `~/.gemini/settings.json` |
| 其他 Harness | [JSONL 接入指南](docs/event-protocol.md) | 由 Harness 的生命周期回调调用 |

Claude Code 2.1.335+ 可用 `python3 agent-logbook.pyz install claude --claude-modern` 额外监听工具失败、轮次失败和中断事件。CLI 与 IDE 扩展共用配置且版本较旧时，使用默认安装命令。Gemini CLI 需要支持 `BeforeAgent` 和 `AfterAgent` 的版本。[Claude Code Hook 事件](https://code.claude.com/docs/en/hooks#hook-events) · [Gemini CLI Hook 文档](https://geminicli.com/docs/hooks/reference/)

Antigravity CLI 安装后重新启动 `agy`，在会话里输入 `/hooks` 查看 `agent-session-logger`。新会话的日志存放在项目的 `docs/agent-logs/agy/`。本地适配器从 Hook 接收 `lastUserInput`，从 CLI 提供的 transcript 读取已确认的最终回复。若 transcript 缺少完整文本，该轮保留待确认状态。[Antigravity CLI Hook 文档](https://antigravity.google/docs/hooks/)

可用 `--home` 指定独立账号的配置目录。

```sh
python3 agent-logbook.pyz install claude --home "$HOME/.claude-personal-pro"
```

安装器合并现有 Hook 配置，并在修改 JSON 文件前保存备份。Codex 和 Claude 的 MCP 注册走各自的 CLI。重复安装会更新本记录器的命令。安装完成后可移动或移除 Git checkout，Hook 会从客户端配置目录中的脚本运行。升级后重新执行安装命令即可更新脚本。

## 看日志

日志目录默认加入 Git 忽略规则。**若项目会发布整个 docs 目录，请额外从发布清单中排除 `docs/agent-logs/`**。只删除 Markdown 不会删除 SQLite 中的内容，后续事件可能重新导出。MCP 查询结果会进入客户端上下文，可能被发给模型服务商。仅将 MCP 接入你信任的客户端。

```text
你的项目/
└── docs/agent-logs/
    ├── codex/2026-12-11-<session-id>.md
    ├── claude/2026-12-11-<session-id>.md
    ├── agy/2026-12-11-<session-id>.md
    └── gemini/2026-12-11-<session-id>.md
```

- 首次识别的工作目录用于确定项目。优先选择最近的 Git 根目录，其次选择带项目标记的祖先目录。会话恢复、跨日或切换工作目录后，沿用首次记录的位置和文件名。没有项目标记时使用启动目录。
- 标题按轮次编号，从输入提取开头。在支持相应 HTML/CSS 的阅读器中最多显示两行。正文用动态围栏保护换行、缩进、代码块等原文，可以从日志源码提取。
- 工具摘要记录可取得的操作类别、部分文件路径及明确报告的退出状态或测试计数。输入和最终回复保持原样。日志正文可能含有敏感内容，请按本地私人文件管理。
- 状态保存在 `$XDG_STATE_HOME/agent-session-logger` 或 `~/.local/state/agent-session-logger`，也可通过 `AGENT_SESSION_LOGGER_STATE_DIR` 自定义。新文件和日志目录分别使用 `0600` 和 `0700`。日志目录自动设置 Git 忽略规则。Git 已跟踪的文件、第三方同步和备份仍由各自的设置控制。

## 管理

```sh
python3 agent-logbook.pyz status agy codex claude gemini
python3 agent-logbook.pyz disable codex
python3 agent-logbook.pyz uninstall claude
```

禁用会移除本记录器的 Hook 和由安装器注册的 MCP 服务。卸载同时移除本记录器的脚本，保留日志、状态和配置备份。重新启动客户端加载新配置。

## 记录边界

Hook 与 transcript 提供的可见文本决定归档内容。图片自身、隐藏推理、完整工具输出和安装前的历史对话不进入日志。Codex 和 Claude 的部分版本可从 transcript 中恢复已记录输入对应的最终回复。没有可验证的最终文本时，轮次保持待确认或显示失败、中断。

Codex 和较新的 Claude 会提供轮次 ID，可准确关联同一会话内并发到达或重放的 Hook。旧版 Claude 和当前 Gemini 的公开 Hook 可能只提供会话 ID，按单一活动轮次接续。对这两类客户端，请在不同终端使用各自的会话。工具事件缺少独立调用 ID 时，重复回调可能计入次数。

如果客户端加载了全局禁用 Hook 的配置或组织策略，先检查客户端的 Hook 设置与信任状态。`last-error-<harness>.txt` 在状态目录中只记录最近的时间与异常类型；后续事件会重试项目内的 Markdown 导出。

## 验证

```sh
python3 -m unittest discover -s tests -v
```

测试覆盖 MCP 项目隔离、按需写入、单文件包、原生适配器的安装和事件处理、原文保留、并发及重放、会话恢复、敏感工具字段过滤、配置保留、权限和失败重试。

本机装有相应的 CLI 后，可运行其原生集成测试。

```sh
python3 tests/smoke_cli.py codex claude
python3 tests/smoke_cli.py gemini
python3 tests/smoke_cli.py agy
```

集成测试通过临时用户配置启动真实 CLI，使用仅监听回环地址的模拟模型服务。每个 CLI 并发启动两个会话，再恢复其中一个会话并验证日志。Codex 的测试进程仅在临时配置中为已知测试 Hook 跳过信任提示。
