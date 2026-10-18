#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Speech2agent 的总开关。
#
#   ./scripts/phone.sh on        全部起来，并把 agent 指向当前目录
#   ./scripts/phone.sh off       停掉网关和 task-server
#   ./scripts/phone.sh status    什么在跑、当前项目是哪个
#   ./scripts/phone.sh restart
#
# 在你想让 agent 干活的那个项目目录里执行。所有进程都脱离当前 shell 常驻，
# 这个终端（或调用它的 Claude Code 会话）关掉之后依然活着。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$REPO_ROOT/.venv"
BASE="http://127.0.0.1:8091"
ASTERISK_PREFIX="${ASTERISK_PREFIX:-$HOME/.local/asterisk}"
ASTERISK_BIN="${ASTERISK_BIN:-$ASTERISK_PREFIX/sbin/asterisk}"
TASK_LABEL=com.speech2agent.taskserver
TASK_PLIST="$HOME/Library/LaunchAgents/$TASK_LABEL.plist"
ASTERISK_LABEL=com.speech2agent.asterisk
ASTERISK_PLIST="$HOME/Library/LaunchAgents/$ASTERISK_LABEL.plist"
GUI="gui/$(id -u)"
LOG_DIR="$HOME/Library/Logs/speech2agent"
TASK_LOG="$LOG_DIR/$TASK_LABEL.log"

ACTION="${1:-status}"
PROJECT="${2:-}"

health() {
    curl -fsS --max-time 3 "$BASE/health" 2>/dev/null
}

task_server_up() { health >/dev/null; }

start_task_server() {
    if task_server_up; then
        echo "  task-server: 已在运行"
        return 0
    fi

    if [[ -f "$TASK_PLIST" ]]; then
        launchctl kickstart "$GUI/$TASK_LABEL" 2>/dev/null \
            || launchctl bootstrap "$GUI" "$TASK_PLIST"
    else
        if [[ ! -x "$VENV/bin/python" ]]; then
            echo "  task-server: 找不到 $VENV/bin/python，先建 venv（见 README）" >&2
            return 1
        fi
        mkdir -p "$LOG_DIR"
        (cd "$REPO_ROOT" && nohup "$VENV/bin/python" -m task_server >>"$TASK_LOG" 2>&1 &)
    fi

    for _ in $(seq 20); do
        sleep 0.5
        if task_server_up; then
            echo "  task-server: 已启动"
            return 0
        fi
    done
    echo "  task-server: 启动失败，日志尾部：" >&2
    tail -15 "$TASK_LOG" 2>/dev/null >&2
    return 1
}

stop_task_server() {
    if [[ -f "$TASK_PLIST" ]]; then
        launchctl bootout "$GUI/$TASK_LABEL" 2>/dev/null
        echo "  task-server: 已停止（launchd 已卸载）"
        return 0
    fi
    if pkill -f 'python -m task_server' 2>/dev/null; then
        echo "  task-server: 已停止"
    else
        echo "  task-server: 本来就没在跑"
    fi
}

gatewayctl() {
    bash "$REPO_ROOT/scripts/gatewayctl.sh" "$1" 2>&1 | sed 's/^/  gateway: /'
}

assert_asterisk() {
    if [[ ! -x "$ASTERISK_BIN" ]]; then
        echo "  asterisk: 没装（跑 ./scripts/install-asterisk.sh）"
        return 1
    fi
    if "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1; then
        echo "  asterisk: 运行中"
        return 0
    fi
    echo "  asterisk: 没在跑，启动它"
    if [[ -f "$ASTERISK_PLIST" ]]; then
        # 归 launchd 管的时候不能手工拉，两边会抢同一个 pid 文件
        launchctl kickstart "$GUI/$ASTERISK_LABEL" 2>/dev/null \
            || launchctl bootstrap "$GUI" "$ASTERISK_PLIST"
    else
        # 不带 -c/-f 就是后台守护模式
        "$ASTERISK_BIN" >/dev/null 2>&1
    fi
    for _ in $(seq 20); do
        sleep 0.5
        "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1 && break
    done
    "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1 \
        && echo "  asterisk: 已启动" \
        || { echo "  asterisk: 启动失败" >&2; return 1; }
}

set_project() {
    local target
    target="$(cd "$1" && pwd)" || return 1
    local reply
    reply="$(curl -fsS --max-time 5 -X POST "$BASE/project" \
        -H 'Content-Type: application/json; charset=utf-8' \
        -d "{\"path\": \"$target\"}" 2>&1)"
    if [[ $? -eq 0 ]]; then
        echo "  project: $target"
    else
        echo "  project: 被拒绝 —— $target"
        echo "           想让 agent 在那儿干活，把它加进 .env 的 ALLOWED_DIRS"
    fi
}

show_registration() {
    if [[ ! -x "$ASTERISK_BIN" ]]; then return; fi
    if "$ASTERISK_BIN" -rx 'pjsip show contacts' 2>/dev/null | grep -q Avail; then
        echo "  phone: 已注册"
    else
        echo "  phone: 未注册 —— 在手机上打开软电话"
    fi
}

show_status() {
    echo "Speech2agent 状态"
    assert_asterisk
    gatewayctl status
    local h
    if h="$(health)"; then
        echo "  task-server: 运行中"
        local proj active
        proj="$(printf '%s' "$h" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("project") or "(未设置，用 ALLOWED_DIRS 默认)")' 2>/dev/null)"
        active="$(printf '%s' "$h" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("active", "?"))' 2>/dev/null)"
        echo "  project: $proj"
        echo "  在跑的任务: $active"
    else
        echo "  task-server: 未运行"
    fi
    show_registration
}

case "$ACTION" in
    on)
        echo "Speech2agent：把电话接上"
        target="${PROJECT:-$(pwd)}"
        assert_asterisk
        start_task_server || exit 1
        gatewayctl start
        set_project "$target"
        show_registration
        echo
        echo "就绪。拨 1001，说你要干什么。"
        ;;
    off)
        echo "Speech2agent：把电话摘掉"
        gatewayctl stop
        stop_task_server
        echo "Asterisk 留着没停（它是独立的守护进程）。"
        ;;
    restart)
        echo "Speech2agent：重启"
        gatewayctl stop
        stop_task_server
        sleep 2
        target="${PROJECT:-$(pwd)}"
        assert_asterisk
        start_task_server || exit 1
        gatewayctl start
        set_project "$target"
        show_registration
        ;;
    status) show_status ;;
    *)
        echo "用法: phone.sh on|off|restart|status [项目目录]" >&2
        exit 1
        ;;
esac
