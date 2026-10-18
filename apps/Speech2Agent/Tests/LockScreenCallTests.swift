// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-30 问题 4：「在锁屏界面接电话可以完成指令操作，但是解锁手机回到 app
/// 需要重新挂断再播一次」。
///
/// 真机 13:36（iPhone app.log，本地时间）：
///
/// ```
/// 13:36:49 值班保活已开启（App 退后台、锁屏）
/// 13:36:53 CallKit 已报来电（回拨汇报：要你批准）
/// 13:36:54 兜底采集被系统打断（reason=2，麦克风被别的客户端占着）
/// 13:36:55 兜底采集断流，拆了重起                      ← 响铃中
/// 13:36:57 兜底采集也起不来 → 采集标成没活着            ← 路由被翻回 audioEngine
/// 13:36:57 didActivate：持续通话开始
/// 13:37:02 要求重起采集，但采集走的不是 AVCaptureSession 兜底，不动
/// 13:37:03 拨号键 1 → 批准（锁屏上完成了指令）
/// 13:37:14 回到前台：通话中，先不装麦克风 tap            ← 解锁回 App 救不回来
/// 13:37:39 挂断：持续通话 43 秒，已送出 0 帧
/// ```
///
/// 按这个顺序驱动 `AudioIO` 用到的那几条判断（`CaptureRecoveryPolicy` +
/// `CaptureFlowPolicy`），一台最小的「采集模拟器」记下每一步做了什么。音频硬件
/// 本身测不了，真机怎么验写在决策记录里。
final class LockScreenCallTests: XCTestCase {
    /// 和 `AudioIO` 里同名状态一一对应的最小模型。只模拟 iPhone 15 那种「引擎输入
    /// 没救、纯播放引擎在役、采集只走 AVCaptureSession」的机器。
    private struct CaptureSim {
        var engineInputHopeless = true
        var pending = false
        var active = false
        var captureRunning = true
        var captureObject = true
        var deferred = false
        /// 系统此刻让不让我们用麦克风（响铃中被来电占着）。
        var micHeldBySystem = false
        var log: [String] = []
        var repairsInCall = 0
        var engineStartsInCall = 0

        var phase: CallKitCapturePhase { CallKitCapturePhase(callKitPending: pending, callKitActive: active) }

        /// `startCaptureSessionFallback`：系统占着麦克风就起不来。
        mutating func tryStart(_ why: String) -> Bool {
            captureObject = true
            captureRunning = !micHeldBySystem
            log.append(captureRunning ? "起采集:\(why)" : "起采集失败:\(why)")
            return captureRunning
        }

        /// `restartCaptureSession`
        mutating func restart(_ why: String) {
            switch CaptureRecoveryPolicy.restart(phase: phase, engineInputHopeless: engineInputHopeless, haveSession: captureObject) {
            case .notOurs:
                log.append("不管:\(why)")
            case .afterActivation:
                deferred = true
                log.append("等接通:\(why)")
            case .now:
                captureObject = false
                if !tryStart(why), !CaptureRecoveryPolicy.keepTryingAfterFailure(engineInputHopeless: engineInputHopeless) {
                    captureObject = false
                }
            }
        }

        mutating func ring() { pending = true }

        mutating func systemInterruptsCapture() {
            micHeldBySystem = true
            captureRunning = false
        }

        /// 每秒巡查（`checkCaptureFlow`）：会话停了就要重起。
        mutating func flowCheck() {
            let action = CaptureFlowPolicy.decide(
                running: captureRunning, interrupted: !captureRunning, sinceLastBuffer: 1.0,
                sinceStart: 10, sinceLastRestart: nil, restartsInARow: 0
            )
            if case .restart(let why) = action { restart(why) }
        }

        /// `handleCallKitActivation`
        mutating func didActivate() {
            pending = false
            active = true
            micHeldBySystem = false
            if CaptureRecoveryPolicy.startOnActivation(
                engineInputHopeless: engineInputHopeless, captureRunning: captureRunning, deferred: deferred
            ) {
                deferred = false
                _ = tryStart("didActivate")
            }
        }

        /// `resumeForeground`
        mutating func foreground() {
            switch CaptureRecoveryPolicy.onForeground(phase: phase, engineInputHopeless: engineInputHopeless, captureRunning: captureRunning) {
            case .fullRepair:
                if active { repairsInCall += 1; engineStartsInCall += 1 }
                log.append("整条复查")
            case .captureOnly(let restart):
                log.append("通话中回前台：只接界面")
                if restart { _ = tryStart("回前台") }
            case .nothing:
                log.append("响铃中回前台：不动")
            }
        }

        /// `AppModel.armCallCaptureCheck` 第 1 次不对劲 → `restartCapture`
        mutating func callHealthCheck() {
            guard !captureRunning else { return }
            restart("持续通话 5 秒麦克风一帧都没送出去")
        }

        mutating func hangUp() {
            active = false
        }
    }

