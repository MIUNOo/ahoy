#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 包里有没有出包这台机器的路径（2026-12-16）。
#
#   bash ./scripts/check-no-build-paths.sh <包或目录> [再多查的路径前缀…]
#
# 发出去的包不该带着出包人的用户名和目录结构。出过一次：Swift 的 #file 字面量（fatalError / precondition
# 的报错位置）、链接器留在二进制里的调试表（每个 .o 的绝对路径）、解释器在构建时顺手写下的 .pyc，
# 都把 /Users/<用户名>/… 原样带进了包。release-mac.sh / release-ios.sh 在编译那一头已经把路径换掉了
# （-file-prefix-map、strip、compileall -s/-p）；这里是最后一道：拼好的包里只要还有，就不往下签名、导出。
#
# 查的是每个文件的原始字节（二进制也查），不分大小写（APFS 默认不分大小写，同一个目录会以
# …/Projects/… 和 …/projects/… 两种写法出现）。查这几样：
#   /Users/<当前用户名>     用户名从 $HOME 的最后一段取，不写死
#   $HOME 本身              家目录不在 /Users 下的时候靠它
#   仓库根                  按脚本所在位置算，带符号链接和不带的两种写法；仓库不在家目录下的时候靠它
#   命令行上多给的前缀
# 别人机器的路径（第三方 wheel 里的 /Users/runner/… 之类）不算：那不是我们泄露的。
# 压缩过的内容（Assets.car、zip 里面）查不到。
#
# 有就列出文件（前 20 个，带出现次数和一条样例）、退 1；没有退 0。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_REAL="$(cd "$REPO_ROOT" && /bin/pwd -P)"   # /bin/pwd：盘上真正的大小写（bash 内建的照抄 $PWD）

[[ $# -ge 1 ]] || { sed -n '3,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2; }
TARGET="$1"; shift
[[ -e "$TARGET" ]] || { echo "没有 $TARGET" >&2; exit 2; }
[[ -n "${HOME:-}" && "$HOME" != / ]] || { echo "\$HOME 是空的或者是 /，没法知道要查哪个用户名" >&2; exit 2; }

# 要查的前缀：去掉结尾的 /，去重，太短的（会到处误报）不要。
needles=()
add_needle() {
    local n="${1%/}" x
    [[ ${#n} -ge 4 ]] || return 0
    for x in ${needles[@]+"${needles[@]}"}; do [[ "$x" == "$n" ]] && return 0; done
    needles+=("$n")
}
add_needle "/Users/$(basename "$HOME")"
add_needle "$HOME"
add_needle "$REPO_ROOT"
add_needle "$REPO_REAL"
for extra in "$@"; do add_needle "$extra"; done

grep_args=()
for n in "${needles[@]}"; do grep_args+=(-e "$n"); done

# LC_ALL=C：按字节比，二进制里的非法 UTF-8 不会让 grep 停下来。-r 不跟符号链接（包里的替身指向的
# 东西本身也在包里，查一遍就够）。grep 没找到退 1，不算出错。
hits="$(LC_ALL=C grep -rlaiF "${grep_args[@]}" -- "$TARGET" 2>/dev/null || true)"
if [[ -z "$hits" ]]; then
    echo "  包里没有出包机器的路径（查了 ${#needles[@]} 个前缀，$(find "$TARGET" -type f | wc -l | tr -d ' ') 个文件）"
    exit 0
fi

total="$(wc -l <<<"$hits" | tr -d ' ')"
echo "包里有出包这台机器的路径：${total} 个文件（${TARGET}）。前 20 个，出现次数和一条样例：" >&2
shown=0
while IFS= read -r f; do
    [[ $shown -lt 20 ]] || break
    shown=$((shown + 1))
    # 样例：从命中的前缀起，往后最多 100 个可打印字符
    matches="$(LC_ALL=C grep -aoiF "${grep_args[@]}" -- "$f" | wc -l | tr -d ' ')"
    sample="$(LC_ALL=C grep -aoiE "($(printf '%s\n' "${needles[@]}" | sed 's/[][\.*^$()+?{}|/]/\\&/g' | paste -sd'|' -))[ -~]{0,100}" -- "$f" | head -n 1 || true)"
    printf '  %6s 处  %s\n            %s\n' "$matches" "${f#"$TARGET"/}" "$sample" >&2
done <<<"$hits"
[[ $total -le 20 ]] || echo "  ……还有 $((total - 20)) 个文件" >&2
# 按扩展名汇总，一眼看出是哪一类东西漏的
echo "按类型：" >&2
while IFS= read -r f; do
    base="${f##*/}"
    if [[ "$base" == *.* ]]; then echo ".${base##*.}"; else echo "（无扩展名）$base"; fi
done <<<"$hits" | sort | uniq -c | sort -rn | head -n 10 | sed 's/^/  /' >&2
cat >&2 <<'EOF'
这个包不能发。路径是从这几处进去的，对着看：
  Swift / C 的源文件路径（#file、__FILE__）  编译时没带 -file-prefix-map / -ffile-prefix-map
  ….o、….a 的路径                            二进制没 strip，链接器的调试表还在
  .pyc                                       不是 compileall -s/-p 编出来的（解释器在构建时自己写的）
EOF
exit 1
