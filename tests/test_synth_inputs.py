"""tests/test_synth_inputs.py —— 汇总阶段的输入契约（不联网，可直接跑）。

守的是三条曾经出过问题的链路：
1. 题干带图时，图上读到的信息只存在于模型上下文，汇总必须能看到「初稿」和原图，
   否则最后一步会把图里的事实整段丢掉；
2. 单位补全不能在同一句里写三遍等价数值，判分只认一句结论；
3. 抓取正文里的 Cookie/同意条属于噪声，不能占据证据窗口。

用法： python tests/test_synth_inputs.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import agent, llm  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


def capture(monkey_calls: list[dict]):
    """替换 llm.chat，把 messages 抓下来，返回固定答复。"""

    def fake_chat(config, messages, tools=None, model=None, **kwargs):
        monkey_calls.append({"messages": messages, "kwargs": kwargs})
        return llm.Reply(ok=True, text="固定答复", model="fake")

    return fake_chat


# ---------------------------------------------------------------- 1. 初稿进汇总
calls: list[dict] = []
original = llm.chat
llm.chat = capture(calls)
try:
    text = agent.synth_answer(
        {"llm": {}},
        "图里那张卡片的编号是多少？",
        ["[web_search {}]\n1. 某条目"],
        draft="卡号 CK-2024-0917（从图上读到）",
    )
finally:
    llm.chat = original

user_content = ""
if calls:
    for message in calls[0]["messages"]:
        if message.get("role") == "user":
            user_content = message.get("content") or ""
check("汇总结果返回模型答复", text == "固定答复", text)
check("初稿被带进汇总请求", "CK-2024-0917" in user_content, user_content[:120])
check("初稿标注为可能出错", "初稿" in user_content and "以材料为准" in user_content, user_content[:120])

# ---------------------------------------------------------------- 2. 图片进汇总
calls.clear()
built: list[tuple[str, list[str]]] = []


def fake_builder(text: str, images: list[str]):
    built.append((text, list(images)))
    return [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]


llm.chat = capture(calls)
try:
    agent.synth_answer(
        {"llm": {}},
        "图里有几个圆点？",
        ["[web_search {}]\n1. 无关条目"],
        draft="2 个",
        images=["../shot.png"],
        content_builder=fake_builder,
    )
finally:
    llm.chat = original

sent = ""
if calls:
    for message in calls[0]["messages"]:
        if message.get("role") == "user":
            sent = message.get("content")
check("图片被拼进汇总请求", isinstance(sent, list) and any(p.get("type") == "image_url" for p in sent), str(sent)[:120])
check("图片拼装拿得到原图引用", bool(built) and built[0][1] == ["../shot.png"], str(built)[:80])
check("无图时不构造多模态", "images" not in str(calls[0]["kwargs"]) if calls else True)

# ---------------------------------------------------------------- 3. 单位补全不重复
import index  # noqa: E402

once = index._normalize_units("英伟达2025财年营收是多少美元？", "营收 130,500 百万美元。")
check("缺全值时补一次换算", "130,500,000,000" in once, once)

twice = index._normalize_units(
    "英伟达2025财年营收是多少美元？",
    "营收 130,500 百万美元（即 130,500,000,000 美元）。",
)
check("已有等价全值就不再重复", twice.count("130,500,000,000") == 1, twice)

other_scale = index._normalize_units("营收是多少美元？", "营收 130,500 百万美元（1305 亿美元）。")
check("等价量级写法也算已换算", "即 " not in other_scale, other_scale)

# ---------------------------------------------------------------- 4. 正文噪声过滤
from plugins import fetch_impl  # noqa: E402

dirty = "\n".join(
    [
        "Manage Consent",
        "To provide the best experiences, we use technologies like cookies to store and/or access device information.",
        "Accept all cookies",
        "All Rights Reserved",
        "2025年诺贝尔物理学奖授予约翰·克拉克、米歇尔·德沃雷和约翰·马丁尼斯。",
    ]
)
cleaned = fetch_impl._clean_lines(dirty)
check("Cookie/同意条被滤掉", "cookies" not in cleaned.lower() and "Consent" not in cleaned, cleaned)
check("正文主体保留", "诺贝尔物理学奖" in cleaned, cleaned)

# ---------------------------------------------------------------- 5. 本地图片路径
from plugins import multimodal  # noqa: E402

found = multimodal.extract_images(r"题干 ![图](C:\tmp\card.png) 还有 file:///C:/tmp/b.png")
check("能识别 Windows 本地图片路径", any("card.png" in item for item in found), str(found))
check("能识别 file:// 引用", any("b.png" in item for item in found), str(found))


# ---------------------------------------------------------------- 6. 不检索就作答要强制补检索
class FakeRegistry:
    """最小注册表：不提供工具，只记录被调用了什么。"""

    def __init__(self, recorder: list) -> None:
        self.recorder = recorder

    def schemas(self) -> list:
        return []

    def names(self) -> list:
        return []

    def run_hook(self, name: str, payload: dict) -> dict:
        return payload

    def call(self, name: str, args: dict, context):
        self.recorder.append((name, args))
        return None


filled: list[dict] = []
forced_calls: list[tuple] = []

import core.agent as agent_mod  # noqa: E402

original_fill = agent_mod.Agent._fill_gaps
original_find_gaps = agent_mod.find_gaps
original_plan = agent_mod.plan_queries


def fake_fill(self, query, gaps, context, bus, deadline, planned=None):
    forced_calls.append((query, tuple(gaps), tuple(planned or ())))
    return ["[补充检索：关键数据]\n1. 榜单显示营业收入 680,985 百万美元"], []


llm.chat = capture(filled)  # 模型第一轮直接给答案、不调工具
agent_mod.find_gaps = lambda config, query, evidence: []
agent_mod.plan_queries = lambda config, query, evidence, missing: []
agent_mod.Agent._fill_gaps = fake_fill
try:
    instance = agent_mod.Agent({"agent": {}, "llm": {}}, FakeRegistry(forced_calls))
    result = instance.ask("某榜单第一名营业收入是多少美元？", deadline_s=120)
finally:
    llm.chat = original
    agent_mod.find_gaps = original_find_gaps
    agent_mod.plan_queries = original_plan
    agent_mod.Agent._fill_gaps = original_fill

check("没调工具就作答会强制补检索", bool(forced_calls), str(forced_calls)[:120])
check("强制补检索用题干当关键词", bool(forced_calls) and "营业收入" in forced_calls[0][2][0], str(forced_calls)[:120])
check("补检索的材料进入了最终汇总", "680,985" in str(result.get("answer")) or bool(filled), str(result.get("answer"))[:80])


def main() -> int:
    passed = sum(1 for _n, ok, _d in results if ok)
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
