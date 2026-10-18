#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 在 macOS 上从源码编译安装 Asterisk 20，并确认 AudioSocket 三个模块可用。
#
#   ./scripts/install-asterisk.sh
#
# 为什么是源码编译：Homebrew 没有 asterisk formula（homebrew-core 里没有，
# 社区 tap leedm777/homebrew-asterisk 停在 2018 年的 Asterisk 15——那还在
# AudioSocket 引入之前，装了也没用），MacPorts 也没有这个 port。容器方案在
# 迁移文档里已经否掉：host networking 是 beta，UDP RTP 端口段映射慢。
#
# 装到 $HOME 下而不是 /usr/local：全程不需要 sudo，和用户级 LaunchAgent
# 的选择一致（见 install-launchagents.sh 开头的理由）。
set -euo pipefail

PREFIX="${ASTERISK_PREFIX:-$HOME/.local/asterisk}"
BUILD_DIR="${ASTERISK_BUILD_DIR:-$HOME/.local/src}"
SRC="$BUILD_DIR/asterisk-20-current"
TARBALL="asterisk-20-current.tar.gz"

command -v brew >/dev/null || { echo "需要 Homebrew。" >&2; exit 1; }

echo "== [1/6] 编译依赖 =="
# gettext 提供 envsubst，deploy-asterisk-config.sh 要用
brew install pkgconf openssl@3 libxml2 sqlite ncurses gettext

BREW="$(brew --prefix)"
export PKG_CONFIG_PATH="$(brew --prefix openssl@3)/lib/pkgconfig:$(brew --prefix libxml2)/lib/pkgconfig:$(brew --prefix sqlite)/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
export CFLAGS="-I$BREW/include ${CFLAGS:-}"
export LDFLAGS="-L$BREW/lib ${LDFLAGS:-}"

echo "== [2/6] 取源码 =="
mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"
[[ -f "$TARBALL" ]] || curl -fL -o "$TARBALL" \
    "https://downloads.asterisk.org/pub/telephony/asterisk/$TARBALL"
rm -rf "$SRC" && mkdir -p "$SRC"
tar xzf "$TARBALL" -C "$SRC" --strip-components=1
cd "$SRC"
echo "版本：$(cat .version)"

echo "== [3/6] configure =="
# pjproject 和 jansson 都用 bundled 的：系统装的版本在 macOS 上和 Asterisk
# 对不上是常态，bundled 省掉一整类问题。
./configure \
    --prefix="$PREFIX" \
    --sysconfdir="$PREFIX/etc" \
    --localstatedir="$PREFIX/var" \
    --with-pjproject-bundled \
    --with-jansson-bundled \
    --with-ssl="$(brew --prefix openssl@3)" \
    --with-libxml2="$(brew --prefix libxml2)"

echo "== [4/6] 修 main/Makefile 里写死的 pjproject 三元组 =="
# Asterisk 20 的 main/Makefile 在 Darwin 分支上把 PJ_TARGET 写死成
# aarch64-apple-darwin25.2.0，而 bundled pjproject 是按本机 uname -r 命名
# 产物的。macOS 版本对不上就链接失败：
#   ld: library 'libpjsip-ua-aarch64-apple-darwin25.2.0.a' not found
# 改成从 pjproject 自己的 build.mak 读 TARGET_NAME，跟着本机走。
if grep -qE '^PJ_TARGET := aarch64-apple-darwin[0-9]' main/Makefile; then
    sed -i '' \
        's|^PJ_TARGET := aarch64-apple-darwin.*$|PJ_TARGET := $(shell sed -n "s/^export TARGET_NAME := //p" $(PJPROJECT_SRCDIR)/build.mak)|' \
        main/Makefile
    echo "  已改为跟随 build.mak"
else
    echo "  没找到写死的 PJ_TARGET，可能上游已经修了，跳过"
fi

echo "== [4.5/6] 补 res_http_websocket 的 TCP_KEEPIDLE =="
# macOS 没有 TCP_KEEPIDLE（Darwin 叫 TCP_KEEPALIVE），res_http_websocket.c
# 直接用了它，编不过。这个模块不能关：ARI 的事件流就是 WebSocket，网关全靠它。
if ! grep -q 'define TCP_KEEPIDLE TCP_KEEPALIVE' res/res_http_websocket.c; then
    python3 - <<'PATCH'
from pathlib import Path
import os
p = Path(os.environ["PWD"]) / "res/res_http_websocket.c"
s = p.read_text()
anchor = '#include "asterisk.h"\n'
shim = anchor + '''
/* macOS 没有 TCP_KEEPIDLE，等价的选项叫 TCP_KEEPALIVE，语义同为
 * 「空闲多久后发第一个探测包」，单位同为秒。 */
#if defined(__APPLE__) && !defined(TCP_KEEPIDLE)
#define TCP_KEEPIDLE TCP_KEEPALIVE
#endif
'''
p.write_text(s.replace(anchor, shim, 1))
PATCH
    echo "  已打补丁"
else
    echo "  已经打过，跳过"
fi

echo "== [5/6] menuselect：勾上 AudioSocket 三件套 =="
make menuselect.makeopts
menuselect/menuselect \
    --enable app_audiosocket \
    --enable chan_audiosocket \
    --enable res_audiosocket \
    --enable chan_pjsip \
    --enable res_ari \
    --enable res_ari_channels \
    --disable BUILD_NATIVE \
    --disable res_geolocation \
    menuselect.makeopts
# res_geolocation 关掉不是嫌它占地方：它的 Makefile 传了 GNU ld 专有的
# -znoexecstack，Apple 的 ld 不认，编到那儿必然断。这模块是给 SIP 紧急呼叫
# 报位置用的，本项目用不到。

echo "== [6/6] 编译安装（久）=="
make -j"$(sysctl -n hw.ncpu)"
make install
make samples

echo
echo "== 验证 AudioSocket =="
# AudioSocket 是 Asterisk 16.6 才引入的，整条媒体链路都建立在它上面，
# 三个模块缺一不可。
missing=0
for mod in app_audiosocket.so chan_audiosocket.so res_audiosocket.so; do
    found="$(find "$PREFIX/lib/asterisk/modules" -name "$mod" -print -quit 2>/dev/null || true)"
    if [[ -n "$found" ]]; then
        echo "  ✓ $mod"
    else
        echo "  ✗ $mod 缺失" >&2
        missing=1
    fi
done
[[ $missing -eq 0 ]] || { echo "AudioSocket 模块不全，媒体链路走不通。" >&2; exit 1; }

"$PREFIX/sbin/asterisk" -V
echo
echo "已装到 $PREFIX"
echo "把它加进 PATH：export PATH=\"$PREFIX/sbin:\$PATH\""
echo "下一步：./scripts/deploy-asterisk-config.sh"
