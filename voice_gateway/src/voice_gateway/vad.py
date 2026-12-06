# SPDX-License-Identifier: AGPL-3.0-only
"""语音活动检测，用 Silero VAD 的 ONNX 模型。

**为什么直接用 ONNX 而不是 silero-vad 那个包**：它的 Python 入口 import torch，
装上就是两个多 GB 的依赖，而我们要的只是那个 2.3MB 的模型文件。所以按
``--no-deps`` 装包拿到模型，用 onnxruntime 直接推理，省掉 40 倍体积，
模型本身一模一样。

VAD 在这个项目里干两件事，重要性不同：

1. **打断（barge-in）** —— 用户一开口就要立刻掐掉正在播的语音。这条路径对
   延迟极其敏感，所以检测到语音起始时**立即**发事件，不等确认。
2. **断句** —— 判断一句话说完了，好把音频交给 ASR 定稿。这条相反，需要足够的
   静音时长才能确认，宁慢勿断错。

两者的阈值因此是不对称的：起始快、结束慢。
"""

from __future__ import annotations

import importlib.util
import sysconfig
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

import numpy as np
import structlog

from .constants import SAMPLE_RATE, SAMPLE_WIDTH

log = structlog.get_logger(__name__)

# Silero v5+ 的窗口大小是固定的：8kHz 用 256 采样，16kHz 用 512。
WINDOW_SAMPLES = {8000: 256, 16000: 512}


_MODEL_PACKAGE = "silero_vad"
_MODEL_RELPATH = ("data", "silero_vad.onnx")


def default_model_path() -> Path:
    """silero-vad 包里自带的 ONNX 模型（同时支持 8k 与 16k）。

    按 import 系统找包的位置（2026-12-06，Ahoy.app 打包）：打包后的运行时把 site-packages
    放在 ``PYTHONPATH`` 上，不是解释器自己的 purelib，按 purelib 拼出来的路径是错的。

    用 ``importlib.util.find_spec`` 而不是 ``importlib.resources.files``：后者要先 import
    这个包，而 silero_vad 的 ``__init__`` 会 import torch——我们正是为了不装 torch 才只用
    它的模型文件（见模块文档）。``find_spec`` 只找位置、不执行包代码。
    找不到这个包时退回老算法（purelib），报错信息和以前一样指向那个路径。
    """
    try:
        spec = importlib.util.find_spec(_MODEL_PACKAGE)
    except (ImportError, ValueError):
        spec = None
    locations = list(spec.submodule_search_locations or []) if spec is not None else []
    for location in locations:
        candidate = Path(location).joinpath(*_MODEL_RELPATH)
        if candidate.is_file():
            return candidate
    if locations:
        return Path(locations[0]).joinpath(*_MODEL_RELPATH)
    return Path(sysconfig.get_paths()["purelib"]) / _MODEL_PACKAGE / Path(*_MODEL_RELPATH)


# ── 喂 VAD 之前先把音量拉到一个固定的档位（2026-10-03，持续通话吞字）──────────
#
# 真机（iPhone 15 兜底采集）上用户说话的峰值只有 -29~-36 dBFS（网关「这一句收尾」那行的
# 峰值），而 silero 的 8kHz 模型对音量很挑：本机拿 13 句真人声 TTS 缩放到不同音量实测
# （scratchpad r11/agc.py），-30 dBFS 时平均晚 0.3 秒才认出、一句话里一大段被判成「不是
# 人声」；-36 dBFS 晚 0.5~0.7 秒、最差只有 4% 的人声被认出来；-40 dBFS 13 句里 4 句整句
# 没认出；反过来 -3 dBFS 那么响它也会漏。门靠它开关——晚认出就吞开头，中途掉线就把一句话
# 劈成两三条识别请求（真机 16:17 那句被劈成三条，最后一条的结果没回来）。
#
# 所以只给 **VAD 的输入** 做自动增益：峰值包络跟着声音走（来得快、退得慢），把每一帧拉到
# 目标峰值附近，最多放大 ``max_gain`` 倍、最少缩到 1/4。实测同一批人声 -3~-46 dBFS 都在
# 0.1~0.3 秒内认出、整句覆盖；高斯底噪 -61/-41/-30 dBFS 各 10 秒一次都没误认。
# **送进 ASR 的音频不动**——这里改的只是「像不像人声」那道判断的输入。
AGC_TARGET_PEAK = 5800  # ≈ -15 dBFS
AGC_MIN_GAIN = 0.25
# 包络退一半要多久：一句话里的轻音节靠它不被放大过头，停下来之后再慢慢把增益放回去。
AGC_RELEASE_SECONDS = 2.0


