#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 把 asterisk/etc/*.tmpl 渲染成成品配置并重载 Asterisk。
#
#   ./scripts/deploy-asterisk-config.sh
#
# 装到用户目录的 Asterisk（见 install-asterisk.sh），所以不需要 sudo，
# 也不需要 chown 到 asterisk 用户——跑 Asterisk 的就是当前用户自己。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPL_DIR="$REPO_ROOT/asterisk/etc"
ASTERISK_PREFIX="${ASTERISK_PREFIX:-$HOME/.local/asterisk}"
DEST_DIR="${ASTERISK_ETC:-$ASTERISK_PREFIX/etc/asterisk}"
ASTERISK_BIN="${ASTERISK_BIN:-$ASTERISK_PREFIX/sbin/asterisk}"
ENV_FILE="$REPO_ROOT/.env"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "缺少 $ENV_FILE，请先 cp .env.example .env 并填写。" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

# envsubst 来自 gettext，macOS 自带的工具链里没有。brew 装的是 keg-only，
# 不在 PATH 上，所以显式找一下。
ENVSUBST="$(command -v envsubst || true)"
if [[ -z "$ENVSUBST" ]]; then
    ENVSUBST="$(brew --prefix gettext 2>/dev/null)/bin/envsubst"
fi
if [[ ! -x "$ENVSUBST" ]]; then
    echo "找不到 envsubst，跑 brew install gettext" >&2
    exit 1
fi

# SIP 只绑 Tailscale 地址（理由见 pjsip.conf.tmpl 里的注释）。
# .env 里显式设了就用设的，否则问 Tailscale 要。
if [[ -z "${SIP_BIND_ADDRESS:-}" ]]; then
    TS_BIN="$(command -v tailscale || true)"
    # GUI 版 Tailscale 的 CLI 藏在 App 包里，不在 PATH 上
    [[ -n "$TS_BIN" ]] || TS_BIN=/Applications/Tailscale.app/Contents/MacOS/Tailscale
    if [[ -x "$TS_BIN" ]]; then
        SIP_BIND_ADDRESS="$("$TS_BIN" ip -4 2>/dev/null | head -1)"
    fi
fi
if [[ -z "${SIP_BIND_ADDRESS:-}" ]]; then
    echo "拿不到 Tailscale 地址。要么启动 Tailscale，要么在 .env 里显式设" >&2
    echo "SIP_BIND_ADDRESS=（不建议填 0.0.0.0，那等于把 5060 暴露给整个局域网）" >&2
    exit 1
fi
export SIP_BIND_ADDRESS
echo "SIP 绑定地址：$SIP_BIND_ADDRESS"

for var in SIP_USER_EXT SIP_USER_PASSWORD SIP_AGENT_EXT AUDIOSOCKET_PORT ARI_USER ARI_PASSWORD; do
    if [[ -z "${!var:-}" ]]; then
        echo "$ENV_FILE 中 $var 为空，请先填写。" >&2
        exit 1
    fi
done

# 只替换这几个变量。extensions.conf 里还有 ${AS_UUID}、${CALLERID(num)} 等
# Asterisk 自己的变量，必须留给 Asterisk 在运行时求值，绝不能被 envsubst 吃掉。
SUBST_VARS='${SIP_USER_EXT} ${SIP_USER_PASSWORD} ${SIP_AGENT_EXT} ${AUDIOSOCKET_PORT} ${ARI_USER} ${ARI_PASSWORD} ${SIP_BIND_ADDRESS}'

mkdir -p "$DEST_DIR"
for tmpl in "$TMPL_DIR"/*.conf.tmpl; do
    name="$(basename "$tmpl" .tmpl)"
    dest="$DEST_DIR/$name"
    if [[ -f "$dest" && ! -f "$dest.speech2agent-backup" ]]; then
        cp "$dest" "$dest.speech2agent-backup"
        echo "已备份原配置 -> $dest.speech2agent-backup"
    fi
    # 模板本身是在 Windows 上写的，去掉 CR 再交给 Asterisk 解析。
    tr -d '\r' < "$tmpl" | "$ENVSUBST" "$SUBST_VARS" > "$dest"
    chmod 640 "$dest"
    echo "已部署 $dest"
done

if [[ -x "$ASTERISK_BIN" ]] && "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1; then
    "$ASTERISK_BIN" -rx 'module reload res_pjsip.so' || true
    "$ASTERISK_BIN" -rx 'dialplan reload'
    "$ASTERISK_BIN" -rx 'module reload res_ari.so' || true
    echo "Asterisk 已重载配置。"
else
    echo "Asterisk 未在运行，配置已就位，启动后生效。"
fi
