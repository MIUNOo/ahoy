import XCTest

/// 麦克风上行的账与采集自愈的判定（2026-09-28）。
///
/// 真机上两件事：CallKit 通话挂断后兜底采集一块音频都不再给（按住说话「本次
/// 发出 0 帧」），以及通话里送出了 254 帧、网关却一句人声都没听见。前者靠
/// `CaptureFlowPolicy` 判断重起，后者靠 `TalkTally.peak` 把「送的是不是声音」
/// 摆到明面上。
final class UplinkTests: XCTestCase {

    // ── 帧账带上峰值 ─────────────────────────────────

    func testTallyKeepsTheLoudestSample() {
        var tally = TalkTally()
        tally.add(3, peak: 120)
        tally.add(2, peak: 4_000)
        tally.add(1, peak: 50)
        XCTAssertEqual(tally.frames, 6)
        XCTAssertEqual(tally.peak, 4_000)
        tally.reset()
        XCTAssertEqual(tally.frames, 0)
        XCTAssertEqual(tally.peak, 0)
    }

    func testDigitalSilenceIsCalledOut() {
        var tally = TalkTally()
        tally.add(250, peak: 0)
        XCTAssertTrue(tally.isDigitalSilence)
        XCTAssertTrue(tally.summary(milliseconds: 5_000).contains("全是静音"))
        XCTAssertEqual(CallUplinkVerdict.judge(tally), .digitalSilence)

        var real = TalkTally()
        real.add(250, peak: 3_000)
        XCTAssertFalse(real.isDigitalSilence)
        XCTAssertFalse(real.summary(milliseconds: 5_000).contains("全是静音"))
        XCTAssertTrue(real.summary(milliseconds: 5_000).contains("dBFS"))
        XCTAssertEqual(CallUplinkVerdict.judge(real), .ok)

        XCTAssertEqual(CallUplinkVerdict.judge(TalkTally()), .noFrames)
    }

    func testMeterText() {
        XCTAssertEqual(TalkTally().meterText, "已送出 0 帧")
        var tally = TalkTally()
        tally.add(123, peak: 32_767)
        XCTAssertEqual(tally.meterText, "已送出 123 帧 · 峰值 0 dBFS")
        XCTAssertEqual(TalkTally.dbfsText(0), "全是 0")
        XCTAssertEqual(TalkTally.dbfsText(16_384), "-6 dBFS")
        XCTAssertEqual(TalkTally.dbfsText(31_000), "0 dBFS", "别打成「-0」")
    }

    // ── 此刻音量（2026-09-28）────────────────────────

    /// 大声说过一句之后，会话页那行字要能掉回底噪——以前显示整段最大值，
    /// 卡在 -2x dBFS 下不来。
    func testLiveMeterFallsBackAfterTheLoudPartScrollsOut() {
        var tally = TalkTally()
        tally.add(10, peak: 11, at: 100.00)       // 底噪 ≈ -69 dBFS
        tally.add(10, peak: 1_500, at: 100.20)    // 说话 ≈ -27 dBFS
        XCTAssertEqual(tally.livePeak(now: 100.25), 1_500)
        XCTAssertEqual(tally.liveMeterText(now: 100.25), "已送出 20 帧 · 此刻 -27 dBFS")
        // 说完了，底噪继续来
        tally.add(10, peak: 12, at: 100.40)
        tally.add(10, peak: 10, at: 100.60)
        XCTAssertEqual(tally.livePeak(now: 100.60), 12, "说话那一块已经滑出 300ms 窗口")
        XCTAssertEqual(tally.liveMeterText(now: 100.60), "已送出 40 帧 · 此刻 -69 dBFS")
        // 整段峰值照旧留给日志
        XCTAssertEqual(tally.peak, 1_500)
        XCTAssertEqual(tally.meterText, "已送出 40 帧 · 峰值 -27 dBFS")
    }

    func testLiveMeterSaysSoWhenNothingArrivesAnyMore() {
        var tally = TalkTally()
        tally.add(5, peak: 800, at: 10)
        XCTAssertNil(tally.livePeak(now: 11))
        XCTAssertEqual(tally.liveMeterText(now: 11), "已送出 5 帧 · 此刻没有音频进来")
        XCTAssertEqual(TalkTally().liveMeterText(now: 11), "已送出 0 帧")
    }

