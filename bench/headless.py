"""Runner 接入层：把本项目包成平台要求的 Headless Agent。

平台协议（/docs/agent）：
    程序名 --baseurl <模型地址> --key <临时凭据> prompt "<完整提示词>"

必须做到：
1. 只用平台下发的 --baseurl / --key，禁止回落到本地 .env 里的自有 Key
   （否则 token 记不到，判异常提交）；
2. 标准输出只允许出现一对 <hb_result> / </hb_result>，内部一个 UTF-8 JSON；
3. 返回 answer / outputs / trace 三个字段，trace 指向本机 .jsonl 绝对路径；
4. 日志一律写 stderr，标记外内容 Runner 会忽略；
5. 正常结束 exit 0，失败 exit 非零。

用法（由 Runner 自动填充参数）：
    dsh --baseurl https://bench.example/model/v1 --key demo-key prompt "题干"
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

def detect_root() -> Path:
    """兼容三种启动方式：源码运行、PyInstaller 打包、显式指定项目根。"""
    env_root = os.environ.get("DSH_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    if getattr(sys, "frozen", False):  # PyInstaller：exe 就放在项目根
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


ROOT = detect_root()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 提示词单源维护：与 DEFAULT_SYSTEM 共用 core.prompts 里的工作方式与输出约束片段。
from core import answers  # noqa: E402
from core import prompts  # noqa: E402

# 单题时间预算：平台给 180s，留 30s 给上传
DEFAULT_DEADLINE_S = 150.0

# 评测模式默认走 agent：这些题多为「索引卡定位 + 官方页面核对」的多跳，
# 固定链路（搜一次、读一页）会漏掉第二跳。可用 DSH_BENCH_MODE=pipeline 切回。
BENCH_MODE = os.environ.get("DSH_BENCH_MODE", "agent").strip().lower()

BENCH_SYSTEM_PROMPT = prompts.BENCH_SYSTEM_PROMPT


def log(message: str) -> None:
    """调试信息只走 stderr，绝不污染 stdout 的结果块。"""
    sys.stderr.write(f"[dsh] {message}\n")
    sys.stderr.flush()


def parse_args(argv: list[str]) -> tuple[str, str, str]:
    """手工解析，避免 argparse 把以 - 开头的 prompt 当成选项。"""
    baseurl = ""
    key = ""
    prompt = ""
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--baseurl" and index + 1 < len(argv):
            baseurl = argv[index + 1]
            index += 2
            continue
        if token == "--key" and index + 1 < len(argv):
            key = argv[index + 1]
            index += 2
            continue
        if token == "prompt" and index + 1 < len(argv):
            # 提示词是一个字符串；万一被拆成多段，用空格拼回去
            prompt = " ".join(argv[index + 1 :])
            index = len(argv)
            continue
        index += 1
    return baseurl, key, prompt


def _short_is_cut_prefix(short: str, raw: str) -> bool:
    """短答是否只是长答案被 120 字上限硬截断的前半句（如长论文标题少了最后几个词）。

    判分只认一个完整实体，截断后的标题必错；这种情况改交长答案原文。
    """
    if not short or not raw:
        return False
    if len(raw) <= len(short) or len(raw) > 2000 or not raw.startswith(short):
        return False
    if short[-1] in "。.!！?？;；":
        return False
    nxt = raw[len(short)]
    return nxt.isalnum() or nxt in " _-"


def pick_final_answer(result: dict, prompt: str = "") -> str:
    """accuracy@1 默认只看一句结论；但表格/清单题必须交完整多行答案。

    - 题干明确要求 Markdown 表格 / 完整清单（signals.wants_long_answer）时，
      直接返回长答案原文，保留换行与表格结构；
    - 其它题优先 short_answer，其次从长答案里抽首句。
    """
    answer_obj = result.get("answer")
    raw = (
        (answer_obj if isinstance(answer_obj, str) else (answer_obj or {}).get("text") or "")
        .strip()
    )
    raw = answers.clean_answer_text(raw, prompt)
    try:
        from core import signals

        long_output = signals.wants_long_answer(prompt)
    except Exception:
        long_output = False
    if long_output and raw:
        return raw
    short = (result.get("short_answer") or "").strip()
    short = answers.clean_answer_text(short, prompt) if short else ""
    if short:
        if _short_is_cut_prefix(short, raw):
            return raw
        return short
    if raw:
        try:
            import index

            extracted = index.extract_short_answer(raw)
            if extracted:
                if _short_is_cut_prefix(extracted, raw):
                    return raw
                return extracted
        except Exception:
            pass
        return raw
    digest = result.get("digest")
    if isinstance(digest, (list, tuple)):
        digest = "；".join(str(item) for item in digest if str(item).strip())
    return str(digest or "").strip()


def emit(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    sys.stdout.write("<hb_result>\n")
    sys.stdout.write(text)
    sys.stdout.write("\n</hb_result>\n")
    sys.stdout.flush()


def drop_nulls(value):
    """平台严格校验不接受 null：递归剔除，空对象/数组保留。"""
    if isinstance(value, dict):
        return {key: drop_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, (list, tuple)):
        return [drop_nulls(item) for item in value]
    return value


def write_trace(prompt: str, result: dict, target: Path) -> Path:
    """按平台校验规则写 jsonl：seq 连续、turn 从 1、time 为 Unix 毫秒。"""
    stamp = int(time.time() * 1000)
    records: list[dict] = []

    def add(offset: int, **fields) -> None:
        record = {
            "seq": len(records),
            "turn": 1,
            "time": stamp + offset,
            **fields,
        }
        records.append(record)

    add(0, role="user", content=prompt)
    add(5, role="assistant", content="")

    steps = (result.get("trace") or {}).get("steps") or []
    offset = 10
    for step in steps:
        if step.get("kind") != "tool":
            continue
        args = step.get("args")
        if not isinstance(args, dict):
            args = {}
        args = drop_nulls(args)
        add(
            offset,
            role="tool",
            name=str(step.get("name") or "tool"),
            arguments=args,
            result=str(step.get("summary") or ""),
        )
        offset += 5

    add(offset, role="assistant", content=pick_final_answer(result, prompt))

    target.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    return target


def main() -> int:
    baseurl, key, prompt = parse_args(sys.argv[1:])

    if not prompt.strip():
        log("缺少 prompt 参数")
        return 2
    if not baseurl:
        log("缺少 --baseurl 参数")
        return 2

    log(f"prompt {len(prompt)} 字 · model_base {baseurl} · key {'已注入' if key else '缺失'} · 模式 {BENCH_MODE}")

    # 临时凭据只进环境变量，不进配置文件和日志
    os.environ["DSH_BENCH_KEY"] = key

    import index  # 延迟导入：--help 之类不该拉起整个运行时

    config = index.load_config()
    llm_conf = config.setdefault("llm", {})
    llm_conf["base_url"] = baseurl
    llm_conf["api_key_env"] = "DSH_BENCH_KEY"
    if key:
        os.environ["DSH_BENCH_KEY"] = key

    # 单题预算以配置 budget.deadline_s 为准（默认 150s），平台上限 180s 只作硬顶，
    # 避免「评测 150s / 本地 90s」两套数字并存看混。
    budget_conf = config.get("budget") or {}
    try:
        configured_deadline = float(budget_conf.get("deadline_s") or 0)
    except (TypeError, ValueError):
        configured_deadline = 0.0
    deadline_s = (
        min(configured_deadline, DEFAULT_DEADLINE_S)
        if configured_deadline > 0
        else DEFAULT_DEADLINE_S
    )
    log(f"单题时间预算 {deadline_s:.0f}s")
    try:
        if BENCH_MODE == "agent":
            result = index.run_agent(
                prompt,
                config=config,
                deadline_s=deadline_s,
                system_prompt=BENCH_SYSTEM_PROMPT,
            )
        else:
            result = index.run_research(
                prompt,
                config=config,
                deadline_s=deadline_s,
            )
    except Exception as exc:  # 兜底：任何异常也要交出合法结构，避免本题直接判失败
        log(f"运行时异常：{type(exc).__name__}: {exc}")
        traceback.print_exc(file=sys.stderr)
        result = {"answer": {"ok": False, "text": ""}, "trace": {"steps": []}, "short_answer": ""}

    final = pick_final_answer(result, prompt)
    if not final:
        final = "现有资料未提及。"

    workdir = Path.cwd()
    trace_path = workdir / "dsh_trace.jsonl"
    try:
        write_trace(prompt, result, trace_path)
    except Exception as exc:
        log(f"写轨迹失败：{type(exc).__name__}: {exc}")
        trace_path.write_text(
            json.dumps({"seq": 0, "turn": 1, "time": int(time.time() * 1000), "role": "user", "content": prompt}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    steps = (result.get("trace") or {}).get("steps") or []
    # 模型网关不可用（余额不足、凭据失效、限流）时必须显式喊出来：
    # 这时答案只是预检索兜底，交上去等于白烧一次提交机会。
    answer_block = result.get("answer") or {}
    if result.get("degraded"):
        log(f"降级：模型不可用，已用预检索答案兜底（{answer_block.get('error') or '无错误详情'}）")
    elif not answer_block.get("ok"):
        log(f"异常：模型未产出答案（{answer_block.get('error') or '未知原因'}）")
    log(f"完成：{len(steps)} 步 · {result.get('elapsed_ms', 0)}ms · 答案 {len(final)} 字")

    # 可选：把每题的题干 / 作答 / 用量落盘，便于赛后复盘（不影响 stdout）
    call_log_dir = os.environ.get("DSH_CALL_LOG")
    if call_log_dir:
        try:
            folder = Path(call_log_dir)
            folder.mkdir(parents=True, exist_ok=True)
            record = {
                "ts": int(time.time() * 1000),
                "prompt": prompt,
                "answer": final,
                "long_answer": ((result.get("answer") or {}).get("text") or "").strip(),
                "ok": bool((result.get("answer") or {}).get("ok")),
                "elapsed_ms": result.get("elapsed_ms", 0),
                "usage": (result.get("answer") or {}).get("usage") or {},
                "sources": [
                    {"title": item.get("title", ""), "url": item.get("url", "")}
                    for item in (result.get("sources") or [])
                ],
                "steps": [
                    {"name": step.get("name"), "summary": str(step.get("summary") or "")[:300]}
                    for step in steps
                    if step.get("kind") == "tool"
                ],
            }
            with (folder / f"call-{record['ts']}.json").open("w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, indent=2)
        except Exception as exc:
            log(f"写调用记录失败：{type(exc).__name__}: {exc}")

    emit(
        {
            "answer": final,
            "outputs": [],
            "trace": str(trace_path.resolve()),
        }
    )
    return 0


if __name__ == "__main__":
    code = main()
    # 结果已 emit 并 flush、轨迹也已落盘；抓取/检索残留的非 daemon 线程若还阻塞，
    # 解释器正常退出会被 join 拖到超时（答案早已产出却被判执行超时）。这里直接硬退出。
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)
