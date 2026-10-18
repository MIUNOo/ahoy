# SPDX-License-Identifier: AGPL-3.0-only
"""带内错误：永久性的必须当场停下来，而不是刷满硬盘。

2026-09-17 的事故现场：用户的火山 ASR 终身音频配额耗尽，服务端从此对**每一片**
上行音频回一条 ``[45000292] quota exceeded for types: audio_duration_lifetime``。
当时 `_read_loop` 对错误帧的处理是 `log.warning` + `continue` —— 记一条、接着
送下一片、再记一条，来回刷了十个多小时：371409 行日志、73MB 文件，此刻还在
每秒几十条地涨。

**MAX_RECONNECTS 那道闸全程没参与**：它守的是 `_reconnect()`，而 `_reconnect()`
只在 `self._ws is None`（连接真断了）时被调用。那天连接一直是好的，日志里
「ASR 连接已断，重连」一条都没有。闸挂错了地方，所以这组测试钉的是**带内**
这条路。
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

import pytest
from structlog.testing import capture_logs

from voice_gateway.asr import (
    MAX_INBAND_ERRORS,
    AsrFatalError,
    AsrHealth,
    AsrSession,
    asr_provider_label,
    is_permanent_error,
    user_message_for,
)
from voice_gateway.volc_protocol import Credentials, MessageType

QUOTA_DETAIL = '{"error":"quota exceeded for types: audio_duration_lifetime"}'


def error_frame(code: int, detail: str) -> bytes:
    """拼一帧服务端的 ERROR_RESPONSE。

    错误帧在头与载荷长度之间多一个 4 字节错误码，见 `volc_protocol.parse`。
    """
    body = detail.encode("utf-8")
    return (
        bytes([0x11, (MessageType.ERROR_RESPONSE << 4) | 0x00, 0x10, 0x00])
        + struct.pack(">I", code)
        + struct.pack(">I", len(body))
        + body
    )


class FeedingSocket:
    """一条**健康**的连接，只不过服务端一直在回错误帧。

    「健康」是重点：`_ws` 始终不是 None，所以重连那条路根本不会被走到 ——
    这正是事故当天的形状。
    """

    def __init__(self, frames: list[bytes]) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._frames = list(frames)

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for frame in self._frames:
            yield frame
        # 帧发完了连接依然开着 —— 真实服务就是这样，不会因为报错就挂断。
        await asyncio.sleep(3600)


@pytest.fixture
def session():
    return AsrSession(Credentials("app", "token", "res"))


class TestClassification:
    """哪些错误重试有意义，哪些再试一万次也一样。"""

    def test_quota_exhaustion_is_permanent(self):
        assert is_permanent_error(45000292, QUOTA_DETAIL) is True

    def test_quota_is_permanent_even_under_an_unknown_code(self):
        """认字不认码：换个没见过的码，只要说的是配额，照样是永久。"""
        assert is_permanent_error(49999999, QUOTA_DETAIL) is True

    def test_idle_timeout_is_transient(self):
        """45000081 是「久不送包，会话被判结束」——重建一条接着说就好。"""
        assert is_permanent_error(45000081, "waiting next packet timeout") is False

    def test_server_side_codes_are_transient(self):
        """55xxxxxx 推断为服务端侧，过会儿可能就好了。"""
        assert is_permanent_error(55000031, "server busy") is False

    def test_an_unknown_client_side_code_is_permanent(self):
        """拿不准就当永久。宁可多停一次，也不要再烧出一个十小时。"""
        assert is_permanent_error(45009999, "something new") is True

    def test_a_missing_code_is_permanent(self):
        assert is_permanent_error(None, "") is True


class TestUserMessage:
    """送到 App 上的必须是人话，而且要能指导行动。"""

    def test_quota_message_points_at_the_console(self):
        message = user_message_for(45000292, QUOTA_DETAIL)
        assert "额度" in message
        assert "火山引擎" in message

    def test_the_english_原文_never_reaches_the_user(self):
        """仓库里已经有一笔「英文 API 错误被 TTS 念出来」的技术债。

        这条新错误不许掉进同一个坑：送出去的那句话里不能有英文原文的影子。
        """
        message = user_message_for(45000292, QUOTA_DETAIL)
        assert "quota" not in message.lower()
        assert "exceeded" not in message.lower()

    def test_an_unknown_error_still_says_something_useful(self):
        message = user_message_for(45009999, "boom")
        assert "45009999" in message
        assert "boom" not in message


class TestPermanentErrorStops:
    async def test_the_read_loop_stops_on_a_permanent_error(self, session):
        """撞上配额耗尽：读循环当场结束，不再回来要下一帧。"""
        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)] * 50)
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        assert isinstance(session.fatal, AsrFatalError)
        assert session.fatal.code == 45000292
        # 50 帧摆在那儿，只该消化第一帧就收手
        assert session._inband_errors == 1

    async def test_a_permanent_error_ends_the_result_stream(self, session):
        """结果流必须收掉，否则上层会永远等一个再也不会来的定稿。"""
        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)])
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        collected = [t async for t in session.results()]
        assert collected == []

    async def test_nothing_more_is_sent_after_a_permanent_error(self, session):
        """"立刻停止重试，不要再发一个字节"——这条得是真的。"""
        socket = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)])
        session._ws = socket
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        sent_before = len(socket.sent)
        session._ws = socket
        await session.feed(b"\x01" * 4096)
        await session.feed(b"\x01" * 4096)
        assert len(socket.sent) == sent_before

    async def test_a_permanent_error_never_reconnects(self, session, monkeypatch):
        attempts: list[int] = []

        async def fake_connect():
            attempts.append(1)

        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)])
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        monkeypatch.setattr(session, "connect", fake_connect)
        session._ws = None
        await session._reconnect()
        assert attempts == []

    async def test_the_user_is_told_in_chinese(self):
        """埋在日志里等于没有：必须有人被叫醒，而且说的是人话。"""
        told: list[AsrFatalError] = []

        async def on_fatal(error: AsrFatalError) -> None:
            told.append(error)

        session = AsrSession(Credentials("a", "b", "c"), on_fatal=on_fatal)
        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)])
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        assert len(told) == 1
        assert "额度" in told[0].user_message

    async def test_the_same_error_is_not_logged_hundreds_of_thousands_of_times(
        self, session
    ):
        """这条就是 73MB 那个日志文件的墓志铭。"""
        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)] * 500)
        with capture_logs() as logs:
            await asyncio.wait_for(session._read_loop(), timeout=1.0)

        complaints = [e for e in logs if "永久性错误" in e["event"]]
        assert len(complaints) == 1
        assert complaints[0]["log_level"] == "error"


class TestTransientErrorsStillHaveACeiling:
    async def test_a_transient_error_does_not_stop_the_loop_at_once(self, session):
        session._ws = FeedingSocket([error_frame(45000081, "idle timeout")])
        with pytest.raises(asyncio.TimeoutError):
            # 没有致命错误，读循环会一直挂在那条还开着的连接上
            await asyncio.wait_for(session._read_loop(), timeout=0.05)
        assert session.fatal is None

    async def test_repeating_transient_errors_eventually_give_up(self, session):
        """分类表不可能穷尽火山的错误码，所以必须有个兜底让它停下来。"""
        session._ws = FeedingSocket(
            [error_frame(45000081, "idle timeout")] * (MAX_INBAND_ERRORS + 10)
        )
        await asyncio.wait_for(session._read_loop(), timeout=1.0)

        assert session.fatal is not None
        assert session._inband_errors == MAX_INBAND_ERRORS

    async def test_a_repeated_transient_error_is_logged_once(self, session):
        session._ws = FeedingSocket(
            [error_frame(45000081, "idle timeout")] * (MAX_INBAND_ERRORS + 10)
        )
        with capture_logs() as logs:
            await asyncio.wait_for(session._read_loop(), timeout=1.0)

        first = [e for e in logs if "判为临时" in e["event"]]
        assert len(first) == 1


class TestHealthForTheConsole:
    """Mac 控制台「语音识别 正常/异常」的判据（2026-09-24）。"""

    def test_never_used_is_unknown_not_ok(self):
        """App 路径空闲时不开 ASR 请求，没证据说它好，就不说它好。"""
        assert AsrHealth().snapshot()["state"] == "unknown"

    def test_a_permanent_error_makes_it_an_error_with_the_human_message(self):
        health = AsrHealth()
        health.note_ok(now=100.0)
        health.note_fatal(AsrFatalError(45000292, QUOTA_DETAIL), now=200.0)
        snap = health.snapshot()
        assert snap["state"] == "error"
        assert "额度" in snap["error"]
        assert "quota" not in snap["error"].lower()
        assert snap["error_at"] == 200

    def test_a_later_success_clears_it(self):
        """充值之后重新连上、识别出一句，控制台自己变回正常，不用重启网关。"""
        health = AsrHealth()
        health.note_fatal(AsrFatalError(45000292, QUOTA_DETAIL), now=200.0)
        health.note_ok(now=300.0)
        snap = health.snapshot()
        assert snap["state"] == "ok"
        # 恢复了就不再挂着旧错误
        assert snap["error"] is None
        assert snap["error_at"] is None

    def test_the_provider_comes_from_the_resource_id(self):
        assert asr_provider_label("volc.seedasr.sauc.duration") == "豆包 2.0"
        assert asr_provider_label("volc.seedasr.sauc.concurrent") == "豆包 2.0"
        assert asr_provider_label("volc.bigasr.sauc.duration") == "豆包 1.0"
        # 认不出就不写，不瞎猜
        assert asr_provider_label("something.else") is None
        assert AsrHealth("something.else").snapshot()["provider"] is None

    async def test_the_read_loop_records_a_permanent_error(self):
        health = AsrHealth()
        session = AsrSession(Credentials("a", "b", "c"), health=health)
        session._ws = FeedingSocket([error_frame(45000292, QUOTA_DETAIL)])
        await asyncio.wait_for(session._read_loop(), timeout=1.0)
        assert health.state == "error"

    async def test_the_inband_error_cap_also_counts_as_an_error(self):
        health = AsrHealth()
        session = AsrSession(Credentials("a", "b", "c"), health=health)
        session._ws = FeedingSocket(
            [error_frame(55000031, "server busy")] * (MAX_INBAND_ERRORS + 5)
        )
        await asyncio.wait_for(session._read_loop(), timeout=1.0)
        assert health.state == "error"

    async def test_a_normal_response_records_ok(self):
        health = AsrHealth()
        session = AsrSession(Credentials("a", "b", "c"), health=health)
        # FULL_SERVER_RESPONSE：头 + 序列号 + 长度 + JSON（不压缩）
        body = b'{"result": {"text": ""}}'
        frame = (
            bytes([0x11, (MessageType.FULL_SERVER_RESPONSE << 4) | 0x01, 0x10, 0x00])
            + struct.pack(">i", 1)
            + struct.pack(">I", len(body))
            + body
        )
        session._ws = FeedingSocket([frame])
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(session._read_loop(), timeout=0.2)
        assert health.state == "ok"