    func testLiveWindowIsTrimmedAndClearedOnReset() {
        var tally = TalkTally()
        for i in 0..<500 { tally.add(1, peak: i, at: Double(i) * 0.02) }
        // 最后 300ms 里最响的是最后一块（峰值随时间递增）
        XCTAssertEqual(tally.livePeak(now: 499 * 0.02), 499)
        tally.reset()
        XCTAssertNil(tally.livePeak(now: 499 * 0.02))
        XCTAssertEqual(tally.frames, 0)
    }

    /// 不带时间戳的记账（老调用）不进窗口，只记帧数和整段峰值。
    func testAddWithoutTimestampOnlyCounts() {
        var tally = TalkTally()
        tally.add(3, peak: 900)
        XCTAssertNil(tally.livePeak(now: 0))
        XCTAssertEqual(tally.peak, 900)
    }

    // ── 块在来但全是 0（2026-09-28）────────────────────

    func testZeroContentIsMeasuredOnlyWhileLevelsArrive() {
        var flow = CaptureFlow()
        XCTAssertNil(flow.digitalSilence(now: 5))
        flow.noteLevel(0, at: 1.0)
        flow.noteLevel(1, at: 2.0)
        XCTAssertEqual(flow.digitalSilence(now: 2.2) ?? -1, 1.2, accuracy: 0.001)
        // 不再送麦克风（量不到了）→ 不作数
        XCTAssertNil(flow.digitalSilence(now: 3.0))
        // 来了一块有声音的 → 清零
        flow.noteLevel(40, at: 3.1)
        XCTAssertNil(flow.digitalSilence(now: 3.2))
        flow.noteLevel(0, at: 3.3)
        flow.reset()
        XCTAssertNil(flow.digitalSilence(now: 3.3))
    }

    func testAllZeroBlocksForLongEnoughMeanRestart() {
        // 在跑、没打断、块照来——以前一律 healthy，那天就这么送了 5 秒全 0。
        guard case .restart(let why) = CaptureFlowPolicy.decide(
            running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
            sinceLastRestart: nil, restartsInARow: 0, digitalSilence: 1.6
        ) else { return XCTFail("全 0 超过 1.5 秒该重起") }
        XCTAssertTrue(why.contains("全是 0"))
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
                sinceLastRestart: nil, restartsInARow: 0, digitalSilence: 0.5
            ),
            .healthy,
            "还没到门槛"
        )
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
                sinceLastRestart: 1, restartsInARow: 1, digitalSilence: 2
            ),
            .wait,
            "离上次重起太近"
        )
    }

    /// 全 0 重起几次都没用：别判死（判死会把「按住说话」置灰），停手就好。
    func testAllZeroNeverGivesUpTheCapture() {
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
                sinceLastRestart: 10, restartsInARow: CaptureFlowPolicy.maxRestartsInARow,
                digitalSilence: 10
            ),
            .wait
        )
    }

    // ── 采集还在不在流 ───────────────────────────────

    func testFlowingCaptureIsHealthy() {
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
                sinceLastRestart: nil, restartsInARow: 0
            ),
            .healthy
        )
    }

    func testJustStartedGetsAGracePeriod() {
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: nil, sinceStart: 0.3,
                sinceLastRestart: nil, restartsInARow: 0
            ),
            .wait
        )
        // 用户已经按下了：不等宽限。
        guard case .restart = CaptureFlowPolicy.decide(
            running: true, interrupted: false, sinceLastBuffer: nil, sinceStart: 0.3,
            sinceLastRestart: nil, restartsInARow: 0, urgent: true
        ) else { return XCTFail("按下时一块都没来过，该当场重起") }
    }

    /// 真机那一次的形状：会话还挂着 isRunning=true，但被打断之后再没来过一块。
    func testRunningButSilentAfterInterruptionRestarts() {
        let action = CaptureFlowPolicy.decide(
            running: true, interrupted: true, sinceLastBuffer: 29, sinceStart: 60,
            sinceLastRestart: nil, restartsInARow: 0
        )
        guard case .restart(let why) = action else { return XCTFail("\(action)") }
        XCTAssertTrue(why.contains("打断"))
    }

    func testStaleBuffersRestart() {
        let action = CaptureFlowPolicy.decide(
            running: true, interrupted: false, sinceLastBuffer: 2.5, sinceStart: 60,
            sinceLastRestart: nil, restartsInARow: 0
        )
        guard case .restart(let why) = action else { return XCTFail("\(action)") }
        XCTAssertTrue(why.contains("2.5 秒没来过一块音频"))
    }

    func testStoppedSessionRestarts() {
        guard case .restart = CaptureFlowPolicy.decide(
            running: false, interrupted: false, sinceLastBuffer: 0.1, sinceStart: 60,
            sinceLastRestart: nil, restartsInARow: 0
        ) else { return XCTFail() }
    }

    func testRestartsAreRateLimited() {
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: true, sinceLastBuffer: nil, sinceStart: 2,
                sinceLastRestart: 1, restartsInARow: 1
            ),
            .wait
        )
        guard case .restart = CaptureFlowPolicy.decide(
            running: true, interrupted: true, sinceLastBuffer: nil, sinceStart: 4,
            sinceLastRestart: 4, restartsInARow: 1
        ) else { return XCTFail() }
    }

    func testGivesUpAfterTooManyRestartsButNotWhenUserPresses() {
        let many = CaptureFlowPolicy.maxRestartsInARow
        guard case .giveUp = CaptureFlowPolicy.decide(
            running: true, interrupted: true, sinceLastBuffer: nil, sinceStart: 4,
            sinceLastRestart: 4, restartsInARow: many
        ) else { return XCTFail() }
        guard case .restart = CaptureFlowPolicy.decide(
            running: true, interrupted: true, sinceLastBuffer: nil, sinceStart: 4,
            sinceLastRestart: 0.5, restartsInARow: many, urgent: true
        ) else { return XCTFail("用户按下时总要再试一次") }
    }

    func testCaptureFlowLedger() {
        var flow = CaptureFlow()
        XCTAssertNil(flow.lastBufferAt)
        flow.note(at: 10)
        flow.note(at: 10.02)
        XCTAssertEqual(flow.buffers, 2)
        XCTAssertEqual(flow.lastBufferAt, 10.02)
        flow.reset()
        XCTAssertEqual(flow, CaptureFlow())
    }
}