    /// 锁屏接听 → 锁屏上按 1 → 解锁回 App：采集一直能用，不用挂断重来。
    func testLockScreenAnswerThenUnlockKeepsTheMicrophone() {
        var sim = CaptureSim()
        sim.ring()                          // 13:36:53 报来电
        sim.systemInterruptsCapture()       // 13:36:54 被来电占着麦克风
        sim.flowCheck()                     // 13:36:55 巡查：要重起
        XCTAssertEqual(sim.log.last, "等接通:采集会话停了（isRunning=false）", "响铃中不去撞必然失败的重起")
        XCTAssertTrue(sim.deferred)
        sim.flowCheck()                     // 响铃期间每秒巡查都一样，不烧重起次数
        XCTAssertFalse(sim.log.contains { $0.hasPrefix("起采集失败") })

        sim.didActivate()                   // 13:36:57 接通：麦克风回来了
        XCTAssertTrue(sim.captureRunning, "didActivate 那一刻当场起兜底")
        XCTAssertFalse(sim.deferred)

        sim.callHealthCheck()               // 13:37:02 5 秒体检：采集在跑，不用动
        sim.foreground()                    // 13:37:14 解锁回 App
        XCTAssertEqual(sim.repairsInCall, 0, "通话中回前台不许整条 repair")
        XCTAssertEqual(sim.engineStartsInCall, 0, "通话中回前台不起主引擎")
        XCTAssertTrue(sim.captureRunning, "回到 App 照常收音，不用挂断重拨")
    }

    /// 改前的形状：响铃中重起失败之后，体检、回前台都救不回来。现在同样的失败也能在
    /// 接通后 / 回前台时被救回来。
    func testAFailedRestartIsRevivedLater() {
        var sim = CaptureSim()
        sim.systemInterruptsCapture()
        sim.restart("不在响铃、但麦克风还被占着")       // 起不来
        XCTAssertFalse(sim.captureRunning)
        sim.ring()
        sim.didActivate()                                // 接通
        XCTAssertTrue(sim.captureRunning, "引擎输入没救的机器上，兜底失败过也要在接通时再起")

        var other = CaptureSim()
        other.pending = false
        other.active = true
        other.captureRunning = false
        other.captureObject = false
        other.callHealthCheck()
        XCTAssertTrue(other.captureRunning, "体检要求重起：会话对象没了也照样起（以前这里「不动」）")

        var third = CaptureSim()
        third.active = true
        third.captureRunning = false
        third.foreground()
        XCTAssertTrue(third.captureRunning, "通话中回前台发现采集没在跑：当场起一次")
        XCTAssertEqual(third.repairsInCall, 0)
    }

    func testForegroundOutsideACallStillRepairsEverything() {
        XCTAssertEqual(
            CaptureRecoveryPolicy.onForeground(phase: .none, engineInputHopeless: true, captureRunning: false),
            .fullRepair
        )
        XCTAssertEqual(
            CaptureRecoveryPolicy.onForeground(phase: .ringing, engineInputHopeless: true, captureRunning: false),
            .nothing
        )
        XCTAssertEqual(
            CaptureRecoveryPolicy.onForeground(phase: .active, engineInputHopeless: true, captureRunning: true),
            .captureOnly(restartCapture: false)
        )
        XCTAssertEqual(
            CaptureRecoveryPolicy.onForeground(phase: .active, engineInputHopeless: false, captureRunning: false),
            .captureOnly(restartCapture: false),
            "引擎 tap 那条路的机器：通话中不装 tap（mayReshapeGraph），也不动"
        )
    }

    func testInstallingInputInACallOnlyTheCaptureSessionWay() {
        XCTAssertTrue(CaptureRecoveryPolicy.mayInstallInput(plan: .captureSessionOnly, phase: .active))
        XCTAssertFalse(CaptureRecoveryPolicy.mayInstallInput(plan: .engine, phase: .active))
        XCTAssertFalse(CaptureRecoveryPolicy.mayInstallInput(plan: .captureSessionThenEngine, phase: .active))
        for plan in [EngineInputAccessPolicy.Plan.captureSessionOnly, .engine, .captureSessionThenEngine] {
            XCTAssertFalse(CaptureRecoveryPolicy.mayInstallInput(plan: plan, phase: .ringing), "响铃中麦克风归系统")
            XCTAssertTrue(CaptureRecoveryPolicy.mayInstallInput(plan: plan, phase: .none))
        }
    }

    func testRestartRules() {
        XCTAssertEqual(CaptureRecoveryPolicy.restart(phase: .ringing, engineInputHopeless: true, haveSession: true), .afterActivation)
        XCTAssertEqual(CaptureRecoveryPolicy.restart(phase: .active, engineInputHopeless: true, haveSession: false), .now)
        XCTAssertEqual(CaptureRecoveryPolicy.restart(phase: .none, engineInputHopeless: false, haveSession: false), .notOurs)
        XCTAssertTrue(CaptureRecoveryPolicy.keepTryingAfterFailure(engineInputHopeless: true))
        XCTAssertFalse(CaptureRecoveryPolicy.startOnActivation(engineInputHopeless: true, captureRunning: true, deferred: false),
                       "采集在跑（哪怕还在送全 0）交给断流巡查，接通那一刻不拆")
        XCTAssertTrue(CaptureRecoveryPolicy.startOnActivation(engineInputHopeless: true, captureRunning: true, deferred: true))
        XCTAssertEqual(CallKitCapturePhase(callKitPending: true, callKitActive: false), .ringing)
        XCTAssertEqual(CallKitCapturePhase(callKitPending: false, callKitActive: true), .active)
        XCTAssertEqual(CallKitCapturePhase(callKitPending: true, callKitActive: true), .active)
    }
}
