# SPDX-License-Identifier: AGPL-3.0-only
"""ASR 结果解析测试。

样本取自真实服务的返回（见 scripts/probe_volc.py 的实测输出），
重点是 definite 的判定 —— 它决定一句话算不算说完，直接影响意图识别的时机。
"""

from __future__ import annotations

import pytest

from voice_gateway.asr import UPLINK_CHUNK_MS, AsrSession, Transcript, _extract
from voice_gateway.constants import BYTES_PER_FRAME, SAMPLE_RATE, SAMPLE_WIDTH
from voice_gateway.volc_protocol import Credentials, Flags, MessageType, parse


def _result(text, utterances=None):
    payload = {"audio_info": {"duration": 100}, "result": {"text": text}}
    if utterances is not None:
        payload["result"]["utterances"] = utterances
    return payload


def _utterance(text, *, definite, start=None, end=None):
    return {"text": text, "definite": definite, "start_time": start, "end_time": end}


class TestExtract:
    def test_no_result_yields_nothing(self):
        assert _extract({"audio_info": {"duration": 0}}, set()) == []

    def test_malformed_result_yields_nothing(self):
        assert _extract({"result": "not a dict"}, set()) == []

    def test_empty_text_yields_nothing(self):
        assert _extract(_result(""), set()) == []

    def test_text_without_utterances_is_treated_as_partial(self):
        """没有断句信息时保守处理成中间结果，避免把半句话当指令执行。"""
        assert _extract(_result("帮我把"), set()) == [
            Transcript(text="帮我把", definite=False)
        ]

    def test_partial_utterance_is_not_definite(self):
        [transcript] = _extract(
            _result("hello", [_utterance("hello", definite=False, start=7202, end=7762)]),
            set(),
        )
        assert transcript.definite is False
        assert transcript.start_ms == 7202

    def test_definite_utterance_is_reported(self):
        [transcript] = _extract(
            _result("你好", [_utterance("你好", definite=True, start=1, end=2)]), set()
        )
        assert transcript.definite is True
        assert transcript.text == "你好"

    def test_completed_sentences_are_not_masked_by_the_one_in_progress(self):
        """服务端逐句累积：说完的句子留在数组里，最后一条是正在说的那句。

        早先的实现只看最后一条的 definite —— 那永远是进行中的句子，
        于是已经说完的话全被忽略，一辈子等不到定稿。这个 bug 真实发生过。
        """
        transcripts = _extract(
            _result(
                "第一句。第二句",
                [
                    _utterance("第一句。", definite=True, start=0, end=1000),
                    _utterance("第二句", definite=False, start=1200, end=1500),
                ],
            ),
            set(),
        )
        assert [t.definite for t in transcripts] == [True, False]
        assert transcripts[0].text == "第一句。"

    def test_definite_sentences_are_reported_only_once(self):
        """同一句 definite 会在后续每一帧里重复出现，不能重复触发指令。"""
        emitted: set = set()
        payload = _result(
            "第一句。", [_utterance("第一句。", definite=True, start=0, end=1000)]
        )

        assert len(_extract(payload, emitted)) == 1
        assert _extract(payload, emitted) == []
        assert _extract(payload, emitted) == []

    def test_partials_are_reported_every_time(self):
        """中间结果需要持续上报，它是"用户还在说"的信号。"""
        emitted: set = set()
        payload = _result("说到一半", [_utterance("说到一半", definite=False)])
        assert len(_extract(payload, emitted)) == 1
        assert len(_extract(payload, emitted)) == 1

    def test_a_new_definite_sentence_after_an_old_one(self):
        emitted: set = set()
        first = _result("A。", [_utterance("A。", definite=True, start=0, end=100)])
        _extract(first, emitted)

        second = _result(
            "A。B。",
            [
                _utterance("A。", definite=True, start=0, end=100),
                _utterance("B。", definite=True, start=200, end=300),
            ],
        )
        new = _extract(second, emitted)
        assert len(new) == 1
        assert new[0].text == "B。"

    def test_blank_utterances_are_skipped(self):
        assert _extract(_result("x", [_utterance("   ", definite=True)]), set()) == []

    def test_non_dict_utterances_are_skipped(self):
        assert _extract(_result("x", ["garbage", None]), set()) == []

    def test_missing_timestamps_do_not_break_dedup(self):
        emitted: set = set()
        payload = _result("你好", [_utterance("你好", definite=True)])
        assert len(_extract(payload, emitted)) == 1
        assert _extract(payload, emitted) == []


class TestTranscript:
    def test_blank_text_is_empty(self):
        assert Transcript(text="   ", definite=True).is_empty

    def test_real_text_is_not_empty(self):
        assert not Transcript(text="你好", definite=True).is_empty