/// 纯播放引擎在役时，采集只许走 AVCaptureSession（2026-09-28）。
///
/// 真机 DEBUG 撞上 `Rig.inputNodeIfAllowed` 那道 assert 的形状：兜底断流 →
/// 重起 → `stopCaptureSessionFallback()` 把路由翻回 `.audioEngine` → 新的采集
/// 会话起不来 → 回前台 `repair()` → `installInputIfPossible()` 掉进正路读
/// `currentInputFormat()`。模拟器上用 `-fakeCaptureFile` 复现过，这里把判定钉住。
final class EngineInputAccessPolicyTests: XCTestCase {
    func testPureRigNeverTouchesInputWhateverTheRouteSays() {
        // 重起空档 / 重起失败之后路由写着 `.audioEngine`——正是撒谎的那一刻。
        XCTAssertFalse(EngineInputAccessPolicy.mayTouchEngineInput(rigIsPure: true, captureRoute: .audioEngine))
        XCTAssertFalse(EngineInputAccessPolicy.mayTouchEngineInput(rigIsPure: true, captureRoute: .captureSession))
    }

    func testOrdinaryRigTouchesInputOnlyWhenCaptureIsOnTheEngine() {
        XCTAssertTrue(EngineInputAccessPolicy.mayTouchEngineInput(rigIsPure: false, captureRoute: .audioEngine))
        XCTAssertFalse(EngineInputAccessPolicy.mayTouchEngineInput(rigIsPure: false, captureRoute: .captureSession))
    }

    func testPureRigPlansCaptureSessionOnlyEvenIfHopelessWasCleared() {
        // 老代码在兜底起不来时会把 hopeless 清成 false 再走正路——纯播放引擎
        // 在役时这两个值都不许把它带回正路。
        XCTAssertEqual(EngineInputAccessPolicy.plan(rigIsPure: true, engineInputHopeless: true), .captureSessionOnly)
        XCTAssertEqual(EngineInputAccessPolicy.plan(rigIsPure: true, engineInputHopeless: false), .captureSessionOnly)
    }

    func testOrdinaryRigKeepsTheOldFallbackThenEngineOrder() {
        XCTAssertEqual(
            EngineInputAccessPolicy.plan(rigIsPure: false, engineInputHopeless: true), .captureSessionThenEngine
        )
        XCTAssertEqual(EngineInputAccessPolicy.plan(rigIsPure: false, engineInputHopeless: false), .engine)
    }

    /// `rebuildEngine()` 不传 `pure` 时按这条定：兜底重起失败后（hopeless 还在、
    /// 路由已经翻回 `.audioEngine`）换出来的仍是纯播放引擎；媒体服务复位先清
    /// hopeless、先 `dropInput()`，才落回普通引擎。
    func testRebuildKeepsPurityUntilMediaServicesReset() {
        XCTAssertTrue(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: true, captureRoute: .audioEngine
        ))
        XCTAssertFalse(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: false, captureRoute: .audioEngine
        ))
    }
}
