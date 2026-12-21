#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 两个网关进程的启停控制。
#
#   gatewayctl.sh [--dry-run] [start|stop|restart|status] [sip|ws|task|iroh|all]
#
#   sip（默认）  com.speech2agent.gateway     python -m voice_gateway            :8090
#   ws           com.speech2agent.wsgateway   python -m voice_gateway.ws_server  :8092
#   task         com.speech2agent.taskserver  python -m task_server              :8091
#   iroh         com.speech2agent.irohbridge  speech2agent-iroh serve            （不占 TCP 端口）
#   all          sip + ws（**不含 task**：all 一直是「两个网关」，别让老调用顺手
#                把正在跑的任务也停了）
#
# iroh 是 2026-10-30 加的远程服务（`apps/IrohBridge`，手机不在同一个 Wi-Fi 时经 iroh
# 连进来）。它不是 python 模块、也不听 TCP 端口：服务表里 SVC_BIN 非空、SVC_PORT 为空，
# start（没装 LaunchAgent 时）和 status 按这两样分叉。Mac 控制台「…」菜单里的
# 「启动 / 停止远程服务」走 `start|stop iroh`，改中继地址后走 `restart iroh`。
# 它也不在 all 里：all 一直是「两个网关」。
#
# task 是 2026-09-28 晚加的：常驻的 task-server 不会随拉代码换新，真机上就出过
# 「网关已经会调取消接口、task-server 还是三天前的进程」——Mac 控制台「…」菜单
# 里的「重启任务服务」走 `restart task`。重启会打断正在跑的任务（进程一死，
# 执行中的 agent 跟着没了；重启后 recover_orphans 把它们记成中断）。
#
# 不写服务名就是 sip。这是为了向后兼容：phone.sh 和 README 里到处是
# `gatewayctl.sh status` 这种不带参数的调用，它们说的都是老的那个 SIP 网关，
# 不能因为多了一个服务就改了意思。
#
# 装了对应的 LaunchAgent 就一切交给 launchd —— 这条对两个服务同样成立。
# 两套机制不能并存：手工 kill 掉进程后 launchd 的 KeepAlive 会立刻把它拉起来，
# 表现为「关不掉」；而手工 start 又会和托管的实例抢同一个端口。
#
# **stop 是「一直关到你再打开」**（2026-09-24，面板重设计方案决策 2）：托管的
# 服务 stop 时先 `launchctl disable` 再 `bootout`，disable 记在 launchd 自己的
# 数据库里，**重启、重新登录都不会再把它拉起来**；start 时先 `enable` 再起。
# 以前只 bootout，plist 还在，下次登录网关悄悄复活——开关没做到说到做到。
# `install-launchagents.sh` 重装时也会先 enable（装就是想让它跑）。
#
# **--dry-run**（或环境变量 GATEWAYCTL_DRY_RUN=1）：会改状态的 launchctl 命令
# （enable / disable / bootout / bootstrap / kickstart）和 kill 只打印、不执行，
# 只读的查询（print / print-disabled / ps / lsof）照常跑。用来在一台正在用的
# 机器上核对「stop / start 到底会执行什么」，而不真把网关关掉：
#   scripts/gatewayctl.sh --dry-run stop ws
set -uo pipefail

DRY_RUN="${GATEWAYCTL_DRY_RUN:-0}"
if [[ "${1:-}" == "--dry-run" ]]; then
    DRY_RUN=1
    shift
fi

# 会改状态的命令一律经过它。dry-run 时只打印，并当作成功。
act() {
    if [[ "$DRY_RUN" == 1 ]]; then
        echo "[dry-run] $*"
        return 0
    fi
    "$@"
}

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-$REPO_ROOT/.venv}"
GUI="gui/$(id -u)"

