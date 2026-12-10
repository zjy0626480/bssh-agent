#!/usr/bin/env bash
# 平台 Agent 入口（Linux / macOS）
# 由 Runner 调用：dsh-agent --baseurl <模型地址> --key <临时凭据> prompt "<题干>"
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 评测走 agent 多轮检索：可自行重搜、打开官方页面核对字段
export DSH_BENCH_MODE="${DSH_BENCH_MODE:-agent}"
# 每题的题干与作答落盘，赛后复盘用；只是本地文件，不影响提交协议
export DSH_CALL_LOG="${DSH_CALL_LOG:-$ROOT/var/agent_calls}"
exec "$ROOT/.venv/bin/python" "$ROOT/bench/headless.py" "$@"
