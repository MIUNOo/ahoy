#!/usr/bin/env bash
# 探针的包装脚本，省掉从 PowerShell 穿透到 WSL bash 的多层引号转义。
#
#   bash ./scripts/probe.sh asr            # 用最近一段通话录音
#   bash ./scripts/probe.sh asr some.wav
#   bash ./scripts/probe.sh tts "你好，任务完成了"
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-/opt/speech2agent/venv}"
cd "$REPO_ROOT"

mode="${1:-asr}"
shift || true

case "$mode" in
    asr)
        target="${1:-}"
        if [[ -z "$target" ]]; then
            target="$(ls -t recordings/*.wav 2>/dev/null | head -1)"
            if [[ -z "$target" ]]; then
                echo "recordings/ 下没有录音，请先拨 1001 录一段。" >&2
                exit 1
            fi
            echo "使用最近的录音: $target"
        fi
        PYTHONPATH="$REPO_ROOT/voice_gateway/src" "$VENV/bin/python" \
            scripts/probe_volc.py asr "$target"
        ;;
    tts)
        text="${1:-你好，任务已经完成了。}"
        shift || true
        PYTHONPATH="$REPO_ROOT/voice_gateway/src" "$VENV/bin/python" \
            scripts/probe_volc.py tts "$text" "$@"
        ;;
    *)
        echo "用法: probe.sh {asr|tts} [参数…]" >&2
        exit 1
        ;;
esac
