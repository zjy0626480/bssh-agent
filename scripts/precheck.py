"""scripts/precheck.py —— 提交前的本地自检（老师要求的"先自己 debug"）。

Runner 只是把平台下发的 --baseurl / --key 替换进同样的命令行，
所以本地能跑通这个命令，平台上一般不会出事。这个脚本把四件事一次做完：

1. 静态自检：架构、反写死、汇总输入契约三组测试；
2. 协议自检：用官方凭证按 Runner 的原样命令跑一题，检查 stdout 只有一对
   <hb_result>、JSON 三字段齐全、trace 每行都能通过平台校验规则；
3. 缺失凭证自检：不给 --key 时必须明确报"缺少 DSH_BENCH_KEY"，不能偷偷用 .env；
4. 汇总：任何一项失败就以非零码退出，避免把没调好的版本交上去。

用法：
    python scripts/precheck.py --key sk-xxxx            # 跑一题
    python scripts/precheck.py --key sk-xxxx --count 3  # 多跑两题
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

# 只用来验证"能不能跑通"，不是评测题；不需要标准答案，只要结构合法
SMOKE_QUESTIONS = [
    "国际单位制中，光速的精确值是多少米每秒？",
    "《中华人民共和国增值税法》自哪一天起施行？",
    "詹姆斯·韦布空间望远镜的主镜由多少块镜片拼接而成？",
]

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))


def run(cmd: list[str], timeout: float = 400) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def credential_check(baseurl: str, key: str) -> None:
    """先用 1 个 token 探一下凭证：余额不足/失效要在跑题之前就发现。

    平台按高价计费，拿一次提交去试"是不是没钱了"最亏；本地这一步几秒钟就能确认。
    """
    import urllib.error
    import urllib.request

    url = baseurl.rstrip("/") + "/chat/completions"
    body = json.dumps(
        {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    ).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            response.read()
        check("凭证可用（余额/连通性）", True)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:200]
        check("凭证可用（余额/连通性）", False, f"HTTP {exc.code}: {detail}")
    except Exception as exc:  # noqa: BLE001
        check("凭证可用（余额/连通性）", False, f"{type(exc).__name__}: {exc}")


def search_backend_check() -> None:
    """确认检索后端真的能用：一次真实检索几十毫秒，比拿一次提交去发现"没 key"便宜得多。"""
    import os

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from plugins import search_impl

    search_impl.load_env()
    if not os.environ.get("BOCHA_API_KEY"):
        check("检索后端可用（博查）", False, "未配置 BOCHA_API_KEY，会回落到 Bing")
        return
    started = time.time()
    try:
        items = search_impl._search_bocha("国际单位制 光速 精确值", 3, 25.0)
        elapsed = round(time.time() - started, 1)
        check("检索后端可用（博查）", bool(items), f"{len(items)} 条 / {elapsed}s")
        if items:
            print(f"      首条：{items[0]['title'][:36]} · snip {len(items[0]['snippet'])} 字")
    except Exception as exc:  # noqa: BLE001
        check("检索后端可用（博查）", False, f"{type(exc).__name__}: {exc}")


def static_checks() -> None:
    for name in ("test_arch.py", "test_generalize.py", "test_synth_inputs.py"):
        proc = run([PY, str(ROOT / "tests" / name)], timeout=180)
        tail = (proc.stdout or "").strip().splitlines()[-1:] or [""]
        check(f"静态自检 {name}", proc.returncode == 0, tail[0])


def check_trace(path: Path) -> tuple[bool, str]:
    if not path.exists():
        return False, f"轨迹文件不存在：{path}"
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            return False, f"轨迹行不是 JSON：{exc}"
    if not records:
        return False, "轨迹为空"
    for position, record in enumerate(records):
        if record.get("seq") != position:
            return False, f"seq 不连续（第 {position} 行是 {record.get('seq')}）"
        if record.get("turn") != 1:
            return False, f"turn 必须是 1（第 {position} 行是 {record.get('turn')}）"
        if not isinstance(record.get("time"), int):
            return False, "time 必须是 Unix 毫秒整数"
        if record.get("role") not in ("user", "assistant", "tool", "system"):
            return False, f"role 非法：{record.get('role')}"

        def has_null(value) -> bool:
            if isinstance(value, dict):
                return any(item is None or has_null(item) for item in value.values())
            if isinstance(value, (list, tuple)):
                return any(item is None or has_null(item) for item in value)
            return False

        if has_null(record):
            return False, "轨迹里出现 null"
        if record["role"] == "tool":
            for field in ("name", "arguments", "result"):
                if field not in record:
                    return False, f"tool 行缺字段 {field}"
    tools = sum(1 for record in records if record["role"] == "tool")
    return True, f"{len(records)} 行 / {tools} 次工具调用"


def agent_entry() -> str:
    """挑当前系统真正能执行的入口：Linux/macOS 用 dsh-agent，Windows 用 dsh.cmd。"""
    candidates = ["dsh-agent", "dsh.cmd"] if os.name != "nt" else ["dsh.cmd", "dsh-agent"]
    for name in candidates:
        path = ROOT / name
        if path.exists() and (os.name == "nt" or os.access(path, os.X_OK)):
            return str(path)
    return str(ROOT / candidates[0])


def protocol_check(baseurl: str, key: str, question: str) -> None:
    cmd = [agent_entry(), "--baseurl", baseurl, "--key", key, "prompt", question]
    started = time.time()
    proc = run(cmd, timeout=400)
    elapsed = round(time.time() - started, 1)
    out = proc.stdout or ""
    check("退出码为 0", proc.returncode == 0, f"exit={proc.returncode}")

    blocks = re.findall(r"<hb_result>\s*(\{.*?\})\s*</hb_result>", out, re.S)
    stripped = re.sub(r"<hb_result>.*?</hb_result>", "", out, flags=re.S).strip()
    check("stdout 只有一对结果块", len(blocks) == 1 and not stripped, stripped[:80])

    payload: dict = {}
    if blocks:
        try:
            payload = json.loads(blocks[0])
        except json.JSONDecodeError as exc:
            check("结果块是合法 JSON", False, str(exc))
            return
    check("结果块是合法 JSON", bool(payload))

    for field in ("answer", "outputs", "trace"):
        check(f"结果含 {field}", field in payload, str(list(payload))[:60])

    answer = str(payload.get("answer") or "").strip()
    check("答案非空", bool(answer), answer[:60])
    check("没有走放弃式兜底", "现有资料未提及" not in answer, answer[:60])

    trace_ok, detail = check_trace(Path(str(payload.get("trace") or "")))
    check("轨迹符合平台校验规则", trace_ok, detail)
    print(f"      用时 {elapsed}s · 答案：{answer[:80]}")


def missing_key_check(baseurl: str) -> None:
    cmd = [agent_entry(), "--baseurl", baseurl, "prompt", "1+1 等于几？"]
    proc = run(cmd, timeout=240)
    stderr = proc.stderr or ""
    check("缺凭证时明确报缺少 DSH_BENCH_KEY", "DSH_BENCH_KEY" in stderr, stderr[-120:])
    check("缺凭证时不会误用 .env 里的 Key", "缺少环境变量" in stderr or "缺少" in stderr, stderr[-120:])


def ensure_runtime() -> None:
    """缺解析依赖时自动切到项目虚拟环境，避免用系统解释器跑出自检假失败。"""
    try:
        import lxml  # noqa: F401
        return
    except ImportError:
        pass
    venv_py = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_py.exists() and Path(sys.executable).resolve() != venv_py.resolve():
        os.execv(str(venv_py), [str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]])


def main() -> int:
    ensure_runtime()
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseurl", default="https://api.deepseek.com/v1")
    parser.add_argument("--key", default="")
    parser.add_argument("--count", type=int, default=1)
    args = parser.parse_args()

    key = args.key.strip()
    if not key:
        print("缺少 --key：请先用 DeepSeek 官方凭证调通，再谈提交。")
        return 2

    print("== 1. 凭证自检 ==")
    credential_check(args.baseurl, key)
    print("\n== 2. 检索后端自检 ==")
    search_backend_check()
    print("\n== 3. 静态自检 ==")
    static_checks()
    print("\n== 4. 协议自检（Runner 原样命令）==")
    for question in SMOKE_QUESTIONS[: max(1, args.count)]:
        print(f"-- {question}")
        protocol_check(args.baseurl, key, question)
    print("\n== 5. 缺失凭证自检 ==")
    missing_key_check(args.baseurl)

    failed = [name for name, ok, _detail in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("本地自检全部通过，可以提交（注意提交次数有限）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
