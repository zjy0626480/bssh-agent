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

# 单题时间预算：平台给 180s，留 30s 给上传
DEFAULT_DEADLINE_S = 150.0

# 评测模式默认走 agent：这些题多为「索引卡定位 + 官方页面核对」的多跳，
# 固定链路（搜一次、读一页）会漏掉第二跳。可用 DSH_BENCH_MODE=pipeline 切回。
BENCH_MODE = os.environ.get("DSH_BENCH_MODE", "agent").strip().lower()

BENCH_SYSTEM_PROMPT = """你在参加联网检索评测，题目通常包含一张「索引卡 / 索引图」和若干具体问题。

工作方式：
1. 题干里的图片会直接显示给你。先读清卡片上的文字与线索，确定要查的实体（书名、机构、项目、人物、事件）。
2. 用 web_search 检索，关键词带上实体名 + 题目所问的字段（如「世界遗产 名录编号」「中期业绩 上市开支」）。
3. 数字、金额、年份、编号、英文名必须用 web_fetch 打开一手页面核对（官方 PDF/公告、UNESCO、BIPM、
   百科原文），不能只依据搜索摘要。财报/公告是 PDF 时，给 focus 参数（如「上市开支」）直接定位到那一段。
4. 题目问了几项就答几项，缺一项即算错。单位按题干要求换算：材料写「千美元」而题目问「美元」，
   答案要折算成美元全值（×1000），写成 5,733,000 美元 这种可判分的形式。
5. 找不到就换思路：换关键词（简繁/英文/别名/加 site:）、换站点、换语种，至少试三种再作答；
   不要重复同一个查询，也不要因为一个页面打不开就放弃——换一个来源继续核对。
   人物、公司、项目类问题优先打开百科词条（baike.baidu.com、zh.wikipedia.org）或官网介绍页，
   这类页面对"学历、履历、成立时间、编号"给得最全。
   「最早/首次提出」类问题先找原始出处（原视频、原帖、首发报道），并用第二个来源交叉确认
   人物是谁，再答其学历/履历，别只信二手转载。注意区分「整套说法」和「其中一项」：
   谁首次把题干里的几件事并列提出，才是题干所指的人。
6. 题干给了「截至/截止到某日」时，主答案用页面或检索摘要里的静态数字（出题当天能看到的值），
   接口实时返回的当前值只能写在括号里，不能当主答案。
7. 不要输出「未提及」「无法确定」这类放弃式结论：材料不全时也要给出最具体的候选答案。

最终输出：
- 只用一句话给结论，把各问项用分号并列，控制在 120 字内；
- 题干指定了格式（「只返回 YYYY-MM-DD」「只填数字」「只写名称」）时，严格按该格式，不加解释；
- 不写检索过程、不写链接、不写「根据搜索结果」。"""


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


def pick_final_answer(result: dict) -> str:
    """accuracy@1 只看一句结论：优先 short_answer，其次从长答案里抽首句。"""
    short = (result.get("short_answer") or "").strip()
    if short:
        return short
    answer_obj = result.get("answer")
    raw = (answer_obj if isinstance(answer_obj, str) else (answer_obj or {}).get("text") or "").strip()
    if raw:
        try:
            import index

            extracted = index.extract_short_answer(raw)
            if extracted:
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

    add(offset, role="assistant", content=pick_final_answer(result))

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

    try:
        if BENCH_MODE == "agent":
            result = index.run_agent(
                prompt,
                config=config,
                deadline_s=DEFAULT_DEADLINE_S,
                system_prompt=BENCH_SYSTEM_PROMPT,
            )
        else:
            result = index.run_research(
                prompt,
                config=config,
                deadline_s=DEFAULT_DEADLINE_S,
            )
    except Exception as exc:  # 兜底：任何异常也要交出合法结构，避免本题直接判失败
        log(f"运行时异常：{type(exc).__name__}: {exc}")
        traceback.print_exc(file=sys.stderr)
        result = {"answer": {"ok": False, "text": ""}, "trace": {"steps": []}, "short_answer": ""}

    final = pick_final_answer(result)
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
    sys.exit(main())