# 服务表。macOS 自带的是 bash 3.2，没有关联数组，所以用 case 填一组全局变量。
# 参数化而不是复制粘贴出第二份：start/stop/status 那三段逻辑对两个服务是
# 一模一样的，不同的只有 label、模块名、端口、pid 文件这几个值。抄一份出来，
# 日后改一处就必然漏一处。
select_service() {
    SVC_BIN=""   # 非空 = 不是 python 模块，是这个二进制（远程服务）
    case "$1" in
        sip|gateway)
            SVC_LABEL=com.speech2agent.gateway
            SVC_MODULE=voice_gateway
            SVC_PORT=8090
            SVC_PIDFILE="${TMPDIR:-/tmp}/speech2agent-gateway.pid"
            SVC_DESC="SIP 网关"
            SVC_PORT_DESC="AudioSocket"
            ;;
        ws)
            SVC_LABEL=com.speech2agent.wsgateway
            SVC_MODULE=voice_gateway.ws_server
            SVC_PORT=8092
            SVC_PIDFILE="${TMPDIR:-/tmp}/speech2agent-wsgateway.pid"
            SVC_DESC="WS 网关"
            SVC_PORT_DESC="App WebSocket"
            ;;
        task|taskserver)
            SVC_LABEL=com.speech2agent.taskserver
            SVC_MODULE=task_server
            SVC_PORT=8091
            SVC_PIDFILE="${TMPDIR:-/tmp}/speech2agent-taskserver.pid"
            SVC_DESC="任务服务"
            SVC_PORT_DESC="task-server HTTP"
            ;;
        iroh|irohbridge)
            SVC_LABEL=com.speech2agent.irohbridge
            SVC_MODULE=""
            SVC_BIN="$REPO_ROOT/apps/IrohBridge/.build/release/speech2agent-iroh"
            SVC_PORT=""
            SVC_PIDFILE="${TMPDIR:-/tmp}/speech2agent-irohbridge.pid"
            SVC_DESC="远程服务"
            SVC_PORT_DESC=""
            ;;
        *)
            echo "未知服务：${1}（可选 sip / ws / task / iroh / all）" >&2
            return 1
            ;;
    esac
    SVC_PLIST="$HOME/Library/LaunchAgents/$SVC_LABEL.plist"
    SVC_LOGFILE="$HOME/Library/Logs/speech2agent/$SVC_LABEL.log"
    # 注意变量都写成 ${VAR}：bash 3.2 不认多字节字符，`$VAR）` 会把全角括号
    # 的头一个字节吃进变量名里，变成「unbound variable」。
    # 认进程用的正则（ERE，喂给 grep -E / pgrep -f / pkill -f）。
    # `-m voice_gateway` 是 `-m voice_gateway.ws_server` 的前缀，光匹配模块名
    # 会把另一个服务也算进来 —— 那样 `stop sip` 会顺手打死 ws。所以模块名
    # 后面必须咬死「空白或行尾」，点号也要转义。
    # 开头用 [[:space:]] 而不是 `-m`：pkill 会把以 - 开头的模式当成选项。
    SVC_PSRE="[[:space:]]-m[[:space:]]+${SVC_MODULE//./\\.}([[:space:]]|\$)"
    # 远程服务认二进制名 + serve。**不能只认 `iroh-bridge`**：spikes/iroh 的试验桥也叫那个名字，
    # 可能正跑着，别顺手打死它（所以正式的这个起名 speech2agent-iroh）。
    if [[ -n "$SVC_BIN" ]]; then
        SVC_PSRE="speech2agent-iroh[[:space:]]+serve([[:space:]]|\$)"
    fi
}

managed_by_launchd() {
    [[ -f "$SVC_PLIST" ]]
}

# 先把输出整个接住再 grep，别 `launchctl … | grep -q`：脚本开着 pipefail，grep -q 一配上
# 就退出，launchctl 若还在往管道里写会吃 SIGPIPE（退 141），整条管道就算失败——
# 明明配上了却答「没有」，偶发的（CI 上见过 status 把「已关闭」说成「未运行」）。
launchd_running() {
    local out
    out="$(launchctl print "$GUI/$SVC_LABEL" 2>/dev/null)"
    grep -qE 'state = running' <<<"$out"
}

# launchd 手上这个服务的进程还在不在（2026-10-05）。比 launchd_running 宽：
# bootout 之后进程收尾那一两秒里状态是 `SIGTERMed`，不是 running，但进程和
# 端口都还在。stop 要等它变成「不在了」（服务卸掉、或者 not running）才算关上。
# 只认顶层那一行 `<TAB>state = …`，嵌套段落里的 `state = active` 不算。
launchd_alive() {
    local state
    state="$(launchctl print "$GUI/$SVC_LABEL" 2>/dev/null \
        | awk -F' = ' '/^\tstate = /{print $2; exit}')"
    [[ -n "$state" && "$state" != "not running" ]]
}

# stop 最多等多久让进程退干净。网关收尾（关 WS、关 ASR 流）实测一秒以内。
STOP_WAIT_TRIES="${GATEWAYCTL_STOP_WAIT_TRIES:-50}"   # × 0.2 秒 = 10 秒

# 被 `launchctl disable` 过（也就是被 stop 关掉、等人再打开）。
# print-disabled 的行长这样：`"com.speech2agent.wsgateway" => disabled`
# （老系统上是 `=> true`），两种都认。
launchd_disabled() {
    local out
    out="$(launchctl print-disabled "$GUI" 2>/dev/null)"   # 先接住，理由见 launchd_running
    grep -qE "\"${SVC_LABEL//./\\.}\"[[:space:]]*=>[[:space:]]*(disabled|true)" <<<"$out"
}

