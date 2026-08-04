#!/usr/bin/env bash
# M1 自检：确认 Asterisk 各部件就位。执行：bash ./scripts/verify-asterisk.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a
# shellcheck disable=SC1091
source "$REPO_ROOT/.env"
set +a

fail=0
check() {
    local label="$1" ok="$2" detail="${3:-}"
    if [[ "$ok" == "1" ]]; then
        echo "  ✓ $label${detail:+  ($detail)}"
    else
        echo "  ✗ $label${detail:+  ($detail)}"
        fail=1
    fi
}

echo "Asterisk 自检"

systemctl is-active --quiet asterisk && check "服务在运行" 1 || check "服务在运行" 0

mods="$(asterisk -rx 'module show like audiosocket' 2>/dev/null)"
for m in app_audiosocket chan_audiosocket res_audiosocket; do
    grep -q "^$m.*Running" <<<"$mods" && check "$m" 1 || check "$m" 0
done

grep -q 'transport-udp.*0.0.0.0:5060' \
    <<<"$(asterisk -rx 'pjsip show transports' 2>/dev/null)" \
    && check "SIP 监听 0.0.0.0:5060" 1 || check "SIP 监听 0.0.0.0:5060" 0

endpoints="$(asterisk -rx 'pjsip show endpoints' 2>/dev/null)"
grep -q "Endpoint:  ${SIP_USER_EXT}/" <<<"$endpoints" \
    && check "分机 ${SIP_USER_EXT} 已配置" 1 || check "分机 ${SIP_USER_EXT} 已配置" 0

if grep -qE "Endpoint:  ${SIP_USER_EXT}/.*(Not in use|Idle|In use)" <<<"$endpoints"; then
    check "分机 ${SIP_USER_EXT} 已注册" 1 "手机在线"
else
    echo "  · 分机 ${SIP_USER_EXT} 尚未注册 —— 手机上的 SIP 软电话还没连上（M1 待办）"
fi

dialplan="$(asterisk -rx 'dialplan show from-internal' 2>/dev/null)"
for ext in 600 601 "${SIP_AGENT_EXT}"; do
    grep -q "'$ext' =>" <<<"$dialplan" && check "分机 $ext 拨号计划" 1 || check "分机 $ext 拨号计划" 0
done

code="$(curl -s -o /dev/null -w '%{http_code}' \
    -u "${ARI_USER}:${ARI_PASSWORD}" \
    http://127.0.0.1:8088/ari/asterisk/info 2>/dev/null)"
[[ "$code" == "200" ]] && check "ARI 认证" 1 "HTTP $code" || check "ARI 认证" 0 "HTTP $code"

echo
if [[ $fail -eq 0 ]]; then
    echo "全部通过。局域网地址："
    ip -4 addr show | awk '/inet 192\.168\.|inet 10\.[0-9]|inet 172\.(1[6-9]|2[0-9]|3[01])\./ {print "  " $2}'
else
    echo "有检查未通过，见上。"
fi
exit $fail
