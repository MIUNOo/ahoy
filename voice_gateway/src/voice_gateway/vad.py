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


def default_model_path() -> Path:
    """silero-vad 包里自带的 ONNX 模型（同时支持 8k 与 16k）。"""
    return Path(sysconfig.get_paths()["purelib"]) / "silero_vad" / "data" / "silero_vad.onnx"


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

    def feed(self, pcm: bytes) -> Iterator[VadResult]:
        """喂入任意长度的 PCM，产出这段音频里发生的事件。

        AudioSocket 的帧是 20ms（160 采样），而模型窗口是 32ms（256 采样），
        对不齐，所以内部攒够一个窗口才推理一次。
        """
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
