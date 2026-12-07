# bench — WebSearchBench 接入说明

## 1. 为什么这样接

老师的要求是"给 Agent 外面包一层，不动本体"。所以：

- Agent 本体：`index.py` 暴露的 `run_research()` / `Agent.ask()`
- 外包装：`bench/entry.py`，只负责读题、调用、输出 JSON + trace
- 换题库、换评测脚本，都不用改 `core/` 和 `plugins/`

## 2. Runner 侧怎么用

Runner 启动一个"能独立答题"的命令，本包装的约定是：

```bash
# 题目作为参数（最简单）
python bench/entry.py "题干内容"

# 题目从 stdin 进来（Runner 常这样传，避免超长参数/引号问题）
python bench/entry.py --stdin < /tmp/question.txt

# 同时落盘一份，方便排查
python bench/entry.py "题干" --out /tmp/result.json
```

stdout 是一行纯 JSON，字段见 `entry.py` 顶部注释。关键三个：

| 字段 | 含义 |
|---|---|
| `answer` | 交给评测的答案文本 |
| `trace` | 执行轨迹（每步工具、参数、耗时、是否成功） |
| `usage` | 模型 token 用量，用于排名里的 token 消耗 |

## 3. 适配不同 Runner 的协议

如果 Runner 要求的字段名不一样，改 `build_payload()` 一处即可，例如：

```python
return {"task_id": task_id, "final_answer": answer.get("text", ""), ...}
```

## 4. 多模态题

题干里的图片链接会被 `multimodal` 插件自动识别（`.png/.jpg/.jpeg/.webp/.gif`），
下载后以 base64 拼进消息，所以 `entry.py` 不需要额外参数。

`images` 字段会回填识别到的图片地址，便于确认"到底看没看到图"。

## 5. 刷榜调优路径

1. 先看 `trace.steps`：哪一步慢、哪个后端 FAIL、抓取是不是全失败
2. 检索侧：`.bssh/config.json` 调 `tools.web_search`（后端组合、limit）
3. 抓取侧：`max_chars` 太大吃 token，太小信息不够
4. 答案侧：`llm.max_tokens` 压到刚够用，排名里 token 权重很高
5. 记忆侧：同类题反复错时，用 `memory_write` 记一条经验，下次会注入提示词
