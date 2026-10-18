// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-30 问题 2：「在听播报的时候挂断并再次打进去会导致音频冲突」。
///
/// 真机 13:38（iPhone app.log，本地时间）：
///
/// ```
/// 13:38:14.924 请求挂断持续通话（第 3 通）
/// 13:38:15.671 服务端开念：收到，我这就去办……      ← 网关在挂断之后才派活、推回话
/// 13:38:15.759 音频引擎已启动（CallKit 通话结束）     ← 主 rig 在普通播放里放这句
/// 13:38:16.752 通话派活：发起外呼（挂断 1.8 秒后）
/// 13:38:17.505 CallKit 交出音频会话，stash 里压着 7 段
/// 13:38:17.532 补播响铃期间攒下的 8 段音频到通话专用播放引擎   ← 旧通话的回话进了新通话
/// 13:38:18.306 **通话专用播放引擎也哑了**（1.5 秒排进 21760 帧、播出 0 帧）
/// ```
///
/// 按用户的操作顺序驱动 `StaleCallAudioGate` + `CallRedialPolicy`（`AudioIO` 的
/// `play` / `beginUtterance` / `endCallAudio` / `prepareForNewCall` 和 `AppModel.startCall`
/// 就是照这两样做的），断言任何时刻都没有两路音频同时被放行、旧通话的声音进不了
/// 新通话。网关那头（挂断即撤回、回话不念、汇报不销账留给下一通）由 pytest 的
/// `test_hangup_redial.py` 按同一个顺序钉着。
final class HangUpRedialTests: XCTestCase {
    /// 下行音频的去向：每段标上属于哪一通电话。
    private struct Downlink {
        var gate = StaleCallAudioGate()
        var played: [String] = []
        var stash: [String] = []

        mutating func sayStart() { gate.open() }
        mutating func audio(_ tag: String, engineRunning: Bool = true) {
            guard gate.admit(bytes: 320) else { return }
            if engineRunning { played.append(tag) } else { stash.append(tag) }
        }
        /// `AudioIO.endCallAudio`
        mutating func hangUp() {
            gate.close()
            stash.removeAll()
        }
        /// `AudioIO.prepareForNewCall`
        mutating func dialNext() {
            gate.close()
            stash.removeAll()
        }
    }

    func testHangUpMidReportThenRedialStartsClean() {
        var link = Downlink()
        // 第 1 通：在念汇报
        link.sayStart()
        for _ in 0..<5 { link.audio("通话1·汇报") }
        // 念到一半挂断
        link.hangUp()
        // 路上还在飞的几帧、以及网关挂断之后才推的「收到，我这就去办」（没带 say_start 之前的尾巴）
        for _ in 0..<3 { link.audio("通话1·汇报") }
        // 主 rig 还没起来时压进 stash 的
        link.audio("通话1·回话", engineRunning: false)
        XCTAssertTrue(link.stash.isEmpty, "挂断之后的旧音频不进 stash（不然收线后的 repair 会补播出来）")

        // 立刻重拨：先清干净
        link.dialNext()
        link.audio("通话1·回话", engineRunning: false)  // 旧的还在路上
        XCTAssertTrue(link.stash.isEmpty, "旧通话的回话不会被当成「响铃期间攒下的音频」补进新通话")

        // 新通话：服务端先应一声
        link.sayStart()
        for _ in 0..<4 { link.audio("通话2·问候") }
        let afterRedial = link.played.drop(while: { $0.hasPrefix("通话1") })
        XCTAssertEqual(Array(afterRedial), Array(repeating: "通话2·问候", count: 4))
        XCTAssertEqual(link.played.filter { $0 == "通话1·汇报" }.count, 5, "挂断前放的那 5 帧照常；挂断后一帧都没放")
        XCTAssertFalse(link.played.contains("通话1·回话"))
    }

    func testDropsAreCountedForTheLog() {
        var gate = StaleCallAudioGate()
        gate.close()
        XCTAssertFalse(gate.admit(bytes: 320))
        XCTAssertFalse(gate.admit(bytes: 640))
        XCTAssertEqual(gate.open(), 960)
        XCTAssertTrue(gate.admit(bytes: 320))
        XCTAssertEqual(gate.open(), 0)
    }

    /// 挂断后 0.1 秒就按「通话派活」：等系统收回会话（didDeactivate，真机上约 0.8 秒）再拨；
    /// 系统一直不给也最多等 2 秒。
    func testRedialWaitsForThePreviousCallToBeReleased() {
        var waited: TimeInterval = 0
        var decisions: [CallRedialPolicy.Decision] = []
        let deactivatedAt: TimeInterval = 0.7
        while true {
            let busy = waited < deactivatedAt
            let decision = CallRedialPolicy.decide(previousCallAudioBusy: busy, waited: waited)
            decisions.append(decision)
            if decision != .wait { break }
            waited += CallRedialPolicy.pollInterval
        }
        XCTAssertEqual(decisions.last, .dialNow)
        XCTAssertGreaterThanOrEqual(waited, deactivatedAt - 0.0001, "旧通话的会话收回之前不拨")
        XCTAssertLessThan(waited, CallRedialPolicy.maxWait)

        XCTAssertEqual(CallRedialPolicy.decide(previousCallAudioBusy: false, waited: 0), .dialNow, "没在收尾：立刻拨")
        XCTAssertEqual(CallRedialPolicy.decide(previousCallAudioBusy: true, waited: 1.9), .wait)
        XCTAssertEqual(CallRedialPolicy.decide(previousCallAudioBusy: true, waited: 2.0), .dialAnyway)
    }

    /// 服务端的 `say_abort`（挂断了）在 App 这头照旧走 `SayAbort.apply`：通话里只清通话那一侧。
    func testServerSayAbortOnHangUpDecodes() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"say_abort","reason":"挂断了"}"#),
            .sayAbort(reason: "挂断了")
        )
    }
}
