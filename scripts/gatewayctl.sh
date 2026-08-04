#!/usr/bin/env bash
# voice-gateway 的启停控制，跑在 WSL 里。
#
#   gatewayctl.sh start|stop|status
#
# 用 setsid + nohup 让它脱离调用者常驻：网关如果挂在某个终端或某次 wsl
# 调用上，那个会话一结束它就跟着死 —— 这正是之前反复遇到的问题。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-/opt/speech2agent/venv}"
PIDFILE=/run/speech2agent-gateway.pid
LOGFILE=/var/log/speech2agent-gateway.log

running_pid() {
    [[ -f "$PIDFILE" ]] || return 1
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null)"
    [[ -n "$pid" ]] || return 1
    # 校验这个 pid 确实是网关，而不是被别的进程复用了同一个号
    grep -q voice_gateway "/proc/$pid/cmdline" 2>/dev/null || return 1
    echo "$pid"
}

start() {
    if pid="$(running_pid)"; then
        echo "网关已在运行（pid $pid）"
        return 0
    fi

    if [[ ! -x "$VENV/bin/python" ]]; then
        echo "找不到 $VENV/bin/python，先跑 scripts/setup-gateway-venv.sh" >&2
        return 1
    fi

    touch "$LOGFILE" 2>/dev/null || LOGFILE=/tmp/speech2agent-gateway.log
    cd "$REPO_ROOT" || return 1

    PYTHONPATH="$REPO_ROOT/voice_gateway/src" \
        setsid nohup "$VENV/bin/python" -m voice_gateway \
        >>"$LOGFILE" 2>&1 &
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
    if pid="$(running_pid)"; then
        echo "运行中（pid $pid）"
        ss -ltnp 2>/dev/null | grep -q ':8090' \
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
    restart) stop; start ;;
    status) status ;;
    *) echo "用法: gatewayctl.sh start|stop|restart|status" >&2; exit 1 ;;
esac
