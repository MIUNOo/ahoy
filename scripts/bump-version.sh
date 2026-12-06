#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 改版本号（2026-12-06，docs/2026-12-06-Mac下载即用设计.md §7.5）。一处来源：仓库根的 VERSION。
#
#   bash ./scripts/bump-version.sh 0.2.0
#   bash ./scripts/bump-version.sh 0.2.0 --dry-run    # 只说要改哪些文件
#
# 改这些（只动版本号那一行，别的一个字节不碰），改完跑 scripts/check-version.sh：
#   VERSION
#   voice_gateway/pyproject.toml、task_server/pyproject.toml      [project] version
#   voice_gateway/src/voice_gateway/__init__.py、task_server/src/task_server/__init__.py   __version__
#   apps/IrohBridge/Sources/IrohBridgeCore/BridgeVersion.swift   BridgeVersion.version
#   apps/Speech2Agent/Configs/Version.xcconfig                   MARKETING_VERSION（有这个文件时）
#
# 构建号不在这里：出包时用提交数（和 release-ios.sh 一样），经 AHOY_SERVICE_BUILD / CFBundleVersion 传。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

new="${1:-}"
dry=0
[[ "${2:-}" == "--dry-run" ]] && dry=1
if [[ ! "$new" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "用法: bump-version.sh X.Y.Z [--dry-run]" >&2
    exit 2
fi

# edit <文件> <python 正则> <替换>：只换第一处，换不到就报错（文件格式变了，别悄悄跳过）。
edit() {
    local file="$1" pattern="$2" replacement="$3"
    if [[ $dry -eq 1 ]]; then
        echo "  会改 $file"
        return
    fi
    python3 - "$file" "$pattern" "$replacement" <<'PY'
import re, sys
path, pattern, replacement = sys.argv[1:4]
text = open(path, encoding="utf-8").read()
new, n = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
if n != 1:
    sys.exit(f"{path}: 没找到版本号那一行")
if new != text:
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
print(f"  改了 {path}")
PY
}

if [[ $dry -eq 1 ]]; then
    echo "  会改 VERSION"
else
    printf '%s\n' "$new" > VERSION
    echo "  改了 VERSION"
fi
# [project] 段里的第一行 version（两个 pyproject 都是 [project] 打头、name 之后紧跟 version）
edit voice_gateway/pyproject.toml '^(version\s*=\s*")[^"]*(")' "\g<1>$new\g<2>"
edit task_server/pyproject.toml '^(version\s*=\s*")[^"]*(")' "\g<1>$new\g<2>"
edit voice_gateway/src/voice_gateway/__init__.py '^(__version__\s*=\s*")[^"]*(")' "\g<1>$new\g<2>"
edit task_server/src/task_server/__init__.py '^(__version__\s*=\s*")[^"]*(")' "\g<1>$new\g<2>"
edit apps/IrohBridge/Sources/IrohBridgeCore/BridgeVersion.swift '(static let version = ")[^"]*(")' "\g<1>$new\g<2>"
if [[ -f apps/Speech2Agent/Configs/Version.xcconfig ]]; then
    edit apps/Speech2Agent/Configs/Version.xcconfig '^(\s*MARKETING_VERSION\s*=\s*)\S+' "\g<1>$new"
fi

if [[ $dry -eq 0 ]]; then
    bash "$REPO_ROOT/scripts/check-version.sh"
fi
