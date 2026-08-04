#!/usr/bin/env bash
# 在 WSL Ubuntu-24.04 上安装 Asterisk 20 并确认 AudioSocket 可用。
# 执行：sudo ./scripts/install-asterisk.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "请用 sudo 执行。" >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
# gettext-base 提供 envsubst，部署配置模板时要用
apt-get install -y asterisk gettext-base uuid-runtime

version="$(asterisk -V)"
echo "已安装：$version"

# AudioSocket 在 Asterisk 16.6 才引入，必须确认这三个模块都在。
# 模块目录随发行版而异（Debian 系放在 /usr/lib/<triplet>/asterisk/modules），
# 所以在整个 /usr/lib 下找而不是写死路径。
missing=0
for mod in app_audiosocket.so chan_audiosocket.so res_audiosocket.so; do
    found="$(find /usr/lib -name "$mod" -print -quit 2>/dev/null)"
    if [[ -n "$found" ]]; then
        echo "  ✓ $mod  ($found)"
    else
        echo "  ✗ $mod 缺失" >&2
        missing=1
    fi
done

if [[ $missing -ne 0 ]]; then
    echo "AudioSocket 模块不全，当前 Asterisk 版本不支持，需换更新的版本。" >&2
    exit 1
fi

echo "AudioSocket 就绪。下一步：sudo ./scripts/deploy-asterisk-config.sh"