class FakeSocket:
    """只记录发出去的帧，够用来验证上行时序。"""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    def frames(self):
        return [parse(raw) for raw in self.sent]


FRAME = BYTES_PER_FRAME                       # AudioSocket 一帧：20ms
CHUNK = SAMPLE_RATE * SAMPLE_WIDTH * UPLINK_CHUNK_MS // 1000  # 上行一片：100ms
FRAMES_PER_CHUNK = CHUNK // FRAME


@pytest.fixture
def session():
    s = AsrSession(Credentials("app", "token", "res"))
    s._ws = FakeSocket()
    return s


class TestUplinkBatching:
    """上行按 100ms 攒批而不是逐 20ms 帧转发。

    逐帧转发意味着每秒 50 次 gzip + websocket 发送，实测会让上行跟不上实时：
    服务端一直在处理十几秒前的音频，识别结果也就晚十几秒。
    """

    async def test_a_single_frame_sends_nothing(self, session):
        await session.feed(b"\x01" * FRAME)
        assert session._ws.sent == [], "20ms 不够一片，应该先攒着"

    async def test_sends_once_per_full_chunk(self, session):
        # 攒满两片（100ms 各一片）之后才会发出第一片
        for _ in range(FRAMES_PER_CHUNK * 2):
            await session.feed(b"\x01" * FRAME)
        assert len(session._ws.frames()) == 1

    async def test_chunk_payload_is_the_configured_size(self, session):
        for _ in range(FRAMES_PER_CHUNK * 2):
            await session.feed(b"\x01" * FRAME)
        assert len(session._ws.frames()[0].payload) == session._chunk_bytes

    async def test_batching_cuts_the_number_of_sends(self, session):
        """一秒钟的音频应该发约 10 次，而不是 50 次。"""
        for _ in range(50):  # 50 帧 = 1 秒
            await session.feed(b"\x01" * FRAME)
        await session.finish()
        assert len(session._ws.sent) <= 12

    async def test_uneven_input_is_repacked(self, session):
        """入向长度不整除时也要正确切片，不能丢样本。"""
        await session.feed(b"\x01" * 250)
        await session.feed(b"\x02" * 1500)
        await session.feed(b"\x03" * 700)
        await session.finish()
        total = sum(len(f.payload) for f in session._ws.frames())
        assert total == 250 + 1500 + 700


class TestTerminatorFraming:
    """结束包必须由最后一片真实音频承载。

    早先的实现发的是空载荷结束包，服务端直接 1006 断开，定稿结果永远拿不到。
    """

    async def test_finish_sends_held_audio_as_the_last_packet(self, session):
        for _ in range(FRAMES_PER_CHUNK * 2):
            await session.feed(b"\x01" * FRAME)
        await session.finish()

        last = session._ws.frames()[-1]
        assert last.payload, "结束包必须带着真实音频，不能是空载荷"
        assert last.flags == Flags.NEGATIVE_SEQUENCE
        assert last.sequence is not None and last.sequence < 0
        assert last.is_last

    async def test_finish_flushes_the_partial_tail(self, session):
        """不足一片的尾巴也要跟着结束包送出去，不能丢。"""
        for _ in range(FRAMES_PER_CHUNK + 2):
            await session.feed(b"\x01" * FRAME)
        await session.finish()
        total = sum(len(f.payload) for f in session._ws.frames())
        assert total == (FRAMES_PER_CHUNK + 2) * FRAME

    async def test_finish_without_any_audio_still_terminates(self, session):
        await session.finish()
        frames = session._ws.frames()
        assert len(frames) == 1
        assert frames[0].flags == Flags.NEGATIVE_SEQUENCE
        assert frames[0].payload, "即使没有音频也不能发空载荷"

    async def test_sequences_increase_monotonically(self, session):
        for _ in range(FRAMES_PER_CHUNK * 5):
            await session.feed(b"\x01" * FRAME)
        await session.finish()

        sequences = [abs(f.sequence) for f in session._ws.frames()]
        assert sequences == sorted(sequences)
        assert len(set(sequences)) == len(sequences)

    async def test_all_frames_are_audio_only_requests(self, session):
        for _ in range(FRAMES_PER_CHUNK * 2):
            await session.feed(b"\x01" * FRAME)
        await session.finish()
        assert all(f.type == MessageType.AUDIO_ONLY_REQUEST for f in session._ws.frames())

    async def test_feed_after_finish_is_ignored(self, session):
        await session.finish()
        before = len(session._ws.sent)
        for _ in range(FRAMES_PER_CHUNK * 2):
            await session.feed(b"\x09" * FRAME)
        assert len(session._ws.sent) == before

    async def test_empty_feed_is_ignored(self, session):
        await session.feed(b"")
        assert session._ws.sent == []
        assert session._pending is None
