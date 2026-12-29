// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 真推送 WP5 运行时的纯规矩（`Protocol/PushRuntime.swift`）：登记退避、要不要重新登记、一轮铃的账、
/// 攒着的「稍后」、presence 去重、「连不上 Mac」的判定、提示音波形、来电名。
final class PushRuntimeTests: XCTestCase {
    // MARK: 退避

    func testRelayBackoffDoublesFromTwoSecondsUpToFiveMinutes() {
        XCTAssertEqual((1...10).map { RelayBackoff.delay(attempt: $0) }, [2, 4, 8, 16, 32, 64, 128, 256, 300, 300])
        XCTAssertEqual(RelayBackoff.delay(attempt: 0), 2, "从 1 数起，0 当 1")
        XCTAssertEqual(RelayBackoff.delay(attempt: 1000), 300, "不溢出")
    }

    func testRelayBackoffHonoursRetryAfter() {
        XCTAssertEqual(RelayBackoff.delay(attempt: 1, retryAfter: 60), 60, "中继说等 60 秒就等 60 秒")
        XCTAssertEqual(RelayBackoff.delay(attempt: 9, retryAfter: 10), 300, "退避更长就按退避")
        XCTAssertEqual(RelayBackoff.delay(attempt: 1, retryAfter: 999_999), 3600, "离谱的 retry_after 封顶")
        XCTAssertEqual(RelayBackoff.delay(attempt: 2, retryAfter: 0), 4)
    }

    // MARK: 要不要重新登记

    private let relay = URL(string: "https://relay.example.com")!
    private let token = Data(repeating: 0xAB, count: 32)

    private func credential(token: Data, iat: Int = 1_000, env: ApsEnvironment = .sandbox) -> PushCredential {
        let response = RelayRegisterResponse(handle: "h1.k1.abc", secret: String(repeating: "s", count: 43), kind: .voip,
                                             env: env, kid: "k1", iat: iat, reregisterAfter: 100)
        return PushCredential(response: response, token: token, relay: relay, bundle: "io.example.app")
    }

    func testRenewalKeepsAFreshMatchingCredential() {
        let decision = RelayRenewal.decide(stored: credential(token: token), token: token, env: .sandbox, relay: relay,
                                           bundle: "io.example.app", now: 1_050, forced: false)
        XCTAssertEqual(decision, .keep)
        XCTAssertEqual(RelayRenewal.decide(stored: credential(token: token), token: nil, env: .sandbox, relay: relay,
                                           bundle: "io.example.app", now: 1_050, forced: false), .keep,
                       "令牌还没到也不急着重登")
    }

    func testRenewalRegistersWhenMissingChangedAgedOrForced() {
        func decide(_ stored: PushCredential?, token: Data?, now: Int = 1_050, forced: Bool = false,
                    env: ApsEnvironment = .sandbox, bundle: String = "io.example.app") -> RelayRenewal.Decision {
            RelayRenewal.decide(stored: stored, token: token, env: env, relay: relay, bundle: bundle, now: now, forced: forced)
        }
        XCTAssertEqual(decide(nil, token: token), .register(reason: "missing"))
        XCTAssertEqual(decide(nil, token: nil), .waitForToken(reason: "missing"), "没令牌就等系统回调")
        XCTAssertEqual(decide(credential(token: Data(repeating: 1, count: 32)), token: token), .register(reason: "tokenChanged"))
        XCTAssertEqual(decide(credential(token: token), token: token, now: 2_000), .register(reason: "aged"))
        XCTAssertEqual(decide(credential(token: token), token: token, env: .production), .register(reason: "envChanged"))
        XCTAssertEqual(decide(credential(token: token), token: token, bundle: "other"), .register(reason: "bundleChanged"))
        XCTAssertEqual(decide(credential(token: token), token: token, forced: true), .register(reason: "forced"))
        XCTAssertEqual(decide(credential(token: token), token: nil, forced: true), .waitForToken(reason: "forced"))
    }

    // MARK: 一轮铃的账

