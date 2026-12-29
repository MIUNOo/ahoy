// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 手机本机识别（2026-10-20）里和识别器无关的那一半：选哪条识别路 / 退回火山的原因、
/// 协议帧、一句话的生命周期（开始、端点、定稿、丢弃、延迟）、字幕气泡。
/// 识别器本身（SpeechAnalyzer）只能真机验，见 `docs/2026-10-20-手机本机识别.md` 的清单。

// MARK: - 选路与退回

final class RecognitionSelectorTests: XCTestCase {
    func testDefaultIsOnDevice() {
        XCTAssertEqual(RecognitionChoice.default, .onDevice)
        XCTAssertEqual(RecognitionChoice.onDevice.label, "手机本机")
        XCTAssertEqual(RecognitionChoice.volcano.label, "火山（Mac）")
    }

    func testOnDeviceOnlyWhenReadyAndGatewaySupportsIt() {
        XCTAssertEqual(RecognitionSelector.route(choice: .onDevice, status: .ready, gatewaySupportsClientASR: true), .onDevice)
        XCTAssertEqual(
            RecognitionSelector.route(choice: .onDevice, status: .ready, gatewaySupportsClientASR: false),
            .volcano(reason: OnDeviceFallback.gatewayTooOld.reason)
        )
        XCTAssertEqual(
            RecognitionSelector.route(choice: .onDevice, status: .ready, gatewaySupportsClientASR: nil),
            .volcano(reason: "还没连上 Mac 的网关"),
            "网关没表态：宁可多走一会儿火山"
        )
        XCTAssertEqual(RecognitionSelector.route(choice: .volcano, status: .ready, gatewaySupportsClientASR: true), .volcano(reason: nil))
    }

    func testEveryFallbackReasonFallsBackToVolcano() {
        let reasons: [OnDeviceFallback] = [
            .systemTooOld, .deviceUnsupported, .localeUnsupported,
            .assetsUnavailable("磁盘满了"), .engineFailed("坏了"), .gatewayTooOld, .notOnThisPlatform,
        ]
        for why in reasons {
            XCTAssertEqual(
                RecognitionSelector.route(choice: .onDevice, status: .unavailable(why), gatewaySupportsClientASR: true),
                .volcano(reason: why.reason)
            )
            XCTAssertEqual(
                RecognitionSelector.statusLine(choice: .onDevice, status: .unavailable(why), gatewaySupportsClientASR: true, active: false),
                "不可用，已改用火山：\(why.reason)"
            )
        }
        XCTAssertEqual(OnDeviceFallback.systemTooOld.reason, "系统低于 iOS 26")
        XCTAssertTrue(OnDeviceFallback.engineFailed("x").retryable)
        XCTAssertTrue(OnDeviceFallback.assetsUnavailable("x").retryable)
        XCTAssertFalse(OnDeviceFallback.localeUnsupported.retryable)
        XCTAssertFalse(OnDeviceFallback.systemTooOld.retryable)
    }

    func testStatusLines() {
        func line(_ status: OnDeviceASRStatus, gateway: Bool? = true, active: Bool = false) -> String {
            RecognitionSelector.statusLine(choice: .onDevice, status: status, gatewaySupportsClientASR: gateway, active: active)
        }
        XCTAssertEqual(line(.ready, active: true), "本机识别就绪")
        XCTAssertEqual(line(.downloading(fraction: 0.426)), "正在下载中文模型 43%")
        XCTAssertEqual(line(.downloading(fraction: nil)), "正在下载中文模型…")
        XCTAssertEqual(line(.checking), "正在检查本机识别…")
        XCTAssertEqual(line(.ready, gateway: false), "不可用，已改用火山：\(OnDeviceFallback.gatewayTooOld.reason)")
        XCTAssertEqual(
            RecognitionSelector.statusLine(choice: .volcano, status: .ready, gatewaySupportsClientASR: true, active: false),
            "用火山识别（音频送到 Mac）"
        )
    }

