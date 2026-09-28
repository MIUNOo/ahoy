import XCTest

/// agent 干活时关语音，按住才能打断（2026-09-28 用户拍板）。
///
/// 右边那个按钮在「通话中 / 不在通话」×「空闲 / 干活 / 等你」六格里各长什么样，
/// 以及那一帧 `talk_interrupt`。门本身在网关（`gate.voice_gate_open`）。
final class TalkInterruptTests: XCTestCase {
    private func button(
        inCall: Bool, agent: AgentActivity, isTalking: Bool = false, canTalk: Bool = true
    ) -> TalkButtonState {
        CallButtons.talkButton(inCall: inCall, agent: agent, isTalking: isTalking, canTalk: canTalk, authorized: true)
    }

    // ── 按钮六格 ────────────────────────────────────

    func testNotInCall() {
        XCTAssertEqual(
            button(inCall: false, agent: .idle),
            TalkButtonState(label: "按住说话", enabled: true, tint: .normal, interrupts: false)
        )
        XCTAssertEqual(
            button(inCall: false, agent: .working),
            TalkButtonState(label: "按住打断", enabled: true, tint: .interrupt, interrupts: true),
            "不在通话里、agent 在干活：按住说话同样打断"
        )
        XCTAssertEqual(
            button(inCall: false, agent: .waiting),
            TalkButtonState(label: "按住说话", enabled: true, tint: .normal, interrupts: false),
            "等你的时候就是回答它，不是打断"
        )
    }

    func testInCall() {
        XCTAssertEqual(
            button(inCall: true, agent: .idle),
            TalkButtonState(label: "通话中", enabled: false, tint: .off, interrupts: false)
        )
        XCTAssertEqual(
            button(inCall: true, agent: .working),
            TalkButtonState(label: "按住打断", enabled: true, tint: .interrupt, interrupts: true),
            "通话里 agent 在干活：灰色「通话中」变成橙色「按住打断」"
        )
        XCTAssertEqual(
            button(inCall: true, agent: .waiting),
            TalkButtonState(label: "通话中", enabled: false, tint: .off, interrupts: false),
            "等你的时候门开着，直接开口"
        )
    }

    func testHoldingIsRedWhateverTheMode() {
        let held = button(inCall: true, agent: .working, isTalking: true)
        XCTAssertEqual(held.label, "松开结束")
        XCTAssertEqual(held.tint, .talking)
        XCTAssertTrue(held.enabled)
        XCTAssertEqual(button(inCall: false, agent: .idle, isTalking: true).tint, .talking)
    }

    func testMicrophoneTroubleWins() {
        let dead = CallButtons.talkButton(inCall: false, agent: .working, isTalking: false, canTalk: false, authorized: false)
        XCTAssertEqual(dead.label, "麦克风未授权")
        XCTAssertFalse(dead.enabled)
        XCTAssertFalse(dead.interrupts)
        XCTAssertEqual(button(inCall: true, agent: .working, canTalk: false).label, "通话中")
    }

    // ── 会话状态 → 三档 ──────────────────────────────

    func testAgentActivityFromSessionStatus() {
        XCTAssertEqual(AgentActivity(sessionStatus: "running"), .working)
        XCTAssertEqual(AgentActivity(sessionStatus: "waiting"), .waiting)
        XCTAssertEqual(AgentActivity(sessionStatus: "idle"), .idle)
        XCTAssertEqual(AgentActivity(sessionStatus: nil), .idle)
        XCTAssertEqual(AgentActivity(sessionStatus: "???"), .idle)
    }

    // ── 状态栏 ──────────────────────────────────────

    func testWorkingBar() {
        XCTAssertEqual(CallPhase.working.label, "agent 在干活 · 语音已关")
        XCTAssertEqual(CallBar.text(phase: .working, elapsedSeconds: 5), "● agent 在干活 · 语音已关 · 00:05")
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"call_state","active":true,"phase":"working"}"#),
            .callState(active: true, phase: .working)
        )
    }

    /// 服务端的 call_state 可能比 session_event 晚一拍：App 看得到的会话状态兜一下。
    func testShownPhaseFollowsTheAgent() {
        XCTAssertEqual(CallPhase.shown(wire: .listening, agent: .working), .working)
        XCTAssertEqual(CallPhase.shown(wire: .working, agent: .idle), .listening)
        XCTAssertEqual(CallPhase.shown(wire: .working, agent: .working), .working)
        XCTAssertEqual(CallPhase.shown(wire: .speaking, agent: .working), .speaking, "agent 在说就是在说")
        XCTAssertEqual(CallPhase.shown(wire: .thinking, agent: .idle), .thinking)
    }

    // ── 帧 ──────────────────────────────────────────

    func testTalkInterruptFrame() throws {
        XCTAssertEqual(try ClientFrame.talkInterrupt.jsonString(), #"{"type":"talk_interrupt"}"#)
        XCTAssertEqual(ClientFrame.talkInterrupt.kindForLog, "talk_interrupt")
    }
}
