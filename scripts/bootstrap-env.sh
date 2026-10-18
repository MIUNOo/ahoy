#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 从 .env.example 生成 .env，并为 SIP 与 ARI 各生成一个随机密码。
# 已存在 .env 时不覆盖。执行：bash ./scripts/bootstrap-env.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -f .env ]]; then
    echo ".env 已存在，保持原样。"
else
    sip_pw="$(openssl rand -hex 12)"
    ari_pw="$(openssl rand -hex 12)"
    # tr -d '\r' 保证是 LF 行尾：这个文件要被 bash source，CRLF 会让值末尾带上回车。
    sed -e "s|^SIP_USER_PASSWORD=.*|SIP_USER_PASSWORD=${sip_pw}|" \
        -e "s|^ARI_PASSWORD=.*|ARI_PASSWORD=${ari_pw}|" \
        .env.example | tr -d '\r' > .env
    chmod 600 .env
    echo "已生成 .env（随机密码）。"
fi

echo
echo "手机 SIP 软电话按这个配："
grep -E '^(SIP_USER_EXT|SIP_USER_PASSWORD|SIP_AGENT_EXT)=' .env
echo
echo "服务器地址填这台机器的局域网 IP："
ip -4 addr show 2>/dev/null | awk '/inet 192\.168\.|inet 10\.|inet 172\.(1[6-9]|2[0-9]|3[01])\./ {print "  " $2}'
