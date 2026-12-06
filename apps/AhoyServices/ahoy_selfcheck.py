# SPDX-License-Identifier: AGPL-3.0-only
"""出包自检：``Ahoy Services selfcheck`` 跑的就是它（scripts/build-python-bundle.sh 装进运行时的 site-packages）。

和两个服务同一个进程身份、同一套 entitlements：签名之后在 hardened runtime 下跑它，才算验过「这个启动器
加载得了包里的每一个 .so」。只导入、跑一次 VAD 推理，不起服务、不读写任何配置（启动器给它的根目录是
/var/empty）。全部通过退 0，打印一行摘要；任何一项不过就抛异常（退 1）。
"""

from __future__ import annotations

import importlib
import sys

MODULES = [
    "voice_gateway.ws_server",
    "voice_gateway.vad",
    "task_server.__main__",
    "task_server.runner",
    "onnxruntime",
    "numpy",
    "cryptography.hazmat.bindings._rust",
    "_cffi_backend",
    "uvloop",
    "httptools",
    "pydantic_core._pydantic_core",
    "websockets.speedups",
    "ssl",
    "sqlite3",
    "ctypes",
]


def main() -> None:
    # 启动器配的解释器：不写字节码、isolated、没有 python 可执行文件（sys.executable 是启动器自己）。
    assert sys.dont_write_bytecode, "解释器会写 .pyc（会破坏包的签名）"
    assert sys.flags.isolated, "解释器没有 isolated"
    for name in MODULES:
        importlib.import_module(name)

    import asyncio

    import numpy as np
    import uvloop
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from voice_gateway.vad import VoiceActivityDetector

    vad = VoiceActivityDetector()
    list(vad.feed(np.zeros(3200, dtype=np.int16).tobytes()))
    ed25519.Ed25519PrivateKey.generate().sign(b"ahoy")  # cryptography 的 Rust 扩展真跑一次
    uvloop.run(asyncio.sleep(0))  # uvloop 的事件循环真跑一次
    print(
        f"  自检通过：{len(MODULES)} 个模块导入成功，VAD 推理、ed25519 签名、uvloop 正常"
        f"（Python {sys.version.split()[0]}，executable {sys.executable}）"
    )


if __name__ == "__main__":
    main()
