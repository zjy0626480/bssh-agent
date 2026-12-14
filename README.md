# bssh-agent

一个可以联网做研究的命令行 Agent：**取时间 → 多后端检索 → 抓正文 → 大模型整理 → 带来源的答案**。

内核只用 Python 标准库，能力全部由插件提供。加一个能力只改配置文件，不动主流程。

```
┌──────────────┐   ┌──────────────┐   ┌──────────────┐
│  TUI / CLI   │   │  bench/entry │   │  你的代码     │
└──────┬───────┘   └──────┬───────┘   └──────┬───────┘
       └──────────────────┼──────────────────┘
                     index.py            ← 唯一对外接口
                          │
                  ┌───────┴────────┐
                  │   core/ 内核    │  config · registry · llm
                  │  仅标准库       │  trace · agent · pipeline
                  └───────┬────────┘
                          │  按 .bssh/config.json 动态加载
        ┌─────────┬───────┼────────┬─────────┬──────────┐
     time     web_search  web_fetch  memory  multimodal  browser
```

## 特点

| 能力 | 说明 |
|---|---|
| 多后端检索 | 博查 / Tavily / Bing 中文 / Bing 国际 并行，RRF 加权融合，URL 归一化去重，同站限流；后端失效（401/402/432）本轮熔断 |
| 查询扩展 | 长问句先压成关键词（去「截至…日」「请问」「多少」这类脚手架）再检索，另按题型补定向查询；结果跑题或空手时自动改用「实体名」「关键词」重搜 |
| 正文抓取 | 并行试抓 3 条候选，按文本密度选正文容器，过滤导航/版权噪声，输出质量分级；PDF 用 `pdftotext` + focus 定位 |
| 顺原始文件多跳 | 抓到的页面若链到公告/年报/白皮书 PDF，结果里会列出这些地址，缺口补检索可自动跟着读一层 |
| 多模态 | 从题干抽取图片（URL / Markdown / 本地路径）转 base64 送入视觉模型 |
| 长期记忆 | 每题落盘 JSONL，`:yes` / `:no 原因` 反馈，下次同类问题按相关度召回 |
| 失败降级 | 无 Key / 断网 / 后端全挂时退回本地摘要，命令行不会崩 |
| 时间预算 | 单题总预算可配，超时自动裁剪后续阶段并交出已有材料 |
| 可插拔协议 | OpenAI / Anthropic / 自定义 Topic 三种模型协议，适配器可注册 |

## 快速开始

```bash
git clone https://github.com/zjy0626480/bssh-agent.git
# 或（已配 SSH key）：git clone git@github.com:zjy0626480/bssh-agent.git
cd bssh-agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # 填入 DEEPSEEK_API_KEY
python ask.py             # 交互式问答
python -m textual run tui_app.py   # 或 ./run_tui.sh 打开 TUI
```

单次提问：

```bash
python bench/entry.py "Python 3.13 是什么时候发布的？"
```

`ask.py` 默认走 agent 多轮循环，终端会实时打印每一轮的工具调用：

```
── 第 1 轮 ──
  → get_time timezone="Asia/Shanghai"
  ← 2026-12-10 10:31:03 UTC+08:00 星期四 · 0 ms
  → web_search query="湛江天气预报 周末"
  ← 5 条 · 801 ms
── 第 2 轮 ──
  → web_fetch url="https://www.chuannei.cn/tianqi/zhanjiang2.html"
  ← 2607 字 · 260 ms
── 第 3 轮 ──
  （本轮未调用工具，直接作答）

...

轨迹：3 轮 · 3 次工具调用（get_time ×1 / web_search ×1 / web_fetch ×1）
trace 文件：var/traces/t1796869862158.json
```

`--pipeline` 切回固定四步链路，`--no-trace` 只看答案不看过程；
每轮的工具名、参数、结果和耗时同时写入 `var/traces/*.json`，答辩时可直接打开核对。

输出一行 JSON，含 `short_answer`（机器判分用的一句结论）、`answer`（完整回答）、`sources`、`trace`。