    func testHelloAsksOnlyWhenReady() {
        XCTAssertTrue(RecognitionSelector.asksForClientASR(choice: .onDevice, status: .ready))
        XCTAssertFalse(RecognitionSelector.asksForClientASR(choice: .onDevice, status: .downloading(fraction: 0.5)))
        XCTAssertFalse(RecognitionSelector.asksForClientASR(choice: .volcano, status: .ready))
    }

    func testGatewayCapability() {
        XCTAssertNil(GatewayASRCapability.supports(nil))
        XCTAssertEqual(GatewayASRCapability.supports(["mute"]), false)
        XCTAssertEqual(GatewayASRCapability.supports(["mute", "client_asr"]), true)
    }

    func testLockedFlag() {
        let flag = LockedFlag()
        XCTAssertFalse(flag.isOn)
        flag.set(true)
        XCTAssertTrue(flag.isOn)
    }
}

// MARK: - 协议帧

final class ClientASRFrameTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let text = try frame.jsonString()
        let data = try XCTUnwrap(text.data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    func testHelloCarriesAsrOnlyWhenAsked() throws {
        XCTAssertEqual(try json(.hello(token: nil, deviceToken: nil, platform: "ios", asr: "client"))["asr"] as? String, "client")
        XCTAssertNil(try json(.hello(token: nil, deviceToken: nil, platform: "ios"))["asr"], "老样子不带")
    }

    func testAsrMode() throws {
        XCTAssertEqual(try json(.asrMode(client: true)) as NSDictionary, ["type": "asr_mode", "mode": "client"])
        XCTAssertEqual(try json(.asrMode(client: false)) as NSDictionary, ["type": "asr_mode", "mode": "server"])
    }

    func testUtteranceStart() throws {
        XCTAssertEqual(
            try json(.utteranceStart(id: "ab-1", ptt: false)) as NSDictionary,
            ["type": "utterance_start", "utterance_id": "ab-1", "ptt": false]
        )
    }

    func testTranscriptFrames() throws {
        XCTAssertEqual(
            try json(.transcript(id: "ab-1", text: "看下", final: false)) as NSDictionary,
            ["type": "transcript", "utterance_id": "ab-1", "text": "看下", "final": false]
        )
        let latency = UtteranceLatency(firstPartialMs: 320, endpointToFinalMs: 140, voiceToFinalMs: 940)
        let fields = try json(.transcript(id: "ab-1", text: "看下磁盘", final: true, latency: latency))
        XCTAssertEqual(fields["final"] as? Bool, true)
        XCTAssertEqual(
            fields["latency"] as? NSDictionary,
            ["first_partial_ms": 320, "endpoint_to_final_ms": 140, "voice_to_final_ms": 940],
            "字段名和网关 latency.LatencyBook.client 一字不差"
        )
        let empty = try json(.transcript(id: "x", text: "", final: true, latency: UtteranceLatency()))
        XCTAssertNil(empty["latency"], "一个数都没有就不带")
    }

    func testServerFrames() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"capabilities","capabilities":["mute","client_asr"]}"#),
            .capabilities(["mute", "client_asr"])
        )
        XCTAssertEqual(ServerFrame.decode(#"{"type":"asr_mode","mode":"client"}"#), .asrMode(client: true))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"asr_mode","mode":"server"}"#), .asrMode(client: false))
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"utterance_drop","utterance_id":"ab-2","reason":"静音中"}"#),
            .utteranceDrop(id: "ab-2", reason: "静音中")
        )
        XCTAssertEqual(ServerFrame.capabilities([]).kindForWatchdog, "capabilities")
    }
}

// MARK: - 一句话的生命周期

final class ClientUtteranceTrackerTests: XCTestCase {
    private func tracker() -> ClientUtteranceTracker {
        ClientUtteranceTracker(idPrefix: "t")
    }

    private func text(_ s: String, final: Bool = false, _ start: Double, _ end: Double) -> RecognizerEvent {
        .text(s, isFinal: final, start: start, end: end)
    }

