#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 「Ahoy Services」启动器和包里 LaunchAgent plist 的单测（2026-12-06）。不需要 Python、不需要签名，CI 能跑。
#
#   bash apps/AhoyServices/test.sh
#
# 1. 只编 Sources/plan.c + Tests/test_plan.c 跑一遍：服务名 → 模块、label、路径、环境变量。
# 2. 核对 apps/Speech2Agent/Configs/LaunchAgents/*.plist：格式、label 和 ServiceLayout.swift / plan.c 一致、
#    BundleProgram 指向 Contents/Helpers/ 下的程序、ProgramArguments、没有 StandardOutPath。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
AGENTS="$REPO_ROOT/apps/Speech2Agent/Configs/LaunchAgents"
LAYOUT_SWIFT="$REPO_ROOT/apps/Speech2Agent/Sources/Shared/Protocol/ServiceLayout.swift"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/ahoy-launcher-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

echo "==> plan 单测"
clang -Wall -Wextra -Werror -O0 -g "$HERE/Sources/plan.c" "$HERE/Tests/test_plan.c" -o "$WORK/test_plan"
"$WORK/test_plan"

echo "==> 包里的 LaunchAgent plist"
bad=0
fail() { echo "  FAIL $*" >&2; bad=1; }
get() { /usr/libexec/PlistBuddy -c "Print :$2" "$1" 2>/dev/null || true; }

# 打包模式的 label 前缀，从 ServiceLayout.swift 里读（别在两处各写一份）
prefix="$(sed -n 's/.*let prefix = mode == \.bundled ? "\([^"]*\)".*/\1/p' "$LAYOUT_SWIFT")"
[ "$prefix" = "com.speech2agent.app." ] || fail "ServiceLayout.swift 里读到的打包模式 label 前缀是「$prefix」"

# 服务 → 期望（label 后缀、程序、参数）
expect() {
    case "$1" in
        ws)   echo "wsgateway|Contents/Helpers/Ahoy Services|Ahoy Services ws" ;;
        task) echo "taskserver|Contents/Helpers/Ahoy Services|Ahoy Services task" ;;
        iroh) echo "irohbridge|Contents/Helpers/speech2agent-iroh|speech2agent-iroh serve --bundled" ;;
    esac
}
count=0
for svc in ws task iroh; do
    IFS='|' read -r suffix program args <<<"$(expect "$svc")"
    label="${prefix}${suffix}"
    f="$AGENTS/$label.plist"
    [ -f "$f" ] || { fail "缺 $f"; continue; }
    count=$((count + 1))
    plutil -lint -s "$f" || fail "$f 格式不对"
    xmllint --noout "$f" 2>/dev/null || fail "$f 不是合法 XML（注释里不能有两个连字符）"
    [ "$(get "$f" Label)" = "$label" ] || fail "$f 的 Label 不是 $label"
    [ "$(get "$f" BundleProgram)" = "$program" ] || fail "$f 的 BundleProgram 不是 $program"
    got_args="$(plutil -extract ProgramArguments json -o - "$f" | /usr/bin/python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)))')"
    [ "$got_args" = "$args" ] || fail "$f 的 ProgramArguments 是「$got_args」，应为「$args」"
    [ "$(get "$f" AssociatedBundleIdentifiers:0)" = "io.github.miunoo.ahoy.mac" ] || fail "$f 的 AssociatedBundleIdentifiers 不对"
    [ "$(get "$f" RunAtLoad)" = "true" ] || fail "$f 没有 RunAtLoad"
    [ "$(get "$f" KeepAlive:SuccessfulExit)" = "false" ] || fail "$f 的 KeepAlive 不是 SuccessfulExit=false"
    [ "$(get "$f" ThrottleInterval)" = "5" ] || fail "$f 的 ThrottleInterval 不是 5"
    [ "$(get "$f" ProcessType)" = "Interactive" ] || fail "$f 的 ProcessType 不是 Interactive"
    [ -n "$(get "$f" EnvironmentVariables:PATH)" ] || fail "$f 没有 PATH"
    [ -z "$(get "$f" StandardOutPath)$(get "$f" StandardErrorPath)" ] || fail "$f 不该有 StandardOutPath / StandardErrorPath"
    plutil -p "$f" | grep -q 'PYTHON' && fail "$f 不该设 PYTHON* 环境变量"
    # ws / task 的 label 要和启动器的服务表一致
    if [ "$svc" != iroh ]; then
        grep -q "{\"$svc\", \"[^\"]*\", \"$label\"}" "$HERE/Sources/plan.c" || fail "plan.c 里 $svc 的 label 不是 $label"
    fi
done
others="$(find "$AGENTS" -name '*.plist' | wc -l | tr -d ' ')"
[ "$others" = "$count" ] || fail "$AGENTS 里有 $others 个 plist，只认得 $count 个"
[ "$bad" = 0 ] || exit 1
echo "  plist：$count 个全过"
