# AGENT.md — 本项目的开发规则（给人和给 AI 看的同一份）

## 0. 一句话

`core/` 是内核，`plugins/` 是能力，`index.py` 是唯一出口，`.bssh/` 是配置。
任何改动都必须守住这四层边界。

## 1. 目录职责

| 目录 / 文件 | 允许做什么 | 禁止做什么 |
|---|---|---|
| `core/` | 编排、注册表、模型客户端、trace、配置加载 | import 任何插件；import 任何第三方包（requests/lxml/playwright…） |
| `plugins/` | 具体能力（搜索、抓取、多模态、记忆、浏览器、协议适配） | 互相直接 import 实现细节；反向修改 core |
| `index.py` | 统一导出对外 API | 写业务逻辑 |
| `.bssh/` | 配置、preset、密钥文件 | 存放代码 |
| `bench/` | 刷榜外包装 | 改 Agent 本体 |

## 2. 硬性规则

1. **不改 core 不动脑子**：修改 `core/` 下的任何文件前，先说明"改哪个文件、为什么必须改、影响哪些调用方"，得到确认再动手。
2. **不写死**：路径、模型名、后端列表、条数、超时、密钥名，一律从 `.bssh/config.json` 读；代码里只允许相对路径常量和一个兜底 DEFAULTS。
3. **不写死密钥**：配置只存环境变量名（`api_key_env`），真实 Key 放 `.bssh/.env` 或系统环境变量，且该文件不进版本库。
4. **core 不引第三方包**：HTTP 用 `urllib`，JSON 用 `json`。要发请求、要解析 HTML，写到插件里。
5. **对外只用 index**：`tui_app.py`、`ask.py`、`bench/entry.py` 只能 `import index`，不得 `from plugins.web_search import ...`。
6. **插件必须可失败**：任何插件抛异常都只能让本次工具调用失败，不能让 Agent 起不来或崩掉。加载失败要在 `Registry.failed` 里留痕。
7. **改完必须测**：`tests/test_arch.py` 全绿 + 至少跑一次真实检索，才算完成。
8. **渐进披露**：提示词只写通用规则，且统一在 `core/prompts.py` 以共享片段组装（`DEFAULT_SYSTEM` / `BENCH_SYSTEM_PROMPT` / `SYNTH_SYSTEM` 不各写一份）；题型专项口径由「题干形态信号（`core/signals.py`）→ `prompts.query_hints` 随题注入 / 工具输出钩子 / 汇总附注」按需给出。工具结果优先返回结构化块（列表条目、主页字段、页面日期、页面主题/分类、focus 命中行、正文配图与关键链接）再给长正文，长正文保留首尾；对话历史超过 `agent.history_chars` 时由 `core/agent._compact_history` 压缩旧工具输出，完整证据始终保留在 evidence 池。提示词与工具参数里不得写死具体题目、实体、站点或后端清单（后端名从配置动态生成）。

## 3. 新增一个插件

```python
# plugins/my_plugin.py
from core.types import ToolResult, ToolSpec

NAME = "my_plugin"

def setup(settings: dict) -> None:      # 可选，读配置
    ...

def tools() -> list[ToolSpec]:          # 必须
    return [ToolSpec(name="my_tool", description="...", parameters={...}, handler=_handle)]

HOOKS = {"before_answer": _hook}        # 可选
```

然后在 `.bssh/config.json` 的 `plugins.enabled` 里加上 `"my_plugin"`，重启即生效——**不要**去改 `tui_app.py` 或 `index.py` 里的写死列表。

## 4. 钩子约定

| 钩子 | 时机 | 可读写字段 |
|---|---|---|
| `extract_images` | 拿到题干后 | `query` → `images` |
| `before_answer` | 调模型前 | `query/time/report/page` → `memories` |
| `answer_content` | 组装消息时 | `content/images` → `content` |
| `user_message` | agent loop 用户消息 | `query/images` → `content/images` |
| `after_answer` | 答案产出后 | `query/answer/digest/report` |

## 5. 验收口径

- 架构：`python tests/test_arch.py` 通过（core 无第三方 import、配置无硬编码路径、插件按配置加载）
- 功能：`./run_tui.sh` 能出答案；`./run_ask.sh "问题"` 能出一问一答
- 刷榜：`python bench/entry.py "问题" --json` 输出合法 JSON，含 `answer` 与 `trace`
