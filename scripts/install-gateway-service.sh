#!/usr/bin/env bash
# 把 voice-gateway 装成 systemd 服务，跟 Asterisk 一样开机自启、崩了自动重来。
# 在 WSL 里执行：sudo ./scripts/install-gateway-service.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${GATEWAY_VENV:-/opt/speech2agent/venv}"
UNIT=/etc/systemd/system/speech2agent-gateway.service

if [[ $EUID -ne 0 ]]; then
    echo "请用 sudo 执行。" >&2
    exit 1
fi

if [[ ! -x "$VENV/bin/python" ]]; then
    echo "找不到 $VENV/bin/python，先跑 scripts/setup-gateway-venv.sh" >&2
    exit 1
fi

cat > "$UNIT" <<UNITFILE
[Unit]
Description=Speech2agent voice gateway
# 网关一启动就要连 ARI，Asterisk 没起来会连不上
After=network-online.target asterisk.service
Wants=asterisk.service

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
Environment=PYTHONPATH=${REPO_ROOT}/voice_gateway/src
ExecStart=${VENV}/bin/python -m voice_gateway
Restart=always
RestartSec=5
# 火山的 websocket 偶尔会断，重连由代码处理；这里兜的是进程级的崩溃。
# StartLimit 放宽一点，免得配置写错时反复重启把日志刷爆后被永久停掉。
StartLimitIntervalSec=300
StartLimitBurst=10
StandardOutput=append:/var/log/speech2agent-gateway.log
StandardError=append:/var/log/speech2agent-gateway.log

[Install]
WantedBy=multi-user.target
UNITFILE

touch /var/log/speech2agent-gateway.log
systemctl daemon-reload
systemctl enable speech2agent-gateway.service >/dev/null

# 装服务前可能已经有个手工起的实例占着 8090，先收掉
if pgrep -f 'python -m voice_gateway' >/dev/null 2>&1; then
    echo "停掉手工启动的网关实例…"
    pkill -f 'python -m voice_gateway' || true
    sleep 2
fi

systemctl restart speech2agent-gateway.service
sleep 3

if systemctl is-active --quiet speech2agent-gateway.service; then
    echo "网关服务已安装并启动，开机自启已开启。"
    echo "  查看日志: journalctl -u speech2agent-gateway -f"
    echo "  或:       tail -f /var/log/speech2agent-gateway.log"
else
    echo "服务启动失败，日志尾部：" >&2
    journalctl -u speech2agent-gateway -n 20 --no-pager >&2
    exit 1
fi
