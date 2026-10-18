// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-30：会话页「自动」切换按钮。按用户实际操作的顺序驱动
/// `AutoApproveToggle` + 解码真实的服务端帧，每一步断言按钮样子 == 服务端真值。
final class AutoApproveTests: XCTestCase {
    /// 一台假的「服务端」：按 5 就翻转开关，然后按网关的规矩回一帧 `auto_state`。
    private struct FakeServer {
        var enabled = false
        /// 这一下网关那头失败了（开关没切），但回执照样按真值发。
        var failNext = false

        mutating func pressFive() -> String {
            if failNext { failNext = false } else { enabled.toggle() }
            return #"{"type":"auto_state","enabled":\#(enabled)}"#
        }

        func callState(phase: String) -> String {
            #"{"type":"call_state","active":true,"phase":"\#(phase)","auto_approve":\#(enabled)}"#
        }
    }

    /// 把一帧服务端文本喂给按钮，和 `AppModel.handle` 一样的分流。
    @discardableResult
    private func deliver(_ text: String, to toggle: inout AutoApproveToggle) -> AutoApproveToggle.Outcome {
        switch ServerFrame.decode(text) {
        case .autoState(let enabled)?:
            return toggle.serverSays(enabled, resolvesPress: true)
        case .callState(let active, _, let auto, _)?:
            if active, let auto { return toggle.serverSays(auto, resolvesPress: false) }
            return .none
        default:
            XCTFail("认不出的帧：\(text)")
            return .none
        }
    }

