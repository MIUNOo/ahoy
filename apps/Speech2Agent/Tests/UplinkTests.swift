// SPDX-License-Identifier: AGPL-3.0-only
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
        // 界面那行（诊断信息）：秒和 dB，全 0 写「无声」。
        XCTAssertEqual(TalkTally.secondsText(frames: 0), "0.0")
        XCTAssertEqual(TalkTally.secondsText(frames: 123), "2.4")
        XCTAssertEqual(TalkTally.secondsText(frames: 60_000), "1200.0", "不出千分位")
        XCTAssertEqual(TalkTally.levelText(0), "无声")
        XCTAssertEqual(TalkTally.levelText(16_384), "-6 dB")
        XCTAssertEqual(TalkTally.levelText(31_000), "0 dB")
    }

    // ── 此刻音量（2026-09-28）────────────────────────

    /// 大声说过一句之后，会话页那行字要能掉回底噪——以前显示整段最大值，
    /// 卡在 -2x dBFS 下不来。
    func testLiveMeterFallsBackAfterTheLoudPartScrollsOut() {
        var tally = TalkTally()
        tally.add(10, peak: 11, at: 100.00)       // 底噪 ≈ -69 dBFS
        tally.add(10, peak: 1_500, at: 100.20)    // 说话 ≈ -27 dBFS
        XCTAssertEqual(tally.livePeak(now: 100.25), 1_500)
        XCTAssertEqual(tally.liveMeterText(now: 100.25), "麦克风：已送出 0.4 秒音频 · 音量 -27 dB")
        // 说完了，底噪继续来
        tally.add(10, peak: 12, at: 100.40)
        tally.add(10, peak: 10, at: 100.60)
        XCTAssertEqual(tally.livePeak(now: 100.60), 12, "说话那一块已经滑出 300ms 窗口")
        XCTAssertEqual(tally.liveMeterText(now: 100.60), "麦克风：已送出 0.8 秒音频 · 音量 -69 dB")
        // 整段峰值照旧留给日志
        XCTAssertEqual(tally.peak, 1_500)
        XCTAssertEqual(tally.meterText, "已送出 40 帧 · 峰值 -27 dBFS")
    }

    func testLiveMeterSaysSoWhenNothingArrivesAnyMore() {
        var tally = TalkTally()
        tally.add(5, peak: 800, at: 10)
        XCTAssertNil(tally.livePeak(now: 11))
        XCTAssertEqual(tally.liveMeterText(now: 11), "麦克风：已送出 0.1 秒音频 · 这会儿没有声音进来")
        XCTAssertEqual(TalkTally().liveMeterText(now: 11), "麦克风：还没送出音频")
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
                sinceLastRestart: 30, restartsInARow: CaptureFlowPolicy.maxTotalRestarts,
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
        let many = CaptureFlowPolicy.maxTotalRestarts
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

// ── 耳机路由与采集重试档位（2026-10-06）。放在这个文件里而不是新开一个，免得为了一个文件去重新生成工程。

/// 蓝牙 / 有线耳机的路由，以及采集起不来时的重试档位（2026-10-06）。
///
/// 真机上两件事：①戴着 Bose 蓝牙耳机打「通话派活」，`didActivate` 那一下无条件
/// override 到扬声器，播报和麦克风全被拽回机身；②采集在通话刚开始 / 刚挂断那几秒
/// 起不来，快档 5 次试完就永久停手，持续通话里没人按按钮，只能退出会话再进。
/// 音频硬件在 CI 上跑不起来，这里钉住 `AudioRoutePolicy` / `CaptureFlowPolicy` /
/// `CaptureRecoveryPolicy` 的纯判断。
final class HeadsetRouteTests: XCTestCase {

    private let bose = AudioRouteSnapshot(
        outputs: [.bluetoothHFP], inputs: [.bluetoothHFP], availableInputs: [.builtInMic, .bluetoothHFP]
    )
    private let bare = AudioRouteSnapshot(
        outputs: [.receiver], inputs: [.builtInMic], availableInputs: [.builtInMic]
    )

    // ── 端口认得对 ───────────────────────────────────

    func testPortKindsFromRawPortTypes() {
        XCTAssertEqual(AudioPortKind(rawPortType: "BluetoothHFP"), .bluetoothHFP)
        XCTAssertEqual(AudioPortKind(rawPortType: "BluetoothA2DPOutput"), .bluetoothA2DP)
        XCTAssertEqual(AudioPortKind(rawPortType: "BluetoothLE"), .bluetoothLE)
        XCTAssertEqual(AudioPortKind(rawPortType: "Headphones"), .wiredHeadphones)
        XCTAssertEqual(AudioPortKind(rawPortType: "MicrophoneWired"), .wiredHeadsetMic)
        XCTAssertEqual(AudioPortKind(rawPortType: "Speaker"), .speaker)
        XCTAssertEqual(AudioPortKind(rawPortType: "Receiver"), .receiver)
        XCTAssertEqual(AudioPortKind(rawPortType: "MicrophoneBuiltIn"), .builtInMic)
        XCTAssertEqual(AudioPortKind(rawPortType: "AirPlay"), .other("AirPlay"))
        XCTAssertTrue(AudioPortKind.bluetoothHFP.isHeadset)
        XCTAssertTrue(AudioPortKind.wiredHeadphones.isHeadset)
        XCTAssertFalse(AudioPortKind.speaker.isHeadset)
        XCTAssertFalse(AudioPortKind.builtInMic.isHeadset)
        XCTAssertFalse(AudioPortKind.other("AirPlay").isHeadset)
    }

    /// override 到扬声器之后输出里只剩扬声器，耳机只在 availableInputs 里还看得见。
    func testHeadsetSeenThroughAvailableInputsAfterOverride() {
        let overridden = AudioRouteSnapshot(
            outputs: [.speaker], inputs: [.builtInMic], availableInputs: [.builtInMic, .bluetoothHFP]
        )
        XCTAssertTrue(overridden.headsetConnected)
        XCTAssertFalse(overridden.outputOnHeadset)
        XCTAssertFalse(bare.headsetConnected)
    }

    // ── 接通那一刻 ───────────────────────────────────

    /// 真机 12:10:17 的形状：路由在 Bose 上，以前照样被 override 到扬声器。
    func testActivationWithBluetoothHeadsetLeavesRouteToSystem() {
        XCTAssertFalse(AudioRoutePolicy.forceSpeakerOnActivation(route: bose, prefersSpeaker: true))
        let wired = AudioRouteSnapshot(outputs: [.wiredHeadphones], inputs: [.wiredHeadsetMic])
        XCTAssertFalse(AudioRoutePolicy.forceSpeakerOnActivation(route: wired, prefersSpeaker: true))
        // A2DP-only 的耳机：输出在耳机上，麦克风在机身。
        let a2dp = AudioRouteSnapshot(outputs: [.bluetoothA2DP], inputs: [.builtInMic])
        XCTAssertFalse(AudioRoutePolicy.forceSpeakerOnActivation(route: a2dp, prefersSpeaker: true))
    }

    /// 没耳机：保留原来的设计——外放（听筒声音太小，用户多半没贴耳朵）。
    func testActivationWithoutHeadsetStillGoesToSpeaker() {
        XCTAssertTrue(AudioRoutePolicy.forceSpeakerOnActivation(route: bare, prefersSpeaker: true))
        XCTAssertFalse(AudioRoutePolicy.forceSpeakerOnActivation(route: bare, prefersSpeaker: false))
    }

    func testDegradedPlaybackOutsideCallRespectsHeadset() {
        XCTAssertFalse(AudioRoutePolicy.forceSpeakerOutsideCall(route: bose, prefersSpeaker: true))
        XCTAssertTrue(AudioRoutePolicy.forceSpeakerOutsideCall(route: bare, prefersSpeaker: true))
    }

    // ── 通话中连上 / 断开耳机 ────────────────────────

    func testHeadsetConnectedMidCallFollowsWithoutTouchingOutput() {
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .newDevice, route: bose, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertFalse(reaction.reapplySpeaker, "系统自己会切到耳机，我们不 override")
        XCTAssertTrue(reaction.restartCapture, "输入换了，兜底采集要接上耳机麦克风")
        XCTAssertTrue(reaction.reviveCallPlayback)
        XCTAssertFalse(reaction.userChoseOutput)
    }

    func testHeadsetGoneMidCallFallsBackToSpeaker() {
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .oldDeviceGone, route: bare, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertTrue(reaction.reapplySpeaker, "掉回听筒了，没耳机就外放")
        XCTAssertTrue(reaction.restartCapture)
        XCTAssertTrue(reaction.reviveCallPlayback)
    }

    func testOneOfTwoHeadsetsGoneKeepsTheOtherOne() {
        // 断了一副，另一副还连着（输出已经切到它上面）。
        let wired = AudioRouteSnapshot(outputs: [.wiredHeadphones], inputs: [.wiredHeadsetMic])
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .oldDeviceGone, route: wired, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertFalse(reaction.reapplySpeaker)
    }

    func testHeadsetGoneWhenAlreadyOnSpeakerDoesNothingToOutput() {
        let onSpeaker = AudioRouteSnapshot(outputs: [.speaker], inputs: [.builtInMic])
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .oldDeviceGone, route: onSpeaker, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertFalse(reaction.reapplySpeaker)
    }

    // ── 用户在系统通话界面里手选输出 ─────────────────

    func testUserPickInCallUIIsRemembered() {
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .override, route: bare, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertTrue(reaction.userChoseOutput)
        XCTAssertFalse(reaction.reapplySpeaker, "用户选了听筒，不许改回扬声器")
        XCTAssertTrue(reaction.restartCapture, "选了 AirPods 的话麦克风也跟着换")
    }

    func testOurOwnOverrideIsNotMistakenForUserPick() {
        XCTAssertTrue(AudioRoutePolicy.overrideIsOurs(sinceOwnOverride: 0.2))
        XCTAssertFalse(AudioRoutePolicy.overrideIsOurs(sinceOwnOverride: 5))
        XCTAssertFalse(AudioRoutePolicy.overrideIsOurs(sinceOwnOverride: nil))
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .override, route: AudioRouteSnapshot(outputs: [.speaker]), prefersSpeaker: true,
            userChoseOutput: false, overrideIsOurs: true
        )
        XCTAssertFalse(reaction.userChoseOutput)
        XCTAssertFalse(reaction.restartCapture)
    }

    /// 用户手选过之后，耳机再断开也不替他改回外放。
    func testAfterUserPickHeadsetGoneDoesNotReapplySpeaker() {
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .oldDeviceGone, route: bare, prefersSpeaker: true, userChoseOutput: true, overrideIsOurs: false
        )
        XCTAssertFalse(reaction.reapplySpeaker)
        XCTAssertTrue(reaction.restartCapture, "输入照样要跟上")
    }

    func testOtherRouteChangesOnlyRevivePlayback() {
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: .other, route: bare, prefersSpeaker: true, userChoseOutput: false, overrideIsOurs: false
        )
        XCTAssertEqual(reaction, AudioRoutePolicy.CallReaction(reviveCallPlayback: true))
        XCTAssertEqual(AudioRouteChangeKind(rawReason: 1), .newDevice)
        XCTAssertEqual(AudioRouteChangeKind(rawReason: 2), .oldDeviceGone)
        XCTAssertEqual(AudioRouteChangeKind(rawReason: 4), .override)
        XCTAssertEqual(AudioRouteChangeKind(rawReason: 3), .other)
    }

    func testRouteLabel() {
        XCTAssertEqual(AudioRoutePolicy.label(outputs: [(.bluetoothHFP, "AirPods")]), "🎧 AirPods")
        XCTAssertEqual(AudioRoutePolicy.label(outputs: [(.speaker, "扬声器")]), "扬声器")
        XCTAssertEqual(AudioRoutePolicy.label(outputs: [(.receiver, "Receiver")]), "听筒")
        XCTAssertEqual(AudioRoutePolicy.label(outputs: []), "没有输出")
    }

    // ── 采集起不来：两档重试，不永久放弃 ─────────────

    func testFastThenSlowRestartIntervals() {
        XCTAssertEqual(CaptureFlowPolicy.restartInterval(afterRestarts: 0), CaptureFlowPolicy.minRestartInterval)
        XCTAssertEqual(CaptureFlowPolicy.restartInterval(afterRestarts: 4), CaptureFlowPolicy.minRestartInterval)
        XCTAssertEqual(CaptureFlowPolicy.restartInterval(afterRestarts: 5), CaptureFlowPolicy.slowRestartInterval)
        XCTAssertFalse(CaptureFlowPolicy.inSlowPhase(restartsInARow: 4))
        XCTAssertTrue(CaptureFlowPolicy.inSlowPhase(restartsInARow: 5))
        XCTAssertGreaterThan(CaptureFlowPolicy.maxTotalRestarts, CaptureFlowPolicy.maxRestartsInARow)
    }

    /// 真机 19:53:56 的形状：挂断后十几秒里快档 5 次全撞上「运行时出错」。
    /// 以前这里就判死、永久停手；现在转慢档，隔 10 秒接着试。
    func testFiveFailuresNoLongerGiveUp() {
        let five = CaptureFlowPolicy.maxRestartsInARow
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: false, interrupted: false, sinceLastBuffer: nil, sinceStart: 4,
                sinceLastRestart: 3.2, restartsInARow: five
            ),
            .wait,
            "慢档：离上次不到 10 秒先等"
        )
        guard case .restart = CaptureFlowPolicy.decide(
            running: false, interrupted: false, sinceLastBuffer: nil, sinceStart: 11,
            sinceLastRestart: 10.5, restartsInARow: five
        ) else { return XCTFail("快档用完了该转慢档接着试，不是停手") }
    }

    func testGivesUpOnlyAfterBothPhases() {
        let all = CaptureFlowPolicy.maxTotalRestarts
        guard case .giveUp = CaptureFlowPolicy.decide(
            running: false, interrupted: false, sinceLastBuffer: nil, sinceStart: 11,
            sinceLastRestart: 11, restartsInARow: all
        ) else { return XCTFail("两档都用完才停手") }
        guard case .restart = CaptureFlowPolicy.decide(
            running: false, interrupted: false, sinceLastBuffer: nil, sinceStart: 11,
            sinceLastRestart: 11, restartsInARow: all - 1
        ) else { return XCTFail() }
    }

    /// 全 0 在慢档里也接着隔 10 秒重起，而不是像以前那样 5 次之后就干等。
    func testAllZeroKeepsRetryingSlowly() {
        let five = CaptureFlowPolicy.maxRestartsInARow
        guard case .restart = CaptureFlowPolicy.decide(
            running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
            sinceLastRestart: 10.5, restartsInARow: five, digitalSilence: 10
        ) else { return XCTFail("全 0、快档用完：慢档接着重起") }
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: true, interrupted: false, sinceLastBuffer: 0.02, sinceStart: 30,
                sinceLastRestart: 4, restartsInARow: five, digitalSilence: 10
            ),
            .wait
        )
    }

    /// 停了手之后，用户下一次开口（按住说话 / 按住打断 / 通话开始送麦克风）就从头再来。
    func testTalkStartsANewRoundAfterGivingUp() {
        XCTAssertTrue(CaptureRecoveryPolicy.newRoundOnTalk(engineInputHopeless: true, gaveUp: true, captureRunning: false))
        XCTAssertTrue(CaptureRecoveryPolicy.newRoundOnTalk(engineInputHopeless: true, gaveUp: false, captureRunning: false))
        XCTAssertFalse(
            CaptureRecoveryPolicy.newRoundOnTalk(engineInputHopeless: true, gaveUp: false, captureRunning: true),
            "在跑的交给巡查，不在开口那一刻去拆它"
        )
        XCTAssertFalse(
            CaptureRecoveryPolicy.newRoundOnTalk(engineInputHopeless: false, gaveUp: true, captureRunning: false),
            "引擎 tap 那条路不归兜底管"
        )
    }
}
