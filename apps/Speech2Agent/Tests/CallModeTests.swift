import XCTest

/// 2026-09-28：iOS「通话派活」里能脱离 CallKit 验的判断。
final class CallModeTests: XCTestCase {
    // ── 帧 ──────────────────────────────────────────

    func testCallStartAndEndFrames() throws {
        XCTAssertEqual(try ClientFrame.callStart(greet: true).jsonString(), #"{"greet":true,"type":"call_start"}"#)
        XCTAssertEqual(try ClientFrame.callStart(greet: false).jsonString(), #"{"greet":false,"type":"call_start"}"#)
        XCTAssertEqual(try ClientFrame.callEnd.jsonString(), #"{"type":"call_end"}"#)
    }

    func testCallStateFrame() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"call_state","active":true,"phase":"speaking"}"#),
            .callState(active: true, phase: .speaking)
        )
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"call_state","active":false,"phase":"???"}"#),
            .callState(active: false, phase: .listening)
        )
    }

    // ── 状态栏 ──────────────────────────────────────

    func testPhaseLabels() {
        XCTAssertEqual(CallPhase.listening.label, "在听你说")
        XCTAssertEqual(CallPhase.thinking.label, "在想")
        XCTAssertEqual(CallPhase.speaking.label, "agent 在说")
    }

    func testBarText() {
        XCTAssertEqual(CallBar.text(phase: .listening, elapsedSeconds: 192), "● 在听你说 · 03:12")
        XCTAssertEqual(CallBar.clock(seconds: 0), "00:00")
        XCTAssertEqual(CallBar.clock(seconds: 3792), "1:03:12")
        XCTAssertEqual(CallBar.clock(seconds: -5), "00:00")
    }

    // ── 两个按钮 ────────────────────────────────────

    func testTalkIsDisabledDuringACall() {
        XCTAssertTrue(CallButtons.talkEnabled(canTalk: true, inCall: false))
        XCTAssertFalse(CallButtons.talkEnabled(canTalk: true, inCall: true))
        XCTAssertFalse(CallButtons.talkEnabled(canTalk: false, inCall: false))
        XCTAssertEqual(
            CallButtons.talkLabel(inCall: true, isTalking: false, canTalk: true, authorized: true), "通话中"
        )
        XCTAssertEqual(
            CallButtons.talkLabel(inCall: false, isTalking: false, canTalk: true, authorized: true), "按住说话"
        )
        XCTAssertEqual(
            CallButtons.talkLabel(inCall: false, isTalking: true, canTalk: true, authorized: true), "松开结束"
        )
        XCTAssertEqual(
            CallButtons.talkLabel(inCall: false, isTalking: false, canTalk: false, authorized: false), "麦克风未授权"
        )
    }

    func testCallButton() {
        XCTAssertTrue(CallButtons.callEnabled(inCall: false, connected: true, canTalk: true, isTalking: false))
        XCTAssertFalse(CallButtons.callEnabled(inCall: false, connected: false, canTalk: true, isTalking: false))
        XCTAssertFalse(CallButtons.callEnabled(inCall: false, connected: true, canTalk: false, isTalking: false))
        XCTAssertFalse(CallButtons.callEnabled(inCall: false, connected: true, canTalk: true, isTalking: true))
        // 挂断永远能按，连接断了也要能挂。
        XCTAssertTrue(CallButtons.callEnabled(inCall: true, connected: false, canTalk: false, isTalking: false))
        XCTAssertEqual(CallButtons.callLabel(inCall: false), "通话派活")
        XCTAssertEqual(CallButtons.callLabel(inCall: true), "挂断")
    }

    // ── 拨号键 ──────────────────────────────────────

    func testDtmfMapsToTheSameHotkeysAsDialogPy() {
        XCTAssertEqual(CallDtmf.route("1", choicePending: false), .hotkey(.approve))
        XCTAssertEqual(CallDtmf.route("2", choicePending: false), .hotkey(.deny))
        XCTAssertEqual(CallDtmf.route("3", choicePending: false), .hotkey(.status))
        XCTAssertEqual(CallDtmf.route("5", choicePending: false), .hotkey(.auto))
        XCTAssertEqual(CallDtmf.route("0", choicePending: false), .hotkey(.repeatLast))
    }

    func testPlanKeyAndOthersAreNotBound() {
        XCTAssertEqual(CallDtmf.route("4", choicePending: false), .ignored)
        XCTAssertEqual(CallDtmf.route("7", choicePending: false), .ignored)
        XCTAssertEqual(CallDtmf.route("*", choicePending: false), .ignored)
        XCTAssertEqual(CallDtmf.route("#", choicePending: false), .ignored)
    }

    func testChoiceTakesOverOneToFour() {
        XCTAssertEqual(CallDtmf.route("1", choicePending: true), .choice(1))
        XCTAssertEqual(CallDtmf.route("4", choicePending: true), .choice(4))
        XCTAssertEqual(CallDtmf.route("5", choicePending: true), .hotkey(.auto))
        XCTAssertEqual(CallDtmf.route("0", choicePending: true), .hotkey(.repeatLast))
    }

    func testSeveralDigitsAtOnce() {
        XCTAssertEqual(CallDtmf.routes("13", choicePending: false), [.hotkey(.approve), .hotkey(.status)])
    }

    // ── 空闲自动挂断 ────────────────────────────────

    func testIdleHangUpAfterTenMinutes() {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        var clock = CallIdleClock(startedAt: t0)
        XCTAssertFalse(clock.shouldHangUp(now: t0.addingTimeInterval(599), agentBusy: false, limitMinutes: 10))
        XCTAssertTrue(clock.shouldHangUp(now: t0.addingTimeInterval(600), agentBusy: false, limitMinutes: 10))
    }

    func testSpeakingResetsTheClock() {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        var clock = CallIdleClock(startedAt: t0)
        clock.note(t0.addingTimeInterval(500))
        XCTAssertFalse(clock.shouldHangUp(now: t0.addingTimeInterval(900), agentBusy: false, limitMinutes: 10))
        XCTAssertTrue(clock.shouldHangUp(now: t0.addingTimeInterval(1100), agentBusy: false, limitMinutes: 10))
    }

    func testAgentWorkingNeverHangsUpAndRestartsTheCount() {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        var clock = CallIdleClock(startedAt: t0)
        XCTAssertFalse(clock.shouldHangUp(now: t0.addingTimeInterval(3600), agentBusy: true, limitMinutes: 10))
        // 干完活之后重新数满 10 分钟。
        XCTAssertFalse(clock.shouldHangUp(now: t0.addingTimeInterval(3600 + 599), agentBusy: false, limitMinutes: 10))
        XCTAssertTrue(clock.shouldHangUp(now: t0.addingTimeInterval(3600 + 600), agentBusy: false, limitMinutes: 10))
    }

    func testZeroMeansNever() {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        var clock = CallIdleClock(startedAt: t0)
        XCTAssertFalse(clock.shouldHangUp(now: t0.addingTimeInterval(86_400), agentBusy: false, limitMinutes: 0))
    }

    func testClockNeverGoesBackwards() {
        let t0 = Date(timeIntervalSince1970: 1_000_000)
        var clock = CallIdleClock(startedAt: t0)
        clock.note(t0.addingTimeInterval(-100))
        XCTAssertEqual(clock.lastActivity, t0)
    }

    func testDefaultIsTenMinutes() {
        XCTAssertEqual(CallIdleClock.defaultMinutes, 10)
    }
}
