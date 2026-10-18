// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 持续通话里的临时静音（2026-10-13；2026-10-15 第二轮：静音球进底排、乐观落地、
/// 静音时按住说话按不动、所有上行巡查认静音）。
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

    func testNoAudioErrorKeepsItsCode() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"error","message":"没声音","code":"no_audio"}"#),
            .error(message: "没声音", code: ServerFrame.noAudioCode)
        )
        XCTAssertEqual(ServerFrame.decode(#"{"type":"error","message":"坏了"}"#), .error(message: "坏了"))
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

    func testResetOnHangUpOrNewCall() {
        var state = CallMuteState()
        state.setMuted(true)
        state.reset()
        XCTAssertEqual(state, CallMuteState())
        XCTAssertTrue(state.sendsAudio)
    }

    func testMutingWhileHoldingInterruptDiscardsThatSentence() {
        // 正按着「按住打断」时被系统静音键静音：按「没说完」丢掉，然后静音。
        XCTAssertTrue(TalkRelease.muted.discards)
        XCTAssertEqual(TalkRelease.muted.frame, .talkEndForced)
    }

    // ── 乐观落地：回声不再落一遍 ──────────────────────

    func testOwnCallKitRequestsAreEchoesButSystemPressesAreNot() {
        var filter = MuteEchoFilter()
        let muteTap = UUID(), unmuteTap = UUID(), systemPress = UUID()
        // 连点两下：静音、取消。两下都已经在 App 里当场落地了。
        filter.requested(muteTap)
        filter.requested(unmuteTap)
        // CallKit 依次执行回来：都是回声，不许再拨一遍（不然界面闪回「静音」）。
        XCTAssertTrue(filter.isEcho(muteTap))
        XCTAssertTrue(filter.isEcho(unmuteTap))
        XCTAssertTrue(filter.isEmpty)
        // 系统通话界面上按的：不是回声，照常落地。
        XCTAssertFalse(filter.isEcho(systemPress))
    }

    func testRejectedRequestLeavesNoPendingEcho() {
        var filter = MuteEchoFilter()
        let tap = UUID()
        filter.requested(tap)
        filter.failed(tap)
        XCTAssertTrue(filter.isEmpty)
        XCTAssertFalse(filter.isEcho(tap))
    }

    // ── 界面上的字 ──────────────────────────────────

    func testMutedTexts() {
        XCTAssertEqual(CallMuteState.statusText, "已静音")
        XCTAssertEqual(CallMuteState.talkLabel, "已静音")
        XCTAssertEqual(CallMuteState.barText(elapsedSeconds: 192), "● 已静音 · 03:12")
        var state = CallMuteState()
        XCTAssertEqual(state.iconName, "mic.fill")
        XCTAssertEqual(state.accessibilityLabel, "静音")
        XCTAssertEqual(state.accessibilityValue, "麦克风开着")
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
    }

    // ── 上行闸 ──────────────────────────────────────

    func testUplinkGateDropsAndCounts() {
        let gate = UplinkMuteGate()
        XCTAssertTrue(gate.admit())
        gate.set(sending: false)
        XCTAssertFalse(gate.isSending)
        XCTAssertFalse(gate.admit())
        XCTAssertFalse(gate.admit(frames: 3))
        XCTAssertEqual(gate.takeDropped(), 4)
        XCTAssertEqual(gate.takeDropped(), 0, "读完清零")
        // 取消静音 = 拨开闸，下一块就放行（不重建任何东西）。
        gate.set(sending: true)
        XCTAssertTrue(gate.admit(frames: 2))
        XCTAssertEqual(gate.takeDropped(), 0)
    }

    // ── 右边那个按钮 ────────────────────────────────

    func testTalkButtonIsGreyAndDeadWhileMuted() {
        for agent in [AgentActivity.idle, .working, .waiting] {
            let muted = CallButtons.talkButton(
                inCall: true, agent: agent, isTalking: false, canTalk: true, authorized: true, muted: true
            )
            XCTAssertEqual(muted.label, "已静音", "\(agent)")
            XCTAssertFalse(muted.enabled, "静音时按住说话 / 按住打断按不动（\(agent)）")
            XCTAssertEqual(muted.tint, .off)
            XCTAssertFalse(muted.interrupts)
        }
        // 采集没活也是「已静音」：静音时那才是用户关心的事。
        let deadMuted = CallButtons.talkButton(
            inCall: true, agent: .idle, isTalking: false, canTalk: false, authorized: true, muted: true
        )
        XCTAssertEqual(deadMuted.label, "已静音")
    }

    func testTalkButtonInCallUnmutedIsUnchanged() {
        let idle = CallButtons.talkButton(
            inCall: true, agent: .idle, isTalking: false, canTalk: true, authorized: true
        )
        XCTAssertFalse(idle.enabled, "不静音时照旧灰掉（门在服务端）")
        XCTAssertEqual(idle.label, "通话中")
        let working = CallButtons.talkButton(
            inCall: true, agent: .working, isTalking: false, canTalk: true, authorized: true
        )
        XCTAssertEqual(working.label, "按住打断")
        XCTAssertTrue(working.enabled)
        let outside = CallButtons.talkButton(
            inCall: false, agent: .idle, isTalking: false, canTalk: true, authorized: true
        )
        XCTAssertEqual(outside.label, "按住说话")
    }

    // ── 静音期间挂上的上行横幅 ──────────────────────

    func testUnmuteClearsOnlyTheUplinkAlarmItRaised() {
        let alarm = "通话里收不到你的声音（送出的 250 帧全是静音）。先挂断，用「按住说话」。"
        XCTAssertTrue(MuteAlarm.clearsOnUnmute(serverError: alarm, raised: alarm))
        XCTAssertFalse(MuteAlarm.clearsOnUnmute(serverError: "ASR 配额用完了", raised: alarm), "别的横幅不归静音管")
        XCTAssertFalse(MuteAlarm.clearsOnUnmute(serverError: alarm, raised: nil))
        XCTAssertFalse(MuteAlarm.clearsOnUnmute(serverError: nil, raised: alarm))
    }
}

/// 2026-10-15 的「静音后检测不到麦克风」：复现卡住的形状，再钉住修法。
///
/// iOS 17 起 CallKit 通话静音时系统把 App 的麦克风输入压成全 0：兜底采集的块照来，
/// 内容全是 0。巡查（`CaptureFlowPolicy`）把它当成「采集在送空块」——1.5 秒全 0 就拆了
/// 重起，每 3 秒一次，5 次之后转慢档、把采集标成没活着（`CaptureDeadBanner` 挂出来、
/// 按钮灰掉）；拆的时候还在静音，重起来照样全 0，越拆越深。5 秒上行体检也一样把静音判成
/// 「送出的帧全是静音」，挂一条永远不清的红横幅。
final class MuteWatchdogTests: XCTestCase {
    /// 按真实节奏模拟兜底采集的每秒巡查：块 20ms 一块、内容由 `zero(t)` 决定，`muted(t)`
    /// 是此刻的静音，`unmuteAt` 时刻调一次 `resumeAfterMute`。返回过程中的动作和
    /// 「采集被标成没活着」那一刻（快档用完 = 横幅挂出来）。
    private struct Sim {
        var flow = CaptureFlow()
        var restarts = 0
        var lastRestart: TimeInterval?
        var startedAt: TimeInterval = 0
        var markedDead: TimeInterval?
        var actions: [(TimeInterval, CaptureFlowPolicy.Action)] = []

        mutating func run(
            from t0: TimeInterval, to t1: TimeInterval,
            zero: (TimeInterval) -> Bool, muted: (TimeInterval) -> Bool,
            unmuteAt: TimeInterval? = nil, honourMute: Bool
        ) {
            var t = t0
            var nextCheck = t0 + 1
            var resumed = false
            while t < t1 {
                t += 0.02
                if let u = unmuteAt, !resumed, t >= u, honourMute {
                    flow.resumeAfterMute(at: t)
                    resumed = true
                }
                flow.note(at: t)
                // 静音时 `capture()` 不量电平（闸关着）；老代码照量。
                if !(honourMute && muted(t)) {
                    flow.noteLevel(zero(t) ? 0 : 900, at: t)
                }
                if t >= nextCheck {
                    nextCheck += 1
                    let action = CaptureFlowPolicy.decide(
                        running: true, interrupted: false,
                        sinceLastBuffer: flow.lastBufferAt.map { t - $0 },
                        sinceStart: t - startedAt,
                        sinceLastRestart: lastRestart.map { t - $0 },
                        restartsInARow: restarts,
                        digitalSilence: flow.digitalSilence(now: t),
                        muted: honourMute && muted(t)
                    )
                    actions.append((t, action))
                    switch action {
                    case .restart:
                        restarts += 1
                        lastRestart = t
                        startedAt = t
                        flow.reset()
                        if CaptureFlowPolicy.inSlowPhase(restartsInARow: restarts), markedDead == nil {
                            markedDead = t
                        }
                    case .healthy:
                        // 和 `AudioIO.checkCaptureFlow` 一样：还在全 0 里不算恢复，不清零。
                        if flow.digitalSilence(now: t) == nil { restarts = 0 }
                    default:
                        break
                    }
                }
            }
        }

        var restartCount: Int {
            actions.filter { if case .restart = $0.1 { return true } else { return false } }.count
        }
    }

    /// 修之前的样子：静音 20 秒（系统压成全 0），巡查拆了一串、把采集标成没活着。
    func testReproduceStuckStateWithoutMuteAwareness() {
        var sim = Sim()
        sim.run(from: 0, to: 20, zero: { $0 >= 2 }, muted: { $0 >= 2 }, honourMute: false)
        XCTAssertGreaterThanOrEqual(sim.restartCount, CaptureFlowPolicy.maxRestartsInARow,
                                    "静音的全 0 被当成断流，一路拆到慢档")
        XCTAssertNotNil(sim.markedDead, "快档用完：采集标成没活着 → 「麦克风没接上」横幅")
    }

    /// 修好之后：静音期间巡查冻住，一次都不拆，采集一直算活着。
    func testMutedZerosNeverTriggerARestart() {
        var sim = Sim()
        sim.run(from: 0, to: 60, zero: { $0 >= 2 }, muted: { $0 >= 2 }, honourMute: true)
        XCTAssertEqual(sim.restartCount, 0)
        XCTAssertNil(sim.markedDead)
    }

    /// 取消静音：系统放开输入还要一百毫秒左右（真机网关日志 14:28:34「上行开始全 0」
    /// 0.1 秒），那一小段全 0 不许被算成「从静音起一直全 0」；真声音一来就是健康的。
    func testUnmuteResetsTheBaselineSoTheReleaseLagIsNotAnAlarm() {
        var sim = Sim()
        let unmute: TimeInterval = 20
        sim.run(
            from: 0, to: 30,
            zero: { $0 >= 2 && $0 < unmute + 0.1 }, muted: { $0 >= 2 && $0 < unmute },
            unmuteAt: unmute, honourMute: true
        )
        XCTAssertEqual(sim.restartCount, 0)
        XCTAssertNil(sim.markedDead)
        let after = sim.actions.filter { $0.0 > unmute + 0.5 }
        XCTAssertFalse(after.isEmpty)
        XCTAssertTrue(after.allSatisfy { $0.1 == .healthy }, "取消静音后巡查从干净状态接着看，一直健康")
    }

    /// 取消静音之后采集真的一直全 0（真坏了）：巡查照样认出来、照样重起——冻的只是静音那段。
    func testARealFailureAfterUnmuteIsStillCaught() {
        var sim = Sim()
        sim.run(
            from: 0, to: 30,
            zero: { $0 >= 2 }, muted: { $0 >= 2 && $0 < 10 },
            unmuteAt: 10, honourMute: true
        )
        let firstRestart = sim.actions.first { if case .restart = $0.1 { return true } else { return false } }
        XCTAssertNotNil(firstRestart)
        XCTAssertGreaterThan(firstRestart!.0, 10 + CaptureFlowPolicy.zeroSilenceSeconds - 0.01,
                             "从取消静音那一刻起数 1.5 秒，不把静音那段算进去")
    }

    /// 静音期间巡查冻住时，回来那一下别把冻住的时间当成断流。
    func testResumeAfterMuteDoesNotLookLikeAStall() {
        var flow = CaptureFlow()
        flow.note(at: 1)
        flow.resumeAfterMute(at: 30)
        let action = CaptureFlowPolicy.decide(
            running: true, interrupted: false,
            sinceLastBuffer: flow.lastBufferAt.map { 30.2 - $0 },
            sinceStart: 30, sinceLastRestart: nil, restartsInARow: 0,
            digitalSilence: flow.digitalSilence(now: 30.2)
        )
        XCTAssertEqual(action, .healthy)
        // 一块都没来过的会话：留着 nil，不编一个「上一块」。
        var never = CaptureFlow()
        never.resumeAfterMute(at: 30)
        XCTAssertNil(never.lastBufferAt)
    }

    func testMutedFreezesEvenAStoppedSession() {
        XCTAssertEqual(
            CaptureFlowPolicy.decide(
                running: false, interrupted: false, sinceLastBuffer: nil, sinceStart: 60,
                sinceLastRestart: nil, restartsInARow: 0, muted: true
            ),
            .wait,
            "静音时一律不动；取消静音时 `AudioIO.setUplinkMuted` 按「用户开口」从头看一轮"
        )
    }

    // ── 5 秒上行体检 ────────────────────────────────

    func testCallUplinkCheckDoesNotJudgeWhileMuted() {
        var zeros = TalkTally()
        zeros.add(250, peak: 0)
        XCTAssertEqual(CallUplinkVerdict.judge(zeros), .digitalSilence, "修之前：静音的全 0 判成「全是静音」")
        XCTAssertEqual(CallUplinkVerdict.judge(zeros, muted: true), .muted)
        XCTAssertEqual(CallUplinkVerdict.judge(TalkTally(), muted: true), .muted, "静音时一帧没送也不算故障")
    }
}
