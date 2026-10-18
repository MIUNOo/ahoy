#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 把 skill 装进 Claude Code。
#
#   ./scripts/install-skill.sh              装到用户级（任何项目都能用）
#   ./scripts/install-skill.sh --project    只装到本仓库的 .claude/skills
#   ./scripts/install-skill.sh --copy       复制而不是软链
#
# 默认用软链而不是复制：仓库始终是唯一事实来源，改完 SKILL.md 立即生效。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE="$REPO_ROOT/skill/speech2agent"
NAME=speech2agent

PROJECT_ONLY=0
COPY=0
for arg in "$@"; do
    case "$arg" in
        --project) PROJECT_ONLY=1 ;;
        --copy) COPY=1 ;;
        *) echo "未知参数：$arg" >&2; exit 1 ;;
    esac
done

[[ -f "$SOURCE/SKILL.md" ]] || { echo "缺少 $SOURCE/SKILL.md" >&2; exit 1; }

if [[ $PROJECT_ONLY -eq 1 ]]; then
    TARGET_ROOT="$REPO_ROOT/.claude/skills"
else
    TARGET_ROOT="$HOME/.claude/skills"
fi
TARGET="$TARGET_ROOT/$NAME"

mkdir -p "$TARGET_ROOT"

if [[ -L "$TARGET" ]]; then
    echo "移除已有软链：$TARGET"
    rm "$TARGET"
elif [[ -d "$TARGET" ]]; then
    echo "移除已有目录：$TARGET"
    rm -rf "$TARGET"
fi

if [[ $COPY -eq 1 ]]; then
    cp -R "$SOURCE" "$TARGET"
    echo "已复制：$TARGET"
    echo "注意：之后改仓库不会同步过去，要重跑这个脚本。"
else
    ln -s "$SOURCE" "$TARGET"
    echo "已软链：$TARGET -> $SOURCE"
fi

echo
echo "验证："
if [[ -r "$TARGET/SKILL.md" ]]; then
    echo "  SKILL.md 可读"
    head -4 "$TARGET/SKILL.md" | tr '\n' '|' | sed 's/^/  /'
    echo
else
    echo "  读不到 $TARGET/SKILL.md" >&2
    exit 1
fi

echo
echo "重启 Claude Code（或开个新会话）让它被识别到。"
echo "然后在任意项目目录里说：接上电话"
