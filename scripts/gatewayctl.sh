#!/usr/bin/env bash
# voice-gateway 的启停控制。
#
#   gatewayctl.sh start|stop|restart|status
#
# 装了 LaunchAgent 就一切交给 launchd。两套机制不能并存：手工 kill 掉进程后
# launchd 的 KeepAlive 会立刻把它拉起来，表现为「关不掉」；而手工 start 又会
# 和托管的实例抢 8090 端口。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-$REPO_ROOT/.venv}"
LABEL=com.speech2agent.gateway
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
GUI="gui/$(id -u)"
LOGFILE="$HOME/Library/Logs/speech2agent/$LABEL.log"
PIDFILE="${TMPDIR:-/tmp}/speech2agent-gateway.pid"

managed_by_launchd() {
    [[ -f "$PLIST" ]]
}

launchd_running() {
    launchctl print "$GUI/$LABEL" 2>/dev/null | grep -qE 'state = running'
}

running_pid() {
    [[ -f "$PIDFILE" ]] || return 1
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null)"
    [[ -n "$pid" ]] || return 1
    # 校验这个 pid 确实是网关，而不是被别的进程复用了同一个号。
    # macOS 没有 /proc，用 ps 拿命令行。
    ps -p "$pid" -o command= 2>/dev/null | grep -q voice_gateway || return 1
    echo "$pid"
}

listening_8090() {
    lsof -nP -iTCP:8090 -sTCP:LISTEN >/dev/null 2>&1
}

start() {
    if managed_by_launchd; then
        launchctl kickstart "$GUI/$LABEL" 2>/dev/null \
            || launchctl bootstrap "$GUI" "$PLIST"
        sleep 2
        if launchd_running; then
            echo "网关已启动（launchd）"
        else
            echo "launchd 启动网关失败，日志尾部：" >&2
            tail -20 "$LOGFILE" >&2 2>/dev/null
            return 1
        fi
        return 0
    fi

    if pid="$(running_pid)"; then
        echo "网关已在运行（pid $pid）"
        return 0
    fi

    if [[ ! -x "$VENV/bin/python" ]]; then
        echo "找不到 $VENV/bin/python，先建 venv（见 README）" >&2
        return 1
    fi

    mkdir -p "$(dirname "$LOGFILE")"
    cd "$REPO_ROOT" || return 1

    # nohup + & 让它脱离调用者常驻：网关挂在某个终端上，那个会话一结束
    # 它就跟着死。macOS 没有 setsid，nohup 足够。
    nohup "$VENV/bin/python" -m voice_gateway >>"$LOGFILE" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 3

    if pid="$(running_pid)"; then
        echo "网关已启动（pid $pid），日志 $LOGFILE"
    else
        echo "网关启动失败，日志尾部：" >&2
        tail -20 "$LOGFILE" >&2
        return 1
    fi
}

stop() {
    if managed_by_launchd; then
        # bootout 是「停下并卸载」，KeepAlive 不会再把它拉起来。
        # 想保留托管只是重启，用 restart。
        launchctl bootout "$GUI/$LABEL" 2>/dev/null
        echo "网关已停止（launchd，已卸载；重装跑 install-launchagents.sh）"
        return 0
    fi

    if pid="$(running_pid)"; then
        kill "$pid" 2>/dev/null
        sleep 1
        kill -9 "$pid" 2>/dev/null
        rm -f "$PIDFILE"
        echo "网关已停止"
    else
        # 兜底：pidfile 丢了但进程还在
        if pkill -f 'python -m voice_gateway' 2>/dev/null; then
            echo "网关已停止（按进程名兜底）"
        else
            echo "网关本来就没在跑"
        fi
        rm -f "$PIDFILE"
    fi
}

status() {
    if managed_by_launchd; then
        if launchd_running; then
            echo "运行中（launchd，登录自启）"
            listening_8090 \
                && echo "AudioSocket 监听正常" \
                || echo "警告：服务在但 8090 没监听"
            return 0
        fi
        echo "未运行（LaunchAgent 已装但没起来）"
        return 1
    fi

    if pid="$(running_pid)"; then
        echo "运行中（pid $pid）"
        listening_8090 \
            && echo "AudioSocket 监听正常" \
            || echo "警告：进程在但 8090 没监听"
    else
        echo "未运行"
        return 1
    fi
}

case "${1:-status}" in
    start)  start ;;
    stop)   stop ;;
    restart)
        if managed_by_launchd; then
            launchctl kickstart -k "$GUI/$LABEL" && echo "网关已重启（launchd）"
        else
            stop; start
        fi
        ;;
    status) status ;;
    *) echo "用法: gatewayctl.sh start|stop|restart|status" >&2; exit 1 ;;
esac
