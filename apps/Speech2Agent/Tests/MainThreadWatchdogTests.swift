// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// B1（2026-10-06）：主线程卡顿检测的判断，以及通话里的两处界面文案。
final class MainThreadWatchdogTests: XCTestCase {
    func testNoStallWhileBeatsKeepComing() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        for t in stride(from: 0.5, through: 10, by: 0.5) {
            XCTAssertEqual(meter.beat(at: t), .none)
            XCTAssertEqual(meter.check(at: t + 0.1), .none)
        }
    }

    func testStallIsReportedOnceThenRecovery() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.beat(at: 0.5), .none)
        XCTAssertEqual(meter.check(at: 1.0), .none)
        XCTAssertEqual(meter.check(at: 1.5), .none)
        XCTAssertEqual(meter.check(at: 2.0), .none)
        XCTAssertEqual(meter.check(at: 2.5), .stalled(seconds: 2.0), "最后一次心跳在 0.5，2.5 时满 2 秒")
        XCTAssertEqual(meter.check(at: 3.0), .none, "同一次卡顿只报一次")
        XCTAssertEqual(meter.check(at: 3.5), .none)
        XCTAssertEqual(meter.beat(at: 4.0), .recovered(seconds: 3.5), "从最后一次心跳算起卡了 3.5 秒")
        XCTAssertEqual(meter.check(at: 4.5), .none)
    }

    func testSuspendedProcessIsNotAStall() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.check(at: 0.5), .none)
        // 进程被挂起了 60 秒（切后台没保活）：计时器自己也没跑，醒来第一次巡查不算卡顿。
        XCTAssertEqual(meter.check(at: 60.5), .none)
        XCTAssertEqual(meter.check(at: 61.0), .none)
        XCTAssertEqual(meter.beat(at: 61.2), .none)
    }

    func testStallAfterResumeIsStillCaught() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.check(at: 60), .none, "醒来：重新计时")
        XCTAssertEqual(meter.check(at: 60.5), .none)
        XCTAssertEqual(meter.check(at: 61), .none)
        XCTAssertEqual(meter.check(at: 61.5), .none)
        XCTAssertEqual(meter.check(at: 62), .stalled(seconds: 2))
    }

    func testRouteBadge() {
        XCTAssertNil(CallBar.routeBadge(""))
        XCTAssertNil(CallBar.routeBadge("  "))
        XCTAssertEqual(CallBar.routeBadge("🎧 Bose QC Headphones"), "🎧 Bose QC Headphones")
        XCTAssertEqual(CallBar.routeBadge("扬声器"), "扬声器")
    }

    func testCaptureDeadTextInAndOutOfACall() {
        XCTAssertEqual(CallBar.captureDeadText(inCall: false), "麦克风没能启动，只能听不能说")
        XCTAssertEqual(CallBar.captureDeadText(inCall: true), "麦克风没接上，正在自动重试…也可以挂断改用按住说话")
    }

    func testWatchdogFrameNamesCarryNoPayload() {
        XCTAssertEqual(ServerFrame.sayStart(text: "很长很长的一段播报").kindForWatchdog, "say_start")
        XCTAssertEqual(ServerFrame.unknown(type: "x").kindForWatchdog, "unknown(x)")
    }
}