    func testWSReportIsAckedOnceAndRecognisedAsDuplicateLater() {
        var book = PushRingBook()
        XCTAssertFalse(book.noteReport(taskID: "t1", ringID: "t1.aa", now: 0), "第一次来：不是重复")
        XCTAssertEqual(book.takeAcks(answering: nil).map { $0.ringID }, ["t1.aa"])
        XCTAssertTrue(book.takeAcks(answering: nil).isEmpty, "同一条连接上只回执一次")
        XCTAssertTrue(book.noteReport(taskID: "t1", ringID: "t1.aa", now: 1), "同一轮又来一次：认得出")
        XCTAssertEqual(book.origin(of: "t1"), .ws)
    }

    func testPushRingIsAckedAfterConnectAndAgainAfterReconnect() {
        var book = PushRingBook()
        book.notePush(taskID: "t2", ringID: "t2.bb", now: 0)
        XCTAssertEqual(book.origin(of: "t2"), .push)
        XCTAssertEqual(book.takeAcks(answering: nil).map { $0.taskID }, ["t2"])
        book.connectionReset()
        XCTAssertEqual(book.takeAcks(answering: nil).map { $0.taskID }, ["t2"], "新连接上要重新报到")
        XCTAssertTrue(book.noteReport(taskID: "t2", ringID: "t2.bb", now: 2), "网关补发的 report = 同一轮")
        XCTAssertEqual(book.origin(of: "t2"), .push, "WS 补发不改来路")
    }

    func testAnsweredRingIsNeverReportedAgain() {
        var book = PushRingBook()
        book.notePush(taskID: "t3", ringID: "t3.cc", now: 0)
        XCTAssertTrue(book.takeAcks(answering: "t3").isEmpty, "正在接听的不报到（网关会回 stale 把它掐掉）")
        book.forget("t3")
        XCTAssertFalse(book.has("t3"))
        XCTAssertEqual(book.origin(of: "t3"), .ws, "没账 = WS 来路")
    }

    func testOldGatewayReportsWithoutRingIDAreNeverAcked() {
        var book = PushRingBook()
        book.noteReport(taskID: "t4", ringID: nil, now: 0)
        XCTAssertTrue(book.takeAcks(answering: nil).isEmpty)
    }

    func testPushNotificationTapCountsAsPushOriginWithoutAck() {
        var book = PushRingBook()
        book.notePushTap(taskID: "t5", now: 0)
        XCTAssertEqual(book.origin(of: "t5"), .push)
        book.connectionReset()
        XCTAssertTrue(book.takeAcks(answering: nil).isEmpty, "点开的通知没有 ring id，不报到")
    }

    func testAcksComeOutOldestFirstAndOldEntriesArePruned() {
        var book = PushRingBook()
        book.notePush(taskID: "b", ringID: "b.2", now: 10)
        book.noteReport(taskID: "a", ringID: "a.1", now: 5)
        XCTAssertEqual(book.takeAcks(answering: nil).map { $0.taskID }, ["a", "b"])
        book.prune(now: 10 + PushRingBook.maxAgeSeconds + 1)
        XCTAssertFalse(book.has("a"))
        XCTAssertFalse(book.has("b"))
    }

    // MARK: 攒着的「稍后」

    func testPendingDeclinesDrainOnceDropStaleAndDedupe() {
        var queue = PendingDeclines()
        queue.add("t1", now: 0)
        queue.add("t1", now: 1)
        queue.add("t2", now: 2)
        queue.add("", now: 3)
        XCTAssertEqual(queue.items.map { $0.taskID }, ["t1", "t2"])
        XCTAssertEqual(queue.drain(now: 3), ["t1", "t2"])
        XCTAssertTrue(queue.isEmpty)

        queue.add("old", now: 0)
        queue.add("new", now: 70)
        XCTAssertEqual(queue.drain(now: 70), ["new"], "一分钟前的不补发（可能落到下一轮头上）")
    }

