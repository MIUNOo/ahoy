# SPDX-License-Identifier: AGPL-3.0-only
"""开始通话 → 接通中 → 问候语 → 念完 → 用户开口第一句（2026-09-30 问题 1）。

用户原话：「在开始通话的时候会闪一下在听你说再变到 agent 正在说，如果一开始是
加载的话要明确当前正在加载，然后到我说的时候经常出现第一句话被吞了，我再说一次
才录进去」。

真机证据（iPhone app.log 本地时间 / 网关日志 UTC，手机钟快约 2 秒）：

- 每通外呼：``didActivate`` 之后兜底采集先送 1.5~2 秒**全 0**，App 重起采集、再过
  约 1 秒才有真声音；网关在 ``call_start`` 那一刻就发了 ``listening``，问候语一开念
  又变 ``speaking``——「在听你说」闪一下，而这时说话根本送不上来。
- 05:34:37 定稿「这个 test 文件。」：用户说的是「删掉这个 test 文件」。上一句
  播完 + 600ms 保护期一过，用户已经在说「删掉」，门的旧规则「被闭嘴过就先等一帧
  安静」把这段人声整段扔了（连预录缓冲都没进），门在「删掉」和「这个」之间那口气
  上才开。
- 05:35:10 定稿「删掉这个 test 文件。」被 echo_guard 当成回声扔了（像的是 agent 刚
  说的「你说"这个 test 文件"……」，10 个字差 2 个、相似度正好 0.8）。用户说第二遍
  才派出去。

这里按用户的操作顺序驱动 CallSession，每一步断言相位、门、送进 ASR 的音频。
"""

from __future__ import annotations

import asyncio

import pytest

from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _session
from test_session_call import QUIET, VOICE, FakeCallVad, _settle

from voice_gateway import session as session_mod
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.echo_guard import RecentSpeech
from voice_gateway.transport import AudioIn, CallStart

# 真麦克风的底噪：不是全 0，但 FakeCallVad 不认成人声（第一个字节不是 1）。
NOISE = b"\x05" * BYTES_PER_FRAME
# 用户开口第一句：带编号，好数到底哪几帧进了 ASR。
def word(i: int) -> bytes:
    return b"\x01" + bytes([i % 250 + 2]) * (BYTES_PER_FRAME - 1)


def _call(conn, asr, *, states, tts=None, guard_ms=40, ready_frames=5, **kw):
    async def on_state(active, phase):
        states.append((active, phase))

    s = _session(
        conn,
        asr=asr,
        tts=tts or FakeTts(frames_per_call=10),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=kw.pop("call_vad_factory", FakeCallVad),
        call_greeting="在呢，你说。",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=guard_ms,
        call_uplink_ready_frames=ready_frames,
        on_call_state=on_state,
        **kw,
    )
    s.player._frame_ms = 2
    return s


def _phases(states) -> list[str]:
    out: list[str] = []
    for active, phase in states:
        if active and (not out or out[-1] != phase):
            out.append(phase)
    return out


async def _wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("等不到")
        await asyncio.sleep(0.005)


class TestOutgoingCallStartsConnecting:
    async def test_start_greet_finish_then_first_sentence_is_complete(self):
        """外呼一整通：接通中 → 问候语 → 保护期 → 麦克风真声音到了 → 在听 → 第一句一帧不丢。"""
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states)
        run = asyncio.create_task(s.run())

        conn.push(CallStart(greet=True))
        await _settle(5)
        assert _phases(states)[0] == "connecting", "拨通那一刻是「正在接通」，不是「在听你说」"

        # iPhone：系统电话刚切换，兜底采集送一阵全 0（问候语同时在念）
        for _ in range(40):
            conn.push(AudioIn(QUIET))
        await _wait_for(lambda: not s._greeting_pending)
        await asyncio.sleep(0.08)  # 播完 + 回声保护期
        await _settle(20)
        assert "listening" not in _phases(states), "麦克风还只送全 0：不许报「在听你说」"
        assert s._connecting()

        # App 重起采集之后真声音来了（底噪）
        for _ in range(6):
            conn.push(AudioIn(NOISE))
        await _settle(40)
        assert _phases(states)[-1] == "listening"
        assert _phases(states) == ["connecting", "speaking", "connecting", "listening"] or _phases(
            states
        ) == ["connecting", "speaking", "listening"], _phases(states)

        # 用户开口第一句：20 帧人声 + 停顿
        for i in range(20):
            conn.push(AudioIn(word(i)))
        for _ in range(6):
            conn.push(AudioIn(NOISE))
        await _settle(80)
        assert asr.utterances == 1
        fed = b"".join(asr.fed)
        for i in range(20):
            assert word(i) in fed, f"第一句的第 {i} 帧没进 ASR"
        assert fed.startswith(NOISE), "开口前的预录（底噪）也补上了"
        conn.close()
        await run

    async def test_voice_before_the_line_is_ready_is_not_sent(self):
        """接通中说的话（问候语还没开念 / 麦克风还没真声音）不开门、不花钱。"""
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states, tts=FakeTts(frames_per_call=1))
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        # 真声音不够 5 帧就断了：一直是接通中
        for _ in range(3):
            conn.push(AudioIn(VOICE))
        conn.push(AudioIn(QUIET))
        await _settle(40)
        assert asr.utterances == 0
        assert _phases(states) == ["connecting"]
        conn.close()
        await run

    async def test_callback_turned_into_a_call_waits_for_the_microphone(self):
        """接听回拨转过来的（不应一声）：没有问候语，照样等麦克风真声音才「在听」。"""
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(QUIET))
        await _settle(30)
        assert _phases(states) == ["connecting"]
        for _ in range(5):
            conn.push(AudioIn(NOISE))
        await _settle(30)
        assert _phases(states) == ["connecting", "listening"]
        conn.close()
        await run

    async def test_a_dead_microphone_does_not_leave_it_connecting_forever(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CONNECTING_MAX_SECONDS", 0.05)
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await asyncio.sleep(0.12)
        await _settle(10)
        assert _phases(states) == ["connecting", "listening"]
        conn.close()
        await run


class TestFirstWordsAfterTheAgentStops:
    async def test_speech_that_starts_in_the_guard_opens_right_after_it(self):
        """agent 刚念完、保护期里用户就开口了（「删掉……」）：保护期里那几帧不要
        （分不清是不是回声），保护期一过**第一帧**就开门，后面一个字不丢。"""
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states, guard_ms=60, ready_frames=0)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        await s.say("你说这个 test 文件，后面好像被截断了。")
        # 保护期里：用户已经在说
        for i in range(3):
            conn.push(AudioIn(word(100 + i)))
        await _settle(10)
        assert asr.utterances == 0, "保护期里不开门"
        await asyncio.sleep(0.08)
        # 保护期过了：他还在说，一口气没停
        for i in range(15):
            conn.push(AudioIn(word(i)))
        for _ in range(6):
            conn.push(AudioIn(NOISE))
        await _settle(80)
        assert asr.utterances == 1
        fed = b"".join(asr.fed)
        assert fed.startswith(word(0)), "保护期一过的第一帧就是这句的开头"
        assert all(word(i) in fed for i in range(15))
        assert all(word(100 + i) not in fed for i in range(3)), "保护期里的帧不进预录"
        conn.close()
        await run


