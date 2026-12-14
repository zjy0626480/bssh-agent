# 刷榜记录（WebSearch Bench）

当前平台：`https://bench.ainami.tech:3072`（2026-12-14 起）· bench：`websearch-bench@v1` · **5 题**
评测机要求 Runner 版本与平台一致（当前 `a33102e6a9b590c0`），旧版会返回 409。

历史平台：`https://bench.ainami.tech:3071` · `websearch-bench@v1` · 7 题（下表 1–5 轮均为旧平台成绩）。
评分：`accuracy@1` 优先，其次总 token，再其次耗时；单题上限 180s。

## 2026-12-14 迁移到 3072

- 旧 Runner 提交被拒：`409 Runner 版本不匹配`；从 `/downloads/harness-bench-linux-amd64` 手动替换，
  `harness-bench --version` = `a33102e6a9b590c0`（旧版备份 `harness-bench.bak-3071`）。
- 用原私有 User ID 登录，沿用参赛 ID `HB-7C021` 与设备绑定；`harness-bench list` 显示只有
  `websearch-bench@v1 · 5 题`，题库已从 7 题换成 5 题。
- 首次跑分 `run_jz3jpniyfxsfmysx5qg3yrrojj`：预检 `image-001` 通过；5/5 提交，
  0 超时 / 0 格式错误；**89,710 token / 235.00 s**；平台评判进行中（4/5，成绩以页面为准）。
- 合规：所有模型调用只使用 Runner 下发的 `--baseurl` / `--key`（`bench/headless.py` 覆盖
  `llm.base_url` 与 `api_key_env`），搜索仍走第三方；预检的临时代理检测已通过。

## 旧平台迭代过程（3071）

| 轮次 | 方案 | 准确率 | 总 token | 总耗时 | 名次 |
|---|---|---|---|---|---|
| 1 | 固定链路（搜一次 → 抓一页 → 生成） | 14.29% (1/7) | 20,687 | 56s | 9 |
| 2 | 同上，修正 Tavily 读错 `.env` 的问题 | 28.57% (2/7) | 24,922 | 62s | 9 |
| 3 | 切 `--agent` 多轮自主检索（8 轮 / 16 调用） | 57.14% (4/7) | 319,817 | 347s | 8 |
| 4 | 压缩回填文本、轮次降到 5/8、去掉浏览器工具 | 42.86% (3/7) | 179,330 | 261s | 15 |
| 5 | 加"预检索答案 + 证据汇总"（当前） | **71.43% (5/7)** | **130,445** | 283s | **6** |

## 当前方案的四个关键设计

1. **预检索（seed）**：开跑前先用 Tavily `search_depth=advanced&include_answer=true` 直接要一份带引用的初步答案。
   中文问句常把服务问出 `listing listing listing` 这种退化文本，检测到重复词或"not provided"时，
   让模型改写成一串英文关键词再问一次。
2. **自主检索**：模型拿到 seed 后仍可用 `get_time / web_search / web_fetch` 核对、换词、开新页面，
   最多 5 轮、8 次调用；相同工具+参数不重复执行。
3. **证据汇总**：所有工具结果单独收集，最后用一次温度 0 的调用"只从材料里抄答案"，
   避免多轮长上下文把结论带偏（这是第 3 轮 57% 波动到第 4 轮 42% 的主因）。
4. **反爬回退**：知乎主页桌面 UA 必 403，按域名切移动端 UA；页面只有 JS 骨架时改调
   `api/v4/members/<token>`，并把 JSON 压成 `key: value` 清单，`answer_count` 一眼可见。

## 逐题现状

| 题 | 考点 | 结果 |
|---|---|---|
| 1 | 索引卡 → 返回舱着陆通报（日期/时刻/场地） | 对 |
| 2 | 索引图 → UNESCO 北京中轴线（年份/编号/《考工记》） | 对 |
| 3 | 索引图 → CGPM 2022 新词头（ronna/quecto 与符号） | 对 |
| 4 | 知乎赵泠回答总数（截止 2026-12-09） | 差一个精确值：给出 21,464 |
| 5 | MiniMax 2026 中期业绩上市开支 | 对（5,733 千美元） |
| 6 | OpenAI 宣布证伪 4D 庞加莱猜想的时间 | 对（2026-12-04） |
| 7 | "喝大水 练薄肌 睡大觉" 最早提出者学历 | 材料口径冲突，未给出确定学历 |

第 4 题属于"快照数字"：平台按某个时点抓的数，事后任何检索都拿不到当时的确切值；
第 7 题属于"原始出处不可达"，公开报道只写身份不写学历。

## 复跑方式

```bash
cd /home/hadoop/lab4
./harness-bench run --data-id websearch-bench@v1 --rerun -- /home/hadoop/lab4/dsh-agent
```

每题题干与作答会落在 `var/agent_calls/call-*.json`，用于赛后复盘。
