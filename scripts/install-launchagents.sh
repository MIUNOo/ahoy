#!/usr/bin/env bash
# 把 voice-gateway 和 task-server 交给 launchd 托管：登录即起、崩了自动重来。
#
#   ./scripts/install-launchagents.sh          装上并立即启动
#   ./scripts/install-launchagents.sh --uninstall   卸掉
#
# 用户级 LaunchAgent，不是 root 的 LaunchDaemon。理由：task-server 要跑 claude
# CLI，而 claude 的登录态在 ~/.claude；做成 root daemon 就得处理跨用户凭据和
# TCC 授权，不值当。两个服务都只绑 >1024 的端口，本来也不需要 root。
#
# Asterisk 不在这里：它自带 -F 前台模式和自己的一套配置，装法见
# install-asterisk.sh，托管与否单独决定。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$REPO_ROOT/.venv"
PYTHON="$VENV/bin/python"
AGENT_DIR="$HOME/Library/LaunchAgents"
LOG_DIR="$HOME/Library/Logs/speech2agent"
GUI="gui/$(id -u)"

GATEWAY_LABEL=com.speech2agent.gateway
TASK_LABEL=com.speech2agent.taskserver

uninstall() {
    for label in "$GATEWAY_LABEL" "$TASK_LABEL"; do
        launchctl bootout "$GUI/$label" 2>/dev/null || true
        rm -f "$AGENT_DIR/$label.plist"
        echo "  已移除 $label"
    done
    echo "日志留在 $LOG_DIR，要清自己删。"
}

if [[ "${1:-}" == "--uninstall" ]]; then
    uninstall
    exit 0
fi

if [[ ! -x "$PYTHON" ]]; then
    echo "找不到 $PYTHON。先建 venv：" >&2
    echo "  python3 -m venv .venv && .venv/bin/pip install -e voice_gateway -e task_server" >&2
    exit 1
fi

mkdir -p "$AGENT_DIR" "$LOG_DIR"

# launchd 给的 PATH 极简（只有 /usr/bin:/bin:/usr/sbin:/sbin），claude、
# tailscale 这些都不在里面。显式补上 Homebrew。.env 里的 CLAUDE_BIN 另外
# 还要写绝对路径——PATH 只兜 claude 自己 fork 出去的子进程。
BREW_BIN="$(brew --prefix 2>/dev/null || echo /opt/homebrew)/bin"

write_plist() {
    local label="$1" module="$2"
    cat > "$AGENT_DIR/$label.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>-m</string>
        <string>$module</string>
    </array>
    <key>WorkingDirectory</key><string>$REPO_ROOT</string>
    <key>RunAtLoad</key><true/>
    <!-- 只在非正常退出时重来。手动 bootout 停掉的不算失败，不会被拉起来。 -->
    <key>KeepAlive</key>
    <dict><key>SuccessfulExit</key><false/></dict>
    <!-- 配置写错时会反复重启，5 秒节流免得把日志刷爆。gateway 起来就要连
         ARI，launchd 没有 systemd 的 After=，靠这里重试到 Asterisk 就绪。 -->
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
    local label="$1" module="$2"
    write_plist "$label" "$module"
    # 已经装过就先收掉，否则 bootstrap 会报 "service already loaded"
    launchctl bootout "$GUI/$label" 2>/dev/null || true
    launchctl bootstrap "$GUI" "$AGENT_DIR/$label.plist"
    echo "  已装 $label"
}

echo "== Speech2agent launchd 托管 =="

# 手工起的实例占着端口的话，托管起来立刻就是启动失败
for pat in 'python -m voice_gateway' 'python -m task_server'; do
    if pgrep -f "$pat" >/dev/null 2>&1; then
        echo "  停掉手工启动的实例：$pat"
        pkill -f "$pat" || true
    fi
done
sleep 1

install_one "$GATEWAY_LABEL" voice_gateway
install_one "$TASK_LABEL" task_server

echo
echo "等服务起来…"
ok=1
for _ in $(seq 20); do
    sleep 0.5
    if curl -fsS --max-time 2 http://127.0.0.1:8091/health >/dev/null 2>&1; then
        echo "  task-server: 有响应"
        ok=0
        break
    fi
done
[[ $ok -eq 0 ]] || echo "  task-server: 没起来，看 $LOG_DIR/$TASK_LABEL.log"

if launchctl print "$GUI/$GATEWAY_LABEL" 2>/dev/null | grep -qE 'state = running'; then
    echo "  voice-gateway: running"
else
    echo "  voice-gateway: 没在跑，看 $LOG_DIR/$GATEWAY_LABEL.log"
    ok=1
fi

echo
echo "两个服务已登录自启。要真正做到重启后无人值守，还得开自动登录："
echo "  系统设置 → 用户与群组 → 自动以此用户身份登录"
echo "另外把插电时的自动睡眠关掉（系统设置 → 电池 → 选件），"
echo "否则合盖/空闲睡下去就等于服务器失联。"
echo
echo "日志：tail -f $LOG_DIR/*.log"
echo "重启单个：launchctl kickstart -k $GUI/$GATEWAY_LABEL"
exit $ok
