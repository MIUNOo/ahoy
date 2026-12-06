#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 编「Ahoy Services」启动器（2026-12-06，见 Sources/main.c 文件头）。
#
#   bash apps/AhoyServices/build.sh --python <解释器目录> --out <输出文件> [--version X.Y.Z] [--build N]
#
# <解释器目录> 是解压出来的 python-build-standalone（要有 include/python3.12/ 和 lib/libpython3.12.dylib），
# scripts/build-python-bundle.sh 在删掉头文件之前调这里。产物不签名（链接器给的 ad-hoc 签名会被
# build-python-bundle.sh 换掉）。
#
# - arm64、最低 macOS 14.5（和 App、iroh 桥一致）。
# - 链接 @rpath/libpython3.12.dylib，rpath = @executable_path/../Frameworks：启动器在
#   Contents/Helpers/，libpython 在 Contents/Frameworks/。
# - 嵌 Info.plist（-sectcreate __TEXT __info_plist）：进程名、codesign identifier、防火墙 / TCC 都认它。
# - 版本号、构建号编进去（AHOY_SERVICE_VERSION / AHOY_SERVICE_BUILD 就从这来），只收短的安全字符。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"

PYDIR=""
OUT=""
VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION")"
BUILD="dev"
while [ $# -gt 0 ]; do
    case "$1" in
        --python) PYDIR="${2:?}"; shift 2 ;;
        --out) OUT="${2:?}"; shift 2 ;;
        --version) VERSION="${2:?}"; shift 2 ;;
        --build) BUILD="${2:?}"; shift 2 ;;
        -h|--help) sed -n '3,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "不认识的参数：$1" >&2; exit 2 ;;
    esac
done
[ -n "$PYDIR" ] && [ -n "$OUT" ] || { echo "要 --python 和 --out" >&2; exit 2; }
[ -f "$PYDIR/include/python3.12/Python.h" ] || { echo "没有头文件：$PYDIR/include/python3.12/Python.h" >&2; exit 1; }
[ -f "$PYDIR/lib/libpython3.12.dylib" ] || { echo "没有 $PYDIR/lib/libpython3.12.dylib" >&2; exit 1; }
for v in "$VERSION" "$BUILD"; do
    [[ "$v" =~ ^[A-Za-z0-9._+-]{1,64}$ ]] || { echo "版本号 / 构建号只能是短的字母数字（收到「$v」）" >&2; exit 2; }
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/ahoy-launcher.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
sed -e "s/@VERSION@/$VERSION/" -e "s/@BUILD@/$BUILD/" "$HERE/Info.plist.in" > "$WORK/Info.plist"
plutil -lint -s "$WORK/Info.plist"

mkdir -p "$(dirname "$OUT")"
clang -arch arm64 -mmacosx-version-min=14.5 -O2 -Wall -Wextra -Werror -Wno-unused-parameter \
    -I "$PYDIR/include/python3.12" \
    -DAHOY_VERSION="\"$VERSION\"" -DAHOY_BUILD="\"$BUILD\"" \
    "$HERE/Sources/main.c" "$HERE/Sources/plan.c" \
    -L "$PYDIR/lib" -lpython3.12 \
    -Wl,-rpath,@executable_path/../Frameworks \
    -Wl,-sectcreate,__TEXT,__info_plist,"$WORK/Info.plist" \
    -o "$OUT"
echo "  编好了：${OUT}（${VERSION}，构建 ${BUILD}）"