class TestEchoGuardDoesNotEatReplies:
    def _spoke(self, text: str, ends: float) -> RecentSpeech:
        recent = RecentSpeech()
        RecentSpeech.finished(recent.started(text), ends)
        return recent

    def test_user_reusing_the_agents_words_is_not_echo(self):
        """真机 05:35:10：agent 问「你说"这个 test 文件"……」，用户答「删掉这个 test 文件」。"""
        recent = self._spoke('你说"这个 test 文件"，后面好像被截断了，我没听到你想怎么处理它。', ends=100.0)
        assert recent.match("删掉这个 test 文件。", onset=101.5, now=103.0) is None

    def test_a_real_echo_is_still_caught(self):
        recent = self._spoke("test 文件已经删掉了。 汇报完毕。", ends=100.0)
        assert recent.match("汇报完毕。", onset=100.7, now=102.0) is not None
        # ASR 把回声听错一个字、紧贴着播完
        recent = self._spoke("好，批准了，继续干活。", ends=100.0)
        assert recent.match("好，批准了，继续干嘛。", onset=100.6, now=102.0) is not None

    def test_fuzzy_needs_a_tight_onset(self):
        """近似规则只管「开口紧贴着播完」的：隔了几秒、又只是差不多，是用户在接话。"""
        recent = self._spoke("好，批准了，继续干活。", ends=100.0)
        assert recent.match("好，批准了，继续干嘛。", onset=104.0, now=105.0) is None


@pytest.mark.parametrize("ready_frames", [0, 5])
async def test_call_end_resets_connecting(ready_frames):
    from voice_gateway.transport import CallEnd

    asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
    s = _call(conn, asr, states=states, ready_frames=ready_frames)
    run = asyncio.create_task(s.run())
    conn.push(CallStart(greet=False))
    conn.push(CallEnd())
    await _settle(20)
    assert not s._connecting()
    assert states[-1] == (False, "listening")
    conn.close()
    await run


class RecordingVad(FakeCallVad):
    def __init__(self) -> None:
        super().__init__()
        self.fed: list[bytes] = []

    def feed(self, pcm):
        self.fed.append(pcm)
        return super().feed(pcm)


class TestDigitalSilenceStaysOutOfTheVad:
    """每通电话开头那 1.5~2 秒全 0 不喂 silero（本机实测喂了之后紧跟着的人声打分
    从 0.96 掉到 0.43~0.81、晚 60~220ms 才认出，有一次整句没认出来），麦克风真接上
    的那一刻 VAD 从干净状态开始。"""

    async def test_zeros_are_not_fed_and_the_vad_restarts_when_the_line_is_live(self):
        vads: list[RecordingVad] = []

        def factory():
            vads.append(RecordingVad())
            return vads[-1]

        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states, call_vad_factory=factory)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        for _ in range(75):
            conn.push(AudioIn(QUIET))
        await _settle(40)
        vad = vads[0]
        assert vad.fed == [], "全 0 一帧都不喂 VAD"
        resets_before = vad.resets
        for _ in range(5):
            conn.push(AudioIn(NOISE))
        await _settle(30)
        assert vad.resets == resets_before + 1, "麦克风真接上：VAD 从头来"
        for i in range(10):
            conn.push(AudioIn(word(i)))
        for _ in range(6):
            conn.push(AudioIn(NOISE))
        await _settle(60)
        assert asr.utterances == 1
        conn.close()
        await run

    async def test_zeros_in_the_middle_of_a_sentence_count_as_quiet(self):
        """说到一半采集掉了（全 0）：对门来说就是没人声，照常数停顿收尾，不会一直开着烧钱。"""
        asr, conn, states = ScriptedAsr(), ScriptedTransport(), []
        s = _call(conn, asr, states=states, ready_frames=0)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        for i in range(5):
            conn.push(AudioIn(word(i)))
        for _ in range(6):
            conn.push(AudioIn(QUIET))
        await _settle(60)
        assert asr.utterances == 1
        assert not asr.utterance_open, "全 0 算安静，停顿够了就收"
        conn.close()
        await run
