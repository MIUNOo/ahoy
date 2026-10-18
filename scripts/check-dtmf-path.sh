#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 验证按键链路依赖的 ARI 订阅接口。
#
# 按键必须走 ARI：Asterisk 的 AudioSocket 只转发音频（文档原文 "Only audio
# frames will be transmitted"），而通道 continue 回拨号计划后就离开了 Stasis，
# 默认不再推送事件 —— 所以要显式订阅。这个脚本确认那个接口存在且参数正确。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a
# shellcheck disable=SC1091
source "$REPO_ROOT/.env"
set +a

BASE="${ARI_URL:-http://127.0.0.1:8088/ari}"
AUTH="${ARI_USER}:${ARI_PASSWORD}"

echo "1. 应用是否已注册"
curl -s -u "$AUTH" "$BASE/applications" | head -c 400
echo

echo
echo "2. 订阅一个不存在的通道（验证路径与参数）"
code=$(curl -s -o /tmp/sub.out -w '%{http_code}' -X POST -u "$AUTH" \
    "$BASE/applications/speech2agent/subscription?eventSource=channel:does-not-exist")
echo "   HTTP $code"
cat /tmp/sub.out
echo

case "$code" in
    404|422)
        echo
        echo "   路径与参数正确 —— 拒绝的是那个不存在的通道，不是接口本身。"
        ;;
    200)
        echo
        echo "   接口正常（Asterisk 接受了这个订阅）。"
        ;;
    *)
        echo
        echo "   意外的状态码，按键链路可能有问题。" >&2
        exit 1
        ;;
esac

echo
echo "3. PJSIP 的 DTMF 模式（必须是 rfc4733 或 auto）"
asterisk -rx "pjsip show endpoint ${SIP_USER_EXT}" 2>/dev/null | grep -i dtmf_mode
