// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-30 问题 1：「在开始通话的时候会闪一下在听你说再变到 agent 正在说，如果
/// 一开始是加载的话要明确当前正在加载」。
///
/// 按真机那一通电话的顺序驱动状态栏：拨出去 → 服务端的 `call_state` 一帧帧到 →
/// 每一步断言状态栏写的是什么。服务端那头的门和相位由 pytest 的
/// `test_call_connecting.py` 按同一个顺序钉着。
final class CallStartTests: XCTestCase {
    private func phase(_ json: String) -> CallPhase {
        guard case .callState(_, let phase, _, _)? = ServerFrame.decode(json) else {
            XCTFail("不是 call_state：\(json)")
            return .listening
        }
        return phase
    }

    private func frame(_ wire: String) -> String {
        #"{"type":"call_state","active":true,"phase":"\#(wire)"}"#
    }

    func testConnectingDecodesAndHasItsOwnLabel() {
        XCTAssertEqual(phase(frame("connecting")), .connecting)
        XCTAssertEqual(CallPhase.connecting.label, "正在接通…")
        XCTAssertEqual(CallBar.text(phase: .connecting, elapsedSeconds: 1), "● 正在接通… · 00:01")
    }

    /// 外呼：按下「通话派活」那一刻到问候语念完 + 回声保护期，状态栏一次都不许写「在听你说」。
    func testOutgoingCallNeverFlashesListeningBeforeTheGreetingIsDone() {
        var shown: [CallPhase] = []
        var wire = CallPhase.initial(greet: true)
        shown.append(CallPhase.shown(wire: wire, agent: .idle))
        // 服务端：call_start → connecting（麦克风还在送全 0）→ 问候语开念 speaking →
        // 念完 + 保护期还是 speaking → 麦克风真声音到了、保护期过完 → listening
        for w in ["connecting", "speaking", "speaking", "connecting", "listening"] {
            wire = phase(frame(w))
            shown.append(CallPhase.shown(wire: wire, agent: .idle))
        }
        XCTAssertEqual(shown.first, .connecting, "拨出去那一刻就是「正在接通…」")
        let firstListening = shown.firstIndex(of: .listening)
        XCTAssertEqual(firstListening, shown.count - 1, "「在听你说」只在最后出现一次：\(shown)")
        XCTAssertFalse(shown.dropLast().contains(.listening))
    }

    /// 接听回拨转过来的：那一刻汇报正在念，照旧「agent 在说」，念完没有问候语，等麦克风就绪。
    func testCallbackTurnedIntoACallStartsSpeaking() {
        XCTAssertEqual(CallPhase.initial(greet: false), .speaking)
        let sequence = ["speaking", "connecting", "listening"].map { CallPhase.shown(wire: phase(frame($0)), agent: .idle) }
        XCTAssertEqual(sequence, [.speaking, .connecting, .listening])
    }

    /// 接通中不看 agent 的状态：agent 在干活也先写「正在接通…」（门本来就关着）。
    func testConnectingWinsOverAgentActivity() {
        for agent in [AgentActivity.idle, .working, .waiting] {
            XCTAssertEqual(CallPhase.shown(wire: .connecting, agent: agent), .connecting)
        }
    }

    /// 老网关不发 connecting：App 自己先写「正在接通…」，第一帧 listening 来了才变。
    func testOldGatewayStillStartsWithConnecting() {
        var wire = CallPhase.initial(greet: true)
        XCTAssertEqual(CallPhase.shown(wire: wire, agent: .idle), .connecting)
        wire = phase(frame("speaking"))
        XCTAssertEqual(CallPhase.shown(wire: wire, agent: .idle), .speaking)
    }
}
