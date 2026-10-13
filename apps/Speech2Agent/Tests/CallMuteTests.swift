import XCTest

/// 2026-10-13：持续通话里的临时静音（`CallMuteState` / `UplinkMuteGate` / `mute` 帧）。
final class CallMuteTests: XCTestCase {
    // ── 帧 ──────────────────────────────────────────

    func testMuteFrameEncoding() throws {
        XCTAssertEqual(try ClientFrame.mute(muted: true).jsonString(), #"{"muted":true,"type":"mute"}"#)
        XCTAssertEqual(try ClientFrame.mute(muted: false).jsonString(), #"{"muted":false,"type":"mute"}"#)
        XCTAssertEqual(ClientFrame.mute(muted: true).kindForLog, "mute")
    }

    func testCallStateCarriesCapabilities() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"call_state","active":true,"phase":"listening","capabilities":["mute"]}"#),
            .callState(active: true, phase: .listening, capabilities: ["mute"])
        )
        // 老网关不带：nil，不是空数组。
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"call_state","active":true,"phase":"listening"}"#),
            .callState(active: true, phase: .listening, capabilities: nil)
        )
    }

    func testSendsMuteFrameOnlyWhenTheGatewayMayKnowIt() {
        XCTAssertTrue(GatewayCallCapabilities.sendsMuteFrame(nil), "还没听网关说过：发")
        XCTAssertTrue(GatewayCallCapabilities.sendsMuteFrame(["mute"]))
        XCTAssertFalse(GatewayCallCapabilities.sendsMuteFrame([]), "老网关：不发（手机照样停发音频）")
    }

    // ── 状态机 ──────────────────────────────────────

    func testMuteAndUnmute() {
        var state = CallMuteState()
        XCTAssertFalse(state.muted)
        XCTAssertTrue(state.sendsAudio)
        XCTAssertTrue(state.setMuted(true))
        XCTAssertTrue(state.muted)
        XCTAssertFalse(state.sendsAudio, "静音：一帧都不送")
        XCTAssertFalse(state.setMuted(true), "没变就不算变（不重发帧）")
        XCTAssertTrue(state.setMuted(false))
        XCTAssertTrue(state.sendsAudio)
    }

    func testHoldingTalkWhileMutedTransmitsThenMutesAgain() {
        var state = CallMuteState()
        state.setMuted(true)
        state.talkPressed()
        XCTAssertTrue(state.muted, "按住不改静音本身")
        XCTAssertTrue(state.sendsAudio, "按住是明确的意图：照送")
        state.talkReleased()
        XCTAssertFalse(state.sendsAudio, "松手回到静音")
    }

    func testUnmutingWhileHoldingKeepsSending() {
        var state = CallMuteState()
        state.setMuted(true)
        state.talkPressed()
        state.setMuted(false)
        state.talkReleased()
        XCTAssertTrue(state.sendsAudio)
    }

    func testResetOnHangUpOrNewCall() {
        var state = CallMuteState()
        state.setMuted(true)
        state.talkPressed()
        state.reset()
        XCTAssertEqual(state, CallMuteState())
        XCTAssertFalse(state.muted)
        XCTAssertTrue(state.sendsAudio)
    }

    // ── 界面上的字 ──────────────────────────────────

    func testMutedTexts() {
        XCTAssertEqual(CallMuteState.statusText, "已静音 · 点击恢复")
        XCTAssertEqual(CallMuteState.barText(elapsedSeconds: 192), "● 已静音 · 点击恢复 · 03:12")
        var state = CallMuteState()
        XCTAssertEqual(state.iconName, "mic.fill")
        XCTAssertEqual(state.accessibilityLabel, "静音")
        state.setMuted(true)
        XCTAssertEqual(state.iconName, "mic.slash.fill")
        XCTAssertEqual(state.accessibilityLabel, "取消静音")
    }

    func testMeterShowsMutedInsteadOfDecibels() {
        var state = CallMuteState()
        let live = "已送出 120 帧 · 此刻 -32 dBFS"
        XCTAssertEqual(state.meter(live: live), live)
        state.setMuted(true)
        XCTAssertEqual(state.meter(live: live), CallMuteState.meterText)
        XCTAssertFalse(state.meter(live: live).contains("dB"))
        state.talkPressed()
        XCTAssertEqual(state.meter(live: live), live, "按住时真在送：照常显示音量")
    }

    // ── 上行闸 ──────────────────────────────────────

    func testUplinkGateDropsAndCounts() {
        let gate = UplinkMuteGate()
        XCTAssertTrue(gate.admit())
        gate.set(sending: false)
        XCTAssertFalse(gate.isSending)
        XCTAssertFalse(gate.admit())
        XCTAssertFalse(gate.admit())
        XCTAssertEqual(gate.takeDropped(), 2)
        XCTAssertEqual(gate.takeDropped(), 0, "读完清零")
        gate.set(sending: true)
        XCTAssertTrue(gate.admit())
    }

    // ── 右边那个按钮 ────────────────────────────────

    func testTalkButtonInCallWhileMuted() {
        let idleMuted = CallButtons.talkButton(
            inCall: true, agent: .idle, isTalking: false, canTalk: true, authorized: true, muted: true
        )
        XCTAssertTrue(idleMuted.enabled, "静音时想说一句只能按住")
        XCTAssertEqual(idleMuted.label, "按住说话")
        XCTAssertEqual(idleMuted.tint, .normal)

        let idle = CallButtons.talkButton(
            inCall: true, agent: .idle, isTalking: false, canTalk: true, authorized: true
        )
        XCTAssertFalse(idle.enabled, "不静音时照旧灰掉（门在服务端）")
        XCTAssertEqual(idle.label, "通话中")

        let working = CallButtons.talkButton(
            inCall: true, agent: .working, isTalking: false, canTalk: true, authorized: true, muted: true
        )
        XCTAssertEqual(working.label, "按住打断")
        XCTAssertTrue(working.interrupts)

        // 不在通话里：静音参数不起作用（也不会被传进来）。
        let outside = CallButtons.talkButton(
            inCall: false, agent: .idle, isTalking: false, canTalk: true, authorized: true
        )
        XCTAssertEqual(outside.label, "按住说话")
    }
}
