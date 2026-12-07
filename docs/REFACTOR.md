# 实验四 Agent · 架构重构版（v2）

基于原来的 `get_time → web_search → web_fetch → 大模型` 链路，
按课程要求做了三件事：**架构规范化、插件动态加载、benchmark 接入**。

只关心输入输出的地方，现在只有 `index.py` 一个文件。

---

## 1. 目录结构

```
lab4/
├── index.py              # 唯一对外接口（UI、bench 只 import 这里）
├── AGENT.md              # 开发规则：谁能改什么、怎么加插件
├── core/                 # 内核，只用标准库
│   ├── config.py         #   配置加载：.bssh/config.json + 环境变量
│   ├── types.py          #   ToolResult / ToolSpec / EventBus
│   ├── registry.py       #   插件动态加载 + 工具注册表
│   ├── llm.py            #   模型客户端（openai / anthropic / topic）
│   ├── agent.py          #   模型自主决策的 agent loop
│   ├── pipeline.py       #   固定研究链（演示 / 刷榜用）
│   ├── presets.py        #   配置化 preset（原 preset_manager 的替代）
│   └── trace.py          #   执行轨迹，供刷榜与调优
├── plugins/              # 能力插件，可用第三方包
│   ├── time_tool.py      #   时间基准
│   ├── web_search.py     #   多后端检索（实现在 search_impl.py）
│   ├── web_fetch.py      #   正文抓取（实现在 fetch_impl.py）
│   ├── multimodal.py     #   多模态：抽图片链接、拼进模型消息
│   ├── memory.py         #   记忆：Yes/No 反馈、经验召回
│   ├── browser.py        #   浏览器爬取：playwright / 会话登录
│   └── api_adapter.py    #   协议适配层：注册自定义厂商
├── bench/entry.py        # 刷榜外包装：读题 → 答题 → 输出 JSON + trace
├── .bssh/                # 隐藏配置目录
│   ├── config.json       #   所有参数
│   ├── presets/default.json
│   └── active_preset.json
├── tests/test_arch.py    # 架构自检（12 项，不联网）
├── tui_app.py            # Textual 界面（演示用）
├── ask.py                # 常驻问答（支持 :yes / :no 反馈）
├── agent_cli.py          # 单问单答，带 --trace
└── run_tui.sh / run_ask.sh
```

## 2. 分层规则（对应老师的四条要求）

| 要求 | 落地方式 |
|---|---|
| 只关心输入输出 | `index.py` 导出 `run_research / Agent / search / fetch_best …`，外部不碰内部类 |
| 架构封闭独立 | `core/` 只 import 标准库，不 import 任何插件；`tests/test_arch.py` 用 AST 自动检查 |
| 规范写进规则文件 | `AGENT.md`：明确"改 core 前先说明影响面"，以及加插件的固定写法 |
| 配置外部化 | 参数、路径、模型、后端全在 `.bssh/config.json`；密钥只存环境变量名 |
| 插件动态加载 | `Registry` 按 `plugins.enabled` 用 `importlib` 加载，命令行入口不含任何插件名 |

## 3. 四个新插件

### 多模态（`multimodal.py`）

不是做上传页面，而是**让命令行程序读懂带图片的题**：

- 从题干里识别图片：`https://…a.png`、`![x](url)`、本地 `.png/.jpg/…`
- 下载后转 base64，拼成 OpenAI 多模态 content（`inline=true`）
- 纯文本模型不支持图片时，自动退回纯文字重试一次，并在结果里标 `images_dropped`
- 提供 `attach_image` 工具，模型可以主动"看一眼"某个链接

实测：题目带 `python-logo.png` 时，答案能描述出"双蛇 + python 字样"。

### Memory（`memory.py`）

- 每题答完自动写一条 `run` 记录（耗时、来源数、后端、是否成功）
- `ask.py` 里 `:yes` / `:no 原因` 写反馈，权重高于普通记录
- 下次问同类问题时按字符二元组重合度召回前 3 条，注入提示词
- 存储是一行一条 JSON（`var/memory.jsonl`），不依赖数据库

