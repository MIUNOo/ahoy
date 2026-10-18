#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 用正式的 asr.py / tts.py 对真实服务跑一次连通验证。
#   bash ./scripts/smoke.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-$REPO_ROOT/.venv}"
cd "$REPO_ROOT"

"$VENV/bin/python" scripts/smoke_voice.py "$@"
