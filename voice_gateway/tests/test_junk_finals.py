# SPDX-License-Identifier: AGPL-3.0-only
"""只有标点的定稿、开头带杂标点的定稿，以及「在想」不许卡住（2026-12-29）。

真机：手机把一阵杂音定稿成「.....」送上来，网关没派活也没回话，手机却一直停在「在想」，
直到用户挂断。
"""

from __future__ import annotations

import asyncio

import pytest
from test_client_asr import _say, _text_call
from test_dialog import FakeClient
from test_hangup_redial import _asker
from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _session
from test_session_call import _settle
from test_stale_report import Timeline, _until

from voice_gateway.asr import Transcript
from voice_gateway.dialog import DialogRouter
from voice_gateway.heard import has_words, strip_leading_junk
from voice_gateway.transport import CallEnd, CallStart, TalkEnd, TalkStart, UtteranceStart


@pytest.mark.parametrize("text", ["", "  ", ".....", "。", "，…！？", "., -", "\"'"])
def test_punctuation_is_not_words(text):
    assert not has_words(text)


@pytest.mark.parametrize("text", ["a", "嗯。", "...5", "はい", "да", "نعم", "ครับ", "네"])
def test_any_script_counts_as_words(text):
    assert has_words(text)


@pytest.mark.parametrize(
    ("heard", "clean"),
    [
        ("., what's up? All good?", "what's up? All good?"),
        (", to., hello to me.", "to., hello to me."),
        ("...hello", "hello"),
        ("。，看下磁盘。", "看下磁盘。"),
        ("? ! - go on", "go on"),
        ("., .env is missing", ".env is missing"),
        (". .5 is wrong", ".5 is wrong"),
    ],
)
def test_leading_junk_is_stripped(heard, clean):
    assert strip_leading_junk(heard) == clean


@pytest.mark.parametrize(
    "text",
    [
        ".env is missing", ".5 is wrong", "./run.sh", "../docs/a.md", ".../x", "/etc/hosts", "~/a",
        '"quoted" text', "'a' or b", "“引号”里的", "「这个」删掉", "(see a)", "-v please", "--help",
        "@main", "#12", "$HOME", ":8080", "!important", "¿Qué tal?", "hello...",
    ],
)
def test_meaningful_openings_are_kept(text):
    assert strip_leading_junk(text) == text


class TestRouter:
    async def test_junk_is_not_dispatched(self):
        client = FakeClient()
        assert await DialogRouter(client, "app")(".....") is None
        assert client.dispatched == []

    async def test_leading_junk_does_not_reach_the_agent(self):
        client = FakeClient()
        await DialogRouter(client, "app")("., what's up? All good?")
        assert [d[0] if isinstance(d, tuple) else d for d in client.dispatched] == ["what's up? All good?"]


def _slow_thinking(s, tl) -> None:
    """发帧之前先问一次 task-server：「在想」那次问得慢，「在听」那次问得快。"""

    async def on_call_state(active, phase):
        await asyncio.sleep(0.02 if phase == "thinking" else 0)
        tl.items.append(("phase", phase))

    s._on_call_state = on_call_state


async def _nothing(text):
    return None


class TestCall:
    async def test_a_final_with_no_reply_and_no_task_goes_back_to_listening(self):
        """「在想」那一帧发得慢，也不许落在「在听」后面——落在后面手机就一直停在「在想」。"""
        tl = Timeline()
        s, conn, _ = _text_call(tl, responder=_nothing)
        _slow_thinking(s, tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _until(lambda: tl.phases()[-1:] == ["listening"])
        conn.push(UtteranceStart("n1"))
        _say(conn, "n1", final="don't hang up")
        await _until(lambda: "thinking" in tl.phases())
        await asyncio.sleep(0.04)
        assert tl.phases()[-1] == "listening"
        conn.close()
        await run

    async def test_a_cancelled_state_frame_is_sent_again(self):
        tl = Timeline()
        s, conn, _ = _text_call(tl, responder=_nothing)
        _slow_thinking(s, tl)
        s._call_active = True
        s._acting = 1
        first = asyncio.create_task(s._publish_call_state())
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert tl.phases() == []
        await s._publish_call_state()
        assert tl.phases() == ["thinking"]

    @pytest.mark.parametrize("junk", [".....", "。", ""])
    async def test_junk_is_silent_and_the_next_sentence_works(self, junk):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, _ = _text_call(tl, responder=responder)
        _slow_thinking(s, tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _until(lambda: tl.phases()[-1:] == ["listening"])
        conn.push(UtteranceStart("j1"))
        _say(conn, "j1", "....", final=junk)
        await _until(lambda: "thinking" in tl.phases())
        await asyncio.sleep(0.04)
        assert tl.phases()[-1] == "listening"
        assert asked == []
        assert "say_start" not in tl.kinds()
        conn.push(UtteranceStart("j2"))
        _say(conn, "j2", final="看下磁盘")
        await _until(lambda: asked == ["看下磁盘"])
        conn.close()
        await run

    async def test_junk_right_before_hanging_up_is_silent(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, _ = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(UtteranceStart("h1"))
        _say(conn, "h1", final=".....")
        conn.push(CallEnd())
        await asyncio.sleep(0.03)
        assert asked == [] and "say_start" not in tl.kinds()
        conn.close()
        await run


class TestPushToTalk:
    async def test_junk_while_holding_is_silent(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, _ = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        _say(conn, "p1", final="...")
        conn.push(TalkEnd())
        await asyncio.sleep(0.03)
        assert asked == [] and "say_start" not in tl.kinds()
        assert s._ptt_flush is None, "不用干等兜底"
        conn.close()
        await run


async def test_junk_from_the_cloud_recogniser_is_ignored_too():
    asked, responder = _asker("收到。")
    asr = ScriptedAsr()
    s = _session(ScriptedTransport(), asr=asr, tts=FakeTts(), vad=None, greeting="", responder=responder)
    await s._on_transcript(Transcript(text="。", definite=True))
    assert asked == []
