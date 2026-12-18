# JSONL adapter · 自定义 Harness 接入

For automatic logging, forward one UTF-8 JSON event per line to `python3 agent-logbook.pyz ingest --jsonl`. Use stable session and turn IDs, pass the absolute project directory on the first event, and send the final visible reply after streaming finishes. Retry with the same IDs to avoid duplicates. The example below creates one complete turn. Only pass content the user has authorized you to save.

Harness 需要有会话和轮次的稳定 ID，并且能从本地回调提供用户原文及最终回复。接入时从生命周期回调转发事件。每条 JSON 使用 UTF-8，可逐条调用，也可按顺序通过 JSONL 批量导入。

```sh
python3 /absolute/path/to/session_logger.py ingest < event.json
python3 /absolute/path/to/session_logger.py ingest --jsonl < events.jsonl
```

## 最小事件流

把 `cwd` 替换为真实存在的项目绝对路径。以下三条事件共同生成 `docs/agent-logs/my-agent/<date>-s1.md`。

```jsonl
{"version":1,"harness":"my-agent","session_id":"s1","event":"session_start","cwd":"/absolute/path/to/project"}
{"version":1,"harness":"my-agent","session_id":"s1","event":"prompt","turn_id":"t1","text":"检查单元测试"}
{"version":1,"harness":"my-agent","session_id":"s1","event":"complete","turn_id":"t1","text":"测试结束。"}
```

| 字段 | 要求 |
| --- | --- |
| `version` | 固定为整数 `1` |
| `harness` | 自选稳定名称，匹配 `[a-z][a-z0-9-]{0,39}` |
| `session_id`、`turn_id` | 由 Harness 提供的稳定 ID，匹配 `[A-Za-z0-9_-]{1,160}`。可对原生 ID 做稳定编码 |
| `cwd` | 本会话首次事件必填，必须为现有项目的绝对路径 |
| `timestamp` | 可选，带时区的 ISO 8601 时间。缺省使用收到事件的 UTC 时间 |
| `text` | `prompt` 和 `complete` 必填，完整字符串 |

支持的事件如下。

- `session_start` 固定会话的项目与名称，适合在首次启动时调用。
- `prompt` 在收到真实用户输入时发送。每条实际输入应使用自己的 `turn_id`，即使文本相同。
- `complete` 在 Harness 确认该轮结束并交付最终文本时发送。应先在 Harness 内合并流式输出，并只提交一次最终文本。
- `failed` 和 `interrupted` 用于已确认的异常结束。两者都带 `turn_id`。
- `tool` 可选，带 `turn_id`、`tool_id`、`tool_name`。还可提供 `tool_input` 对象、文本 `tool_output`、`status`（`unknown`、`returned` 或 `failed`）和整数 `exit_code`。如果工具附带敏感信息，建议只转发产生摘要所需的字段。
- `checkpoint` 重试导出已写入 SQLite 的内容，可在会话结束时发送。

同一 Harness 下以 `session_id` 隔离状态，轮次与工具调用 ID 用于去重。重试时沿用原 ID 和内容，重新执行任务时使用新的轮次 ID。批量导入中途失败，修正对应事件后可重放原批。导入错误返回退出码 1。若在实时回调中调用，可捕获错误并保留原 Harness 的响应流程。

## Python 回调示例

使用标准库即可调用。同样的 stdin 协议可从 Node.js、Go、Rust、shell 或自定义 CLI 接入。

```python
import json
import subprocess
import sys
from pathlib import Path

logger = "/absolute/path/to/session_logger.py"
scope = {
    "version": 1,
    "harness": "my-agent",
    "session_id": "id-from-the-harness",
    "cwd": str(Path.cwd()),
}

def on_event(event, **fields):
    payload = dict(scope, event=event, **fields)
    subprocess.run(
        [sys.executable, logger, "ingest"],
        input=json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
        check=True,
    )

on_event("session_start")
on_event("prompt", turn_id="turn-a", text="输入原文")
on_event("complete", turn_id="turn-a", text="最终回复原文")
```