    func testPendingDeclineIsCancelledByAnswerAndCapped() {
        var queue = PendingDeclines()
        queue.add("t1", now: 0)
        queue.remove("t1")
        XCTAssertTrue(queue.isEmpty)
        for i in 0..<20 { queue.add("t\(i)", now: Double(i)) }
        XCTAssertEqual(queue.items.count, PendingDeclines.maxCount)
        XCTAssertEqual(queue.items.first?.taskID, "t12", "只留最新的几条")
    }

    // MARK: presence

    func testPresenceIsSentOnlyWhenItChangesSinceHello() {
        var sync = PresenceSync()
        let bg = PushPresence(fg: false, keep: false)
        sync.helloSent(PushPresence(fg: true, keep: false))
        XCTAssertFalse(sync.shouldSend(PushPresence(fg: true, keep: false)), "hello 里带过了")
        XCTAssertTrue(sync.shouldSend(bg))
        XCTAssertFalse(sync.shouldSend(bg))
        XCTAssertTrue(sync.shouldSend(PushPresence.make(sceneActive: false, dutyEffective: false, inCall: false, callKitCallActive: true)),
                      "CallKit 来电在响 = keep")
        sync.reset()
        XCTAssertTrue(sync.shouldSend(bg))
    }

    // MARK: 连不上 Mac

    func testUnreachableOnlyForPushOriginNeverSpokeWhileDisconnected() {
        let never = ReportHandoff.Close.neverSpoke(taskID: "t", seconds: 30)
        XCTAssertTrue(ReportHandoff.isUnreachable(never, origin: .push, connected: false))
        XCTAssertFalse(ReportHandoff.isUnreachable(never, origin: .push, connected: true), "连上了只是 Mac 没念：老路子")
        XCTAssertFalse(ReportHandoff.isUnreachable(never, origin: .ws, connected: false), "WS 来的铃照旧")
        XCTAssertFalse(ReportHandoff.isUnreachable(.gatewayLost(taskID: "t"), origin: .push, connected: false))
        XCTAssertFalse(ReportHandoff.isUnreachable(.spokenThrough(taskID: "t"), origin: .push, connected: false))
    }

    // MARK: 没听到就留一条通知

    func testNoticeTable() {
        typealias E = MissedReport.Ending
        let table: [(String, E, Bool, MissedReport.Notice?)] = [
            ("汇报按了稍后", .declined(needsDecision: false), true, .declined(known: true)),
            ("请求按了稍后，过会儿还会响", .declined(needsDecision: true), true, nil),
            ("还不知道是哪种就按了稍后", .declined(needsDecision: nil), false, .declined(known: false)),
            ("早就结束了", .alreadyOver, true, nil),
            ("接了，等不到声音挂了", .hungUpBeforeVoice, true, .missed),
            ("听到一半自己挂的", .hungUpWhileSpeaking, true, nil),
            ("响够了没人接", .unanswered, false, .missed),
            ("推送到得太晚", .expired, false, .missed),
            ("系统没让它响", .systemRefused, true, .missed),
            ("系统自己结束的", .systemEnded, true, .missed),
            ("网关：没人接", .dismissed(reason: "timeout", ended: nil), true, .missed),
            ("网关：别的设备接了", .dismissed(reason: "taken", ended: nil), true, nil),
            ("网关：看过了", .dismissed(reason: "seen", ended: nil), true, nil),
            ("网关：都拒了", .dismissed(reason: "declined", ended: nil), true, nil),
            ("迟到，那一轮没人接", .dismissed(reason: "stale", ended: "timeout"), true, .missed),
            ("迟到，那一轮被接走了", .dismissed(reason: "stale", ended: "taken"), true, nil),
            ("迟到，看过了", .dismissed(reason: "stale", ended: "seen"), true, nil),
            ("迟到，老网关没说", .dismissed(reason: "stale", ended: nil), true, .missed),
            ("念完了", .closed(.spokenThrough(taskID: "t")), true, nil),
            ("念到一半断了", .closed(.gatewayLost(taskID: "t")), false, .unreachable),
            ("一直没开口，断着", .closed(.neverSpoke(taskID: "t", seconds: 20)), false, .unreachable),
            ("一直没开口，连着", .closed(.neverSpoke(taskID: "t", seconds: 20)), true, .missed),
        ]
        for (name, ending, connected, expected) in table {
            XCTAssertEqual(MissedReport.notice(for: ending, connected: connected), expected, name)
        }
        XCTAssertGreaterThan(MissedReport.guardSeconds, VoipPushDecision.localRingTimeoutSeconds)
    }