class InputLevel:
    """VAD 输入的自动增益。纯函数式的小状态机，单测直接喂帧。"""

    def __init__(
        self,
        *,
        max_gain: float = 10.0,
        target_peak: float = AGC_TARGET_PEAK,
        frame_ms: int = 20,
    ) -> None:
        self.max_gain = max(1.0, max_gain)
        self.target_peak = target_peak
        self._decay = 0.5 ** (frame_ms / 1000 / AGC_RELEASE_SECONDS)
        self._floor = target_peak / self.max_gain
        self._level = self._floor
        self.gain = self.max_gain

    def reset(self) -> None:
        self._level = self._floor
        self.gain = self.max_gain

    def apply(self, pcm: bytes) -> bytes:
        usable = len(pcm) - len(pcm) % 2
        if usable <= 0:
            return pcm
        x = np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32)
        peak = float(np.abs(x).max())
        self._level = max(peak, self._level * self._decay, self._floor)
        self.gain = min(self.max_gain, max(AGC_MIN_GAIN, self.target_peak / self._level))
        return np.clip(x * self.gain, -32768, 32767).astype(np.int16).tobytes()


class VadEvent(Enum):
    SPEECH_START = auto()
    SPEECH_END = auto()


@dataclass(frozen=True, slots=True)
class VadResult:
    event: VadEvent
    # 事件发生时距会话开始的毫秒数
    at_ms: int
    probability: float