### 浏览器爬取（`browser.py`）

两个引擎自动降级：

| 引擎 | 能力 | 依赖 |
|---|---|---|
| `playwright` | 真浏览器、执行 JS、等选择器、截图 | `pip install playwright && playwright install chromium` |
| `requests` | 会话保持 + 表单登录 + Cookie 抓取 | 已有依赖，零安装 |

`engine: auto` 时优先 playwright，没装就自动用会话模式，
结果里会标 `[playwright]` / `[requests]`，不会假装成功。

### API 适配层（`api_adapter.py`）

三种协议已内置，可在 `.bssh/config.json` 切换：

```json
"llm": {"adapter": "openai"}     // DeepSeek、vLLM、one-api
"llm": {"adapter": "anthropic"}  // Claude Messages
"llm": {"adapter": "topic"}      // 自建网关：发 {question} 收 {answer}
```

还能声明别名厂商（例如换一家 OpenAI 兼容服务）：

```json
"tools": {"api_adapter": {"custom": [
  {"name": "moonshot", "type": "openai",
   "base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k"}
]}}
```

## 4. 配置与密钥

`.bssh/config.json` 常用项：

| 键 | 作用 |
|---|---|
| `llm.model` / `base_url` / `api_key_env` | 模型与网关，密钥只写变量名 |
| `plugins.enabled` | 插件开关，增删即热插拔 |
| `tools.web_search.backends` | 后端组合：`bing` / `bing-global` / `tavily` / `duckduckgo` |
| `tools.web_fetch.max_chars` | 正文上限，直接影响 token 消耗 |
| `tools.memory.recall` | 每次注入几条历史经验 |
| `paths.traces` | trace 落盘目录 |

环境变量可覆盖：`DSH_LLM_MODEL`、`DSH_SEARCH_BACKENDS`、`DSH_CONFIG`、`DSH_PRESET`。

密钥放 `.bssh/.env`（优先）或项目根 `.env`：

```
DEEPSEEK_API_KEY=sk-...
TAVILY_API_KEY=tvly-...
```

## 5. 怎么运行

```bash
cd /home/hadoop/lab4

./run_tui.sh                       # Textual 界面（演示用）
./run_ask.sh                       # 常驻问答：:h 帮助，:yes/:no 反馈，:q 退出
.venv/bin/python agent_cli.py "Python 3.13 是什么时候发布的？" --trace
.venv/bin/python tests/test_arch.py        # 架构自检
```

## 6. 刷榜接入

```bash
.venv/bin/python bench/entry.py "题干（可含图片链接）" --out /tmp/result.json
.venv/bin/python bench/entry.py --stdin < question.txt
.venv/bin/python bench/entry.py "问题" --agent      # 模型自主决策版
```

输出：`answer`（答案）+ `trace`（轨迹）+ `usage`（token）。
排名看准确率、token、耗时，三条对应三处可调：

| 指标 | 调哪里 |
|---|---|
| 准确率 | 后端组合、抓取条数、`memory_write` 记经验 |
| token | `web_fetch.max_chars`、`llm.max_tokens` |
| 耗时 | 检索 `timeout`、`web_fetch.tries`、并行候选数 |

实测同一题：固定链路约 4.1s / 2.6k token；`--agent` 自主模式约 13.3s / 15.5k token
（4 轮、5 次工具调用）。刷榜默认用固定链路，`--agent` 只在需要多跳推理时开。

## 7. 演示动线（3 分钟）

1. `./run_tui.sh` → 问「Python 3.13 是什么时候发布的？」→ 看答案 + 来源
2. `Ctrl+T` 切详细模式 → 看每个后端的条数/耗时、候选抓取命中情况
3. 退出，`./run_ask.sh` → 问一题 → 输入 `:no 票房口径不对` → 再问同类题，看记忆被召回
4. `python tests/test_arch.py` → 12 项全绿，说明架构合规
5. `python bench/entry.py "..."` → 展示刷榜 JSON 与 trace