    func testMissedReportBook() {
        var book = MissedReportBook()
        book.noteNoticed("t")
        XCTAssertTrue(book.noticed.contains("t"))
        book.reopen("t")
        XCTAssertFalse(book.noticed.contains("t"), "又响起来了")
        XCTAssertFalse(book.settled("t", pushSentAt: 100))
        book.noteSettled("t", now: 200)
        XCTAssertTrue(book.settled("t", pushSentAt: 100), "听过之后才到的老推送：不算未接")
        XCTAssertFalse(book.settled("t", pushSentAt: 300), "同一个任务后来的新一轮照算")
        XCTAssertFalse(book.settled("other", pushSentAt: 100))
    }

    /// 按过「稍后」的只留那一条通知，直到它再响起来。
    func testDeclinedIsRememberedUntilItRingsAgain() {
        var book = MissedReportBook()
        book.noteDeclined("t", now: 200)
        XCTAssertTrue(book.declined.contains("t"))
        XCTAssertTrue(book.settled("t", pushSentAt: 100), "迟到的推送不再算未接")
        book.reopen("t")
        XCTAssertFalse(book.declined.contains("t"))
    }

    func testPushAnswerWaitsLongerThanWSAnswer() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t", connectionOpen: false, origin: .push)
        XCTAssertEqual(handoff.origin.voiceTimeoutSeconds, 30)
        _ = handoff.accept(taskID: "t", connectionOpen: true)
        XCTAssertEqual(handoff.origin.voiceTimeoutSeconds, 20, "不带来路 = WS，和以前一样")
    }

    // MARK: 提示音

    func testCueToneIsAValidMono16BitWav() throws {
        let data = CueTone.wav(CueTone.connecting)
        XCTAssertEqual(String(decoding: data.prefix(4), as: UTF8.self), "RIFF")
        XCTAssertEqual(String(decoding: data[8..<12], as: UTF8.self), "WAVE")
        func u32(_ at: Int) -> UInt32 { data[at..<at + 4].enumerated().reduce(0) { $0 | UInt32($1.element) << (8 * $1.offset) } }
        func u16(_ at: Int) -> UInt16 { UInt16(data[at]) | UInt16(data[at + 1]) << 8 }
        XCTAssertEqual(u16(20), 1, "PCM")
        XCTAssertEqual(u16(22), 1, "单声道")
        XCTAssertEqual(u32(24), UInt32(CueTone.sampleRate))
        XCTAssertEqual(u16(34), 16)
        let samples = (110 + 70 + 110) * CueTone.sampleRate / 1000
        XCTAssertEqual(Int(u32(40)), samples * 2)
        XCTAssertEqual(data.count, 44 + samples * 2)
        XCTAssertEqual(Int(u32(4)), data.count - 8)
        // 首尾淡入淡出：第一个样本是 0，峰值不超过设定的音量。
        let pcm = stride(from: 44, to: data.count, by: 2).map { Int16(bitPattern: u16($0)) }
        XCTAssertEqual(pcm.first, 0)
        XCTAssertLessThanOrEqual(Double(pcm.map { abs(Int($0)) }.max() ?? 0), CueTone.amplitude * Double(Int16.max) + 1)
        XCTAssertGreaterThan(pcm.map { abs(Int($0)) }.max() ?? 0, 1000, "听得见")
    }

    func testUnreachableCueDescends() {
        let hz = CueTone.unreachable.map(\.hz)
        XCTAssertEqual(hz, hz.sorted(by: >))
        XCTAssertEqual(CueTone.connecting.map(\.hz), CueTone.connecting.map(\.hz).sorted())
    }

    // MARK: 来电名

    func testCallerNameIsGenericUntilTheTitleIsKnown() {
        XCTAssertEqual(PushCallerName.named(nil), "Ahoy!")
        XCTAssertEqual(PushCallerName.named("  "), "Ahoy!")
        XCTAssertEqual(PushCallerName.named("修好登录页"), "Ahoy · 修好登录页")
        XCTAssertEqual(VoipPushDecision.localRingTimeoutSeconds, 55)
    }
}

