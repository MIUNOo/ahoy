# SPDX-License-Identifier: AGPL-3.0-only
"""电话链路的固定音频参数。

单独成模块且不依赖任何第三方库，好让协议层、重采样等纯逻辑模块可以脱离
配置系统独立测试。
"""

# Asterisk AudioSocket 恒定以 8kHz / 16bit / 单声道小端 PCM 传输，
# 每 20ms 一帧 = 160 采样 = 320 字节。
SAMPLE_RATE = 8000
SAMPLE_WIDTH = 2
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 160
BYTES_PER_FRAME = SAMPLES_PER_FRAME * SAMPLE_WIDTH  # 320

# 火山引擎的流式 ASR 与 TTS 都直接收发 8kHz PCM —— 已用真实凭据实测确认
# （见 scripts/probe_volc.py）。因此整条管线自始至终工作在 8kHz，
# 不需要任何重采样：少一层依赖、少一份延迟、少一处出错的地方。
#
# 原设计里的 8k↔16k 重采样和 soxr 依赖据此删除。若将来换用只接受 16kHz 的
# ASR 供应商，再把重采样加回来。
