#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""摸清 silero_vad.onnx 的实际输入输出签名，并验证它在 8kHz 上能用。

不靠文档猜：直接加载模型、打印签名、喂静音和喂噪声各跑一次，看输出是否有区分度。
"""

import sysconfig
from pathlib import Path

import numpy as np
import onnxruntime as ort

# 不要 import silero_vad —— 它的 __init__ 会 import torch，而我们正是为了
# 甩掉 torch 才走 ONNX 路线。模型文件按路径直接找。
MODEL = Path(sysconfig.get_paths()["purelib"]) / "silero_vad" / "data" / "silero_vad.onnx"
print(f"模型: {MODEL}  ({MODEL.stat().st_size:,} 字节)\n")

session = ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])

print("输入:")
for i in session.get_inputs():
    print(f"  {i.name:<10} shape={i.shape}  type={i.type}")
print("输出:")
for o in session.get_outputs():
    print(f"  {o.name:<10} shape={o.shape}  type={o.type}")

# silero v5+ 的窗口：16kHz 用 512 采样，8kHz 用 256 采样
for rate, window in ((8000, 256), (16000, 512)):
    print(f"\n=== {rate} Hz, 窗口 {window} 采样 ({window * 1000 // rate} ms) ===")
    state = np.zeros((2, 1, 128), dtype=np.float32)
    rng = np.random.default_rng(0)

    for label, audio in (
        ("静音", np.zeros(window, dtype=np.float32)),
        ("白噪声", rng.normal(0, 0.3, window).astype(np.float32)),
        ("正弦(类语音)", (0.5 * np.sin(2 * np.pi * 200 * np.arange(window) / rate)).astype(np.float32)),
    ):
        try:
            out, state = session.run(
                None,
                {
                    "input": audio.reshape(1, -1),
                    "state": state,
                    "sr": np.array(rate, dtype=np.int64),
                },
            )
            print(f"  {label:<12} → 语音概率 {float(out[0][0]):.4f}")
        except Exception as exc:
            print(f"  {label:<12} → 失败: {exc}")
            break