    func testPushToTalkLifecycle() {
        var t = tracker()
        XCTAssertEqual(t.press(audioNow: 0, now: 100), [.begin(id: "t-1", ptt: true)])
        XCTAssertEqual(t.recognizer(text("看一下", 0, 0.6), now: 100.5, audioNow: 0.6), [.partial(id: "t-1", text: "看一下")])
        XCTAssertEqual(t.recognizer(text("看一下磁盘", 0, 1.0), now: 100.9, audioNow: 1.0), [.partial(id: "t-1", text: "看一下磁盘")])
        // 按着的时候停顿再久也不算说完。
        XCTAssertEqual(t.tick(now: 105, audioNow: 1.0), [])
        XCTAssertEqual(t.release(audioNow: 1.2, now: 105.2), [.endpoint(id: "t-1", throughAudio: 1.2)])
        // 识别器把结果定到松手那一刻，定稿到了就发。
        let out = t.recognizer(text("看一下磁盘。", final: true, 0, 1.2), now: 105.4, audioNow: 1.2)
        XCTAssertEqual(out, [.final(id: "t-1", text: "看一下磁盘。",
                                    latency: UtteranceLatency(firstPartialMs: 500, endpointToFinalMs: 200, voiceToFinalMs: 200))])
        XCTAssertFalse(t.isBusy)
        XCTAssertEqual(t.finalized(id: "t-1", now: 105.5), [], "已经发过了")
    }

