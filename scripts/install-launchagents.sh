#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 把 ws-gateway、task-server（以及点名时的 Asterisk、SIP 网关、远程服务）交给 launchd 托管：
# 登录即起、崩了自动重来。
#
#   ./scripts/install-launchagents.sh              装 ws + taskserver（App 要的两个）并立即启动
#   ./scripts/install-launchagents.sh ws           只装其中几个
#   ./scripts/install-launchagents.sh --uninstall  卸掉全部五个（同样可以只点名几个）
#   ./scripts/install-launchagents.sh iroh         装远程服务（2026-10-30，手机不在同一 Wi-Fi 也能连）
#   ./scripts/install-launchagents.sh --dry-run …  只打印会装 / 卸哪几个，什么都不动
#
# **不带参数只装 ws + taskserver**（2026-11-30 由「四个全装」改）：SIP 电话入口已停用，
# 而 SIP 网关（gateway）没有火山凭据就起不来——launchd 会每 5 秒把它拉起来一次，日志刷个不停。
# 要 SIP 那条链路就点名：`install-launchagents.sh asterisk gateway`。
#
# 为什么能只装几个：全量重装会把正在服务用户的另外几个也 bootout 一次再拉起来，
# 只为加一个新服务而中断电话链路，不值当。
#
# 服务名：asterisk / gateway（SIP 那条，:8090）/ ws（原生 App 那条，:8092）/
# taskserver / iroh（远程服务，`apps/IrohBridge`，不占 TCP 端口）。
#
# iroh **不在默认里**：它要先用 Xcode 的工具链编一次（`swift build -c release`，
# 首次会下载约 40 MB 的 iroh 预编译库），没装 Xcode 的机器上全装会卡在这一步。要用就点名装。
#
# 四个都是用户级 LaunchAgent，不是 root 的 LaunchDaemon。理由：task-server 要跑
# claude CLI，而 claude 的登录态在 ~/.claude；做成 root daemon 就得处理跨用户凭据
# 和 TCC 授权，不值当。四个服务绑的端口（5060/8088/8090/8091/8092）全都 >1024，
# 本来也不需要 root。
#
# Asterisk 用 -f（不 fork）跑：launchd 要能盯住进程本身，让它自己 daemonize
# 会让 launchd 立刻认为服务退出了。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$REPO_ROOT/.venv"
PYTHON="$VENV/bin/python"
AGENT_DIR="$HOME/Library/LaunchAgents"
LOG_DIR="$HOME/Library/Logs/speech2agent"
GUI="gui/$(id -u)"

ASTERISK_PREFIX="${ASTERISK_PREFIX:-$HOME/.local/asterisk}"
ASTERISK_BIN="${ASTERISK_BIN:-$ASTERISK_PREFIX/sbin/asterisk}"

ASTERISK_LABEL=com.speech2agent.asterisk
GATEWAY_LABEL=com.speech2agent.gateway
WS_LABEL=com.speech2agent.wsgateway
TASK_LABEL=com.speech2agent.taskserver
IROH_LABEL=com.speech2agent.irohbridge
IROH_DIR="$REPO_ROOT/apps/IrohBridge"
IROH_BIN="$IROH_DIR/.build/release/speech2agent-iroh"

label_of() {
    case "$1" in
        asterisk)   echo "$ASTERISK_LABEL" ;;
        gateway)    echo "$GATEWAY_LABEL" ;;
        ws)         echo "$WS_LABEL" ;;
        taskserver) echo "$TASK_LABEL" ;;
        iroh)       echo "$IROH_LABEL" ;;
    esac
}

# 不点名时：装 = App 要的两个（ws + taskserver）；卸 = 可能装过的全部五个
# （以前默认装过的 asterisk / gateway、点名装的 iroh 都卸得掉）。
DEFAULT_INSTALL="ws taskserver"
ALL_SERVICES="asterisk gateway ws taskserver iroh"
DO_UNINSTALL=0
DRY_RUN=0
picked=""
for a in "$@"; do
    case "$a" in
        --uninstall) DO_UNINSTALL=1 ;;
        --dry-run) DRY_RUN=1 ;;
        asterisk|gateway|ws|taskserver|iroh) picked="$picked $a" ;;
        *)
            echo "不认识的参数：$a" >&2
            echo "用法: install-launchagents.sh [--dry-run] [--uninstall] [asterisk|gateway|ws|taskserver|iroh ...]" >&2
            exit 1
            ;;
    esac
done
if [[ -n "$picked" ]]; then
    WANTED="${picked# }"   # 去掉累加时带出来的前导空格
elif [[ $DO_UNINSTALL -eq 1 ]]; then
    WANTED="$ALL_SERVICES"
else
    WANTED="$DEFAULT_INSTALL"
fi

# --dry-run：只说会动哪几个，什么都不碰（不 bootout、不写 plist、不停手工起的进程）。
if [[ $DRY_RUN -eq 1 ]]; then
    if [[ $DO_UNINSTALL -eq 1 ]]; then
        echo "[dry-run] 会卸掉：${WANTED}"
    else
        echo "[dry-run] 会装：${WANTED}"
    fi
    exit 0
