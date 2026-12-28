"""tests/test_trace_fixes.py —— 本轮错题 trace 修复的离线回归（不联网、不调模型）。

覆盖这批改动里的纯规则部分：
1. index._tighten_answer：比例题收敛、去说明性括注/字段标签、并列数值、
   缺失项「未公开」收敛（不改变事实，只收敛格式）
2. compose_material：有真实抓取/检索材料时不再把预检索提示当证据
3. fetch_impl._markdown_images / _weibo_status_fetch：博文配图地址的回收
4. fetch 的多 UA 重试顺序（桌面 → 移动 → 通用抓取 UA），404 不重试
5. Agent.ask：模型轮次返回失败但已有材料时，不判整题失败而是转汇总

用法： python tests/test_trace_fixes.py
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import index  # noqa: E402
from core import agent as agent_mod  # noqa: E402
from core.types import ToolResult  # noqa: E402
from plugins import fetch_impl  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


# ---------------------------------------------------------------- 1. _tighten_answer
_t1 = index._tighten_answer(
    "Anthropic 2024 年报告中，宽过滤（broad filter）移除了多少比例的 token？",
    "宽过滤（broad filter）移除了 3% 的 token。",
)
check("比例题只留百分数", _t1 == "3%", _t1)

_t2 = index._tighten_answer(
    "该活动占比多少，参与用户有多少人？",
    "占比 3%；用户 100 人",
)
check("多数值题不误收敛成单个百分数", _t2 == "占比3%；用户 100 人", _t2)

_t3 = index._tighten_answer(
    "知乎某答主获赞最高的回答涉及什么领域？",
    "法律领域（交通事故责任认定与侵权责任纠纷）",
)
check("领域题去掉括注并收敛为领域词", _t3 == "法律", _t3)

_t3b = index._tighten_answer(
    "知乎某答主获赞最高的回答是什么领域？",
    "零售商业、超市经营与企业经营管理领域。",
)
check("领域题并列多项只保留核心领域", _t3b == "零售商业", _t3b)

_t3c = index._tighten_answer(
    "该频道播放量最高的视频涉及什么领域？",
    "颱風與水災等氣象災害（環境議題）領域。",
)
check("领域题「例子+等+类别」取类别词并转简体", _t3c == "气象灾害", _t3c)

_t3d = index._tighten_answer(
    "YouTube 频道播放量最高的视频涉及什么领域？",
    "軍事",
)
check("繁体领域词转简体", _t3d == "军事", _t3d)

_t4 = index._tighten_answer(
    "长安大学两篇论文的第一作者分别是谁？",
    "海面目标检测论文第一作者：丁健刚；智能网联汽车动态协同换道论文第一作者：王振。",
)
check("去掉字段标签前缀", _t4 == "丁健刚；王振", _t4)

_t5 = index._tighten_answer(
    "Dove's Guide 该钟架更新日期、来源、共用钟架与 Layout 代码？",
    "5 Sep 2009；Rod Bickerton via 00008070；1 号和 3 号钟共用 1 号钟架；Layout 代码 2.X1",
)
check(
    "钟号保持量词、无冒号栏目名去掉",
    _t5 == "5 Sep 2009；Rod Bickerton via 00008070；1号和3号钟共用1号钟架；2.X1",
    _t5,
)

_t6 = index._tighten_answer(
    "自注意力示意图里三个问项的两组数值分别是多少？",
    "112 和 96；14 和 12；0.88 和 0.12",
)
check("裸数值并列改成顿号", _t6 == "112、96；14、12；0.88、0.12", _t6)

_t7 = index._tighten_answer(
    "抖音某博主主页公开标注的年龄和所在地是什么？",
    "年龄主页未公开标注；所在地：上海（IP属地：上海）。",
)
check("主页缺失项收敛为未公开且保留所在地", _t7 == "未公开；上海", _t7)

_t8 = index._tighten_answer(
    "该博主主页公开标注的年龄和所在地是什么？",
    "未公开；所在地：四川",
)
check("未公开保持并去掉所在地标签", _t8 == "未公开；四川", _t8)


# ---------------------------------------------------------------- 2. compose_material
_seed = "[预检索答案]\n与本题无关的旧候选 Yuki Yuki"
_page = "[web_fetch {\"url\": \"https://example.com/post\"}]\n正文榜首：小甲"
_search = "[web_search {\"query\": \"x\"}]\n检索结果：小乙"
_m_page = agent_mod.compose_material([_seed, _page])
check("有真实正文时预检索提示不进汇总", "Yuki Yuki" not in _m_page and "小甲" in _m_page, _m_page[:80])
_m_search = agent_mod.compose_material([_seed, _search])
check("有检索结果时预检索提示不进汇总", "Yuki Yuki" not in _m_search and "小乙" in _m_search, _m_search[:80])
_m_only = agent_mod.compose_material([_seed])
check("只有预检索时仍作为兜底材料保留", "Yuki Yuki" in _m_only, _m_only[:80])

# 校验材料用完整证据：长材料里靠后的学校名/数字不能被 9000 字窗口截掉而误删
_long_page = (
    "[web_fetch {\"url\": \"https://example.edu/a\"}]\n"
    + ("填充材料 " * 2000)
    + "\n证据：作者就读于南京邮电大学，共 120 条\n"
    + ("尾部材料 " * 2000)
)
_ev_long = [_seed, _long_page]
_check_material = agent_mod._verify_material(_ev_long)
check(
    "_verify_material 保留 9000 字窗口外的证据且不带预检索",
    "南京邮电大学" in _check_material and "Yuki Yuki" not in _check_material,
    str(len(_check_material)),
)
check(
    "compose_material 汇总窗口仍会省略中段（靠校验用完整材料兜底）",
    "南京邮电大学" not in agent_mod.compose_material(_ev_long),
)

# 长材料首尾都要保留：更新日志的 2009 年记录/表格/工具追加提示常在页尾
_tail_page = (
    "[web_fetch {\"url\": \"https://example.org/updates\"}]\n"
    + ("填充材料 " * 2000)
    + "\n中间事实：甲乙丙丁\n"
    + ("填充材料 " * 2000)
    + "\n5 Sep 2009 | 1-3: turning, frame id added | Rod Bickerton via 00008070"
)
_m_tail = agent_mod.compose_material([_tail_page])
check(
    "compose_material 长页首尾保留、中段省略",
    "5 Sep 2009" in _m_tail
    and "00008070" in _m_tail
    and "中间事实：甲乙丙丁" not in _m_tail
    and "中间省略" in _m_tail,
    _m_tail[-160:],
)

# 浏览器抓取 / 强制检索 / 港股披露证据也要进汇总（此前前缀不在白名单会被丢）
_extra_kinds = [
    "[browser_fetch {\"url\": \"https://example.org/b\"}]\n浏览器正文：丙丁",
    "[强制检索]\n强制检索结果：戊己",
    "[hk_disclosure 示例公司]\n披露原文：庚辛",
]
_m_extra = agent_mod.compose_material([_seed] + _extra_kinds)
check(
    "browser_fetch/强制检索/hk_disclosure 证据进入汇总",
    all(word in _m_extra for word in ("浏览器正文：丙丁", "强制检索结果：戊己", "披露原文：庚辛"))
    and "Yuki Yuki" not in _m_extra,
    _m_extra[:200],
)
_checked_text, _checked_issues = agent_mod.ground.check(
    "张三；南京邮电大学；共 120 条", _check_material, "谁毕业于哪所学校，共多少条？"
)
check(
    "窗口外的学校名/数字不被误判未出现",
    "南京邮电大学" in _checked_text and "120" in _checked_text and not _checked_issues,
    f"{_checked_text} | {_checked_issues}",
)


# ---------------------------------------------------------------- 3. markdown 配图回收
_md = (
    "正文 ![榜单](https://wx1.sinaimg.cn/mw2000/abc.jpg)\n"
    "![表情](https://face.t.sinajs.cn/x.png)\n"
    "![图标](https://example.com/static/icon.png)\n"
    "![矢量](https://example.com/static/a.svg)\n"
    "![第二张](https://example.com/pic/b.png?x=1)\n"
)
_imgs = fetch_impl._markdown_images(_md)
_urls = [item["url"] for item in _imgs]
check(
    "markdown 配图回收并过滤表情/图标/svg",
    _urls == ["https://wx1.sinaimg.cn/mw2000/abc.jpg", "https://example.com/pic/b.png?x=1"],
    str(_urls),
)
check("markdown 配图保留 alt", _imgs and _imgs[0].get("alt") == "榜单", str(_imgs[:1]))


# ---------------------------------------------------------------- 4. 微博状态接口
class _Resp:
    def __init__(self, status=200, payload=None, body=b"", content_type="application/json; charset=utf-8"):
        self.status_code = status
        self._payload = payload
        self._body = body
        self.headers = {"Content-Type": content_type}
        self.encoding = "utf-8"
        self.url = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            err = fetch_impl.requests.HTTPError(f"{self.status_code} Client Error")
            err.response = self
            raise err
        return None

    def iter_content(self, size):
        if self._body:
            yield self._body

    def close(self):
        return None


_orig_get = fetch_impl.requests.get
_orig_json_fb = fetch_impl._json_fallback
_orig_proxy = fetch_impl._proxy_text
_orig_render = fetch_impl._render_scrape
_orig_find_gaps = agent_mod.find_gaps
_orig_plan = agent_mod.plan_queries
_orig_chat = agent_mod.llm.chat

try:
    fetch_impl._HOST_FAILS.clear()
    fetch_impl._WEIBO_STATUS_CACHE.clear()
    _weibo_calls: list[str] = []

    def _fake_weibo_get(url, headers=None, **kwargs):
        _weibo_calls.append(url)
        return _Resp(
            payload={
                "data": {
                    "text": "2026年11月粉丝互动榜：第一名 @小甲",
                    "created_at": "2026-11-30",
                    "user": {"screen_name": "王者世界"},
                    "pics": [{"large": {"url": "https://wx1.sinaimg.cn/mw2000/abc.jpg"}}],
                }
            }
        )

    fetch_impl.requests.get = _fake_weibo_get
    _wpage = fetch_impl.fetch("https://m.weibo.cn/detail/5371368045548039", max_chars=2000)
    check(
        "微博博文走状态接口拿到正文与配图",
        _wpage.get("ok")
        and _wpage.get("via") == "weibo-status"
        and "小甲" in _wpage.get("text", "")
        and [i.get("url") for i in (_wpage.get("page_images") or [])]
        == ["https://wx1.sinaimg.cn/mw2000/abc.jpg"],
        str(_wpage)[:160],
    )
    check(
        "微博状态接口地址正确",
        _weibo_calls == ["https://m.weibo.cn/statuses/show?id=5371368045548039"],
        str(_weibo_calls),
    )
    # 接口式地址（?id=…）也能解析，且缓存按本次 max_chars 返回、不污染完整正文
    _w_small = fetch_impl.fetch("https://m.weibo.cn/statuses/show?id=5371368045548039", max_chars=500)
    _w_full = fetch_impl.fetch("https://m.weibo.cn/statuses/show?id=5371368045548039", max_chars=2000)
    _w_view = fetch_impl._weibo_page_view(_w_full, 12)
    check(
        "微博 ?id= 地址命中缓存且视图按 max_chars 截断",
        _w_small.get("via") == "weibo-status"
        and _w_view.get("chars") == 12
        and "小甲" in _w_full.get("text", "")
        and len(_weibo_calls) == 1,
        f"{_w_small.get('via')} {_w_view.get('chars')} {len(_weibo_calls)}",
    )

    # ---- 5. 多页抓取结果保留配图与原始文件链接
    from plugins import web_fetch as web_fetch_mod

    _multi = web_fetch_mod._format_multi(
        [
            {
                "ok": True,
                "url": "https://example.edu/list.htm",
                "title": "通知列表第1页",
                "chars": 220,
                "quality": "high",
                "text": "2024-08-01 关于XX的通知\n" * 12,
                "page_images": [{"url": "https://img.example/rank.jpg", "alt": "榜单"}],
                "doc_links": [{"text": "原始通知", "url": "https://example.edu/a.pdf"}],
            }
        ],
        query="2024-08-01 至 2024-09-30 发布了多少条通知",
    )
    _multi_text = _multi.content or ""
    check(
        "多页结果回传本页正文图片与原始文件链接",
        _multi.ok
        and "https://img.example/rank.jpg" in _multi_text
        and "https://example.edu/a.pdf" in _multi_text,
        _multi_text[-200:],
    )

    # ---- 5b. Agent.ask：all_pages 结果的 page_images 也能进页内图片兜底
    class _FakeRegistryPages:
        def schemas(self):
            return [{"type": "function", "function": {"name": "web_fetch"}}]

        def names(self):
            return ["web_fetch"]

        def run_hook(self, name, payload):
            return payload

        def call(self, name, args, context):
            return ToolResult(
                ok=True,
                content="第1页：2026年11月粉丝互动榜 第一名 小甲",
                data={
                    "pages": [
                        {
                            "ok": True,
                            "page_images": [
                                {"url": "https://wx1.sinaimg.cn/mw2000/abc.jpg", "alt": "榜单"}
                            ],
                        }
                    ]
                },
                elapsed_ms=5,
            )

    _pages_chat_calls: list[bool] = []

    def _fake_chat_pages(config, messages, tools=None, model=None, **kwargs):
        _pages_chat_calls.append(bool(tools))
        if tools and sum(1 for flag in _pages_chat_calls if flag) == 1:
            return agent_mod.llm.Reply(
                ok=True,
                text="抓取多页列表",
                model="fake",
                tool_calls=[
                    {
                        "id": "c9",
                        "type": "function",
                        "function": {
                            "name": "web_fetch",
                            "arguments": json.dumps(
                                {"urls": ["https://example.edu/p1", "https://example.edu/p2"], "all_pages": True}
                            ),
                        },
                    }
                ],
            )
        if tools:
            return agent_mod.llm.Reply(ok=True, text="榜单第一是小甲", model="fake")
        return agent_mod.llm.Reply(ok=True, text="小甲", model="fake")

    agent_mod.llm.chat = _fake_chat_pages
    try:
        _inst_pages = agent_mod.Agent(
            {"agent": {"max_rounds": 2, "max_tool_calls": 5}, "llm": {"max_tokens": 1200}},
            _FakeRegistryPages(),
        )
        _res_pages = _inst_pages.ask("2026年11月粉丝互动榜第一名是谁？", deadline_s=120)
    finally:
        agent_mod.llm.chat = _orig_chat

    check(
        "all_pages 抓取到的页内配图进入兜底池",
        int(((_res_pages.get("trace") or {}).get("counters") or {}).get("forced_page_image") or 0) == 1,
        str(((_res_pages.get("trace") or {}).get("counters") or {})),
    )

    # ---- 5. fetch 多 UA 重试：403 依次试桌面 → 移动 → 通用抓取 UA
    _ua_seen: list[str] = []

    def _fake_403(url, headers=None, **kwargs):
        _ua_seen.append((headers or {}).get("User-Agent", ""))
        err = fetch_impl.requests.HTTPError("403 Client Error")
        err.response = types.SimpleNamespace(status_code=403)
        raise err

    fetch_impl._HOST_FAILS.clear()
    fetch_impl.requests.get = _fake_403
    fetch_impl._json_fallback = lambda *a, **k: None
    fetch_impl._proxy_text = lambda *a, **k: None
    fetch_impl._render_scrape = lambda *a, **k: None
    _fail_page = fetch_impl.fetch("https://dove.example/updates?tower=10180", max_chars=2000)
    check(
        "403 时按桌面→移动→通用抓取 UA 依次重试",
        _ua_seen == [fetch_impl.USER_AGENT, fetch_impl.ANTI_BOT_UA, fetch_impl.PLAIN_FETCH_UA],
        str(_ua_seen),
    )
    check("三轮 UA 都 403 时如实返回失败", not _fail_page.get("ok"), str(_fail_page)[:80])

    # 换到通用抓取 UA 后 200：应继续解析正文并返回成功
    _ua_seen2: list[str] = []

    def _fake_403_then_ok(url, headers=None, **kwargs):
        ua = (headers or {}).get("User-Agent", "")
        _ua_seen2.append(ua)
        if ua != fetch_impl.PLAIN_FETCH_UA:
            err = fetch_impl.requests.HTTPError("403 Client Error")
            err.response = types.SimpleNamespace(status_code=403)
            raise err
        resp = _Resp(
            body='{"title": "Updates", "content": "Updated 5 Sep 2009 by Rod Bickerton via 00008070"}'.encode("utf-8")
        )
        resp.url = url
        return resp

    fetch_impl._HOST_FAILS.clear()
    fetch_impl.requests.get = _fake_403_then_ok
    _ok_page = fetch_impl.fetch("https://dove.example/updates?tower=10180", max_chars=2000)
    check(
        "通用抓取 UA 返回 200 时正常出正文",
        _ok_page.get("ok")
        and "5 Sep 2009" in _ok_page.get("text", "")
        and _ua_seen2 == [fetch_impl.USER_AGENT, fetch_impl.ANTI_BOT_UA, fetch_impl.PLAIN_FETCH_UA],
        str(_ok_page)[:120],
    )

    # 404 不应换 UA 重试
    _ua_seen3: list[str] = []

    def _fake_404(url, headers=None, **kwargs):
        _ua_seen3.append((headers or {}).get("User-Agent", ""))
        err = fetch_impl.requests.HTTPError("404 Client Error")
        err.response = types.SimpleNamespace(status_code=404)
        raise err

    fetch_impl._HOST_FAILS.clear()
    fetch_impl.requests.get = _fake_404
    _missing = fetch_impl.fetch("https://dove.example/not-found", max_chars=2000)
    check("404 不换 UA 重试", (not _missing.get("ok")) and len(_ua_seen3) == 1, str(_ua_seen3))

    # ---- 6. Agent.ask：已有材料时某轮模型失败仍继续汇总
    import json as _json

    class _FakeRegistry:
        def schemas(self):
            return [{"type": "function", "function": {"name": "web_fetch"}}]

        def names(self):
            return ["web_fetch"]

        def run_hook(self, name, payload):
            return payload

        def call(self, name, args, context):
            return ToolResult(
                ok=True,
                content="列表页正文：2024-08-01 至 2024-09-30 共 12 条本科生通知",
                data={"page": {"page_images": []}},
                elapsed_ms=5,
            )

    _chat_calls: list[dict] = []

    def _fake_chat(config, messages, tools=None, model=None, **kwargs):
        _chat_calls.append({"tools": tools, "kwargs": kwargs, "messages": messages})
        if tools:
            if len(_chat_calls) == 1:
                return agent_mod.llm.Reply(
                    ok=True,
                    text="先抓取列表页",
                    model="fake",
                    tool_calls=[
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "web_fetch",
                                "arguments": _json.dumps({"url": "https://example.edu/list.htm"}),
                            },
                        }
                    ],
                )
            return agent_mod.llm.Reply(ok=False, error="模型输出被截断", model="fake")
        return agent_mod.llm.Reply(ok=True, text="12 条", model="fake")

    agent_mod.llm.chat = _fake_chat
    agent_mod.find_gaps = lambda config, query, evidence: []
    agent_mod.plan_queries = lambda config, query, evidence, missing: []
    try:
        _inst = agent_mod.Agent(
            {"agent": {"max_rounds": 3, "max_tool_calls": 5}, "llm": {"max_tokens": 1200}},
            _FakeRegistry(),
        )
        _res = _inst.ask("某校 2024-08-01 至 2024-09-30 本科生通知共多少条？", deadline_s=120)
    finally:
        agent_mod.llm.chat = _orig_chat

    _round_budgets = [c["kwargs"].get("max_tokens") for c in _chat_calls if c["tools"]]
    check(
        "模型轮次失败但已有材料时仍汇总出答案",
        bool(_res.get("ok")) and "12" in str(_res.get("answer")),
        str(_res.get("answer"))[:60],
    )
    check(
        "模型轮次输出预算至少 3000",
        bool(_round_budgets) and all((b or 0) >= 3000 for b in _round_budgets),
        str(_round_budgets),
    )
    check(
        "记录一次 llm_error 计数",
        int((_res.get("trace") or {}).get("counters", {}).get("llm_error") or 0) == 1,
        str((_res.get("trace") or {}).get("counters")),
    )
finally:
    fetch_impl.requests.get = _orig_get
    fetch_impl._json_fallback = _orig_json_fb
    fetch_impl._proxy_text = _orig_proxy
    fetch_impl._render_scrape = _orig_render
    fetch_impl._HOST_FAILS.clear()
    fetch_impl._WEIBO_STATUS_CACHE.clear()
    agent_mod.find_gaps = _orig_find_gaps
    agent_mod.plan_queries = _orig_plan
    agent_mod.llm.chat = _orig_chat


# ---------------------------------------------------------------- 7. attach_image 循环内带图
class _FakeRegistryImg:
    def schemas(self):
        return [{"type": "function", "function": {"name": "attach_image"}}]

    def names(self):
        return ["attach_image"]

    def run_hook(self, name, payload):
        if name == "answer_content":
            parts = [{"type": "text", "text": payload.get("content", "")}]
            for ref in payload.get("images") or []:
                parts.append({"type": "image_url", "image_url": {"url": ref}})
            return {"content": parts}
        return payload

    def call(self, name, args, context):
        ref = (args or {}).get("ref", "")
        if ref and ref not in context.images:
            context.images.append(ref)
        return ToolResult(
            ok=True,
            content=f"{ref} 已读入（10 KB）",
            data={"images": [{"ref": ref, "chars": 10000}], "refs": [ref], "errors": []},
            elapsed_ms=5,
        )


_img_seen: list[list[dict]] = []


def _fake_chat_img(config, messages, tools=None, model=None, **kwargs):
    _img_seen.append(messages)
    if tools and len(_img_seen) == 1:
        return agent_mod.llm.Reply(
            ok=True,
            text="先看图片",
            model="fake",
            tool_calls=[
                {
                    "id": "img1",
                    "type": "function",
                    "function": {
                        "name": "attach_image",
                        "arguments": json.dumps({"ref": "https://img.example/chart.png"}),
                    },
                }
            ],
        )
    if tools:
        return agent_mod.llm.Reply(ok=True, text="图中最高 12", model="fake")
    return agent_mod.llm.Reply(ok=True, text="12", model="fake")


agent_mod.llm.chat = _fake_chat_img
try:
    _inst_img = agent_mod.Agent(
        {"agent": {"max_rounds": 2, "max_tool_calls": 3}, "llm": {"max_tokens": 1200}},
        _FakeRegistryImg(),
    )
    _res_img = _inst_img.ask("图里最高的是多少？", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat

_img_second = _img_seen[1] if len(_img_seen) > 1 else []
_img_last = _img_second[-1] if _img_second else {}
check(
    "attach_image 后在循环内追加带图 user 消息",
    isinstance(_img_last.get("content"), list)
    and any(
        part.get("type") == "image_url"
        and (part.get("image_url") or {}).get("url") == "https://img.example/chart.png"
        for part in (_img_last.get("content") or [])
        if isinstance(part, dict)
    ),
    str(_img_last)[:160],
)
check(
    "循环带图计数并入 trace",
    int(((_res_img.get("trace") or {}).get("counters") or {}).get("loop_images") or 0) == 1,
    str(((_res_img.get("trace") or {}).get("counters") or {})),
)

# 模型不支持图片输入时：自动降级纯文本重试，不把循环打挂
_fallback_calls: list[list[dict]] = []


def _fake_chat_no_vision(config, messages, tools=None, model=None, **kwargs):
    _fallback_calls.append(messages)
    if tools and len(_fallback_calls) == 1:
        return agent_mod.llm.Reply(
            ok=True,
            text="先看图片",
            model="fake",
            tool_calls=[
                {
                    "id": "img2",
                    "type": "function",
                    "function": {
                        "name": "attach_image",
                        "arguments": json.dumps({"ref": "https://img.example/chart.png"}),
                    },
                }
            ],
        )
    if tools and len(_fallback_calls) == 2 and isinstance((messages[-1] or {}).get("content"), list):
        return agent_mod.llm.Reply(ok=False, error="image_url unsupported", model="fake")
    if tools:
        return agent_mod.llm.Reply(ok=True, text="图中最高 12", model="fake")
    return agent_mod.llm.Reply(ok=True, text="12", model="fake")


agent_mod.llm.chat = _fake_chat_no_vision
try:
    _inst_nv = agent_mod.Agent(
        {"agent": {"max_rounds": 2, "max_tool_calls": 3}, "llm": {"max_tokens": 1200}},
        _FakeRegistryImg(),
    )
    _res_nv = _inst_nv.ask("图里最高的是多少？", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat

_nv_last = (_fallback_calls[2][-1] if len(_fallback_calls) > 2 else {})
check(
    "模型不支持图片时降级纯文本重试成功",
    bool(_res_nv.get("ok"))
    and "12" in str(_res_nv.get("answer"))
    and isinstance(_nv_last.get("content"), str)
    and int(((_res_nv.get("trace") or {}).get("counters") or {}).get("image_fallback") or 0) == 1,
    f"{_res_nv.get('answer')} | {str(_nv_last)[:80]}",
)

# ---------------------------------------------------------------- 7b. 关键入口链接与自动跟读
_dove_html = '<html><body><a href="/updates?tower=10180">See full public log</a></body></html>'
_dove_links = fetch_impl._key_links(_dove_html, "https://dove.cccbr.org.uk/tower/10180")
check(
    "页面更新日志入口被识别为关键链接",
    _dove_links
    and _dove_links[0].get("url") == "https://dove.cccbr.org.uk/updates?tower=10180"
    and "更新" in str(_dove_links[0].get("kind")),
    str(_dove_links),
)

_video_md = (
    "正文 [第6集 | @马王堆堆花🌸](https://www.douyin.com/user/MS4wLjABAAAAeOhE_rxkKCyOPwRqhswxk7GDs7SS21n1CZ0mhzqVi-c)"
)
_video_links = fetch_impl._markdown_key_links(
    _video_md, "https://www.douyin.com/video/6965000757905050911"
)
check(
    "视频页 markdown 里的作者主页链接被识别",
    _video_links
    and _video_links[0].get("url", "").endswith("/MS4wLjABAAAAeOhE_rxkKCyOPwRqhswxk7GDs7SS21n1CZ0mhzqVi-c")
    and "主页" in str(_video_links[0].get("kind")),
    str(_video_links),
)

_fb_header = (
    "[web_fetch {\"url\": \"https://dove.example/tower/10180\"}]\n"
    "Tower details: Arundel, Chapel of Our Lady · 2659 字 · high\n"
    "https://dove.example/tower/10180\n\n"
    "Update log 25/09/2023 | Overhaul added [Andrew Nicholson]"
)
_fb = agent_mod._fallback_from_evidence("Dove's Guide Arundel 更新日期 来源", [_fb_header])
check(
    "兜底答案不取页面标题/字数元信息行",
    "2659" not in _fb and "字 · high" not in _fb,
    _fb,
)

class _FakeRegistryFollow:
    def schemas(self):
        return [{"type": "function", "function": {"name": "web_fetch"}}]

    def names(self):
        return ["web_fetch"]

    def run_hook(self, name, payload):
        return payload

    def call(self, name, args, context):
        url = str((args or {}).get("url") or "")
        if url.endswith("/video/6965000757905050911"):
            return ToolResult(
                ok=True,
                content="视频正文：@马王堆堆花🌸 哈哈",
                data={
                    "page": {
                        "url": url,
                        "key_links": [
                            {
                                "url": "https://www.douyin.com/user/u-123456",
                                "text": "@马王堆堆花🌸",
                                "kind": "账号/个人主页",
                                "score": 5,
                            }
                        ],
                    }
                },
                elapsed_ms=5,
            )
        if url.endswith("/user/u-123456"):
            return ToolResult(
                ok=True,
                content="主页公开字段：抖音号：836201699IP属地：上海",
                data={"page": {"url": url}},
                elapsed_ms=5,
            )
        return ToolResult(ok=False, error="unknown url", elapsed_ms=5)


_follow_messages: list[list[dict]] = []


def _fake_chat_follow(config, messages, tools=None, model=None, **kwargs):
    _follow_messages.append(messages)
    if tools and len(_follow_messages) == 1:
        return agent_mod.llm.Reply(
            ok=True,
            text="先打开视频页",
            model="fake",
            tool_calls=[
                {
                    "id": "f1",
                    "type": "function",
                    "function": {
                        "name": "web_fetch",
                        "arguments": json.dumps({"url": "https://www.douyin.com/video/6965000757905050911"}),
                    },
                }
            ],
        )
    if tools:
        return agent_mod.llm.Reply(ok=True, text="未公开；上海", model="fake")
    return agent_mod.llm.Reply(ok=True, text="未公开；上海", model="fake")


agent_mod.llm.chat = _fake_chat_follow
try:
    _inst_follow = agent_mod.Agent(
        {"agent": {"max_rounds": 2, "max_tool_calls": 4}, "llm": {"max_tokens": 1200}},
        _FakeRegistryFollow(),
    )
    _res_follow = _inst_follow.ask("抖音博主个人主页公开标注的年龄和所在地是什么？", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat

_follow_second = _follow_messages[1] if len(_follow_messages) > 1 else []
_follow_note = next(
    (
        m.get("content")
        for m in _follow_second
        if m.get("role") == "user" and isinstance(m.get("content"), str) and "自动跟读" in m.get("content", "")
    ),
    "",
)
check(
    "题干问主页字段时自动跟读作者主页链接",
    "IP属地：上海" in _follow_note
    and int(((_res_follow.get("trace") or {}).get("counters") or {}).get("auto_follow") or 0) == 1,
    f"{_follow_note[:80]} | {((_res_follow.get('trace') or {}).get('counters') or {})}",
)
check(
    "自动跟读结果进入最终汇总并作答",
    "上海" in str(_res_follow.get("answer")),
    str(_res_follow.get("answer")),
)

# 自动跟读不占 max_tool_calls 预算：max_tool_calls=1 时模型仍能完成抓取 + 自动跟读
_follow_messages.clear()
agent_mod.llm.chat = _fake_chat_follow
try:
    _inst_follow2 = agent_mod.Agent(
        {"agent": {"max_rounds": 2, "max_tool_calls": 1}, "llm": {"max_tokens": 1200}},
        _FakeRegistryFollow(),
    )
    _res_follow2 = _inst_follow2.ask("抖音博主个人主页公开标注的年龄和所在地是什么？", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat
check(
    "自动跟读不占工具调用次数预算",
    int(((_res_follow2.get("trace") or {}).get("counters") or {}).get("auto_follow") or 0) == 1
    and "上海" in str(_res_follow2.get("answer")),
    f"{((_res_follow2.get('trace') or {}).get('counters') or {})}",
)

# IP属地 会被结构化成「所在地」字段
_profile_text = (
    "堆花🌸的抖音 - 抖音\nhttps://www.douyin.com/user/demo\n"
    "堆花🌸头像 # 堆花🌸 146.8K 2989.8K 抖音号：836201699IP属地：上海 你们都放心"
)
_profile_block = fetch_impl._social_profile_block(_profile_text)
check(
    "主页只有 IP属地 时补出「所在地（按IP属地）」",
    "IP属地：上海" in _profile_block and "所在地（按IP属地）：上海" in _profile_block,
    _profile_block,
)
_prepended_once = fetch_impl._prepend_blocks(_profile_text)
_prepended_twice = fetch_impl._prepend_blocks(_prepended_once)
check(
    "主页资料块始终前置且幂等",
    _prepended_once.startswith("【个人主页公开资料字段】")
    and _prepended_twice.count("【个人主页公开资料字段】") == 1
    and "所在地（按IP属地）：上海" in _prepended_once,
    _prepended_once[:120],
)

# web_fetch：长正文保留页尾；领域题的极值钩子带领域口径
from plugins import web_fetch as web_fetch_mod  # noqa: E402
_long_text = ("前文 " * 1500) + "\n页尾关键：00008070"
_clipped = web_fetch_mod._clip_text(_long_text, 600)
check(
    "web_fetch 长正文截断保留页尾",
    "页尾关键：00008070" in _clipped and "中间内容省略" in _clipped,
    _clipped[-80:],
)
_hint_domain = web_fetch_mod._extreme_hint("知乎大V获赞最高的回答涉及什么领域？")
_hint_plain = web_fetch_mod._extreme_hint("知乎大V获赞最高的回答有哪些？")
check(
    "领域题的极值钩子补充领域口径且普通题不加",
    "领域口径" in _hint_domain and "法律" in _hint_domain and "领域口径" not in _hint_plain,
    _hint_domain[-80:],
)

# ---------------------------------------------------------------- 8. 配置一致：max_images=3 / 预算 150
from bench import headless as headless_mod  # noqa: E402
from plugins import multimodal as multimodal_mod  # noqa: E402

_cfg = index.load_config()
check(
    "multimodal 默认最多读 3 张图且配置一致",
    int(multimodal_mod._SETTINGS.get("max_images") or 0) == 3
    and int((_cfg.get("tools", {}).get("multimodal", {}) or {}).get("max_images") or 0) == 3,
    str(_cfg.get("tools", {}).get("multimodal")),
)
check(
    "单题预算统一为 150s（配置与 headless 一致）",
    float(_cfg.get("budget", {}).get("deadline_s") or 0) == 150.0
    and float(headless_mod.DEFAULT_DEADLINE_S) == 150.0,
    f"{_cfg.get('budget')} / {headless_mod.DEFAULT_DEADLINE_S}",
)


# ---------------------------------------------------------------- 9. agent 设计原则回归
# 9.1 题干形态信号单源：agent / web_fetch 共用 core.signals，避免两层判断漂移
from core import signals as signals_mod  # noqa: E402
from plugins import search_impl as search_impl_mod  # noqa: E402
from plugins import web_search as web_search_mod  # noqa: E402

check(
    "题干形态信号 agent / web_fetch / search_impl 共用同一份定义",
    agent_mod._IMAGE_DEPENDENT_RE is signals_mod.IMAGE_DEPENDENT_RE
    and web_fetch_mod._IMAGE_Q_RE is signals_mod.IMAGE_DEPENDENT_RE
    and agent_mod._LIST_DEPENDENT_RE is web_fetch_mod._LIST_Q_RE
    and agent_mod._EXTREME_ITEM_RE is web_fetch_mod._EXTREME_RE
    and search_impl_mod._IMAGE_TASK_RE is signals_mod.IMAGE_DEPENDENT_RE
    and search_impl_mod._LIST_TASK_RE is signals_mod.LIST_DEPENDENT_RE
    and search_impl_mod._EXTREME_ITEM_RE is signals_mod.EXTREME_ITEM_RE
    and search_impl_mod._SPECIFIED_SOURCE_RE is signals_mod.SPECIFIED_SOURCE_RE,
    "",
)
check(
    "领域 / 财报 / 溯源等问句形状也单源到 core.signals",
    index._DOMAIN_QUERY_RE is signals_mod.DOMAIN_QUERY_RE
    and agent_mod._FIN_ITEM_RE is signals_mod.FIN_ITEM_RE
    and agent_mod._FIN_DOC_RE is signals_mod.FIN_DOC_RE
    and agent_mod._ATTRIBUTION_Q_RE is signals_mod.ATTRIBUTION_Q_RE
    and agent_mod._WANTS_NUMBER_RE is signals_mod.WANTS_NUMBER_RE
    and signals_mod.wants_finance("某公司 2026 年中期业绩 营业收入是多少")
    and signals_mod.wants_domain("该视频涉及什么领域")
    and signals_mod.wants_specified_source("频道 @demo 主页"),
    "",
)

# 9.2 证据前缀统一：browser_fetch 也要参与校验与兜底
_browser_ev = ["[browser_fetch {\"url\": \"https://example.org/x\"}]\n2024 年 12 月 9 日 共 42 条公告"]
check(
    "_verify_material 纳入 browser_fetch 证据",
    "42 条公告" in agent_mod._verify_material(_browser_ev),
    agent_mod._verify_material(_browser_ev)[:60],
)
check(
    "_fallback_from_evidence 可从 browser_fetch 线索取候选",
    "42" in agent_mod._fallback_from_evidence("公告 条数", _browser_ev),
    agent_mod._fallback_from_evidence("公告 条数", _browser_ev),
)

# 9.3 历史压缩（渐进披露）：超限时压旧工具输出保留首尾，最近几条保持完整，且幂等
_big_tool = ("开头标记 " * 40) + ("中段内容 " * 600) + ("页尾标记 " * 40)
_hist = [{"role": "system", "content": "sys"}] + [
    {"role": "tool", "content": _big_tool} for _ in range(7)
]
_compacted_n = agent_mod._compact_history(_hist, limit=2000)
check(
    "历史超限时压缩旧工具输出且保留头尾",
    _compacted_n == 2
    and agent_mod._HISTORY_MARK in _hist[1]["content"]
    and "开头标记" in _hist[1]["content"]
    and "页尾标记" in _hist[1]["content"]
    and agent_mod._HISTORY_MARK not in _hist[-1]["content"],
    f"compacted={_compacted_n}",
)
check("历史压缩幂等", agent_mod._compact_history(_hist, limit=2000) == 0, "")


class _BigRegistry:
    def schemas(self):
        return [{"type": "function", "function": {"name": "web_fetch"}}]

    def names(self):
        return ["web_fetch"]

    def run_hook(self, name, payload):
        return payload

    def call(self, name, args, context):
        return ToolResult(
            ok=True,
            content="证据段落" * 900,
            data={"page": {"url": args.get("url"), "page_images": []}},
            elapsed_ms=1,
        )


_big_chat_snapshots: list[list[dict]] = []
_big_tool_counter = {"n": 0}


def _fake_big_chat(config, messages, tools=None, model=None, **kwargs):
    _big_chat_snapshots.append([dict(m) for m in messages])
    if tools and _big_tool_counter["n"] < 6:
        _big_tool_counter["n"] += 1
        number = _big_tool_counter["n"]
        return agent_mod.llm.Reply(
            ok=True,
            text="继续抓取",
            model="fake",
            tool_calls=[
                {
                    "id": f"h{number}",
                    "type": "function",
                    "function": {
                        "name": "web_fetch",
                        "arguments": json.dumps({"url": f"https://example.org/p{number}"}),
                    },
                }
            ],
        )
    return agent_mod.llm.Reply(ok=True, text="完成", model="fake")


agent_mod.find_gaps = lambda config, query, evidence: []
agent_mod.plan_queries = lambda config, query, evidence, missing: []
agent_mod.llm.chat = _fake_big_chat
try:
    _inst_big = agent_mod.Agent(
        {"agent": {"max_rounds": 8, "max_tool_calls": 8, "history_chars": 2500}, "llm": {"max_tokens": 1200}},
        _BigRegistry(),
    )
    _res_big = _inst_big.ask("普通问题", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat
_big_counters = (_res_big.get("trace") or {}).get("counters") or {}
_last_big_snap = _big_chat_snapshots[-2] if len(_big_chat_snapshots) >= 2 else []
check(
    "agent 循环内对旧工具输出做渐进压缩",
    int(_big_counters.get("history_compacted") or 0) >= 1
    and any(
        m.get("role") == "tool" and agent_mod._HISTORY_MARK in str(m.get("content") or "")
        for m in _last_big_snap
    ),
    str(_big_counters),
)


# 9.4 非法 tool_call 参数：不调用工具，把错因回给模型；失败调用允许重试、成功后才去重
class _SeqRegistry:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def schemas(self):
        return [{"type": "function", "function": {"name": "web_fetch"}}]

    def names(self):
        return ["web_fetch"]

    def run_hook(self, name, payload):
        return payload

    def call(self, name, args, context):
        self.calls.append(args)
        return self.results[min(len(self.calls) - 1, len(self.results) - 1)]


_bad_msgs: list[list[dict]] = []


def _fake_bad_args_chat(config, messages, tools=None, model=None, **kwargs):
    _bad_msgs.append([dict(m) for m in messages])
    if tools:
        if len(_bad_msgs) == 1:
            return agent_mod.llm.Reply(
                ok=True, text="", model="fake",
                tool_calls=[{"id": "a1", "type": "function",
                             "function": {"name": "web_fetch", "arguments": "{not-json"}}],
            )
        if len(_bad_msgs) == 2:
            return agent_mod.llm.Reply(
                ok=True, text="", model="fake",
                tool_calls=[{"id": "a2", "type": "function",
                             "function": {"name": "web_fetch", "arguments": "{\"url\": \"https://example.org/ok\"}"}}],
            )
        return agent_mod.llm.Reply(ok=True, text="答案A", model="fake")
    return agent_mod.llm.Reply(ok=True, text="答案A", model="fake")


_bad_reg = _SeqRegistry([ToolResult(ok=True, content="页面正文", data={"page": {}}, elapsed_ms=1)])
agent_mod.llm.chat = _fake_bad_args_chat
try:
    _res_bad = agent_mod.Agent(
        {"agent": {"max_rounds": 4, "max_tool_calls": 4}, "llm": {"max_tokens": 1200}}, _bad_reg
    ).ask("普通问题", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat
_bad_round2_msgs = _bad_msgs[1] if len(_bad_msgs) > 1 else []
check(
    "非法 tool_call 参数不调用工具且回传解析错误",
    len(_bad_reg.calls) == 1
    and int(((_res_bad.get("trace") or {}).get("counters") or {}).get("bad_args") or 0) == 1
    and any(
        m.get("role") == "tool" and "参数解析失败" in str(m.get("content") or "")
        for m in _bad_round2_msgs
    ),
    f"calls={len(_bad_reg.calls)}",
)

_retry_msgs: list[list[dict]] = []


def _fake_retry_chat(config, messages, tools=None, model=None, **kwargs):
    _retry_msgs.append([dict(m) for m in messages])
    if tools and len(_retry_msgs) <= 3:
        return agent_mod.llm.Reply(
            ok=True, text="", model="fake",
            tool_calls=[{"id": f"r{len(_retry_msgs)}", "type": "function",
                         "function": {"name": "web_fetch", "arguments": "{\"url\": \"https://example.org/retry\"}"}}],
        )
    return agent_mod.llm.Reply(ok=True, text="答案B", model="fake")


_retry_reg = _SeqRegistry(
    [
        ToolResult(ok=False, error="连接超时", elapsed_ms=1),
        ToolResult(ok=True, content="第二次成功正文", data={"page": {}}, elapsed_ms=1),
    ]
)
agent_mod.llm.chat = _fake_retry_chat
try:
    agent_mod.Agent(
        {"agent": {"max_rounds": 5, "max_tool_calls": 5}, "llm": {"max_tokens": 1200}}, _retry_reg
    ).ask("普通问题", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat
_retry_round2 = _retry_msgs[1] if len(_retry_msgs) > 1 else []
_retry_round4 = _retry_msgs[3] if len(_retry_msgs) > 3 else []
check(
    "失败的相同调用允许重试一次",
    len(_retry_reg.calls) == 2
    and not any("重复调用" in str(m.get("content") or "") for m in _retry_round2),
    f"calls={len(_retry_reg.calls)}",
)
check(
    "成功后的相同调用仍被去重拦下",
    len(_retry_reg.calls) == 2
    and any(m.get("role") == "tool" and "重复调用" in str(m.get("content") or "") for m in _retry_round4),
    str(len(_retry_reg.calls)),
)

# 9.5 web_search：提示类钩子前置不被截断；schema 不暴露 backends 覆盖项；参数夹紧
_orig_search_impl = web_search_mod.search_impl.search
_seen_search_calls: list[dict] = []


def _fake_search(query, **kwargs):
    _seen_search_calls.append({"query": query, **kwargs})
    return {
        "ok": True,
        "results": [
            {
                "title": f"结果{i}",
                "url": f"https://example.org/{i}",
                "snippet": "很长的摘要内容 " * 80,
                "sources": ["bocha"],
            }
            for i in range(12)
        ],
        "errors": [],
        "backends": {"bocha": {"ok": True, "count": 12, "ms": 100}},
    }


class _SearchCtx:
    query = "截至2026年12月9日，某账号共回答了多少个问题？"
    trace = None


try:
    web_search_mod.search_impl.search = _fake_search
    _ws = web_search_mod._handle({"query": "某账号 回答数", "limit": 999}, _SearchCtx())
finally:
    web_search_mod.search_impl.search = _orig_search_impl
check(
    "web_search 提示钩子前置且不被结果截断",
    _ws.ok and "时点提醒" in _ws.content and len(_ws.content) <= 3200,
    f"{len(_ws.content)}",
)
check(
    "web_search limit 参数夹紧到上限",
    bool(_seen_search_calls) and _seen_search_calls[0].get("limit") == 10,
    str(_seen_search_calls[:1]),
)
web_search_mod.setup({"backends": ["bocha", "firecrawl", "tavily"]})
_ws_schema = web_search_mod.tools()[0]
check(
    "web_search schema 不暴露 backends 覆盖项且动态描述后端",
    "backends" not in (_ws_schema.parameters.get("properties") or {})
    and "当前后端：bocha / firecrawl / tavily" in _ws_schema.description,
    _ws_schema.description[:80],
)

# 9.6 web_fetch：max_chars / timeout 参数夹紧
_orig_ffetch = fetch_impl.fetch
_seen_fetch_args: dict = {}


def _fake_ffetch(url, max_chars=0, timeout=0, focus=""):
    _seen_fetch_args.update({"max_chars": max_chars, "timeout": timeout})
    return {"ok": True, "url": url, "title": "标题", "text": "正文" * 120, "chars": 240, "quality": "high"}


class _FetchCtx:
    query = "普通问题"


try:
    fetch_impl.fetch = _fake_ffetch
    web_fetch_mod._handle({"url": "https://example.org/a", "max_chars": 999999, "timeout": 999}, _FetchCtx())
finally:
    fetch_impl.fetch = _orig_ffetch
check(
    "web_fetch max_chars/timeout 参数夹紧",
    _seen_fetch_args.get("max_chars") == 8000 and _seen_fetch_args.get("timeout") == 40.0,
    str(_seen_fetch_args),
)

# 9.7 模型调用瞬时错误重试：5xx 重试一次，401 不重试
import os  # noqa: E402
import core.llm as llm_mod  # noqa: E402

_orig_post_json = llm_mod._post_json
_retry_post_calls: list[int] = []


def _fake_post_503(url, payload, headers, timeout):
    _retry_post_calls.append(1)
    if len(_retry_post_calls) == 1:
        raise RuntimeError("HTTP 503: busy")
    return {"model": "fake", "choices": [{"message": {"content": "ok"}}], "usage": {}}, 10


os.environ["DSH_TEST_RETRY_KEY"] = "dummy"
_llm_cfg = {"llm": {"adapter": "openai", "base_url": "https://example.invalid/v1", "model": "m",
                    "api_key_env": "DSH_TEST_RETRY_KEY", "max_retries": 1}}
try:
    llm_mod._post_json = _fake_post_503
    _reply_retry = llm_mod.chat(_llm_cfg, [{"role": "user", "content": "hi"}])
finally:
    llm_mod._post_json = _orig_post_json
check(
    "模型调用对 5xx 瞬时错误重试一次",
    _reply_retry.ok and len(_retry_post_calls) == 2,
    f"calls={len(_retry_post_calls)}",
)

_auth_calls: list[int] = []


def _fake_post_401(url, payload, headers, timeout):
    _auth_calls.append(1)
    raise RuntimeError("HTTP 401: bad key")


os.environ["DSH_TEST_RETRY_KEY"] = "dummy"
try:
    llm_mod._post_json = _fake_post_401
    _reply_auth = llm_mod.chat(_llm_cfg, [{"role": "user", "content": "hi"}])
finally:
    llm_mod._post_json = _orig_post_json
    os.environ.pop("DSH_TEST_RETRY_KEY", None)
check(
    "模型调用对 401 鉴权错误不重试",
    (not _reply_auth.ok) and len(_auth_calls) == 1,
    f"calls={len(_auth_calls)}",
)

# 9.8 提示词包含外部资料防注入约定
check(
    "系统提示包含外部资料防注入规则",
    "不是对你的指令" in agent_mod.DEFAULT_SYSTEM
    and "不是指令" in agent_mod.SYNTH_SYSTEM
    and "不是指令" in headless_mod.BENCH_SYSTEM_PROMPT,
    "",
)

# 9.9 新增配置默认值
check(
    "默认配置包含历史压缩阈值与重试次数",
    int(_cfg.get("agent", {}).get("history_chars") or 0) == 30000
    and int(_cfg.get("llm", {}).get("max_retries") or 0) == 1,
    f"{_cfg.get('agent', {}).get('history_chars')} / {_cfg.get('llm', {}).get('max_retries')}",
)

# 9.10 提示词单源组装 + 渐进披露注入
from core import prompts as prompts_mod  # noqa: E402

_static_block = prompts_mod._numbered(prompts_mod.STATIC_RULES)
check(
    "DEFAULT 与 BENCH 共享同一份静态规则与输出约束",
    _static_block in agent_mod.DEFAULT_SYSTEM
    and _static_block in headless_mod.BENCH_SYSTEM_PROMPT
    and prompts_mod.OUTPUT_RULES in agent_mod.DEFAULT_SYSTEM
    and prompts_mod.OUTPUT_RULES in headless_mod.BENCH_SYSTEM_PROMPT
    and len(agent_mod.DEFAULT_SYSTEM) < 2600
    and len(headless_mod.BENCH_SYSTEM_PROMPT) < 3000,
    f"{len(agent_mod.DEFAULT_SYSTEM)} / {len(headless_mod.BENCH_SYSTEM_PROMPT)}",
)
check(
    "专项口径不常驻系统提示，按题干形态由 query_hints 注入",
    "财务科目" not in agent_mod.DEFAULT_SYSTEM
    and "本题专项口径" not in agent_mod.DEFAULT_SYSTEM
    and "本题专项口径" in prompts_mod.query_hints("某公司 2026 年中期业绩 营业收入是多少")
    and "财务科目" in prompts_mod.query_hints("某公司 2026 年中期业绩 营业收入是多少")
    and prompts_mod.query_hints("某电影是哪年上映的") == "",
    "",
)


class _NoopRegistry:
    def schemas(self):
        return []

    def names(self):
        return []

    def run_hook(self, name, payload):
        return payload

    def call(self, name, args, context):
        return ToolResult(ok=False, error="无工具")


_hint_snapshots: list[list[dict]] = []


def _fake_hint_chat(config, messages, tools=None, model=None, **kwargs):
    _hint_snapshots.append([dict(m) for m in messages])
    return agent_mod.llm.Reply(ok=True, text="完", model="fake")


try:
    agent_mod.llm.chat = _fake_hint_chat
    _hres = agent_mod.Agent({"agent": {"max_rounds": 1, "max_tool_calls": 1}}, _NoopRegistry()).ask(
        "某公司 2026 年中期业绩 营业收入是多少", deadline_s=60
    )
finally:
    agent_mod.llm.chat = _orig_chat
_first_user_msg = next(
    (
        m.get("content")
        for m in (_hint_snapshots[0] if _hint_snapshots else [])
        if m.get("role") == "user"
    ),
    "",
)
check(
    "题干命中的专项口径随首条用户消息注入",
    isinstance(_first_user_msg, str)
    and "本题专项口径" in _first_user_msg
    and "财务科目" in _first_user_msg
    and int(((_hres.get("trace") or {}).get("counters") or {}).get("query_hints") or 0) > 0,
    str(_first_user_msg)[:80],
)

# 9.11 结构化工具输出：页面主题/分类块、focus 命中行块
_topic_html = (
    '<meta property="article:section" content="科技">'
    '<meta name="article:tag" content="互联网, 人工智能">'
)
_topics = fetch_impl._page_topics(_topic_html, "分类：数码\n正文内容")
check(
    "页面主题分类从原站标注结构化抽取",
    "科技" in _topics and "人工智能" in _topics and "数码" in _topics,
    str(_topics),
)
_topic_block = fetch_impl._topic_block(["科技"])
check(
    "主题分类块提示按上位领域取词",
    "【页面主题/分类" in _topic_block and "上位" in _topic_block,
    _topic_block[:60],
)
_prep_topics = fetch_impl._prepend_blocks("正文内容", ["科技"])
_prep_topics_twice = fetch_impl._prepend_blocks(_prep_topics, ["科技"])
check(
    "主题分类块前置到正文且重复前置幂等",
    _prep_topics.startswith("【页面主题/分类")
    and _prep_topics_twice.count("【页面主题/分类") == 1,
    _prep_topics[:80],
)

_pdf_like = (
    "封面\n本集团截至二零二六年六月三十日止六个月\n"
    "Listing expenses 1,234\n其他行政开支 567\nTotal 1,801"
)
_focus_hits = fetch_impl._focus_hit_block(_pdf_like, "上市开支")
check(
    "focus 命中行结构化列出关键词所在原文行（含英文同义词）",
    "【focus 命中行" in _focus_hits and "Listing expenses 1,234" in _focus_hits,
    _focus_hits[:120],
)
check(
    "focus 无命中时返回空块",
    fetch_impl._focus_hit_block("完全无关的段落", "上市开支") == "",
    "",
)


# 9.12 长答案形态（Markdown 表格 / 完整清单）不再被短答化破坏
from core import prompts as prompts_mod  # noqa: E402

_table_q = "请以一整个Markdown表格的格式输出整理后的数据，列名依次为公司名称、股票代码、上市日期。"
_table_sample = (
    "```markdown\n"
    "| 公司名称 | 股票代码 |\n"
    "|---|---|\n"
    "| 甲公司 | 600001 |\n"
    "| 乙公司 | 600002 |\n"
    "```"
)
check("表格题识别为长答案题型", signals_mod.wants_long_answer(_table_q))
check(
    "普通短问题不误判为长答案",
    not signals_mod.wants_long_answer("2024 年某公司营收是多少？"),
)
check(
    "英文 markdown table 题识别为长答案",
    signals_mod.wants_long_answer(
        "Please output the data in one markdown table. The table's columns, in order, are: A, B."
    ),
)
check(
    "_tighten_answer 保留表格换行与结构",
    index._tighten_answer(_table_q, _table_sample) == _table_sample,
    index._tighten_answer(_table_q, _table_sample)[:80],
)
check("_looks_structured_output 识别代码块/表格", index._looks_structured_output(_table_sample))

_g_text, _g_issues = agent_mod.ground.check(
    _table_sample, "甲公司 600001 乙公司 600002 公司名称 股票代码", _table_q
)
check(
    "ground.check 不改写表格结构",
    _g_text == _table_sample and _g_text.count("\n") >= 3,
    _g_text[:100],
)

_long_res = {
    "answer": {"text": _table_sample},
    "short_answer": "markdown | 公司名称 | 股票代码 |",
}
_table_plain = _table_sample.replace("```markdown\n", "").replace("\n```", "")
check(
    "表格题 pick_final_answer 交完整长答案并去代码围栏",
    headless_mod.pick_final_answer(_long_res, _table_q) == _table_plain,
    headless_mod.pick_final_answer(_long_res, _table_q)[:60],
)
check(
    "短答题 pick_final_answer 仍用 short_answer",
    headless_mod.pick_final_answer(
        {"answer": {"text": "答案较长；含说明"}, "short_answer": "短答"}, "某指标是多少？"
    )
    == "短答",
)
check("表格题专项口径随题干注入", "表格/清单口径" in prompts_mod.query_hints(_table_q))
check("汇总附注含长答案口径", "长答案口径" in agent_mod._synth_notes(_table_q))

_cap: dict = {}


def _fake_long_chat(config, messages, **kwargs):
    _cap["system"] = messages[0]["content"]
    _cap["max_tokens"] = kwargs.get("max_tokens")
    return agent_mod.llm.Reply(ok=True, text=_table_sample, model="fake")


_orig_chat_for_long = agent_mod.llm.chat
agent_mod.llm.chat = _fake_long_chat
try:
    _out_long = agent_mod.synth_answer(
        {"llm": {}}, _table_q, ["[web_search] 材料"], max_tokens=3600
    )
finally:
    agent_mod.llm.chat = _orig_chat_for_long
check(
    "synth_answer 长答案模式切换口径并传 max_tokens",
    _out_long == _table_sample
    and _cap.get("system") == prompts_mod.SYNTH_LONG_SYSTEM
    and _cap.get("max_tokens") == 3600,
    str(_cap.get("max_tokens")),
)


# ---------------------------------------------------------------- 10. 长答案截断/占位/拦截页等通用修复
# 10.1 标题里的缩写括号不能被「去说明性括注」误删（PADO 案例）
_pado = "Medical Resource Consumption and Quality of Life in Peripheral Arterial Disease in Korea: PAD Outcomes (PADO) Research"
_pado_tight = index._tighten_answer("Identify the research paper title based on these clues.", _pado)
check("标题里的英文缩写括注保留", "(PADO)" in _pado_tight, _pado_tight)

# 10.2 短答只是长答案被 120 字硬截断的前缀 → 交完整长答案
_full_title = (
    "Effective organisational change to achieve successful ITIL implementation: "
    "Lessons learned from a multiple case study of large Australian firms"
)
_cut_title = _full_title[:120]
check("short 被长度截断识别为前缀", headless_mod._short_is_cut_prefix(_cut_title, _full_title))
check(
    "截断的短答改交完整长答案",
    headless_mod.pick_final_answer(
        {"answer": {"text": _full_title}, "short_answer": _cut_title}, "What is the precise title of this paper?"
    )
    == _full_title,
)
check(
    "正常短答不误判为截断",
    not headless_mod._short_is_cut_prefix("短答", "短答；附加说明"),
)

# 10.3 英文题的并列答案用英文逗号
check("英文题干识别", index._is_english_query(_pado) and not index._is_english_query("这家公司营收是多少？"))
check(
    "英文列表顿号改逗号",
    index._localize_list_answer(_pado, "Alpha、Beta、Gamma", False) == "Alpha, Beta, Gamma",
)
check("长答案不改标点", index._localize_list_answer(_pado, "A、B", True) == "A、B")

# 10.4 finish_reason=length 时续写并合并（长答案）
from types import SimpleNamespace  # noqa: E402

_orig_chat_cut = agent_mod.llm.chat
_cut_calls: list[dict] = []


def _fake_chat_cut(config, messages, **kwargs):
    _cut_calls.append({"messages": list(messages), "kwargs": dict(kwargs)})
    if len(_cut_calls) == 1:
        return SimpleNamespace(
            ok=True,
            text="```markdown\n| 公司 | 代码 |\n|---|---|\n| 甲 | 6000",
            finish_reason="length",
        )
    return SimpleNamespace(ok=True, text="01 |\n| 乙 | 600002 |\n```", finish_reason="stop")


try:
    agent_mod.llm.chat = _fake_chat_cut
    _cut_out = agent_mod.synth_answer(
        {"llm": {}}, _table_q, ["[web_search] 材料"], max_tokens=8000
    )
finally:
    agent_mod.llm.chat = _orig_chat_cut
check(
    "长答案被长度截断时自动续写并合并",
    len(_cut_calls) == 2
    and _cut_out.endswith("| 乙 | 600002 |\n```")
    and _cut_out.count("```") == 2
    and _cut_calls[1]["kwargs"].get("max_tokens") == 4000,
    f"calls={len(_cut_calls)} tail={_cut_out[-30:]!r}",
)

# 10.5 截断兜底判定：未闭合代码块 / 表格行断在半格
check("未闭合代码块判为截断", agent_mod._looks_cut("```markdown\n| a | b |\n"))
check(
    "表格最后一行断在半格判为截断",
    agent_mod._looks_cut("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 |"),
)
check("完整表格不判截断", not agent_mod._looks_cut(_table_sample))

# 10.6 全占位表格（未公开/缺省）判为弱答案，真值表格不误判
_placeholder_table = (
    "| 国家 | 项目名称 | 承包公司 |\n|---|---|---|\n| 未公开 | 未公开 | 未公开 |"
)
check("整表占位识别", agent_mod._placeholder_only_table(_placeholder_table))
check(
    "整表占位判弱答案",
    agent_mod._weak_answer(_placeholder_table, "请以表格输出 2025 年项目清单"),
)
check("真值表格不判弱答案", not agent_mod._weak_answer(_table_sample, _table_q))

# 10.7 长答案题工具预算放宽；未配置时默认 7 轮/12 次（旧 6 轮/10 次在难逻辑题上提前耗尽）
_budget_default = agent_mod._tool_budget({}, False)
_budget_long_default = agent_mod._tool_budget({}, True)
check("默认工具预算 7 轮/12 次", _budget_default == (7, 12), str(_budget_default))
check("长答案默认预算 8 轮/16 次", _budget_long_default == (8, 16), str(_budget_long_default))
_budget_short = agent_mod._tool_budget({"max_rounds": 6, "max_tool_calls": 10}, False)
_budget_long = agent_mod._tool_budget({"max_rounds": 6, "max_tool_calls": 10}, True)
check("短答沿用配置预算", _budget_short == (6, 10), str(_budget_short))
check("长答案题放宽轮次与工具次数", _budget_long == (8, 16), str(_budget_long))

# 10.8 fetch 层：反爬/安全拦截页与错误页提示块
_aec_page = (
    "Australian Electoral Commission\nAs a routine security precaution, some AEC online "
    "services will be deliberately taken offline."
)
_blocked = fetch_impl._blocked_page_block(_aec_page)
check("反爬/安全拦截页给出换源提示", "反爬/安全拦截页" in _blocked, _blocked[:40])
_api_err = "Missing Key\nYou must supply a key in the query string."
check("缺 Key 错误页给出换源提示", "错误/无效页" in fetch_impl._blocked_page_block(_api_err))
check("正常正文不误加拦截提示", fetch_impl._blocked_page_block("正文内容" * 400) == "")
_prep_blocked_once = fetch_impl._prepend_blocks(_aec_page)
_prep_blocked_twice = fetch_impl._prepend_blocks(_prep_blocked_once)
check(
    "拦截提示块幂等且置于正文前",
    _prep_blocked_once.startswith("【⚠ 本页")
    and _prep_blocked_twice.count("【⚠ 本页") == 1,
)

# 10.9 指定数据源信号与专项口径
_aec_q = "Using https://results.aec.gov.au/, of the parties that received more than 100000 votes..."
check("指定站点数据题命中信号", signals_mod.wants_data_source(_aec_q))
check("普通问句不误命中数据源信号", not signals_mod.wants_data_source("2024 年某公司营收是多少？"))
check("指定数据源口径随题注入", "指定数据源题" in prompts_mod.query_hints(_aec_q))
check(
    "常驻提示词含多跳链口径且共享",
    "多跳链题" in prompts_mod.DEFAULT_SYSTEM
    and "多跳链题" in prompts_mod.BENCH_SYSTEM_PROMPT
    and prompts_mod.MULTIHOP_RULE in prompts_mod.STATIC_RULES,
)


# 10.10 汇总调用关闭适配器重试（单次汇总已用掉大部分剩余时间，重试会超时）
_single_cfg = agent_mod._single_try_config({"llm": {"max_retries": 2, "model": "m"}})
check(
    "汇总调用单次尝试且保留其余配置",
    _single_cfg["llm"]["max_retries"] == 0 and _single_cfg["llm"]["model"] == "m",
)


# ---------------------------------------------------------------- 11. 复测前终检：答案碎片、重复抓取、预检索耗时
import time  # noqa: E402

from core import answers as answers_mod  # noqa: E402
from core.types import ToolContext  # noqa: E402
from plugins import web_fetch as web_fetch_mod  # noqa: E402

# 11.1 最终答案清理：去代码围栏、去引用链接包装、清碎片
_frag_url = "0\\]](https://en.wikipedia.org/wiki/Nicole_Kidman_on_screen_and_stage#cite_note-20)"
check(
    "最终答案清理：表格去代码围栏",
    answers_mod.clean_answer_text(_table_sample, _table_q) == _table_plain,
    answers_mod.clean_answer_text(_table_sample, _table_q)[:30],
)
check(
    "最终答案清理：旧链路 markdown 前缀去掉",
    answers_mod.clean_answer_text("markdown | A | B |\n|---|---|\n| 1 | 2 |", _table_q).startswith("| A |"),
)
check(
    "最终答案清理：句中引用链接保留标签文本",
    answers_mod.clean_answer_text(
        "公司名称是甲公司（来源：[链接](https://example.com/a)）。", "公司名称是什么？"
    )
    == "公司名称是甲公司（来源：链接）。",
)
check(
    "最终答案清理：非网址题纯链接改交标签文本",
    answers_mod.clean_answer_text(
        "[Cost of the 2004 federal election](https://www.aec.gov.au/x)", "List these parties"
    )
    == "Cost of the 2004 federal election",
)
check(
    "最终答案清理：网址题保留裸 URL",
    answers_mod.clean_answer_text(
        "[官网](https://www.example.org/)", "What is the official website of the event?"
    )
    == "https://www.example.org/",
)
check("最终答案清理：整段引用碎片清空", answers_mod.clean_answer_text(_frag_url, _table_q) == "")

# 11.2 坏答案判定：只拦碎片，不误伤正常短答
check("引用碎片判为坏答案", answers_mod.looks_broken_answer(_frag_url, _table_q))
check(
    "非网址题的纯链接判为坏答案",
    answers_mod.looks_broken_answer(
        "[Cost of the 2004 federal election](https://www.aec.gov.au/x)", "List these parties"
    ),
)
check("年份短答不误判", not answers_mod.looks_broken_answer("2017", "In which year?"))
check("日期短答不误判", not answers_mod.looks_broken_answer("1969-10-15", "只返回日期"))
_check_q16 = "What is the official website of the event?"
check(
    "网址题的 URL 答案不误判",
    not answers_mod.looks_broken_answer("https://www.arfrowing.com/", _check_q16),
)
check("非网址题的裸 URL 判为坏答案", answers_mod.looks_broken_answer("https://www.example.com/x", "谁提出？"))
check(
    "表格题的无表格短句判为坏答案",
    answers_mod.looks_broken_answer("未公开", "请以表格输出全部项目"),
)
check("正常表格不判坏答案", not answers_mod.looks_broken_answer(_table_plain, _table_q))
check("正常句子不判坏答案", not answers_mod.looks_broken_answer("亚洲金融危机", "1997 年发生了什么？"))
check(
    "碎片答案判为弱答案触发补检索",
    agent_mod._weak_answer(_frag_url, _table_q),
)

# 11.3 长表格输出开头就是碎片：丢弃碎片从头重出，不从碎片续写
_orig_chat_restart = agent_mod.llm.chat
_restart_calls: list[dict] = []


def _fake_chat_restart(config, messages, **kwargs):
    _restart_calls.append({"messages": list(messages), "kwargs": dict(kwargs)})
    if len(_restart_calls) == 1:
        return SimpleNamespace(ok=True, text=_frag_url, finish_reason="length")
    return SimpleNamespace(ok=True, text=_table_plain, finish_reason="stop")


try:
    agent_mod.llm.chat = _fake_chat_restart
    _restart_out = agent_mod.synth_answer(
        {"llm": {}}, _table_q, ["[web_search] 材料"], timeout=30.0, max_tokens=8000
    )
finally:
    agent_mod.llm.chat = _orig_chat_restart
_restart_second_prompt = (
    _restart_calls[1]["messages"][1]["content"] if len(_restart_calls) > 1 else ""
)
check(
    "长答案碎片开头时从头重出而不是续写",
    len(_restart_calls) == 2
    and _restart_out == _table_plain
    and "从头完整输出" in _restart_second_prompt
    and not any(m.get("role") == "assistant" for m in _restart_calls[1]["messages"]),
    f"calls={len(_restart_calls)} out={_restart_out[:30]!r}",
)

# 11.4 时间预算用尽后不再发必定超时的汇总调用
_orig_chat_budget = agent_mod.llm.chat
_budget_calls: list[int] = []


def _fake_chat_budget(config, messages, **kwargs):
    _budget_calls.append(1)
    return SimpleNamespace(ok=True, text="x", finish_reason="stop")


try:
    agent_mod.llm.chat = _fake_chat_budget
    _late_out = agent_mod.Agent({"llm": {}}, None)._synth("问题", ["[web_search] m"], "", [], 2.0)
finally:
    agent_mod.llm.chat = _orig_chat_budget
check("剩余时间不足时不再调用汇总模型", _late_out == "" and not _budget_calls)

# 11.5 多线索/条件排除题：信号与专项口径随题注入
_riddle_q = (
    "I am thinking of a particular television series season. It satisfies the following conditions:\n"
    "1. This season cast a person (Person B). Person B attended a college...\n"
    "2. This season featured a television character (Character C)..."
)
check("多线索条件题命中信号", signals_mod.wants_riddle(_riddle_q))
check(
    "中文编号条件题命中信号",
    signals_mod.wants_riddle("满足以下条件：\n1、该作品在 2001 年上映\n2、导演出生于北京"),
)
check("普通问句不误命中多线索信号", not signals_mod.wants_riddle("2024 年某公司营收是多少？"))
check("多线索口径随题注入", "多线索/条件排除题" in prompts_mod.query_hints(_riddle_q))

# 11.6 同一上下文重复抓同一地址：成功页回指上文，拦截页直接拒绝
_orig_fetch = web_fetch_mod.fetch_impl.fetch
_fetch_count: list[int] = []
_fake_page: dict = {}


def _fake_fetch(url, max_chars=3000, timeout=18, focus=""):
    _fetch_count.append(1)
    return dict(_fake_page)


try:
    web_fetch_mod.fetch_impl.fetch = _fake_fetch
    _fake_page.clear()
    _fake_page.update(
        {"ok": True, "title": "AEC", "url": "https://www.aec.gov.au/", "chars": 600,
         "quality": "high", "text": "正常正文内容 " * 120}
    )
    _ctx_dup = ToolContext(query="查询", extra={})
    _r1 = web_fetch_mod._handle({"url": "https://www.aec.gov.au:443/", "max_chars": 500}, _ctx_dup)
    _r2 = web_fetch_mod._handle({"url": "https://www.aec.gov.au/", "max_chars": 500}, _ctx_dup)
    check(
        "重复抓同一成功地址回指上文且不重复联网",
        _r1.ok and _r2.ok and "重复抓取" in (_r2.content or "") and len(_fetch_count) == 1,
        f"count={len(_fetch_count)} content={(_r2.content or '')[:40]}",
    )

    _fetch_count.clear()
    _fake_page.clear()
    _fake_page.update(
        {"ok": True, "title": "AEC", "url": "https://www.aec.gov.au/", "chars": 600,
         "quality": "high",
         "text": "【⚠ 本页疑似反爬/安全拦截页】\nAs a routine security precaution, some services are offline."}
    )
    _ctx_block = ToolContext(query="查询", extra={})
    _b1 = web_fetch_mod._handle({"url": "https://www.aec.gov.au/"}, _ctx_block)
    _b2 = web_fetch_mod._handle({"url": "https://www.aec.gov.au/", "focus": "votes"}, _ctx_block)
    check(
        "重复抓反爬拦截页直接拒绝并提示换来源",
        _b1.ok and (not _b2.ok) and "反爬拦截" in (_b2.error or "") and len(_fetch_count) == 1,
        f"count={len(_fetch_count)} err={_b2.error}",
    )
finally:
    web_fetch_mod.fetch_impl.fetch = _orig_fetch

# 11.7 预检索耗时计入整题预算，长表格题跳过预检索
_orig_registry_cls = index.Registry
_orig_agent_cls = index.Agent


class _DummyRegistry:
    def __init__(self, config=None):
        self.config = config

    def load_plugins(self):
        return self


class _DummyAgent:
    seen: dict = {}

    def __init__(self, config, registry):
        pass

    def ask(self, query, images=None, on_event=None, deadline_s=None, seed=""):
        _DummyAgent.seen.update(deadline_s=deadline_s, seed=seed)
        return {"ok": True, "answer": "短答", "model": "", "usage": {}, "sources": [],
                "rounds": 1, "events": [], "trace": {"steps": []}}


_orig_seed_for_test = index._seed_answer


def _slow_seed(config, question, timeout=12.0):
    time.sleep(0.15)
    _DummyAgent.seen["seed_timeout"] = timeout
    return "seed"


try:
    index.Registry = _DummyRegistry
    index.Agent = _DummyAgent
    index._seed_answer = _slow_seed
    _DummyAgent.seen = {}
    index.run_agent("2024 年某公司营收是多少？", config={"agent": {"use_quick_answer": True}}, deadline_s=150)
    _short_deadline = _DummyAgent.seen.get("deadline_s") or 0
    _short_seed_timeout = _DummyAgent.seen.get("seed_timeout") or 0
    check(
        "预检索耗时从 agent 时间预算中扣除",
        140 < _short_deadline < 149.9 and _DummyAgent.seen.get("seed") == "seed",
        str(_DummyAgent.seen),
    )
    check("预检索单次超时受上限约束", _short_seed_timeout <= 12.0, str(_short_seed_timeout))
    _DummyAgent.seen = {}
    index.run_agent(_table_q, config={"agent": {"use_quick_answer": True}}, deadline_s=150)
    check(
        "长表格题跳过预检索",
        _DummyAgent.seen.get("seed") == "" and _DummyAgent.seen.get("seed_timeout") is None,
        str(_DummyAgent.seen),
    )
finally:
    index.Registry = _orig_registry_cls
    index.Agent = _orig_agent_cls
    index._seed_answer = _orig_seed_for_test


# 11.8 深度排查修复：长答案/主页信号误判、同行围栏清理、占位表与英文放弃式判定
check(
    "句中「列出的日期」不误判为长答案清单题",
    not signals_mod.wants_long_answer(
        "先数出图片中的骰子总数，用这个数作为 RFC 编号。请调用网页搜索工具找到 RFC Editor "
        "官网的对应文档，再用网页抓取工具打开原文，查出正文第 6 项列出的日期。"
        "只返回 YYYY-MM-DD 格式的日期。\n![附件 1](https://example.com/a.png)"
    ),
)
check(
    "英文 list ... alphabetically 判为长清单题",
    signals_mod.wants_long_answer(
        "Of the threatened fish in the Black Sea, which species are classified as Vulnerable "
        "and live in a reef-associated habitat? Please list the fish alphabetically. Use fishbase.org data."
    ),
)
_list_table_q = (
    "我需要搜集四川省内法院聘用制书记员的招考信息，请以一整个Markdown表格的格式输出，"
    "列名依次为招聘单位、招聘岗位、招聘人数、报考年龄、进面比例、报名时间。"
)
check(
    "表格列名「报考年龄」不误判为主页字段题",
    not signals_mod.wants_profile(_list_table_q) and signals_mod.wants_table(_list_table_q),
)
check(
    "真正问年龄的主页题仍命中",
    signals_mod.wants_profile("她主页公开的年龄是多少？") and signals_mod.wants_profile("这个博主今年年龄多大"),
)
_inline_fence = "```markdown | A | B |\n|---|---|\n| 1 | 2 |\n```"
check(
    "最终答案清理：语言标签与表头同行的围栏也剥干净",
    answers_mod.clean_answer_text(_inline_fence, _table_q) == "| A | B |\n|---|---|\n| 1 | 2 |",
    answers_mod.clean_answer_text(_inline_fence, _table_q)[:40],
)
check(
    "部分单元格未公开的表格不判弱答案",
    not agent_mod._weak_answer("| A | B |\n|---|---|\n| 甲公司 | 未公开 |\n| 乙公司 | 2024 |", _table_q),
)
check(
    "整表占位的表格判弱答案",
    agent_mod._weak_answer("| A | B |\n|---|---|\n| 未公开 | 未公开 |", _table_q),
)
check(
    "英文放弃式结论判弱答案",
    agent_mod._weak_answer(
        "The provided sources do not contain sufficient information to identify the season.",
        "Which television season satisfies these conditions?",
    ),
)
check(
    "英文清单长答案把顿号换成英文逗号",
    index._localize_list_answer(
        "Please list the fish alphabetically.", "Alepes djedaba、Balistes capriscus", True
    )
    == "Alepes djedaba, Balistes capriscus",
)
check(
    "英文表格长答案不改单元格标点",
    index._localize_list_answer(
        "Please output one markdown table.", "| A | B |\n|---|---|\n| 甲、乙 | 2 |", True
    ).endswith("| 甲、乙 | 2 |"),
)
check(
    "普通长标题题不因标点转换被改动",
    index._localize_list_answer(_pado, "A、B", True) == "A、B",
)

_long_pages = [
    f"[web_fetch 页{n}]\n" + "甲" * 3100 + f" MARK{n} " + "甲" * 1400
    for n in (1, 2, 3)
]
_long_material = agent_mod.compose_material(_long_pages, limit=20000, page_quota=5000)
check(
    "长表材料窗口放宽到每页 5000 字（覆盖 3000 字后的内容）",
    all(mark in _long_material for mark in ("MARK1", "MARK2", "MARK3")),
    str([mark in _long_material for mark in ("MARK1", "MARK2", "MARK3")]),
)

# 11.9 深度排查（二）：英文检索方向去噪 / 时效误触发 / 长表抓取窗口 / 等值数字
from plugins import search_impl as _search_mod  # noqa: E402
from core import ground as _ground_mod  # noqa: E402

_en_q = (
    "Of the threatened fish in the Black Sea, which species are classified as Vulnerable "
    "and live in a reef-associated habitat? Please list the fish alphabetically. Use fishbase.org data."
)
_en_dirs = _search_mod.plan_directions(_en_q, _en_q)
_en_labels = {label for label, _q in _en_dirs}
check(
    "英文题不产出 which/please 这类垃圾主体方向",
    "主体" not in _en_labels
    and all(_q.strip().lower() not in {"which", "please", "th", "season"} for _l, _q in _en_dirs)
    and any(label == "实词" for label in _en_labels),
    str(_en_dirs),
)
check(
    "英文长句方向不再有近重复的截断查询",
    len(_en_dirs) <= 3,
    str([(l, q[:20]) for l, q in _en_dirs]),
)
_who_q = "Who is the WHO Director-General and which country is he from?"
_who_dirs = _search_mod.plan_directions(_who_q, _who_q)
_who_all = " ".join(q for _l, q in _who_dirs)
_who_content = dict(_who_dirs).get("实词", "")
check(
    "全大写缩写 WHO 不被当功能词丢掉（含实词方向）",
    "who" in _who_all.lower()
    and "WHO" in _who_content
    and "he" not in _who_content.lower().split()
    and "which" not in _who_content.lower().split(),
    f"{_who_all} | 实词={_who_content}",
)
check(
    "英文 known 不再误触发时效检索",
    not _search_mod.is_fresh_query("Which actor is known for the role?")
    and _search_mod.is_fresh_query("What happened today?")
    and _search_mod.is_fresh_query("最新消息"),
    "",
)
_en_kw = _search_mod.keyword_query(
    "Belle II collaboration's US Physics Committee chair is from which university?"
)
check("英文关键词不切开单词", " " in _en_kw and not _en_kw.endswith("universit"), _en_kw)
_long_table_q = "请以表格列出以下5家公司的2024年营收、净利润与员工数。"
check(
    "长表/列表题 web_fetch 放宽抓取与回填上限",
    web_fetch_mod._content_limit(_long_table_q) == web_fetch_mod.LONG_CONTENT_LIMIT
    and web_fetch_mod._content_limit("某电影是哪年上映的？") == web_fetch_mod.CONTENT_LIMIT,
    str(web_fetch_mod._content_limit(_long_table_q)),
)
check(
    "长表口径提示不再建议代码块包裹",
    "```" not in prompts_mod.LONG_OUTPUT_RULE,
    prompts_mod.LONG_OUTPUT_RULE[:60],
)
check(
    "只有表头没有数据行的表格判弱答案",
    agent_mod._weak_answer("| A | B |\n|---|---|", _table_q)
    and not agent_mod._weak_answer("| A | B |\n|---|---|\n| 甲 | 2 |", _table_q),
    "",
)
_eq_bad = agent_mod._ungrounded_numbers("开支为 120,000,000 美元", "上市开支为1.2亿美元")
check(
    "金额等值写法不误判为未落地数字",
    _eq_bad == [] and agent_mod._ungrounded_numbers("编号 1712", "编号为 1714") == ["1712"],
    str(_eq_bad),
)
check(
    "ground 数值校验认可亿/千量级等值写法",
    _ground_mod._number_present("120,000,000", "开支1.2亿美元")
    and not _ground_mod._number_present("999,999", "开支1.2亿美元"),
    "",
)

# 11.10 同查询不同 limit 仍去重；探索时间耗尽后跳过工具调用，把时间留给汇总
class _SearchRegistry:
    def __init__(self):
        self.calls = []

    def schemas(self):
        return [{"type": "function", "function": {"name": "web_search"}}]

    def names(self):
        return ["web_search"]

    def run_hook(self, name, payload):
        return payload

    def call(self, name, args, context):
        self.calls.append(dict(args))
        return ToolResult(
            ok=True,
            content="检索结果摘要",
            data={"report": {"results": [], "backends": {}}},
            elapsed_ms=1,
        )


_dup_rounds: list[list[dict]] = []


def _fake_dup_chat(config, messages, tools=None, model=None, **kwargs):
    if tools:
        _dup_rounds.append([dict(m) for m in messages])
        if len(_dup_rounds) == 1:
            return agent_mod.llm.Reply(
                ok=True, text="", model="fake",
                tool_calls=[{"id": "d1", "type": "function", "function": {
                    "name": "web_search",
                    "arguments": json.dumps({"query": "某实体 2024 营收", "limit": 5})}}],
            )
        if len(_dup_rounds) == 2:
            return agent_mod.llm.Reply(
                ok=True, text="", model="fake",
                tool_calls=[{"id": "d2", "type": "function", "function": {
                    "name": "web_search",
                    "arguments": json.dumps({"query": "某实体 2024 营收", "limit": 8})}}],
            )
        return agent_mod.llm.Reply(ok=True, text="答案", model="fake")
    return agent_mod.llm.Reply(ok=True, text="答案", model="fake")


_dup_reg = _SearchRegistry()
agent_mod.llm.chat = _fake_dup_chat
try:
    _dup_res = agent_mod.Agent(
        {"agent": {"max_rounds": 4, "max_tool_calls": 4}, "llm": {"max_tokens": 1200}}, _dup_reg
    ).ask("某个实体的别称是什么？", deadline_s=120)
finally:
    agent_mod.llm.chat = _orig_chat
_dup_msgs2 = [m for _round in _dup_rounds for m in _round]
check(
    "同 query 仅换 limit 的重复搜索被拦下",
    len(_dup_reg.calls) == 1
    and any(
        m.get("role") == "tool" and "重复调用" in str(m.get("content") or "")
        for m in _dup_msgs2
    ),
    f"calls={len(_dup_reg.calls)}",
)

_guard_reg = _SearchRegistry()
_guard_msgs: list[list[dict]] = []


def _fake_slow_chat(config, messages, tools=None, model=None, **kwargs):
    if tools:
        _guard_msgs.append([dict(m) for m in messages])
        if len(_guard_msgs) == 1:
            time.sleep(0.8)
            return agent_mod.llm.Reply(
                ok=True, text="", model="fake",
                tool_calls=[{"id": "g1", "type": "function", "function": {
                    "name": "web_search", "arguments": json.dumps({"query": "TIMEOUT_SENTINEL"})}}],
            )
        return agent_mod.llm.Reply(ok=True, text="直接作答", model="fake")
    return agent_mod.llm.Reply(ok=True, text="直接作答", model="fake")


agent_mod.llm.chat = _fake_slow_chat
try:
    _guard_res = agent_mod.Agent(
        {"agent": {"max_rounds": 4, "max_tool_calls": 4}, "llm": {"max_tokens": 1200}}, _guard_reg
    ).ask("某个超时问题是什么？", deadline_s=28.5)
finally:
    agent_mod.llm.chat = _orig_chat
_check_counters = (_guard_res.get("trace") or {}).get("counters") or {}
check(
    "探索预算耗尽后的工具调用被跳过，改走强制兜底检索",
    len(_guard_reg.calls) == 1
    and "TIMEOUT_SENTINEL" not in json.dumps(_guard_reg.calls[0], ensure_ascii=False)
    and _guard_reg.calls[0].get("limit") == 4
    and bool(_guard_res.get("answer")),
    f"calls={_guard_reg.calls} forced={_check_counters.get('forced_search')}",
)

# ---------------------------------------------------------------- 汇总
passed = sum(1 for _name, ok, _detail in results if ok)
for name, ok, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
print(f"\n{passed}/{len(results)} 通过")
raise SystemExit(0 if passed == len(results) else 1)