    func testFrameDecodes() {
        XCTAssertEqual(ServerFrame.decode(#"{"type":"auto_state","enabled":true}"#), .autoState(enabled: true))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"auto_state","enabled":false}"#), .autoState(enabled: false))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"auto_state"}"#), .autoState(enabled: false))
    }

    /// 连上 → 服务端报「关」→ 连按 6 次（每次等回执）：每一步按钮都等于服务端真值，
    /// 回执之前按钮先按用户的意思画、而且锁住不收第二下。
    func testRapidTogglingAlwaysMatchesTheServer() {
        var server = FakeServer()
        var toggle = AutoApproveToggle()
        XCTAssertFalse(toggle.isOn, "还没听服务端说过：画成关")
        XCTAssertNil(toggle.badgeValue, "没听服务端说过就不显示小标记")

        deliver(#"{"type":"auto_state","enabled":false}"#, to: &toggle)  // 连上时那一帧
        XCTAssertEqual(toggle.truth, false)

        var now: TimeInterval = 100
        for round in 1...6 {
            let before = server.enabled
            XCTAssertEqual(toggle.press(now: now), .send, "第 \(round) 下该发")
            XCTAssertEqual(toggle.isOn, !before, "按下去先按用户的意思画")
            XCTAssertTrue(toggle.isBusy)
            XCTAssertEqual(toggle.press(now: now + 0.05), .none, "等回执时第二下不发")
            let reply = server.pressFive()
            XCTAssertEqual(deliver(reply, to: &toggle), .confirmed(server.enabled))
            XCTAssertEqual(toggle.isOn, server.enabled, "第 \(round) 下之后按钮 == 服务端")
            XCTAssertEqual(toggle.badgeValue, server.enabled, "状态栏小标记和按钮同源")
            XCTAssertFalse(toggle.isBusy)
            now += 0.3
        }
        XCTAssertFalse(server.enabled, "按了偶数次，回到关")
    }

    /// 网关那头这一下没切成（比如 task-server 报错）：回执带的还是旧值 → 弹回 + 横幅。
    func testFailedToggleSnapsBackWithABanner() {
        var server = FakeServer(enabled: true)
        var toggle = AutoApproveToggle()
        deliver(#"{"type":"auto_state","enabled":true}"#, to: &toggle)
        XCTAssertTrue(toggle.isOn)

        _ = toggle.press(now: 1)
        XCTAssertFalse(toggle.isOn, "先画成关")
        server.failNext = true
        let outcome = deliver(server.pressFive(), to: &toggle)
        XCTAssertEqual(outcome, .failed(AutoApproveToggle.failureText(now: true)))
        XCTAssertTrue(toggle.isOn, "没切成：弹回服务端的真实状态（开）")
        XCTAssertTrue(server.enabled)
    }

    /// 通话里：状态栏因为别的事变了，排在按 5 前面的那帧 `call_state` 带着旧值——
    /// 不能拿它判「没切成」；按 5 之后的 `auto_state` 才算回执。
    func testStaleCallStateDuringAPressIsNotAFailure() {
        var server = FakeServer()
        var toggle = AutoApproveToggle()
        deliver(server.callState(phase: "listening"), to: &toggle)
        XCTAssertEqual(toggle.truth, false)

        _ = toggle.press(now: 10)
        // agent 状态变了（speaking → working 之类），网关发的状态帧还是切之前的值
        XCTAssertEqual(deliver(server.callState(phase: "speaking"), to: &toggle), .none)
        XCTAssertTrue(toggle.isOn, "还在等回执：保持用户按下的样子")
        XCTAssertTrue(toggle.isBusy)
        XCTAssertEqual(deliver(server.pressFive(), to: &toggle), .confirmed(true))
        // 之后每一帧状态都带真值
        for phase in ["working", "waiting", "speaking", "listening"] {
            deliver(server.callState(phase: phase), to: &toggle)
            XCTAssertTrue(toggle.isOn, "\(phase)：按钮 == 服务端")
        }
    }

    /// 别处（通话里按拨号键 5、别的设备、SIP 电话）切了开关：task-server 的 mode 事件
    /// 被网关翻成 `auto_state` 推过来，按钮没按过也跟着变。
    func testSomebodyElseTogglingMovesTheButton() {
        var toggle = AutoApproveToggle()
        deliver(#"{"type":"auto_state","enabled":false}"#, to: &toggle)
        deliver(#"{"type":"auto_state","enabled":true}"#, to: &toggle)
        XCTAssertTrue(toggle.isOn)
        XCTAssertFalse(toggle.isBusy)
        deliver(#"{"type":"auto_state","enabled":false}"#, to: &toggle)
        XCTAssertFalse(toggle.isOn)
    }

    /// 通话挂断之后按钮不清空（以前 `callAutoApprove = nil`，挂了标记就没了）。
    func testStateSurvivesTheEndOfACall() {
        var toggle = AutoApproveToggle()
        deliver(#"{"type":"call_state","active":true,"phase":"listening","auto_approve":true}"#, to: &toggle)
        XCTAssertTrue(toggle.isOn)
        deliver(#"{"type":"call_state","active":false,"phase":"listening"}"#, to: &toggle)
        XCTAssertTrue(toggle.isOn, "通话结束不改开关")
        XCTAssertEqual(toggle.badgeValue, true)
    }

    /// 回执一直不来（老网关、帧丢了）：到点弹回最后一次听到的真值，并说清楚。
    func testNoReplyTimesOutBackToTheTruth() {
        var toggle = AutoApproveToggle()
        deliver(#"{"type":"auto_state","enabled":false}"#, to: &toggle)
        _ = toggle.press(now: 0)
        XCTAssertEqual(toggle.tick(now: AutoApproveToggle.replyTimeout - 0.1), .none)
        XCTAssertTrue(toggle.isOn)
        guard case .failed(let text) = toggle.tick(now: AutoApproveToggle.replyTimeout) else {
            return XCTFail("到点该放弃")
        }
        XCTAssertTrue(text.contains("关着"), text)
        XCTAssertFalse(toggle.isOn)
        XCTAssertEqual(toggle.press(now: 20), .send, "放弃之后可以再按")
    }

    /// 断线：等回执的那一下作废，按钮弹回真值；重连后服务端再发一帧照常。
    func testDisconnectDropsThePendingPress() {
        var toggle = AutoApproveToggle()
        deliver(#"{"type":"auto_state","enabled":true}"#, to: &toggle)
        _ = toggle.press(now: 0)
        XCTAssertFalse(toggle.isOn)
        toggle.connectionLost()
        XCTAssertTrue(toggle.isOn)
        XCTAssertFalse(toggle.isBusy)
        deliver(#"{"type":"auto_state","enabled":true}"#, to: &toggle)
        XCTAssertTrue(toggle.isOn)
    }

    /// 各种 agent 状态下的通话状态栏小标记都读同一份值。
    func testBadgeFollowsTheSameValue() {
        var toggle = AutoApproveToggle()
        XCTAssertNil(CallBar.autoBadge(toggle.badgeValue))
        deliver(#"{"type":"auto_state","enabled":true}"#, to: &toggle)
        XCTAssertEqual(CallBar.autoBadge(toggle.badgeValue), "自动批准已开")
        _ = toggle.press(now: 0)
        XCTAssertNil(CallBar.autoBadge(toggle.badgeValue), "按下关：标记跟着按钮先收起")
    }
}
