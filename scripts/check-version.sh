#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 版本号是不是只有一个（2026-12-06，docs/2026-12-06-Mac下载即用设计.md §7.5）。
#
#   bash ./scripts/check-version.sh                       # 查仓库里的
#   bash ./scripts/check-version.sh path/to/ahoy-runtime.json   # 出包时连运行时清单一起查
#
# 唯一的来源是仓库根的 VERSION。这些地方必须和它一样（改号用 scripts/bump-version.sh，别手改）：
#   voice_gateway/pyproject.toml、task_server/pyproject.toml      [project] version
#   voice_gateway/src/voice_gateway/__init__.py、task_server/src/task_server/__init__.py   __version__
#   apps/IrohBridge/Sources/IrohBridgeCore/BridgeVersion.swift   BridgeVersion.version
#   apps/Speech2Agent/Configs/Version.xcconfig                   MARKETING_VERSION（有这个文件时）
#   ahoy-runtime.json 的 "version"（给了才查）
#
# App 那边还没接上 Version.xcconfig 时（project.yml 里写死 MARKETING_VERSION），只提示、不算失败。
# 不一样就列出来、退 1。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ ! -f VERSION ]]; then
    echo "缺仓库根的 VERSION 文件" >&2
    exit 1
fi
want="$(tr -d '[:space:]' < VERSION)"
if [[ ! "$want" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "VERSION 不是 X.Y.Z：'$want'" >&2
    exit 1
fi

bad=0
check() {  # check <说明> <读到的值>
    if [[ "$2" == "$want" ]]; then
        echo "  ok   $1 = $2"
    else
        echo "  FAIL $1 = '${2}'，应为 $want" >&2
        bad=1
    fi
}

pyproject_version() {
    sed -n '/^\[project\]/,/^\[/{s/^version[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p;}' "$1" | head -n 1
}
dunder_version() {
    sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$1" | head -n 1
}

echo "VERSION = $want"
check voice_gateway/pyproject.toml "$(pyproject_version voice_gateway/pyproject.toml)"
check task_server/pyproject.toml "$(pyproject_version task_server/pyproject.toml)"
check voice_gateway/__init__.py "$(dunder_version voice_gateway/src/voice_gateway/__init__.py)"
check task_server/__init__.py "$(dunder_version task_server/src/task_server/__init__.py)"
check BridgeVersion.swift \
    "$(sed -n 's/.*static let version = "\([^"]*\)".*/\1/p' apps/IrohBridge/Sources/IrohBridgeCore/BridgeVersion.swift | head -n 1)"

XCCONFIG=apps/Speech2Agent/Configs/Version.xcconfig
if [[ -f "$XCCONFIG" ]]; then
    check Version.xcconfig \
        "$(sed -n 's/^[[:space:]]*MARKETING_VERSION[[:space:]]*=[[:space:]]*\([^[:space:]]*\).*/\1/p' "$XCCONFIG" | head -n 1)"
else
    yml="$(sed -n 's/^[[:space:]]*MARKETING_VERSION:[[:space:]]*"\{0,1\}\([^"]*\)"\{0,1\}.*/\1/p' apps/Speech2Agent/project.yml | head -n 1)"
    echo "  note App 还没有 ${XCCONFIG}（project.yml 里写死 MARKETING_VERSION = ${yml:-?}），这一项先不查"
fi

if [[ $# -ge 1 ]]; then
    runtime_version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("version",""))' "$1")"
    check "$1" "$runtime_version"
fi

if [[ $bad -ne 0 ]]; then
    echo "版本号不一致。改号用：bash ./scripts/bump-version.sh X.Y.Z" >&2
    exit 1
fi
echo "版本号一致。"