    func testFinalizedWithoutAFinalResultSendsWhatItHas() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        _ = t.recognizer(text("帮我提交", 0, 0.8), now: 0.5, audioNow: 0.8)
        _ = t.release(audioNow: 1.0, now: 1.0)
        let out = t.finalized(id: "t-1", now: 1.3)
        guard case .final(_, let text, let latency) = out.first else { return XCTFail("\(out)") }
        XCTAssertEqual(text, "帮我提交", "临时结果也算（尽力而为）")
        XCTAssertEqual(latency.endpointToFinalMs, 300)
    }

    func testEmptyPressGivesAnEmptyFinal() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        _ = t.release(audioNow: 0.5, now: 0.5)
        XCTAssertEqual(t.finalized(id: "t-1", now: 0.6),
                       [.final(id: "t-1", text: "", latency: UtteranceLatency(firstPartialMs: nil, endpointToFinalMs: 100, voiceToFinalMs: 100))])
    }

    func testCallOpensOnlyWhileListeningAndOnRealText() {
        var t = tracker()
        // 不在听：出了字也不开句。
        XCTAssertEqual(t.recognizer(text("回声", 0, 0.5), now: 1, audioNow: 0.5), [])
        XCTAssertEqual(t.setListening(true, audioNow: 0.5, now: 1), [])
        // 只有空白不开句。
        XCTAssertEqual(t.recognizer(text("  ", 0.5, 0.8), now: 1.2, audioNow: 0.8), [])
        XCTAssertEqual(t.recognizer(text("看下", 0.5, 1.0), now: 1.4, audioNow: 1.0),
                       [.begin(id: "t-1", ptt: false), .partial(id: "t-1", text: "看下")])
    }

    func testCallEndpointAfterHangoverOfSilence() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.voice(peak: 3000, audioEnd: 0.3, now: 0.3)
        _ = t.recognizer(text("看下磁盘", 0, 0.5), now: 0.6, audioNow: 0.5)
        _ = t.voice(peak: 3000, audioEnd: 1.0, now: 1.0)   // 最后一次有人声
        XCTAssertEqual(t.voice(peak: 50, audioEnd: 1.5, now: 1.5), [], "才停了 0.5 秒")
        XCTAssertEqual(t.voice(peak: 50, audioEnd: 1.81, now: 1.81), [], "2026-12-22 前 0.8 秒就收了；现在要 1.5 秒")
        XCTAssertEqual(t.voice(peak: 50, audioEnd: 2.49, now: 2.49), [], "差一点，还不够 1.5 秒")
        XCTAssertEqual(t.voice(peak: 50, audioEnd: 2.51, now: 2.51), [.endpoint(id: "t-1", throughAudio: 1.2)],
                       "末尾人声 + 0.2 秒尾音")
        let out = t.recognizer(text("看下磁盘。", final: true, 0, 1.2), now: 2.65, audioNow: 2.65)
        XCTAssertEqual(out, [.final(id: "t-1", text: "看下磁盘。",
                                    latency: UtteranceLatency(firstPartialMs: 0, endpointToFinalMs: 140, voiceToFinalMs: 1650))])
    }

    func testDefaultPauseIsOneAndAHalfSeconds() {
        XCTAssertEqual(ClientUtteranceTracker.Config().hangover, 1.5, "和网关 CALL_HANGOVER_MS 的默认值（1500）一起改")
        XCTAssertGreaterThanOrEqual(ClientUtteranceTracker.Config().noisyQuietCap - ClientUtteranceTracker.Config().hangover, 1.7,
                                    "停顿里字不变、接着说之后新字还要晚一秒上下：这道闸得比停顿长出一截")
    }

    /// 2026-12-22 真机：「The login test is flaky.（喘口气）Find out why and fix it…」
    /// 第一句说完停了一秒多，半句就被派出去了。停顿不到 1.5 秒接着说，还是同一句。
    func testABreathBetweenTwoSentencesStaysOneUtterance() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.voice(peak: 3000, audioEnd: 0.5, now: 0.5)
        _ = t.recognizer(text("The login test is flaky.", 0, 1.8), now: 1.9, audioNow: 1.9)
        _ = t.voice(peak: 3000, audioEnd: 2.0, now: 2.0)   // 第一句的最后一点人声
        var out: [ClientUtteranceTracker.Output] = []
        for step in 1...28 {                                // 停 1.4 秒（2.05 … 3.40）
            let now = 2.0 + Double(step) * 0.05
            out += t.voice(peak: 50, audioEnd: now, now: now)
        }
        XCTAssertEqual(out, [], "停顿不到 1.5 秒：不收尾")
        // 接着说第二句。新字晚一秒才到（识别器一秒一批）：这期间字一直没变，也不许收。
        for step in 29...49 {                               // 3.45 … 4.45
            let now = 2.0 + Double(step) * 0.05
            out += t.voice(peak: 3000, audioEnd: now, now: now)
        }
        XCTAssertEqual(out, [], "离上一次字变已经 2.5 秒（以前那道闸的数），人还在说，不许切")
        XCTAssertEqual(t.recognizer(text("The login test is flaky. Find out why", 0, 4.4), now: 4.5, audioNow: 4.5),
                       [.partial(id: "t-1", text: "The login test is flaky. Find out why")])
        XCTAssertEqual(t.openID, "t-1")
    }

    func testNoisyRoomEndsWhenTextStopsChanging() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("跑一下测试", 0, 0.5), now: 0.5, audioNow: 0.5)
        var out: [ClientUtteranceTracker.Output] = []
        for step in 1...30 {
            let now = 0.5 + Double(step) * 0.1
            out += t.voice(peak: 5000, audioEnd: now, now: now)  // 一直吵
        }
        XCTAssertEqual(out, [], "字停了才 3 秒（2026-12-22 前 2.5 秒就收了）")
        for step in 31...35 {
            let now = 0.5 + Double(step) * 0.1
            out += t.voice(peak: 5000, audioEnd: now, now: now)
        }
        XCTAssertEqual(out.count, 1)
        guard case .endpoint = out.first else { return XCTFail("\(out)") }
    }

    func testDetectorCanEndASentenceInANoisyRoom() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("好的", 0, 0.4), now: 0.4, audioNow: 0.4)
        _ = t.recognizer(.speech(detected: true, start: 0, end: 0.6), now: 0.6, audioNow: 0.6)
        _ = t.voice(peak: 5000, audioEnd: 1.0, now: 1.0)
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 0.6, end: 1.0), now: 1.0, audioNow: 1.0), [], "才 0.4 秒")
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 1.0, end: 1.5), now: 1.5, audioNow: 1.5), [],
                       "0.9 秒：2026-12-22 前这里就收了")
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 1.5, end: 2.2), now: 2.2, audioNow: 2.2),
                       [.endpoint(id: "t-1", throughAudio: 0.8)])
    }

    /// 字比声音晚到：开句时这句的人声检测器早就报过了。开句后第一个「没人声」得从那段人声的
    /// 末尾算停顿，不是从句子开头算——不然话音刚落就收尾。
    func testDetectorSpeechHeardBeforeTheFirstWordCounts() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(.speech(detected: true, start: 0, end: 1.5), now: 1.5, audioNow: 1.5)
        _ = t.voice(peak: 5000, audioEnd: 1.55, now: 1.55)
        _ = t.recognizer(text("The login test is flaky.", 0, 1.5), now: 1.55, audioNow: 1.55)
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 1.5, end: 1.75), now: 1.75, audioNow: 1.75), [],
                       "话音落下才 0.25 秒（从句子开头算是 1.75 秒）")
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 1.75, end: 2.75), now: 2.75, audioNow: 2.75), [], "1.25 秒")
        XCTAssertEqual(t.recognizer(.speech(detected: false, start: 2.75, end: 3.25), now: 3.25, audioNow: 3.25),
                       [.endpoint(id: "t-1", throughAudio: 1.7)])
    }

    func testLeavingListeningEndsTheSentenceNormally() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("帮我看日志", 0, 0.5), now: 0.5, audioNow: 0.5)
        XCTAssertEqual(t.setListening(false, audioNow: 0.7, now: 0.7), [.endpoint(id: "t-1", throughAudio: 0.7)],
                       "网关不在听了（比如汇报要念）：这句已经被认了，收尾照常发")
        XCTAssertEqual(t.recognizer(text("回声", 0.8, 1.2), now: 1.2, audioNow: 1.2), [], "不在听：不开新句")
    }

    func testFinalizeTimeoutSendsWhatItHas() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("提交", 0, 0.4), now: 0.4, audioNow: 0.4)
        _ = t.setListening(false, audioNow: 0.5, now: 0.5)
        XCTAssertEqual(t.tick(now: 3.0, audioNow: 0.5), [])
        guard case .final(_, let text, _) = t.tick(now: 3.6, audioNow: 0.5).first else { return XCTFail() }
        XCTAssertEqual(text, "提交")
    }

    func testDropOnMuteOrHangUp() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("删掉这个", 0, 0.5), now: 0.5, audioNow: 0.5)
        XCTAssertEqual(t.drop(reason: "静音", audioNow: 0.6), [.dropped(id: "t-1", reason: "静音")])
        // 被丢那段音频的晚到结果不复活。
        XCTAssertEqual(t.recognizer(text("删掉这个文件", final: true, 0, 0.6), now: 0.7, audioNow: 0.6), [])
        // 之后的新话照常开句。
        guard case .begin(let id, false)? = t.recognizer(text("新的一句", 0.7, 1.0), now: 1.0, audioNow: 1.0).first else {
            return XCTFail()
        }
        XCTAssertEqual(id, "t-2")
    }

    func testDropOnlyTheSentenceTheGatewayRejected() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("一", 0, 0.3), now: 0.3, audioNow: 0.3)
        XCTAssertEqual(t.drop(id: "other", reason: "x", audioNow: 0.3), [])
        XCTAssertEqual(t.drop(id: "t-1", reason: "agent 在说", audioNow: 0.3), [.dropped(id: "t-1", reason: "agent 在说")])
    }

    func testDropWhileFinishing() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        _ = t.recognizer(text("删掉", 0, 0.3), now: 0.3, audioNow: 0.3)
        _ = t.release(audioNow: 0.4, now: 0.4)
        XCTAssertEqual(t.drop(reason: "挂断", audioNow: 0.4), [.dropped(id: "t-1", reason: "挂断")])
        XCTAssertEqual(t.finalized(id: "t-1", now: 0.5), [], "丢了的不再出定稿")
    }

    func testSegmentsAccumulate() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        _ = t.recognizer(text("先跑测试", final: true, 0, 1), now: 1, audioNow: 1)
        XCTAssertEqual(t.recognizer(text("再提交", 1, 1.5), now: 1.5, audioNow: 1.5), [.partial(id: "t-1", text: "先跑测试再提交")])
    }

    func testPartialBurstsAreThrottledAndTheRestFlushedByTick() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 10)
        XCTAssertEqual(t.recognizer(text("帮", 0, 1.1), now: 11.000, audioNow: 1.1), [.partial(id: "t-1", text: "帮")])
        // 一批里逐字吐（实测几毫秒十几条）：不每条都发。
        XCTAssertEqual(t.recognizer(text("帮我", 0, 1.1), now: 11.002, audioNow: 1.1), [])
        XCTAssertEqual(t.recognizer(text("帮我看", 0, 1.1), now: 11.004, audioNow: 1.1), [])
        XCTAssertEqual(t.tick(now: 11.1, audioNow: 1.1), [])
        XCTAssertEqual(t.tick(now: 11.16, audioNow: 1.1), [.partial(id: "t-1", text: "帮我看")], "剩下的由 tick 补发")
        XCTAssertEqual(t.tick(now: 11.5, audioNow: 1.1), [], "没变就不再发")
    }

    func testNormalizeDropsSpacesBeforeChinesePunctuation() {
        XCTAssertEqual(ClientUtteranceTracker.normalize(" 有哪些文件 ，然后跑一下测试 。"), "有哪些文件，然后跑一下测试。")
        XCTAssertEqual(ClientUtteranceTracker.normalize("看一下 git 的 diff"), "看一下 git 的 diff", "英文词之间的空格不动")
    }

    // ── 坏定稿（2026-12-29，国区真机 build 286 + Mac 上复现的原文）──────────

    /// 按住说一句：先来临时结果，再来定稿，返回最后发出去的字。
    private func said(_ results: [(String, Bool)]) -> String? {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        var at = 0.0
        for (s, final) in results {
            _ = t.recognizer(text(s, final: final, at, at + 1), now: at + 1, audioNow: at + 1)
            at += 1
        }
        _ = t.release(audioNow: at + 0.5, now: at + 0.5)
        guard case .final(_, let text, _)? = t.finalized(id: "t-1", now: at + 0.6).first else { return nil }
        return text
    }

    func testJunkFinalsFromThePhoneWithoutVolatileText() {
        XCTAssertEqual(said([(".....", true)]), "")
        XCTAssertEqual(said([("., what's up? All good?", true)]), "what's up? All good?")
        XCTAssertEqual(said([(", to., hello to me.", true)]), "hello to me.", "夹在两串标点中间的词是凭空多出来的")
        XCTAssertEqual(said([("，。。看一下磁盘。", true)]), "看一下磁盘。")
    }

    func testJunkHeadIsCutWhereTheVolatileTextStarts() {
        XCTAssertEqual(said([("Say another whole sentence to me.", false), (",.., say another whole sentence to me.", true)]),
                       "say another whole sentence to me.")
        XCTAssertEqual(said([("Hi, Test connection and reply hello to me.", false),
                             (",... Hi, chest connection and reply hello to me.", true)]),
                       "Hi, chest connection and reply hello to me.")
        XCTAssertEqual(said([("Find out why the login test is flaky and fix it.", false),
                             (", you.. Find out why the login test is flaky and fix it.", true)]),
                       "Find out why the login test is flaky and fix it.")
    }

    func testVolatileWordsWinWhenTheFinalLostThem() {
        let hi = "Hi, testest connection and reply hello to me."
        XCTAssertEqual(said([(hi, false), (",.. Test connection and reply hello to me.", true)]), hi, "开头的 Hi 丢了")
        let find = "Find out why the login test is flaky and fix it."
        XCTAssertEqual(said([(find, false), (", you..............", true)]), find)
        XCTAssertEqual(said([("Say another whole sentence to me.", false), ("to.....", true)]), "Say another whole sentence to me.")
        XCTAssertEqual(said([("What's up?", false), (",..", true), ("All good?", true)]), "What's up? All good?")
        XCTAssertEqual(said([("帮我看一下登录页", false), ("。。。", true)]), "帮我看一下登录页")
        XCTAssertEqual(said([("Fix the login test", false), ("the login test.", true)]), "Fix the login test")
    }

    func testGoodFinalsAreTakenAsTheyAre() {
        XCTAssertEqual(said([("Hi, testest connection", false), ("Hi, test connection.", true)]), "Hi, test connection.")
        XCTAssertEqual(said([("What's up? All good", false), ("What's up?", true), ("All good?", true)]), "What's up? All good?",
                       "一段临时结果分两次定稿：不算丢字")
        XCTAssertEqual(said([("帮我看一下登陆业的测试", false), ("帮我看一下登录页的测试。", true)]), "帮我看一下登录页的测试。")
        XCTAssertEqual(said([("uh", false), ("Run the tests.", true)]), "Run the tests.")
    }

    func testARescuedPieceDoesNotRepeatTheNextOne() {
        XCTAssertEqual(said([("What's up? All good", false), (",..", true), ("All good?", true)]), "What's up? All good?")
        XCTAssertEqual(said([("Stop.", false), ("", true), ("Stop.", true)]), "Stop.")
        XCTAssertEqual(said([("No.", true), ("No.", true)]), "No. No.", "真说了两遍的留着")
    }

    func testLegitimatePunctuationIsLeftAlone() {
        for s in [".env is missing", ".5 is too low", "./run.sh fails", "../docs is empty", "/usr/bin is fine",
                  "--help prints nothing", "'s what I said", "wait... what", "3.5 or 4", "\"yes\" is fine"] {
            XCTAssertEqual(said([(s, true)]), s)
        }
        XCTAssertEqual(said([("run the tests", true), (", and then push", true)]), "run the tests, and then push")
        XCTAssertEqual(said([("看一下磁盘", true), ("。", true)]), "看一下磁盘。")
        XCTAssertEqual(said([("Run it.", true), ("...", true), ("Then push.", true)]), "Run it. Then push.", "中间只有标点的段去掉")
        XCTAssertEqual(said([(", .env is missing", true)]), ".env is missing")
    }

    func testPartialsAreCleanedToo() {
        var t = tracker()
        _ = t.press(audioNow: 0, now: 0)
        XCTAssertEqual(t.recognizer(text(".....", 0, 1), now: 1, audioNow: 1), [], "只有标点：字幕不动")
        XCTAssertEqual(t.recognizer(text("., what's up?", 0, 1), now: 1.5, audioNow: 1), [.partial(id: "t-1", text: "what's up?")])
    }

    func testPunctuationOnlyDoesNotOpenASentence() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        XCTAssertEqual(t.recognizer(text(".....", 0, 1), now: 1, audioNow: 1), [])
        XCTAssertEqual(t.recognizer(text(",..", final: true, 0, 1), now: 1.1, audioNow: 1), [])
        XCTAssertEqual(t.recognizer(text("., what's up?", 1, 2), now: 2, audioNow: 2),
                       [.begin(id: "t-1", ptt: false), .partial(id: "t-1", text: "what's up?")])
    }

    func testLateResultsOfAFinishedSentenceDoNotOpenANewOne() {
        var t = tracker()
        _ = t.setListening(true, audioNow: 0, now: 0)
        _ = t.recognizer(text("好", 0, 0.3), now: 0.3, audioNow: 0.3)
        _ = t.setListening(false, audioNow: 0.5, now: 0.5)
        _ = t.finalized(id: "t-1", now: 0.6)
        _ = t.setListening(true, audioNow: 0.5, now: 1.0)
        XCTAssertEqual(t.recognizer(text("好的", final: true, 0, 0.5), now: 1.1, audioNow: 0.5), [], "上一句范围里的晚到结果")
    }
}

