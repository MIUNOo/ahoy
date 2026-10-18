#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 把火山引擎的 Access Token 写进 .env，不让它出现在命令历史或聊天记录里。
# 用法：bash ./scripts/set-volc-token.sh
# 然后按提示粘贴 token（输入不回显）。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/.env"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "找不到 $ENV_FILE，请先跑 scripts/bootstrap-env.sh。" >&2
    exit 1
fi

read -rsp "粘贴 VOLC_ACCESS_TOKEN（输入不回显，粘贴后回车）: " token
echo

if [[ -z "$token" ]]; then
    echo "没有输入，已取消。" >&2
    exit 1
fi

# 用 | 作分隔符，避免 token 里的 / 把 sed 表达式打断
if grep -q '^VOLC_ACCESS_TOKEN=' "$ENV_FILE"; then
    sed -i "s|^VOLC_ACCESS_TOKEN=.*|VOLC_ACCESS_TOKEN=${token}|" "$ENV_FILE"
else
    printf 'VOLC_ACCESS_TOKEN=%s\n' "$token" >> "$ENV_FILE"
fi

chmod 600 "$ENV_FILE"
echo "已写入。校验（只显示长度与首尾各 4 位）："
awk -F= '/^VOLC_ACCESS_TOKEN=/ {
    v = substr($0, index($0, "=") + 1)
    printf "  长度 %d, %s…%s\n", length(v), substr(v, 1, 4), substr(v, length(v) - 3)
}' "$ENV_FILE"
awk -F= '/^VOLC_APP_ID=/ { print "  VOLC_APP_ID=" substr($0, index($0, "=") + 1) }' "$ENV_FILE"
