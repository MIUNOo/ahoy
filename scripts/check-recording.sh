#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 检查最近一段通话录音：格式对不对、里面是不是真有声音。
# 用法：bash ./scripts/check-recording.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${1:-$REPO_ROOT/recordings}"

latest="$(ls -t "$DIR"/*.wav 2>/dev/null | head -1)"
if [[ -z "$latest" ]]; then
    echo "$DIR 下没有录音文件。"
    exit 1
fi

echo "文件: $latest"
echo
soxi "$latest" | grep -E 'Duration|Sample Rate|Channels|Precision'
echo
echo "幅度统计（全是 0 就说明录到的是静音）:"
sox "$latest" -n stat 2>&1 | grep -E 'Maximum amplitude|RMS +amplitude|Volume adjustment'
