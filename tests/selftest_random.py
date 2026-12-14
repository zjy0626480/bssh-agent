"""随机题自测：完全走 Runner 同款命令行，只用官方凭证。

    python tests/selftest_random.py [--baseurl ...] [--key ...] [--file q.txt] [--limit N]

题目从 --file 逐行读（空行/# 注释跳过），没有就给内置的一组通用题。
输出每题：耗时、答案、trace 路径，最后打印汇总表。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_QUESTIONS = [
    "国际货币基金组织现任总裁是谁？她来自哪个国家？",
    "《中华人民共和国网络安全法》最近一次修正是在哪一年？修正后的施行日期是哪天？",
    "第一部获得雨果奖的长篇中文科幻小说是哪一部？作者是谁？英文译者是谁？",
    "2024年诺贝尔奖每个奖项的奖金是多少瑞典克朗？",
    "世界上第一个获得奥运会金牌的中国运动员是谁？在哪一届奥运会、哪个项目？",
    "国际单位制中，光速的精确值是多少米每秒？",
    "英伟达公司2025财年全年营业收入是多少美元？",
    "截至2025年，联合国共有多少个会员国？其中最新加入的是哪个国家？",
]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseurl", default="https://api.deepseek.com/v1")
    ap.add_argument("--key", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--limit", type=int, default=0)
    return ap.parse_args()


def load_key(explicit: str) -> str:
    if explicit:
        return explicit
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DEEPSEEK_API_KEY="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("缺少 key：--key 或 .env 里的 DEEPSEEK_API_KEY")


def questions(path: str, limit: int) -> list[str]:
    if path:
        raw = Path(path).read_text(encoding="utf-8").splitlines()
        items = [ln.strip() for ln in raw if ln.strip() and not ln.strip().startswith("#")]
    else:
        items = list(DEFAULT_QUESTIONS)
    return items[:limit] if limit else items


def run_one(question: str, baseurl: str, key: str) -> dict:
    entry = ROOT / "bench" / "headless.py"
    cmd = [sys.executable, str(entry), "--baseurl", baseurl, "--key", key, "prompt", question]
    started = time.time()
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    elapsed = round(time.time() - started, 1)
    out = proc.stdout or ""
    match = re.search(r"<hb_result>\s*(\{.*?\})\s*</hb_result>", out, re.S)
    if not match:
        return {"q": question, "ok": False, "elapsed": elapsed, "answer": f"协议层失败: {out[:200]}{proc.stderr[-300:]}",
                "trace": "", "code": proc.returncode}
    try:
        payload = json.loads(match.group(1))
    except Exception as exc:  # noqa: BLE001
        return {"q": question, "ok": False, "elapsed": elapsed, "answer": f"JSON 解析失败: {exc}", "trace": "", "code": proc.returncode}
    return {
        "q": question,
        "ok": proc.returncode == 0,
        "elapsed": elapsed,
        "answer": (payload.get("answer") or "").strip().replace("\n", " "),
        "trace": payload.get("trace") or "",
        "code": proc.returncode,
        "stderr": (proc.stderr or "").strip().splitlines()[-1:] or [],
    }


def main() -> None:
    args = parse_args()
    key = load_key(args.key)
    items = questions(args.file, args.limit)
    rows = []
    for idx, q in enumerate(items, 1):
        print(f"\n[{idx}/{len(items)}] {q}", flush=True)
        row = run_one(q, args.baseurl, key)
        rows.append(row)
        flag = "OK " if row["ok"] else "ERR"
        print(f"  {flag} {row['elapsed']}s  {row['answer']}", flush=True)
    total = round(sum(r["elapsed"] for r in rows), 1)
    print("\n=== 汇总 ===")
    for idx, r in enumerate(rows, 1):
        print(f"{idx:>2}. {r['elapsed']:>6}s  {r['answer'][:110]}")
    print(f"总耗时 {total}s · 平均 {round(total / max(len(rows), 1), 1)}s")

    out = ROOT / "var" / "selftest_last.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细已写入 {out}")


if __name__ == "__main__":
    main()
