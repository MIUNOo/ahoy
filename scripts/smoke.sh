#!/usr/bin/env bash
# 用正式的 asr.py / tts.py 对真实服务跑一次连通验证。
#   bash ./scripts/smoke.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-/opt/speech2agent/venv}"
cd "$REPO_ROOT"

PYTHONPATH="$REPO_ROOT/voice_gateway/src" "$VENV/bin/python" scripts/smoke_voice.py "$@"
