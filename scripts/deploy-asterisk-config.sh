#!/usr/bin/env bash
# 把 asterisk/etc/*.tmpl 渲染成 /etc/asterisk 下的成品配置并重载 Asterisk。
# 在 WSL Ubuntu-24.04 里执行：sudo ./scripts/deploy-asterisk-config.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPL_DIR="$REPO_ROOT/asterisk/etc"
DEST_DIR="${ASTERISK_ETC:-/etc/asterisk}"
ENV_FILE="$REPO_ROOT/.env"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "缺少 $ENV_FILE，请先 cp .env.example .env 并填写。" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

for var in SIP_USER_EXT SIP_USER_PASSWORD SIP_AGENT_EXT AUDIOSOCKET_PORT ARI_USER ARI_PASSWORD; do
    if [[ -z "${!var:-}" ]]; then
        echo "$ENV_FILE 中 $var 为空，请先填写。" >&2
        exit 1
    fi
done

# 只替换这几个变量。extensions.conf 里还有 ${AS_UUID}、${CALLERID(num)} 等
# Asterisk 自己的变量，必须留给 Asterisk 在运行时求值，绝不能被 envsubst 吃掉。
SUBST_VARS='${SIP_USER_EXT} ${SIP_USER_PASSWORD} ${SIP_AGENT_EXT} ${AUDIOSOCKET_PORT} ${ARI_USER} ${ARI_PASSWORD}'

mkdir -p "$DEST_DIR"
for tmpl in "$TMPL_DIR"/*.conf.tmpl; do
    name="$(basename "$tmpl" .tmpl)"
    dest="$DEST_DIR/$name"
    if [[ -f "$dest" && ! -f "$dest.speech2agent-backup" ]]; then
        cp "$dest" "$dest.speech2agent-backup"
        echo "已备份原配置 -> $dest.speech2agent-backup"
    fi
    # 模板可能是在 Windows 上编辑的，去掉 CR 再交给 Asterisk 解析。
    tr -d '\r' < "$tmpl" | envsubst "$SUBST_VARS" > "$dest"
    chmod 640 "$dest"
    chown root:asterisk "$dest" 2>/dev/null || true
    echo "已部署 $dest"
done

if command -v asterisk >/dev/null && asterisk -rx 'core show version' >/dev/null 2>&1; then
    asterisk -rx 'module reload res_pjsip.so' || true
    asterisk -rx 'dialplan reload'
    asterisk -rx 'module reload res_ari.so' || true
    echo "Asterisk 已重载配置。"
else
    echo "Asterisk 未在运行，配置已就位，启动后生效。"
fi