// MARK: - 延迟汇总

final class LatencyStatsTests: XCTestCase {
    func testPercentilesMatchTheGateway() {
        XCTAssertNil(LatencyStats.percentile([], 50))
        XCTAssertEqual(LatencyStats.percentile([100], 90), 100)
        XCTAssertEqual(LatencyStats.percentile(Array(1...10), 50), 5)
        XCTAssertEqual(LatencyStats.percentile(Array(1...10), 90), 9)
    }

    func testSummaryLine() {
        var stats = LatencyStats()
        XCTAssertTrue(stats.isEmpty)
        stats.add(UtteranceLatency(firstPartialMs: 300, endpointToFinalMs: 100, voiceToFinalMs: 900))
        stats.add(UtteranceLatency(firstPartialMs: 500, endpointToFinalMs: 300, voiceToFinalMs: 1100))
        XCTAssertEqual(
            stats.summary,
            "本机识别延迟汇总：2 句，首字 p50 300 / p90 500 毫秒，说完到定稿 p50 100 / p90 300 毫秒，末尾人声到定稿 p50 900 / p90 1100 毫秒"
        )
        stats.reset()
        XCTAssertTrue(stats.isEmpty)
    }
}

// MARK: - 字幕气泡

final class LiveCaptionTests: XCTestCase {
    func testGrowsThenTurnsFinalThenGivesWayToTheRealLine() {
        var c = LiveCaption()
        c.begin(id: "a", now: 0)
        XCTAssertEqual(c.bubble?.displayText, "…")
        XCTAssertEqual(c.bubble?.final, false)
        c.update(id: "a", text: "看下", now: 0.3)
        c.update(id: "a", text: "看下磁盘", now: 0.6)
        XCTAssertEqual(c.bubble?.text, "看下磁盘")
        c.instructionLineArrived()
        XCTAssertNotNil(c.bubble, "还在说的不让位")
        c.finish(id: "a", text: "看下磁盘。", now: 1)
        XCTAssertEqual(c.bubble, LiveCaption.Bubble(id: "a", text: "看下磁盘。", final: true, updatedAt: 1))
        c.instructionLineArrived()
        XCTAssertNil(c.bubble)
    }