running_pid() {
    [[ -f "$SVC_PIDFILE" ]] || return 1
    local pid
    pid="$(cat "$SVC_PIDFILE" 2>/dev/null)"
    [[ -n "$pid" ]] || return 1
    # 校验这个 pid 确实是本服务，而不是被别的进程复用了同一个号。
    # macOS 没有 /proc，用 ps 拿命令行。
    local cmd
    cmd="$(ps -p "$pid" -o command= 2>/dev/null)"   # 先接住，理由见 launchd_running
    grep -qE "$SVC_PSRE" <<<"$cmd" || return 1
    echo "$pid"
}

listening() {
    # 不听 TCP 的服务（远程服务）：进程在就算。
    [[ -z "$SVC_PORT" ]] && return 0
    lsof -nP -iTCP:"$SVC_PORT" -sTCP:LISTEN >/dev/null 2>&1
}

start() {
    if managed_by_launchd; then
        # 先 enable：被 stop 关掉的服务是 disabled 的，不 enable 的话 bootstrap
        # 会报「Service is disabled」起不来。没被 disable 过时 enable 是空操作。
        act launchctl enable "$GUI/$SVC_LABEL"
        act launchctl kickstart "$GUI/$SVC_LABEL" 2>/dev/null \
            || act launchctl bootstrap "$GUI" "$SVC_PLIST"
        if [[ "$DRY_RUN" == 1 ]]; then
            echo "[dry-run] $SVC_DESC 将被打开（launchd，之后登录也会自启）"
            return 0
        fi
        sleep 2
        if launchd_running; then
            echo "$SVC_DESC 已启动（launchd）"
        else
            echo "launchd 启动 $SVC_DESC 失败，日志尾部：" >&2
            tail -20 "$SVC_LOGFILE" >&2 2>/dev/null
            return 1
        fi
        return 0
    fi

    if pid="$(running_pid)"; then
        echo "$SVC_DESC 已在运行（pid ${pid}）"
        return 0
    fi

    if [[ "$DRY_RUN" == 1 ]]; then
        echo "[dry-run] 没装 LaunchAgent：会用 nohup 直接起 ${SVC_MODULE:-$SVC_BIN}"
        return 0
    fi

    if [[ -n "$SVC_BIN" ]]; then
        if [[ ! -x "$SVC_BIN" ]]; then
            echo "找不到 ${SVC_BIN}，先编译：cd apps/IrohBridge && swift build -c release" >&2
            return 1
        fi
        mkdir -p "$(dirname "$SVC_LOGFILE")"
        cd "$REPO_ROOT" || return 1
        nohup "$SVC_BIN" serve >>"$SVC_LOGFILE" 2>&1 &
        echo $! > "$SVC_PIDFILE"
        sleep 2
        if pid="$(running_pid)"; then
            echo "$SVC_DESC 已启动（pid ${pid}），日志 $SVC_LOGFILE"
            return 0
        fi
        echo "$SVC_DESC 没起来（没设 WS_AUTH_TOKEN 时它会自己退出），日志尾部：" >&2
        tail -20 "$SVC_LOGFILE" >&2
        return 1
    fi

    if [[ ! -x "$VENV/bin/python" ]]; then
        echo "找不到 $VENV/bin/python，先建 venv（见 README）" >&2
        return 1
    fi

    mkdir -p "$(dirname "$SVC_LOGFILE")"
    cd "$REPO_ROOT" || return 1

    # nohup + & 让它脱离调用者常驻：网关挂在某个终端上，那个会话一结束
    # 它就跟着死。macOS 没有 setsid，nohup 足够。
    nohup "$VENV/bin/python" -m "$SVC_MODULE" >>"$SVC_LOGFILE" 2>&1 &
    echo $! > "$SVC_PIDFILE"
    sleep 3

    if pid="$(running_pid)"; then
        echo "$SVC_DESC 已启动（pid ${pid}），日志 $SVC_LOGFILE"
    else
        echo "$SVC_DESC 启动失败，日志尾部：" >&2
        tail -20 "$SVC_LOGFILE" >&2
        return 1
    fi
}