fi

wants() { [[ " $WANTED " == *" $1 "* ]]; }

uninstall() {
    for svc in $WANTED; do
        local label
        label="$(label_of "$svc")"
        launchctl bootout "$GUI/$label" 2>/dev/null || true
        # 清掉 gatewayctl stop 留下的 disable 记录，别让它在 launchd 数据库里挂着。
        launchctl enable "$GUI/$label" 2>/dev/null || true
        rm -f "$AGENT_DIR/$label.plist"
        echo "  已移除 $label"
    done
    # ${VAR} 不能省：bash 3.2 不认多字节字符，`$LOG_DIR，` 会把全角逗号的头一个
    # 字节吃进变量名，报「unbound variable」——set -e 之下就是卸载卸到一半退出。
    echo "日志留在 ${LOG_DIR}，要清自己删。"
}

if [[ $DO_UNINSTALL -eq 1 ]]; then
    uninstall
    exit 0
fi

if [[ ! -x "$PYTHON" ]]; then
    echo "找不到 ${PYTHON}。先建 venv：" >&2
    echo "  python3 -m venv .venv && .venv/bin/pip install -e voice_gateway -e task_server" >&2
    exit 1
fi
if wants asterisk && [[ ! -x "$ASTERISK_BIN" ]]; then
    echo "找不到 ${ASTERISK_BIN}。先跑 ./scripts/install-asterisk.sh" >&2
    exit 1
fi

if wants iroh && [[ ! -x "$IROH_BIN" ]]; then
    # 编远程服务。xcode-select 常指着 Command Line Tools，那套工具链编不了 iroh 的 xcframework，
    # 有 Xcode 就显式用它。
    echo "编译远程服务（首次会下载 iroh 预编译库）…"
    if [[ -z "${DEVELOPER_DIR:-}" && -d /Applications/Xcode.app/Contents/Developer ]]; then
        export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
    fi
    if ! (cd "$IROH_DIR" && swift build -c release); then
        echo "远程服务编译失败。要装 Xcode（不是只装 Command Line Tools）。" >&2
        exit 1
    fi
fi

mkdir -p "$AGENT_DIR" "$LOG_DIR"

# launchd 给的 PATH 极简（只有 /usr/bin:/bin:/usr/sbin:/sbin），claude、
# tailscale 这些都不在里面。显式补上 Homebrew。claude / codex 本身不靠这条
# PATH：task-server 会自己去常见位置找（local_cli.py，2026-11-15），.env 里不用写
# CLAUDE_BIN / CODEX_BIN。这条 PATH 兜的是 agent 自己 fork 出去的子进程。
BREW_BIN="$(brew --prefix 2>/dev/null || echo /opt/homebrew)/bin"

# write_plist <label> <程序参数...>
write_plist() {
    local label="$1"; shift
    local args=""
    for a in "$@"; do
        args+="        <string>$a</string>
"
    done
    cat > "$AGENT_DIR/$label.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
    <key>ProgramArguments</key>
    <array>
$args    </array>
    <key>WorkingDirectory</key><string>$REPO_ROOT</string>
    <key>RunAtLoad</key><true/>
    <!-- 只在非正常退出时重来。手动 bootout 停掉的不算失败，不会被拉起来。 -->
    <key>KeepAlive</key>
    <dict><key>SuccessfulExit</key><false/></dict>
    <!-- 配置写错时会反复重启，5 秒节流免得把日志刷爆。
         启动顺序也靠它兜：Asterisk 要等 tailscaled 起来才绑得上 Tailscale 地址，
         gateway 一起来就要连 ARI，launchd 没有 systemd 的 After=，
         失败重试到依赖就绪即可。 -->
    <key>ThrottleInterval</key><integer>5</integer>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>$BREW_BIN:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>StandardOutPath</key><string>$LOG_DIR/$label.log</string>
    <key>StandardErrorPath</key><string>$LOG_DIR/$label.log</string>
    <key>ProcessType</key><string>Interactive</string>
</dict>
</plist>
PLIST
}

install_one() {
    local label="$1"; shift
    write_plist "$label" "$@"
    # 已经装过就先收掉，否则 bootstrap 会报 "service already loaded"
    launchctl bootout "$GUI/$label" 2>/dev/null || true
    # 被 `gatewayctl.sh stop` 关过的服务是 disabled 的，不 enable 的话 bootstrap
    # 报「Service is disabled」。重装就是想让它跑，所以先 enable。
    launchctl enable "$GUI/$label"
    launchctl bootstrap "$GUI" "$AGENT_DIR/$label.plist"
    echo "  已装 $label"
}

echo "== Ahoy launchd 托管 =="

