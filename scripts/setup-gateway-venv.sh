#!/usr/bin/env bash
# 在 WSL 里为 voice-gateway 建 Python 运行环境。
# venv 放在 WSL 自己的文件系统而不是 /mnt/f —— 跨 9p 挂载点跑 Python 会慢很多。
set -euo pipefail

VENV="${GATEWAY_VENV:-/opt/speech2agent/venv}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
    echo "请用 sudo 执行。" >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq python3-venv python3-dev >/dev/null

mkdir -p "$(dirname "$VENV")"
if [[ ! -d "$VENV" ]]; then
    python3 -m venv "$VENV"
    echo "已创建 venv: $VENV"
fi

# M2 只需要这几个；VAD 与重采样等 M3 的重依赖等到那时再装。
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q \
    "pydantic>=2.7" "pydantic-settings>=2.3" \
    "httpx>=0.27" "websockets>=12.0" "structlog>=24.1"

echo "依赖已就位："
"$VENV/bin/python" -c "import pydantic, httpx, websockets, structlog; print('  pydantic', pydantic.VERSION); print('  httpx', httpx.__version__); print('  websockets', websockets.__version__); print('  structlog', structlog.__version__)"

echo
echo "启动网关："
echo "  sudo PYTHONPATH=$REPO_ROOT/voice_gateway/src $VENV/bin/python -m voice_gateway"