/// 2026-12-06 真机：杀掉 App → 推送叫醒 → 接听 → 汇报念完转持续通话，麦克风没上线，挂断重打才好。
/// 这里是 `AppModel` 照着走的两条纯规则；采集那一半在 `LockScreenCallTests`。
final class PushAnsweredCallTests: XCTestCase {
    func testContinuationNeedsTheSettingACallKitCallAndTheMicrophone() {
        XCTAssertEqual(
            ReportCallContinuation.decide(continueSetting: true, hasCallKitCall: true, alreadyInCall: false, micAuthorized: true),
            .continueWithMic
        )
        XCTAssertEqual(
            ReportCallContinuation.decide(continueSetting: true, hasCallKitCall: true, alreadyInCall: false, micAuthorized: false),
            .reportOnlyMicUnavailable,
            "后台弹不出授权框：只念汇报，念完提示"
        )
        XCTAssertEqual(
            ReportCallContinuation.decide(continueSetting: false, hasCallKitCall: true, alreadyInCall: false, micAuthorized: false),
            .notApplicable, "设置关着：照旧只念汇报，不提示麦克风"
        )
        XCTAssertEqual(
            ReportCallContinuation.decide(continueSetting: true, hasCallKitCall: false, alreadyInCall: false, micAuthorized: true),
            .notApplicable, "App 内横幅 / 通知接听（没有 CallKit 来电）：照旧"
        )
        XCTAssertEqual(
            ReportCallContinuation.decide(continueSetting: true, hasCallKitCall: true, alreadyInCall: true, micAuthorized: true),
            .notApplicable, "已经在持续通话里（汇报直接念）：不再开一通"
        )
    }

    /// 推送叫醒后接听：系统交出音频会话（didActivate）时 WS 还在经 iroh 选路，`call_start` 发不出去。
    /// 改前它就这么丢了（网关不知道这通电话，汇报念完门不开）；现在连上补发，期间连接抖一下也不挂。
    func testACallStartThatCouldNotBeSentIsResentOnConnect() {
        var delivery = CallStartDelivery()
        XCTAssertFalse(delivery.hangsUpOnDisconnect(awaitingReport: true), "还没到 didActivate、在等汇报开口：不挂")
        XCTAssertTrue(delivery.hangsUpOnDisconnect(awaitingReport: false), "外呼还没接通就断了：照旧挂")

        delivery.attempted(sent: false)          // didActivate 时 socket 还没开出来
        XCTAssertTrue(delivery.resendOnConnect)
        XCTAssertFalse(delivery.hangsUpOnDisconnect(awaitingReport: false), "网关不知道这通电话：断了也不挂，等连上补发")

        delivery.attempted(sent: true)           // 连上了，补发
        XCTAssertFalse(delivery.resendOnConnect)
        XCTAssertTrue(delivery.hangsUpOnDisconnect(awaitingReport: true), "网关知道这通电话了：再断就照旧挂")

        delivery.reset()
        XCTAssertFalse(delivery.resendOnConnect)
    }

    func testTheNormalPathIsUnchanged() {
        var delivery = CallStartDelivery()
        delivery.attempted(sent: true)
        XCTAssertFalse(delivery.resendOnConnect, "连着的时候一次就发出去了，不补发")
        XCTAssertTrue(delivery.hangsUpOnDisconnect(awaitingReport: false))
    }
}