    func testDroppedOnMuteHangUpOrReject() {
        var c = LiveCaption()
        c.begin(id: "a", now: 0)
        c.update(id: "a", text: "删掉", now: 0.2)
        c.drop(id: "b")
        XCTAssertNotNil(c.bubble, "别的句子的作废不碰它")
        c.dropUnfinished()
        XCTAssertNil(c.bubble)
        c.begin(id: "c", now: 1)
        c.finish(id: "c", text: "说完了", now: 1.5)
        c.dropUnfinished()
        XCTAssertNotNil(c.bubble, "说完了的照常派，挂断不撤")
        c.drop()
        XCTAssertNil(c.bubble)
    }

    func testEmptyFinalRemovesIt() {
        var c = LiveCaption()
        c.begin(id: "a", now: 0)
        c.finish(id: "a", text: "  ", now: 1)
        XCTAssertNil(c.bubble)
        c.begin(id: "b", now: 2)
        c.finish(id: "b", text: ".....", now: 3)
        XCTAssertNil(c.bubble, "只有标点 = 没听到")
        c.serverFinal(".....", now: 4)
        XCTAssertNil(c.bubble)
    }

    func testStaleUpdatesForAnotherSentenceAreIgnored() {
        var c = LiveCaption()
        c.begin(id: "a", now: 0)
        c.update(id: "old", text: "旧的", now: 0.1)
        XCTAssertEqual(c.bubble?.text, "")
    }

    func testExpires() {
        var c = LiveCaption()
        c.begin(id: "a", now: 0)
        c.finish(id: "a", text: "派出去了", now: 1)
        XCTAssertFalse(c.expire(now: 5))
        XCTAssertTrue(c.expire(now: 1 + LiveCaption.finalLinger))
        XCTAssertNil(c.bubble)
    }

    func testVolcanoCaptionsAccumulate() {
        var c = LiveCaption()
        c.serverPartial("先跑", now: 0)
        XCTAssertEqual(c.bubble?.text, "先跑")
        c.serverFinal("先跑测试。", now: 0.5)
        XCTAssertEqual(c.bubble?.final, true)
        c.serverPartial("再提", now: 0.8)
        XCTAssertEqual(c.bubble?.text, "先跑测试。再提")
        XCTAssertEqual(c.bubble?.final, false)
        c.serverFinal("再提交。", now: 1)
        XCTAssertEqual(c.bubble?.text, "先跑测试。再提交。")
        c.instructionLineArrived()
        XCTAssertNil(c.bubble)
        c.serverPartial("新的", now: 2)
        XCTAssertEqual(c.bubble?.text, "新的", "上一轮攒的清掉了")
    }
}