stop() {
    if managed_by_launchd; then
        # disable：记进 launchd 的数据库，重启 / 重新登录都不再自启，直到 start。
        # bootout：停下并卸载，KeepAlive 不会再把它拉起来。
        # 顺序是先 disable 后 bootout——反过来的话两步之间若恰好碰上登录，
        # 服务会被 RunAtLoad 拉起来一次。想保留托管只是重启，用 restart。
        #
        # **退 0 = 进程真没了**（2026-10-05，Mac 控制台开关回弹）：bootout 只是把
        # SIGTERM 发出去就返回（实测 10 毫秒），网关收尾还要零点几秒到一秒，那段
        # 时间里进程、端口都在。以前脚本这时就退 0，「关上了」其实是「正在关」。
        # 现在等到 launchd 手上没有这个进程了才退；10 秒还在就退 1、说清楚。
        # bootout 自己报错（服务本来就没加载时会报）不算失败——判据是进程还在不在。
        act launchctl disable "$GUI/$SVC_LABEL"
        local bootout_err=""
        if [[ "$DRY_RUN" == 1 ]]; then
            act launchctl bootout "$GUI/$SVC_LABEL"
        else
            bootout_err="$(launchctl bootout "$GUI/$SVC_LABEL" 2>&1 >/dev/null)"
            local tries=0
            while launchd_alive && (( tries < STOP_WAIT_TRIES )); do
                sleep 0.2
                tries=$((tries + 1))
            done
            if launchd_alive; then
                echo "$SVC_DESC 没关掉：bootout 之后 $((STOP_WAIT_TRIES / 5)) 秒进程还在${bootout_err:+（launchctl：${bootout_err}）}" >&2
                return 1
            fi
        fi
        echo "$SVC_DESC 已关闭（launchd；重启后也保持关闭，打开用 start）"
        return 0
    fi

    if [[ "$DRY_RUN" == 1 ]]; then
        echo "[dry-run] 没装 LaunchAgent：会按 pid 文件 / 进程名结束 $SVC_DESC"
        return 0
    fi

    if pid="$(running_pid)"; then
        kill "$pid" 2>/dev/null
        sleep 1
        kill -9 "$pid" 2>/dev/null
        rm -f "$SVC_PIDFILE"
        echo "$SVC_DESC 已停止"
    else
        # 兜底：pidfile 丢了但进程还在
        if pkill -f "$SVC_PSRE" 2>/dev/null; then
            echo "$SVC_DESC 已停止（按进程名兜底）"
        else
            echo "$SVC_DESC 本来就没在跑"
        fi
        rm -f "$SVC_PIDFILE"
    fi
}

status() {
    if managed_by_launchd; then
        if launchd_running; then
            echo "运行中（launchd，登录自启）"
            if [[ -n "$SVC_PORT" ]]; then
                listening \
                    && echo "$SVC_PORT_DESC 监听正常（:${SVC_PORT}）" \
                    || echo "警告：服务在但 $SVC_PORT 没监听"
            fi
            return 0
        fi
        if launchd_disabled; then
            echo "已关闭（被 stop 关掉的，重启后也不会自启；打开用 start）"
        else
            echo "未运行（LaunchAgent 已装但没起来），日志 $SVC_LOGFILE"
        fi
        return 1
    fi

    if pid="$(running_pid)"; then
        echo "运行中（pid ${pid}）"
        if [[ -n "$SVC_PORT" ]]; then
            listening \
                && echo "$SVC_PORT_DESC 监听正常（:${SVC_PORT}）" \
                || echo "警告：进程在但 $SVC_PORT 没监听"
        fi
    else
        echo "未运行"
        return 1
    fi
}

restart() {
    if managed_by_launchd; then
        # 关着的服务不给「重启」偷偷打开：那是 start 的事。
        if launchd_disabled; then
            echo "$SVC_DESC 是关着的，要打开用 start" >&2
            return 1
        fi
        act launchctl kickstart -k "$GUI/$SVC_LABEL" && echo "$SVC_DESC 已重启（launchd）"
    else
        stop
        start
    fi
}

usage() {
    cat >&2 <<'USAGE'
用法: gatewayctl.sh [--dry-run] [start|stop|restart|status] [sip|ws|task|iroh|all]
  stop 会一直关到下次 start（重启也不自启）；--dry-run 只打印要执行的 launchctl
  sip   SIP 网关（默认）  com.speech2agent.gateway     :8090
  ws    WS 网关           com.speech2agent.wsgateway   :8092  原生 App 走这条
  task  任务服务          com.speech2agent.taskserver  :8091  重启会打断正在跑的任务
  iroh  远程服务          com.speech2agent.irohbridge         手机不在同一 Wi-Fi 时经它连进来
  all   sip + ws（不含 task）
USAGE
}

ACTION="${1:-status}"
TARGET="${2:-sip}"

case "$ACTION" in
    start|stop|restart|status) ;;
    *) usage; exit 1 ;;
esac

case "$TARGET" in
    all)          SERVICES="sip ws" ;;
    sip|gateway)  SERVICES="sip" ;;
    ws)           SERVICES="ws" ;;
    task|taskserver) SERVICES="task" ;;
    iroh|irohbridge) SERVICES="iroh" ;;
    *)            usage; exit 1 ;;
esac

rc=0
for svc in $SERVICES; do
    select_service "$svc" || { rc=1; continue; }
    # 单个服务时不加标题，免得改了老命令的输出形状
    [[ "$TARGET" == all ]] && echo "== $SVC_DESC =="
    "$ACTION" || rc=1
done
exit $rc