class VoiceActivityDetector:
    """流式 VAD。持续喂 PCM，按需吐出语音起止事件。

    参数取值全部来自对真实电话录音的实测（``scripts/check_vad.py`` 会打印概率
    曲线）。实测结论：**Silero 的 8kHz 模型在电话窄带音频上概率整体偏低** ——
    确认有语音的段落峰值只有 0.5-0.8，部分被 ASR 成功转写的语音甚至不到 0.4，
    而底噪在 0.28 上下。默认的 0.5 阈值会漏掉大量真实语音。

    因此：

    - ``start_threshold`` 定在 0.3，恰好落在底噪与语音之间。
    - 但 0.28 的噪声与 0.30 的语音靠得很近，单窗口触发必然误判，所以要求
      ``start_windows`` 个**连续**窗口都越线。代价是多 32ms 延迟 —— 对打断
      完全无感（人对被打断的反应本就在 200ms 以上），却能滤掉绝大多数毛刺。
    - ``end_threshold`` 更低，形成迟滞，避免一句话中间的换气被当成结束。
    - ``min_silence_ms`` 默认 600ms —— 中文口语停顿常有 300-400ms，
      太短会把一句话切成两半。
    """

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        start_threshold: float = 0.3,
        end_threshold: float = 0.2,
        start_windows: int = 2,
        min_silence_ms: int = 600,
        min_speech_ms: int = 120,
        model_path: Path | None = None,
        input_max_gain: float | None = None,
    ) -> None:
        if sample_rate not in WINDOW_SAMPLES:
            raise ValueError(f"不支持的采样率 {sample_rate}，只支持 {list(WINDOW_SAMPLES)}")

        self.sample_rate = sample_rate
        self.window = WINDOW_SAMPLES[sample_rate]
        self.window_ms = self.window * 1000 // sample_rate
        self.start_threshold = start_threshold
        self.end_threshold = end_threshold
        self.start_windows = max(1, start_windows)
        self.min_silence_windows = max(1, min_silence_ms // self.window_ms)
        self.min_speech_windows = max(1, min_speech_ms // self.window_ms)

        # 输入自动增益（见 InputLevel）。None / <=1 = 不做，原样喂（电话链路、老配置）。
        self._level = (
            InputLevel(max_gain=input_max_gain)
            if input_max_gain is not None and input_max_gain > 1
            else None
        )

        self._session = _load_session(model_path or default_model_path())
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._sr = np.array(sample_rate, dtype=np.int64)

        self._buffer = bytearray()
        self._elapsed_ms = 0
        self._in_speech = False
        self._speech_windows = 0
        self._silence_windows = 0
        self._last_probability = 0.0

    @property
    def is_speaking(self) -> bool:
        return self._in_speech

    @property
    def last_probability(self) -> float:
        return self._last_probability

    def reset(self) -> None:
        """回到初始状态。换一通电话时调用。"""
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._buffer.clear()
        self._elapsed_ms = 0
        self._in_speech = False
        self._speech_windows = 0
        self._silence_windows = 0
        self._last_probability = 0.0
        if getattr(self, "_level", None) is not None:
            self._level.reset()

    def feed(self, pcm: bytes) -> Iterator[VadResult]:
        """喂入任意长度的 PCM，产出这段音频里发生的事件。

        AudioSocket 的帧是 20ms（160 采样），而模型窗口是 32ms（256 采样），
        对不齐，所以内部攒够一个窗口才推理一次。
        """
        level = getattr(self, "_level", None)
        if level is not None:
            pcm = level.apply(pcm)
        self._buffer.extend(pcm)
        frame_bytes = self.window * SAMPLE_WIDTH

        while len(self._buffer) >= frame_bytes:
            chunk = bytes(self._buffer[:frame_bytes])
            del self._buffer[:frame_bytes]
            yield from self._process_window(chunk)

    def _process_window(self, chunk: bytes) -> Iterator[VadResult]:
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
        probability, self._state = _infer(self._session, samples, self._state, self._sr)
        yield from self.advance(probability)

    def advance(self, probability: float) -> Iterator[VadResult]:
        """按一个窗口的语音概率推进状态机。

        与模型推理分开，好让状态机（迟滞、连续窗口、静音挂起）可以用构造好的
        概率序列独立测试 —— 这些边界条件靠喂音频是试不出来的。
        """
        self._last_probability = probability
        self._elapsed_ms += self.window_ms

        if not self._in_speech:
            if probability >= self.start_threshold:
                self._speech_windows += 1
                if self._speech_windows >= self.start_windows:
                    self._in_speech = True
                    self._silence_windows = 0
                    yield VadResult(VadEvent.SPEECH_START, self._elapsed_ms, probability)
            else:
                # 必须是连续的，中断一次就重新计数
                self._speech_windows = 0
            return

        if probability < self.end_threshold:
            self._silence_windows += 1
            if self._silence_windows >= self.min_silence_windows:
                self._in_speech = False
                # 太短的"语音"多半是杂音，不当作一次有效发言
                was_real = self._speech_windows >= self.min_speech_windows
                self._speech_windows = 0
                if was_real:
                    yield VadResult(VadEvent.SPEECH_END, self._elapsed_ms, probability)
        else:
            self._silence_windows = 0
            self._speech_windows += 1


def _load_session(model_path: Path):
    import onnxruntime as ort

    if not model_path.exists():
        raise FileNotFoundError(
            f"找不到 VAD 模型 {model_path}。"
            " 请执行 pip install --no-deps silero-vad"
        )
    options = ort.SessionOptions()
    # VAD 是单窗口小推理，多线程反而因调度开销变慢
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    return ort.InferenceSession(
        str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
    )


def _infer(session, samples: np.ndarray, state: np.ndarray, sr: np.ndarray):
    outputs = session.run(
        None,
        {"input": samples.reshape(1, -1), "state": state, "sr": sr},
    )
    return float(outputs[0][0][0]), outputs[1]