## 提交前先在本地跑通（重要）

Runner 只是把平台下发的 `--baseurl / --key` 替换进同一条命令，所以本地这条命令能跑通，
平台上一般不会出问题。**先用 DeepSeek 官方凭证在本地调通，再提交**（提交机会有限，平台 run 不是调试器）：

```bash
# 和 Runner 完全一样的命令
./dsh.cmd --baseurl https://api.deepseek.com --key sk-xxxx prompt "奶娃的由来"
# Linux / macOS
./dsh-agent --baseurl https://api.deepseek.com --key sk-xxxx prompt "奶娃的由来"
```

一键自检（凭证余额 → 静态测试 → 协议格式 → trace 校验 → 缺凭证不回落 .env）：

```bash
python scripts/precheck.py --key sk-xxxx --count 2
```

随机题批量自测（跑的是同一套命令行，统计耗时与答案，明细落 `var/selftest_last.json`）：

```bash
python tests/selftest_random.py --key sk-xxxx
python tests/selftest_random.py --key sk-xxxx --file tests/questions_hard.txt
```

## 目录结构

```
index.py            唯一对外接口（TUI / CLI / bench 都只 import 这个）
core/
  config.py         配置读取：.bssh/config.json + 环境变量
  registry.py       插件动态加载与工具注册
  llm.py            模型适配器（openai / anthropic / topic）
  pipeline.py       固定链路：时间→检索→抓取→作答，含时间预算
  agent.py          模型自主决策的 agent loop（可选）
  trace.py          执行轨迹
plugins/
  time_tool.py      当前时间
  web_search.py     多后端检索插件
  search_impl.py    检索实现（并行 + RRF 融合）
  web_fetch.py      正文抓取插件
  fetch_impl.py     抓取实现（并行候选 + 密度提正文）
  multimodal.py     图片抽取与多模态 content 拼装
  memory.py         记忆存取与召回
  browser.py        requests / playwright 双引擎
  api_adapter.py    自定义模型协议
bench/entry.py      评测包装：读题 → 调 index → 输出 JSON
tests/test_arch.py  架构自检（依赖方向、配置驱动、接口收敛）
docs/REFACTOR.md    这一版重构的动机与逐项对照说明
```

## 配置

所有参数集中在 `.bssh/config.json`，密钥只写变量名，真实值放 `.env`：

```json
{
  "llm": { "model": "deepseek-chat", "api_key_env": "DEEPSEEK_API_KEY", "timeout": 60 },
  "budget": { "deadline_s": 90 },
  "tools": {
    "web_search": { "backends": ["bing", "bing-global", "tavily"], "limit": 5, "timeout": 12 },
    "web_fetch":  { "max_chars": 3000, "timeout": 12, "tries": 3 },
    "memory":     { "path": "var/memory.jsonl", "recall": 3 }
  },
  "plugins": { "enabled": ["time_tool", "web_search", "web_fetch", "multimodal", "memory", "browser", "api_adapter"] }
}
```

环境变量优先级高于配置文件，方便临时切换模型或网关。

## 插件怎么写

一个插件就是一个模块，导出可选的四样东西：

```python
NAME = "my_tool"
def setup(settings: dict) -> None: ...          # 收到 tools.my_tool 配置
def tools() -> list[ToolSpec]: ...              # 注册给模型的工具
HOOKS = {"before_answer": fn, "after_answer": fn}   # 生命周期钩子
```

写进 `plugins.enabled` 即生效。加载失败只记录错误，不影响其他插件。

## 架构约束

`core/` 不允许 import 任何插件或第三方包（HTTP 用 `urllib`），保证内核可独立替换。
`tests/test_arch.py` 用 AST 扫描 import 语句，违规直接 FAIL：

```bash
python tests/test_arch.py
```

## 自定义模型网关

`llm.adapter` 支持三种协议。接自建网关时用 `topic`：

```json
{ "llm": { "adapter": "topic", "base_url": "http://your-gateway/answer",
           "topic_request_field": "question", "topic_response_field": "answer" } }
```

## License

MIT