# 手工起的实例占着端口的话，托管起来立刻就是启动失败。
# 只停要装的那几个：没点名的服务不该被这一趟碰到。
#
# 匹配必须咬死模块名的结尾。`-m voice_gateway` 是 `-m voice_gateway.ws_server`
# 的前缀，松一点的模式会把 ws 网关一起打死 —— 这个坑在只有一个 python 服务时
# 不显形，多了 ws 之后才会咬人。开头用 [[:space:]] 而不是 `-m`，
# 否则 pkill 会把模式当成自己的选项。
kill_manual() {   # kill_manual <服务名> <模块名>
    wants "$1" || return 0
    local re="[[:space:]]-m[[:space:]]+${2//./\\.}([[:space:]]|\$)"
    if pgrep -f "$re" >/dev/null 2>&1; then
        echo "  停掉手工启动的实例：python -m $2"
        pkill -f "$re" || true
    fi
}
kill_manual gateway voice_gateway
kill_manual ws voice_gateway.ws_server
kill_manual taskserver task_server
if wants iroh && pgrep -f "speech2agent-iroh[[:space:]]+serve" >/dev/null 2>&1; then
    # 只认正式的二进制名：spikes/iroh 的试验桥叫 iroh-bridge，别碰它。
    echo "  停掉手工启动的远程服务"
    pkill -f "speech2agent-iroh[[:space:]]+serve" || true
fi

if wants asterisk && "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1; then
    echo "  停掉手工启动的 Asterisk"
    "$ASTERISK_BIN" -rx 'core stop now' >/dev/null 2>&1 || true
    for _ in $(seq 20); do
        sleep 0.5
        "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1 || break
    done
fi
sleep 1

wants asterisk   && install_one "$ASTERISK_LABEL" "$ASTERISK_BIN" -f
wants gateway    && install_one "$GATEWAY_LABEL" "$PYTHON" -m voice_gateway
wants ws         && install_one "$WS_LABEL" "$PYTHON" -m voice_gateway.ws_server
wants taskserver && install_one "$TASK_LABEL" "$PYTHON" -m task_server
wants iroh       && install_one "$IROH_LABEL" "$IROH_BIN" serve

echo
echo "等服务起来…"
ok=0

if wants asterisk; then
    for _ in $(seq 30); do
        sleep 0.5
        "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1 && break
    done
    if "$ASTERISK_BIN" -rx 'core show version' >/dev/null 2>&1; then
        echo "  asterisk: 有响应"
    else
        echo "  asterisk: 没起来，看 $LOG_DIR/$ASTERISK_LABEL.log"
        ok=1
    fi
fi

if wants taskserver; then
    up=1
    for _ in $(seq 30); do
        sleep 0.5
        if curl -fsS --max-time 2 http://127.0.0.1:8091/health >/dev/null 2>&1; then
            echo "  task-server: 有响应"
            up=0
            break
        fi
    done
    if [[ $up -ne 0 ]]; then
        echo "  task-server: 没起来，看 $LOG_DIR/$TASK_LABEL.log"
        ok=1
    fi
fi

if wants gateway; then
    if launchctl print "$GUI/$GATEWAY_LABEL" 2>/dev/null | grep -qE 'state = running'; then
        echo "  voice-gateway: running"
    else
        echo "  voice-gateway: 没在跑，看 $LOG_DIR/$GATEWAY_LABEL.log"
        ok=1
    fi
fi

if wants ws; then
    # 这个直接看端口：它是 WS 服务端，没有 /health，而 launchd 的
    # state = running 只说明进程还活着，不代表 socket 已经绑上。
    up=1
    for _ in $(seq 30); do
        sleep 0.5
        if lsof -nP -iTCP:8092 -sTCP:LISTEN >/dev/null 2>&1; then
            echo "  ws-gateway: 已监听 8092"
            up=0
            break
        fi
    done
    if [[ $up -ne 0 ]]; then
        echo "  ws-gateway: 没起来，看 $LOG_DIR/$WS_LABEL.log"
        echo "              最常见的原因：.env 里 WS_HOST 绑了非回环地址却没设"
        echo "              WS_AUTH_TOKEN，这时网关会拒绝启动（日志里有中文指引）。"
        ok=1
    fi
fi

if wants iroh; then
    sleep 2
    if launchctl print "$GUI/$IROH_LABEL" 2>/dev/null | grep -qE 'state = running'; then
        echo "  远程服务: running（上线要 1–4 秒，状态在 ~/Library/Application Support/speech2agent/iroh-status.json）"
    else
        echo "  远程服务: 没在跑，看 $LOG_DIR/${IROH_LABEL}.log"
        echo "            最常见的原因：.env 里没设 WS_AUTH_TOKEN，远程服务会拒绝开张。"
        ok=1
    fi
fi

echo
echo "已登录自启：${WANTED}。要真正做到重启后无人值守，还得开自动登录："
echo "  系统设置 → 用户与群组 → 自动以此用户身份登录"
echo "另外把插电时的自动睡眠关掉（系统设置 → 电池 → 选件，或 sudo pmset -c sleep 0），"
echo "否则合盖/空闲睡下去就等于服务器失联。"
echo
echo "日志：tail -f $LOG_DIR/*.log"
echo "重启单个：./scripts/gatewayctl.sh restart ws（任务服务是 restart task）"
echo "          或者 launchctl kickstart -k $GUI/${WS_LABEL}"
exit $ok
