"""tests/test_generalize.py —— 反“对着题目写死”的守门测试。

背景：评测题库是随机下发的，v3 只给 2 次提交机会。凡是把某个题干、某个人名、
某个站点路径写进提示词或分支逻辑，换一道题就失效，属于无效优化。

这个测试机械地守住四条底线（不联网，可直接跑）：
1. 提示词里不出现具体题目实体（人名、作品、机构、具体数字、具体站点）
2. 检索层没有「领域词 → 指定站点」这类映射表
3. 代码里没有写死的密钥/地址；模型调用只在 core/llm.py 发 HTTP
4. 站点适配是数据表（SITE_ADAPTERS），不是散落的 if 分支

用法： python tests/test_generalize.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 1. 提示词洁净度
# 这些词来自做过的具体题目。出现在提示词里 = 对着题目写死。
QUESTION_TOKENS = (
    "赵泠", "MarryMea", "孙浩然", "邵艾伦", "喝大水", "练薄肌", "睡大觉",
    "minimax", "MiniMax", "上市开支", "ronna", "quecto", "考工记", "中轴线",
    "庞加莱", "5,733", "21,477", "21,464", "1714",
)
# 具体站点路径（站点级适配属于数据表，不能出现在给模型看的提示词里）
SITE_TOKENS = ("zhihu.com/people", "baike.baidu.com/item", "whc.unesco.org", "hkexnews")

PROMPT_SOURCES = {
    "core/agent.py": ("DEFAULT_SYSTEM", "SYNTH_SYSTEM", "GAP_SYSTEM", "PLAN_SYSTEM"),
    "bench/headless.py": ("BENCH_SYSTEM_PROMPT",),
}


def extract_prompt(rel: str, names: tuple[str, ...]) -> str:
    """把指定文件里几个提示词常量的正文拼起来。"""
    text = read(rel)
    chunks: list[str] = []
    for name in names:
        found = re.search(rf"^{name}\s*=\s*\"\"\"(.*?)\"\"\"", text, re.S | re.M)
        if found:
            chunks.append(found.group(1))
    return "\n".join(chunks)


prompts = "\n".join(extract_prompt(rel, names) for rel, names in PROMPT_SOURCES.items())
hit_question = [token for token in QUESTION_TOKENS if token in prompts]
check("提示词不含具体题目实体", not hit_question, f"命中：{hit_question}")

hit_site = [token for token in SITE_TOKENS if token in prompts]
check("提示词不含具体站点路径", not hit_site, f"命中：{hit_site}")

# 提示词里出现具体 URL 也说明写死了路径
urls = re.findall(r"https?://[^\s\"'）)]+", prompts)
check("提示词不含具体 URL", not urls, f"命中：{urls[:3]}")

# ---------------------------------------------------------------- 2. 检索层无领域站点映射
search_src = read("plugins/search_impl.py")
check(
    "检索层无领域→站点映射表",
    "OFFICIAL_SITES" not in search_src,
    "OFFICIAL_SITES 仍在",
)
check(
    "检索层具备通用权威站点发现",
    "_discover_authority" in search_src and "is_authority_host" in search_src,
    "缺少 _discover_authority/is_authority_host",
)

# ---------------------------------------------------------------- 3. 无写死凭据/地址
CODE_FILES = [
    "index.py",
    "core/agent.py",
    "core/config.py",
    "core/llm.py",
    "core/pipeline.py",
    "core/ground.py",
    "plugins/search_impl.py",
    "plugins/fetch_impl.py",
    "plugins/web_fetch.py",
    "bench/headless.py",
]
secret_hits: list[str] = []
for rel in CODE_FILES:
    src = read(rel)
    for pattern in (r"sk-[A-Za-z0-9]{12,}", r"Bearer\s+[A-Za-z0-9_\-]{20,}"):
        if re.search(pattern, src):
            secret_hits.append(f"{rel}:{pattern}")
check("代码里没有写死密钥", not secret_hits, f"命中：{secret_hits}")

# 模型 HTTP 调用只允许出现在 core/llm.py：其它文件出现 chat/completions 就是绕过网关
bypass: list[str] = []
for rel in CODE_FILES:
    if rel == "core/llm.py":
        continue
    if "chat/completions" in read(rel):
        bypass.append(rel)
check("模型调用统一走 core.llm", not bypass, f"命中：{bypass}")

# 网关参数必须由 bench/headless 从命令行注入，不能回落本地 .env
headless_src = read("bench/headless.py")
check(
    "网关地址与密钥由平台下发注入",
    "llm_conf[\"base_url\"] = baseurl" in headless_src
    and "DSH_BENCH_KEY" in headless_src,
    "缺少 baseurl/key 注入",
)

# ---------------------------------------------------------------- 4. 站点适配是数据表
fetch_src = read("plugins/fetch_impl.py")
check("站点适配是数据表", "SITE_ADAPTERS" in fetch_src and "_match_adapter" in fetch_src, "缺少 SITE_ADAPTERS")
check(
    "站点判断不再散落 if 分支",
    "endswith(\"zhihu.com\")" not in fetch_src,
    "仍有硬编码域名判断",
)


def main() -> int:
    passed = sum(1 for _name, ok, _detail in results if ok)
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
