// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 手机本机播报（2026-10-21）里和合成器无关的那一半：选哪条播报路 / 退回的原因、每句用哪个
/// 合成器、每日上限、系统语音怎么挑、协议帧、一句话从收到到播完的回执、PCM 切块、火山的帧格式
/// （拿网关 Python 拼出来的字节当金标准）、钥匙串的那层薄壳、固定句缓存。
/// 合成器本身（`AVSpeechSynthesizer.write`、火山直连）和真的出声只能真机验，见
/// `docs/2026-10-21-手机本机播报.md` 的清单。

private func hex(_ text: String) -> Data {
    var data = Data()
    var index = text.startIndex
    while index < text.endIndex {
        let next = text.index(index, offsetBy: 2)
        data.append(UInt8(text[index..<next], radix: 16)!)
        index = next
    }
    return data
}

// MARK: - 选路与退回

final class SpeechOutputSelectorTests: XCTestCase {
    func testDefaults() {
        XCTAssertEqual(SpeechOutputChoice.default, .onDevice)
        XCTAssertEqual(SpeechOutputChoice.onDevice.label, "手机本机")
        XCTAssertEqual(SpeechOutputChoice.mac.label, "火山（Mac）")
        XCTAssertEqual(SpeechEngineChoice.default, .system)
        XCTAssertEqual(SpeechEngineChoice.volcano.label, "火山（手机直连）")
    }

    func testOnDeviceOnlyOnPhoneWithVoiceAndGatewaySupport() {
        XCTAssertEqual(SpeechOutputSelector.route(choice: .onDevice, isPhone: true, hasChineseVoice: true, gatewaySupportsClientTTS: true), .onDevice)
        XCTAssertEqual(
            SpeechOutputSelector.route(choice: .onDevice, isPhone: true, hasChineseVoice: true, gatewaySupportsClientTTS: false),
            .mac(reason: SpeechFallback.gatewayTooOld.reason)
        )
        XCTAssertEqual(
            SpeechOutputSelector.route(choice: .onDevice, isPhone: true, hasChineseVoice: true, gatewaySupportsClientTTS: nil),
            .mac(reason: "还没连上 Mac 的网关"),
            "网关没表态：宁可多听一会儿网关合成的"
        )
        XCTAssertEqual(
            SpeechOutputSelector.route(choice: .onDevice, isPhone: false, hasChineseVoice: true, gatewaySupportsClientTTS: true),
            .mac(reason: SpeechFallback.notOnThisPlatform.reason)
        )
        XCTAssertEqual(
            SpeechOutputSelector.route(choice: .onDevice, isPhone: true, hasChineseVoice: false, gatewaySupportsClientTTS: true),
            .mac(reason: SpeechFallback.noChineseVoice.reason)
        )
        XCTAssertEqual(SpeechOutputSelector.route(choice: .mac, isPhone: true, hasChineseVoice: true, gatewaySupportsClientTTS: true), .mac(reason: nil))
    }

    func testHelloAsksOnlyOnPhoneWhenChosen() {
        XCTAssertTrue(SpeechOutputSelector.asksForClientTTS(choice: .onDevice, isPhone: true, hasChineseVoice: true))
        XCTAssertFalse(SpeechOutputSelector.asksForClientTTS(choice: .mac, isPhone: true, hasChineseVoice: true))
        XCTAssertFalse(SpeechOutputSelector.asksForClientTTS(choice: .onDevice, isPhone: false, hasChineseVoice: true), "Mac App 一直让网关合成")
        XCTAssertFalse(SpeechOutputSelector.asksForClientTTS(choice: .onDevice, isPhone: true, hasChineseVoice: false))
    }

    func testStatusLines() {
        func line(_ choice: SpeechOutputChoice = .onDevice, engine: SpeechEngineChoice = .system, gateway: Bool? = true, active: Bool = true, key: Bool = false, fallback: SpeechFallback? = nil) -> String {
            SpeechOutputSelector.statusLine(
                choice: choice, engine: engine, isPhone: true, hasChineseVoice: true,
                gatewaySupportsClientTTS: gateway, active: active, hasCloudKey: key, lastFallback: fallback
            )
        }
        XCTAssertEqual(line(.mac), "用 Mac 上的网关合成（火山）")
        XCTAssertEqual(line(), "本机播报就绪：系统语音")
        XCTAssertEqual(line(gateway: false, active: false), "不可用，已改用网关合成：\(SpeechFallback.gatewayTooOld.reason)")
        XCTAssertEqual(line(gateway: nil, active: false), "本机播报就绪（等连上网关就切过去）")
        XCTAssertEqual(line(engine: .volcano, key: false), "本机播报就绪：系统语音（没填火山的 App ID / Access Token）")
        XCTAssertEqual(line(engine: .volcano, key: true), "本机播报就绪：火山（手机直连）")
        XCTAssertEqual(line(engine: .volcano, key: true, fallback: .cloudTimeout), "火山直连没用上，这句改用系统语音：火山直连首包超时")
    }

    func testFallbackReasonsAreHumanAndDistinct() {
        let all: [SpeechFallback] = [
            .gatewayTooOld, .notOnThisPlatform, .noChineseVoice, .cloudNoKey,
            .cloudFailed("403"), .cloudTimeout, .cloudCapReached(5000),
        ]
        XCTAssertEqual(Set(all.map(\.reason)).count, all.count)
        XCTAssertTrue(SpeechFallback.cloudCapReached(5000).reason.contains("5000"))
        XCTAssertTrue(SpeechFallback.cloudFailed("403").reason.contains("403"))
    }

    func testGatewayCapability() {
        XCTAssertNil(GatewayTTSCapability.supports(nil), "老网关不发 capabilities")
        XCTAssertEqual(GatewayTTSCapability.supports(["mute", "client_asr"]), false)
        XCTAssertEqual(GatewayTTSCapability.supports(["mute", "client_asr", "client_tts"]), true)
    }
}

// MARK: - 每句用哪个合成器、每日上限

final class SpeechProviderPlanTests: XCTestCase {
    private let today = "2026-10-21"

    func testSystemEngineNeverUsesCloud() {
        let cap = DailyCharCap(limit: 0, day: today)
        XCTAssertEqual(SpeechProviderPlanner.plan(engine: .system, hasCloudKey: true, cap: cap, chars: 10), .system(fallback: nil))
    }

    func testCloudNeedsAKey() {
        let cap = DailyCharCap(limit: 0, day: today)
        XCTAssertEqual(SpeechProviderPlanner.plan(engine: .volcano, hasCloudKey: false, cap: cap, chars: 10), .system(fallback: .cloudNoKey))
        XCTAssertEqual(SpeechProviderPlanner.plan(engine: .volcano, hasCloudKey: true, cap: cap, chars: 10), .cloud)
    }

    func testCapIsWholeSentence() {
        var cap = DailyCharCap(limit: 100, day: today)
        cap.add(95)
        XCTAssertEqual(SpeechProviderPlanner.plan(engine: .volcano, hasCloudKey: true, cap: cap, chars: 5), .cloud, "正好用到上限：还行")
        XCTAssertEqual(
            SpeechProviderPlanner.plan(engine: .volcano, hasCloudKey: true, cap: cap, chars: 6),
            .system(fallback: .cloudCapReached(100)),
            "这一句会超：整句用系统语音，不拆"
        )
        XCTAssertEqual(cap.remaining, 5)
    }

    func testCapRollsOverAtMidnightAndZeroMeansUnlimited() {
        var cap = DailyCharCap(limit: 10, day: "2026-10-20", used: 10)
        XCTAssertFalse(cap.allows(1))
        cap.roll(to: "2026-10-20")
        XCTAssertEqual(cap.used, 10, "同一天不清")
        cap.roll(to: today)
        XCTAssertEqual(cap.used, 0)
        XCTAssertEqual(cap.day, today)
        XCTAssertTrue(cap.allows(10))
        let unlimited = DailyCharCap(limit: 0, day: today, used: 1_000_000)
        XCTAssertTrue(unlimited.allows(50_000))
        XCTAssertNil(unlimited.remaining)
    }

    func testCapSurvivesEncoding() throws {
        var cap = DailyCharCap(limit: 3000, day: today)
        cap.add(120)
        let data = try JSONEncoder().encode(cap)
        XCTAssertEqual(try JSONDecoder().decode(DailyCharCap.self, from: data), cap)
    }

    func testNegativeInputsAreClamped() {
        var cap = DailyCharCap(limit: -5, day: today, used: -3)
        XCTAssertEqual(cap.limit, 0)
        XCTAssertEqual(cap.used, 0)
        cap.add(-10)
        XCTAssertEqual(cap.used, 0)
    }

    func testDayKeyIsLocalCalendarDay() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Asia/Shanghai")!
        let date = Date(timeIntervalSince1970: 1_792_540_800)  // 2026-10-21 00:00 +08:00 附近
        XCTAssertEqual(DailyCharCap.dayKey(date, calendar: calendar).count, 10)
    }
}

// MARK: - 系统语音怎么挑、语速

final class SystemVoicePickerTests: XCTestCase {
    private let tingting = SystemVoiceInfo(id: "com.apple.voice.compact.zh-CN.Tingting", name: "Tingting", language: "zh-CN", quality: .standard)
    private let eddy = SystemVoiceInfo(id: "com.apple.eloquence.zh-CN.Eddy", name: "Eddy", language: "zh-CN", quality: .standard)
    private let tingtingEnhanced = SystemVoiceInfo(id: "com.apple.voice.enhanced.zh-CN.Tingting", name: "Tingting", language: "zh-CN", quality: .enhanced)
    private let lili = SystemVoiceInfo(id: "com.apple.voice.premium.zh-CN.Lili", name: "Lili", language: "zh-CN", quality: .premium)
    private let meijia = SystemVoiceInfo(id: "com.apple.voice.compact.zh-TW.Meijia", name: "Meijia", language: "zh-TW", quality: .premium)

    func testPremiumBeatsEnhancedBeatsStandard() {
        XCTAssertEqual(SystemVoicePicker.pick([tingting, tingtingEnhanced, lili, eddy], preferred: nil), lili)
        XCTAssertEqual(SystemVoicePicker.pick([tingting, tingtingEnhanced, eddy], preferred: nil), tingtingEnhanced)
    }

    func testFunVoicesLoseToPlainOnesAtTheSameQuality() {
        // 这台 Mac 上实测：Tingting（compact）+ 八个 eloquence，全是标准质量。
        XCTAssertEqual(SystemVoicePicker.pick([eddy, tingting], preferred: nil), tingting)
    }

    func testOnlyMandarinCounts() {
        XCTAssertEqual(SystemVoicePicker.chineseVoices([meijia, tingting]), [tingting])
        XCTAssertNil(SystemVoicePicker.pick([meijia], preferred: nil))
        let underscore = SystemVoiceInfo(id: "x", name: "X", language: "zh_CN", quality: .standard)
        XCTAssertEqual(SystemVoicePicker.chineseVoices([underscore]).count, 1)
    }

    func testPreferredWinsWhileInstalled() {
        XCTAssertEqual(SystemVoicePicker.pick([tingting, lili], preferred: tingting.id), tingting)
        XCTAssertEqual(SystemVoicePicker.pick([tingting, lili], preferred: "com.apple.voice.gone"), lili, "删掉了就退回自动挑")
    }

    func testListIsSortedByQuality() {
        XCTAssertEqual(SystemVoicePicker.chineseVoices([tingting, lili, tingtingEnhanced]).map(\.quality), [.premium, .enhanced, .standard])
        XCTAssertEqual(lili.label, "Lili · 高级")
    }

    func testOnlyStandardHint() {
        XCTAssertTrue(SystemVoicePicker.onlyStandard([tingting, eddy]))
        XCTAssertFalse(SystemVoicePicker.onlyStandard([tingting, tingtingEnhanced]))
        XCTAssertFalse(SystemVoicePicker.onlyStandard([]), "一个都没有是另一回事")
    }

    func testRateMapping() {
        XCTAssertEqual(SpeechRateMapping.systemRate(1), 0.5, accuracy: 0.0001, "1 倍 = 系统默认 0.5")
        XCTAssertEqual(SpeechRateMapping.systemRate(0.5), 0.35, accuracy: 0.0001)
        XCTAssertEqual(SpeechRateMapping.systemRate(2), 0.65, accuracy: 0.0001)
        XCTAssertEqual(SpeechRateMapping.systemRate(9), 0.65, accuracy: 0.0001, "超出范围夹住")
        XCTAssertEqual(SpeechRateMapping.volcanoRate(1), 0)
        XCTAssertEqual(SpeechRateMapping.volcanoRate(0.5), -50)
        XCTAssertEqual(SpeechRateMapping.volcanoRate(2), 100)
        XCTAssertEqual(SpeechRateMapping.label(1.2), "1.2 倍")
    }
}

// MARK: - 协议帧

final class ClientTTSFrameTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let text = try frame.jsonString()
        let data = try XCTUnwrap(text.data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    func testHelloCarriesTtsOnlyWhenAsked() throws {
        XCTAssertEqual(try json(.hello(token: nil, deviceToken: nil, platform: "ios", tts: "client"))["tts"] as? String, "client")
        XCTAssertNil(try json(.hello(token: nil, deviceToken: nil, platform: "ios", asr: "client"))["tts"], "老样子不带")
    }

    func testTtsModeFrame() throws {
        XCTAssertEqual(try json(.ttsMode(client: true)) as NSDictionary, ["type": "tts_mode", "mode": "client"])
        XCTAssertEqual(try json(.ttsMode(client: false)) as NSDictionary, ["type": "tts_mode", "mode": "server"])
    }

    func testSayAckFrames() throws {
        var started = SayAckFrame(speechID: "s3", event: .started)
        started.provider = .volcano
        started.firstAudioMs = 412
        started.fallback = nil
        XCTAssertEqual(
            try json(.sayAck(started)) as NSDictionary,
            ["type": "say_ack", "speech_id": "s3", "event": "started", "provider": "volcano", "first_audio_ms": 412]
        )
        var done = SayAckFrame(speechID: "s3", event: .done)
        done.provider = .system
        done.playedMs = 2300
        done.cloudChars = 14
        done.fallback = "火山直连首包超时"
        XCTAssertEqual(
            try json(.sayAck(done)) as NSDictionary,
            [
                "type": "say_ack", "speech_id": "s3", "event": "done", "provider": "system",
                "played_ms": 2300, "cloud_chars": 14, "fallback": "火山直连首包超时",
            ]
        )
        let aborted = SayAckFrame(speechID: "s4", event: .aborted, reason: "网关：让位")
        XCTAssertEqual(try json(.sayAck(aborted))["reason"] as? String, "网关：让位")
        XCTAssertNil(try json(.sayAck(aborted))["cloud_chars"], "0 字不带")
    }

    func testServerFramesDecode() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"say","speech_id":"s1","text":"在呢，你说。","priority":4,"kind":"reply","fixed":true}"#),
            .say(SayRequest(speechID: "s1", text: "在呢，你说。", priority: 4, kind: "reply", fixed: true))
        )
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"say","speech_id":"s2","text":"要你批准","priority":3,"kind":"request","fixed":false,"topic":{"task_id":"t1","status":"needs_confirm","kind":"report"}}"#),
            .say(SayRequest(speechID: "s2", text: "要你批准", priority: 3, kind: "request", fixed: false, topicTaskID: "t1"))
        )
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say","text":"没编号"}"#), .unknown(type: "say（缺字段）"))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"tts_mode","mode":"client"}"#), .ttsMode(client: true))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"tts_mode","mode":"server"}"#), .ttsMode(client: false))
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"say_abort","reason":"让位给更要紧的话","speech_id":"s1"}"#),
            .sayAbort(reason: "让位给更要紧的话", speechID: "s1")
        )
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say_abort","reason":"挂断了"}"#), .sayAbort(reason: "挂断了"), "服务端播报照旧不带编号")
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say","speech_id":"s1","text":"x"}"#)?.kindForWatchdog, "say")
    }

    func testSayRequestDefaults() {
        let request = SayRequest(json: ["speech_id": .string("s9"), "text": .string("好")])
        XCTAssertEqual(request, SayRequest(speechID: "s9", text: "好", priority: 4, kind: "reply", fixed: false))
        XCTAssertNil(SayRequest(json: ["speech_id": .string(""), "text": .string("好")]))
    }
}

// MARK: - 一句话的回执状态机

final class ClientSpeechQueueTests: XCTestCase {
    private let a = SayRequest(speechID: "s1", text: "任务做完了")
    private let b = SayRequest(speechID: "s2", text: "要你批准", priority: 3, kind: "request")

    func testHappyPathStartedThenDone() {
        var q = ClientSpeechQueue()
        XCTAssertEqual(q.receive(a, now: 10.0), [])
        q.plan("s1", provider: .system, fallback: nil)
        XCTAssertTrue(q.isActive)
        let started = q.audio("s1", milliseconds: 60, now: 10.04)
        XCTAssertEqual(started.map(\.event), [.started])
        XCTAssertEqual(started.first?.firstAudioMs, 40, "收到 say → 第一块音频")
        XCTAssertEqual(started.first?.provider, .system)
        XCTAssertEqual(q.audio("s1", milliseconds: 200, now: 10.05), [], "只回一次 started")
        let (acks, deadline) = q.sealed("s1", now: 10.06)
        XCTAssertEqual(acks, [])
        XCTAssertEqual(try XCTUnwrap(deadline), 10.04 + 0.26 + ClientSpeechQueue.drainSlack, accuracy: 0.0001)
        let done = q.drained(now: 10.4)
        XCTAssertEqual(done.map(\.event), [.done])
        XCTAssertEqual(done.first?.playedMs, 260)
        XCTAssertFalse(q.isActive)
        XCTAssertEqual(q.drained(now: 10.5), [], "终态只回一次")
        XCTAssertEqual(q.deadlinePassed("s1", now: 12), [], "播完之后到点也不再回")
    }

    func testDrainBeforeSealIsIgnored() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        _ = q.audio("s1", milliseconds: 60, now: 0.01)
        XCTAssertEqual(q.drained(now: 0.02), [], "还在合成：不算播完（封口之前的「播完」是假的）")
        XCTAssertTrue(q.isActive)
    }

    func testDeadlineWhenTheHardwareNeverSaysSo() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        _ = q.audio("s1", milliseconds: 500, now: 0.1)
        _ = q.sealed("s1", now: 0.2)
        let acks = q.deadlinePassed("s1", now: 2.1)
        XCTAssertEqual(acks.map(\.event), [.done])
        XCTAssertNotNil(acks.first?.reason)
    }

    func testAbortByIdOrAny() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        _ = q.audio("s1", milliseconds: 60, now: 0.1)
        XCTAssertEqual(q.abort("s9", reason: "别的那句", now: 0.2), [], "编号对不上：不是这一句")
        let acks = q.abort("s1", reason: "网关：让位", now: 0.6)
        XCTAssertEqual(acks.map(\.event), [.aborted])
        XCTAssertEqual(acks.first?.playedMs, 500)
        XCTAssertEqual(acks.first?.reason, "网关：让位")
        XCTAssertEqual(q.audio("s1", milliseconds: 60, now: 0.7), [], "停了之后晚到的块不认")
        _ = q.receive(b, now: 1)
        XCTAssertEqual(q.abort(nil, reason: "按住说话", now: 1.1).map(\.speechID), ["s2"])
    }

    func testANewSayReplacesAnUnfinishedOne() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        _ = q.audio("s1", milliseconds: 60, now: 0.1)
        let acks = q.receive(b, now: 0.5)
        XCTAssertEqual(acks.map(\.speechID), ["s1"])
        XCTAssertEqual(acks.map(\.event), [.aborted])
        XCTAssertEqual(q.currentID, "s2")
        XCTAssertEqual(q.audio("s1", milliseconds: 60, now: 0.6), [], "上一句的块不再认")
    }

    func testFailureBeforeAndAfterSound() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        XCTAssertEqual(q.failed("s1", reason: "没有中文语音", now: 0.1).map(\.event), [.failed])
        _ = q.receive(b, now: 1)
        _ = q.audio("s2", milliseconds: 60, now: 1.1)
        XCTAssertEqual(q.failed("s2", reason: "坏了", now: 1.2).map(\.event), [.aborted], "出过声的按停了算")
    }

    func testSealWithoutAnyAudioIsAFailure() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        let (acks, deadline) = q.sealed("s1", now: 0.1)
        XCTAssertEqual(acks.map(\.event), [.failed])
        XCTAssertNil(deadline)
        XCTAssertFalse(q.isActive)
    }

    func testCloudFallbackKeepsTheBilledCharsAndTheReason() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        q.plan("s1", provider: .volcano, fallback: nil)
        q.plan("s1", provider: .volcano, fallback: nil, cloudChars: 5)
        q.fellBack("s1", reason: SpeechFallback.cloudTimeout.reason)
        let started = q.audio("s1", milliseconds: 60, now: 3.2)
        XCTAssertEqual(started.first?.provider, .system)
        XCTAssertEqual(started.first?.fallback, "火山直连首包超时")
        XCTAssertEqual(started.first?.firstAudioMs, 3200, "首包延迟含云端那 3 秒超时")
        _ = q.sealed("s1", now: 3.3)
        let done = q.drained(now: 3.4)
        XCTAssertEqual(done.first?.cloudChars, 5, "云端已经交了字：照样算钱")
    }

    func testEventsForAnotherSentenceAreIgnored() {
        var q = ClientSpeechQueue()
        _ = q.receive(a, now: 0)
        q.plan("s2", provider: .volcano, fallback: nil, cloudChars: 9)
        XCTAssertEqual(q.audio("s2", milliseconds: 60, now: 0.1), [])
        XCTAssertEqual(q.sealed("s2", now: 0.2).acks, [])
        XCTAssertEqual(q.deadlinePassed("s2", now: 1), [])
        XCTAssertEqual(q.failed("s2", reason: "x", now: 1), [])
        _ = q.audio("s1", milliseconds: 60, now: 0.3)
        _ = q.sealed("s1", now: 0.4)
        XCTAssertEqual(q.drained(now: 0.5).first?.cloudChars, 0)
    }
}

// MARK: - PCM 切块

final class PCMChunkerTests: XCTestCase {
    func testFirstChunkIsSmallThenBigOnes() {
        var chunker = PCMChunker()
        XCTAssertEqual(chunker.append(Data(count: 500)), [], "60 毫秒（960 字节）之前不交")
        let first = chunker.append(Data(count: 500))
        XCTAssertEqual(first.map(\.count), [960])
        XCTAssertEqual(chunker.append(Data(count: 3000)).map(\.count), [], "之后攒到 200 毫秒（3200 字节）")
        XCTAssertEqual(chunker.append(Data(count: 3500)).map(\.count), [3200, 3200])
        XCTAssertEqual(chunker.flush()?.count, 140)
        XCTAssertNil(chunker.flush())
    }

    func testFlushDropsAHalfSample() {
        var chunker = PCMChunker()
        _ = chunker.append(Data(count: 7))
        XCTAssertEqual(chunker.flush()?.count, 6)
    }

    func testMilliseconds() {
        XCTAssertEqual(PCMChunker.milliseconds(of: Data(count: 3200)), 200)
    }
}

// MARK: - 火山的帧格式（金标准：网关 volc_protocol.py 拼出来的字节）

final class VolcTTSWireTests: XCTestCase {
    func testResourceIdFollowsTheVoiceGeneration() {
        XCTAssertEqual(VolcTTS.resourceID(forVoice: "zh_female_xiaohe_uranus_bigtts"), "seed-tts-2.0")
        XCTAssertEqual(VolcTTS.resourceID(forVoice: "saturn_zh_female_x"), "seed-tts-2.0")
        XCTAssertEqual(VolcTTS.resourceID(forVoice: "zh_female_wanwanxiaohe_moon_bigtts"), "volc.service_type.10029")
        XCTAssertEqual(VolcTTS.resourceID(forVoice: "zh_male_x_mars_bigtts"), "volc.service_type.10029")
        XCTAssertEqual(VolcTTS.resourceID(forVoice: "something_new"), "seed-tts-2.0", "认不出的按 2.0")
        XCTAssertEqual(VolcTTS.defaultVoice, "zh_female_xiaohe_uranus_bigtts")
    }

    func testHeadersUseTheGatewayNames() {
        let headers = VolcTTS.headers(appID: "app", accessToken: "tok", resourceID: "seed-tts-2.0", requestID: "r", connectID: "c")
        XCTAssertEqual(headers["X-Api-App-Key"], "app")
        XCTAssertEqual(headers["X-Api-Access-Key"], "tok")
        XCTAssertEqual(headers["X-Api-Resource-Id"], "seed-tts-2.0")
        XCTAssertEqual(headers["X-Api-Request-Id"], "r")
        XCTAssertEqual(headers["X-Api-Connect-Id"], "c")
    }

    func testClientFrameLayout() throws {
        let frame = VolcTTS.clientFrame(event: .startSession, payload: ["a": .number(1)], sessionID: "sess-1")
        let bytes = [UInt8](frame)
        XCTAssertEqual(Array(bytes[0..<4]), [0x11, 0x14, 0x11, 0x00], "full client request + 事件位、JSON + gzip")
        XCTAssertEqual(Array(bytes[4..<8]), [0, 0, 0, 100], "事件码大端")
        XCTAssertEqual(Array(bytes[8..<12]), [0, 0, 0, 6])
        XCTAssertEqual(String(decoding: bytes[12..<18], as: UTF8.self), "sess-1")
        let size = Int(bytes[18]) << 24 | Int(bytes[19]) << 16 | Int(bytes[20]) << 8 | Int(bytes[21])
        XCTAssertEqual(size, bytes.count - 22)
        let body = try XCTUnwrap(Gzip.decompress(Data(bytes[22...])))
        XCTAssertEqual(String(data: body, encoding: .utf8), #"{"a":1}"#)
        // 自己拼的也解得回来
        let parsed = try VolcTTS.parse(frame)
        XCTAssertEqual(parsed.event, 100)
        XCTAssertEqual(parsed.sessionID, "sess-1")
        XCTAssertEqual(String(data: parsed.payload, encoding: .utf8), #"{"a":1}"#)
        // 不带 session id 的
        let bare = [UInt8](VolcTTS.clientFrame(event: .startConnection, payload: [:]))
        XCTAssertEqual(Array(bare[4..<8]), [0, 0, 0, 1])
    }

    func testParsesFramesBuiltByTheGateway() throws {
        let started = try VolcTTS.parse(hex("119411000000009600000006736573732d31000000161f8b08003318d86a02ffabae050043bfa6a302000000"))
        XCTAssertEqual(started.event, VolcTTS.Event.sessionStarted.rawValue)
        XCTAssertEqual(started.sessionID, "sess-1")
        XCTAssertEqual(String(data: started.payload, encoding: .utf8), "{}")

        let audio = try VolcTTS.parse(hex("11b400000000016000000006736573732d3100000006010203040506"))
        XCTAssertTrue(audio.isAudio)
        XCTAssertEqual(audio.event, VolcTTS.Event.ttsResponse.rawValue)
        XCTAssertEqual([UInt8](audio.payload), [1, 2, 3, 4, 5, 6])

        let error = try VolcTTS.parse(hex("11f0100002aea664000000397b226572726f72223a2271756f746120657863656564656420666f722074797065733a20746578745f776f7264735f6c69666574696d65227d"))
        XCTAssertTrue(error.isError)
        XCTAssertEqual(error.errorCode, 45_000_292)
        XCTAssertTrue(error.errorText.hasPrefix("[45000292] "))
        XCTAssertTrue(VolcTTS.isPermanent(error.errorText), "额度用完：再试也没用")

        let connected = try VolcTTS.parse(hex("1194110000000032000000271f8b08003318d86a02ffab562a2e492c292d8e4fce4f4955b2323280805a00a66770f518000000"))
        XCTAssertEqual(connected.event, VolcTTS.Event.connectionStarted.rawValue)
        XCTAssertNil(connected.sessionID, "没带 session id 的事件不误读")
        XCTAssertEqual(String(data: connected.payload, encoding: .utf8), #"{"status_code":20000000}"#)
    }

    func testTruncatedFramesThrow() {
        XCTAssertThrowsError(try VolcTTS.parse(Data([0x11, 0x94])))
        XCTAssertThrowsError(try VolcTTS.parse(hex("11940000000000960000")))
    }

    func testGzipInteropWithPython() throws {
        let fromPython = hex("1f8b08003318d86a02ff7bb277c1d3a57b0141b8a25006000000")
        XCTAssertEqual(String(data: try XCTUnwrap(Gzip.decompress(fromPython)), encoding: .utf8), "你好")
        let roundTrip = try XCTUnwrap(Gzip.decompress(Gzip.compress(Data("任务做完了".utf8))))
        XCTAssertEqual(String(data: roundTrip, encoding: .utf8), "任务做完了")
        XCTAssertEqual(Gzip.crc32(Data("123456789".utf8)), 0xCBF4_3926, "CRC-32 标准校验值")
        XCTAssertNil(Gzip.decompress(Data([1, 2, 3])))
    }

    func testRequestPayloadsMatchTheGatewayShape() throws {
        let params = VolcTTS.requestParams(voice: VolcTTS.defaultVoice, speechRate: 0)
        let task = VolcTTS.sessionPayload(event: .taskRequest, uid: "u", params: params, text: "你好")
        let data = try JSONEncoder.volc.encode(task)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(object["event"] as? Int, 200)
        XCTAssertEqual(object["namespace"] as? String, "BidirectionalTTS")
        let req = try XCTUnwrap(object["req_params"] as? [String: Any])
        XCTAssertEqual(req["text"] as? String, "你好")
        XCTAssertEqual(req["speaker"] as? String, VolcTTS.defaultVoice)
        let audio = try XCTUnwrap(req["audio_params"] as? [String: Any])
        XCTAssertEqual(audio["format"] as? String, "pcm")
        XCTAssertEqual(audio["sample_rate"] as? Int, 8000)
        XCTAssertNil(VolcTTS.sessionPayload(event: .finishSession, uid: "u", params: nil)["req_params"])
        XCTAssertTrue(String(data: data, encoding: .utf8)!.contains("你好"), "中文不转义")
    }

    func testPermanentErrorWords() {
        XCTAssertTrue(VolcTTS.isPermanent("HTTP 403 unauthorized"))
        XCTAssertTrue(VolcTTS.isPermanent("Invalid Token"))
        XCTAssertFalse(VolcTTS.isPermanent("speaker not found"))
    }
}

// MARK: - 钥匙串那层薄壳

final class SecretStoreTests: XCTestCase {
    func testCredentialsRoundTripThroughAStore() {
        let store = MemorySecretStore()
        XCTAssertNil(VolcanoTTSCredentials.load(from: store))
        XCTAssertTrue(VolcanoTTSCredentials.save(appID: " 123456 ", accessToken: "fake-token-for-tests", to: store))
        XCTAssertEqual(VolcanoTTSCredentials.load(from: store), VolcanoTTSCredentials(appID: "123456", accessToken: "fake-token-for-tests"))
        VolcanoTTSCredentials.save(appID: "123456", accessToken: "", to: store)
        XCTAssertNil(VolcanoTTSCredentials.load(from: store), "缺一项就是没有")
        XCTAssertNil(store.read(VolcanoTTSCredentials.tokenAccount), "空串 = 删掉")
    }

    func testMaskedShowsOnlyTheTail() {
        XCTAssertEqual(VolcanoTTSCredentials.masked("1234567890"), "••••••7890")
        XCTAssertEqual(VolcanoTTSCredentials.masked("abc"), "•••")
        XCTAssertEqual(VolcanoTTSCredentials.masked(nil), "")
        XCTAssertFalse(VolcanoTTSCredentials.masked("secret-token-xyz1").contains("secret"))
    }

    func testKeychainStoreIsASecretStore() {
        // 不在单测里真去碰钥匙串（CI 上可能锁着 / 要弹框）；只钉住它的形状和 service 名。
        let store: SecretStore = KeychainSecretStore(service: "com.speech2agent.tests")
        XCTAssertEqual((store as? KeychainSecretStore)?.service, "com.speech2agent.tests")
        XCTAssertEqual(KeychainSecretStore().service, "com.speech2agent.cloud-tts")
    }
}

// MARK: - 固定句缓存

final class TTSPhraseCacheTests: XCTestCase {
    private var directory: URL!

    override func setUp() {
        directory = FileManager.default.temporaryDirectory.appendingPathComponent("tts-cache-\(UUID().uuidString)")
    }

    override func tearDown() {
        try? FileManager.default.removeItem(at: directory)
    }

    func testKeyDependsOnEverythingThatChangesTheSound() {
        let base = TTSPhraseCache.key(text: "在呢，你说。", voice: "v", speechRate: 0, sampleRate: 8000)
        XCTAssertEqual(base, TTSPhraseCache.key(text: "在呢，你说。", voice: "v", speechRate: 0, sampleRate: 8000), "稳定")
        XCTAssertNotEqual(base, TTSPhraseCache.key(text: "在呢。", voice: "v", speechRate: 0, sampleRate: 8000))
        XCTAssertNotEqual(base, TTSPhraseCache.key(text: "在呢，你说。", voice: "w", speechRate: 0, sampleRate: 8000))
        XCTAssertNotEqual(base, TTSPhraseCache.key(text: "在呢，你说。", voice: "v", speechRate: 10, sampleRate: 8000))
        XCTAssertNotEqual(base, TTSPhraseCache.key(text: "在呢，你说。", voice: "v", speechRate: 0, sampleRate: 16000))
        XCTAssertEqual(base.count, 16)
    }

    func testStoreLoadAndEvictTheOldest() throws {
        let cache = TTSPhraseCache(directory: directory, maxEntries: 2)
        XCTAssertNil(cache.load("a"))
        cache.store(Data([1, 2]), for: "a")
        cache.store(Data(), for: "empty")
        XCTAssertEqual(cache.load("a"), Data([1, 2]))
        XCTAssertNil(cache.load("empty"), "空音频不存")
        let old = directory.appendingPathComponent("a.pcm")
        try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -3600)], ofItemAtPath: old.path)
        cache.store(Data([3]), for: "b")
        cache.store(Data([4]), for: "c")
        XCTAssertEqual(cache.count, 2)
        XCTAssertNil(cache.load("a"), "最久没用的先淘汰")
        XCTAssertEqual(cache.load("c"), Data([4]))
    }
}

// MARK: - 延迟汇总

final class SpeechLatencyStatsTests: XCTestCase {
    func testSummaryPerProvider() {
        var stats = SpeechLatencyStats()
        XCTAssertTrue(stats.isEmpty)
        for ms in [30, 40, 50, 300] { stats.add(provider: "系统语音", firstAudioMs: ms) }
        stats.add(provider: "火山直连", firstAudioMs: 450)
        XCTAssertEqual(
            stats.summary,
            "本机播报延迟汇总：火山直连 1 句 首包 p50 450 / p90 450 毫秒；系统语音 4 句 首包 p50 40 / p90 300 毫秒"
        )
        stats.reset()
        XCTAssertTrue(stats.isEmpty)
    }
}

/// 2026-12-06 真机：长汇报念到一半就停了，没有「汇报完毕」/「后面还有，看屏幕吧」。
///
/// 网关日志里手机回的 `say_ack done`：335 字只有 32.6 秒音频、298 字只有 12.7 秒（短句都是一秒
/// 4–6 个字）——稿子是整段交给手机的，结尾在稿子里，是手机系统语音把一整段长 utterance 的尾巴
/// 合成丢了。这里钉住两件事：长稿切段、结束语单独一段；以及系统语音「什么时候算合成完」。
final class LongReportSpeechTests: XCTestCase {
    /// 真实形状的汇报稿：网关 `render_announcement` 拼好的（正文 + 「后面还有，看屏幕吧。」+ 「汇报完毕。」）。
    private let body = String(repeating: "我把网关的推送模块看了一遍，登记、中继和响铃三段都通了，测试也全部通过。", count: 9)
    private var script: String { body + " 后面还有，看屏幕吧。 汇报完毕。" }

    func testShortTextsAreUntouched() {
        XCTAssertEqual(SpeechSegmenter.segments("截图已经删掉了。 汇报完毕。"), ["截图已经删掉了。 汇报完毕。"])
        XCTAssertEqual(SpeechSegmenter.segments("  "), [])
        let plan = SpeechSegmentPlan(text: "好的。", segmented: true)
        XCTAssertEqual(plan.segments, ["好的。"])
        XCTAssertEqual(SpeechSegmentPlan(text: "", segmented: true).segments, [""], "空稿照旧交给合成器，按「合成出来是空的」失败")
        XCTAssertEqual(SpeechSegmentPlan(text: script, segmented: false).segments, [script], "火山直连不切")
    }

    func testALongReportIsCutAtSentencesAndTheClosingStandsAlone() {
        let segments = SpeechSegmenter.segments(script)
        XCTAssertGreaterThan(segments.count, 2)
        XCTAssertEqual(segments.last, "汇报完毕。", "结束语永远单独一段")
        XCTAssertTrue(segments.contains { $0.hasSuffix("后面还有，看屏幕吧。") })
        for segment in segments {
            XCTAssertLessThanOrEqual(segment.count, SpeechSegmenter.maxChars)
            XCTAssertFalse(segment.isEmpty)
        }
        // 一个字都不丢、不多（切点处只多/少空白）。
        let strip = { (s: String) in s.filter { !$0.isWhitespace } }
        XCTAssertEqual(strip(segments.joined()), strip(script))
    }

    func testEnglishSentencesAndDottedNames() {
        let sentence = "I updated api.py and the relay config, then ran the whole suite. "
        let text = String(repeating: sentence, count: 4) + "End of report."
        let segments = SpeechSegmenter.segments(text)
        XCTAssertEqual(segments.last, "End of report.")
        XCTAssertFalse(segments.contains { $0.hasSuffix("api.") }, "api.py 的点不是句号")
    }

    func testAnOverlongSentenceFallsBackToCommasThenAHardCut() {
        let commas = String(repeating: "改了一个文件，", count: 40) + "汇报完毕。"
        let segments = SpeechSegmenter.segments(commas)
        XCTAssertTrue(segments.allSatisfy { $0.count <= SpeechSegmenter.maxChars })
        XCTAssertTrue(segments.dropLast().allSatisfy { $0.hasSuffix("，") })
        let noPunct = String(repeating: "啊", count: 300)
        XCTAssertTrue(SpeechSegmenter.segments(noPunct).allSatisfy { $0.count <= SpeechSegmenter.maxChars })
        XCTAssertEqual(SpeechSegmenter.segments(noPunct).joined(), noPunct)
    }

    /// 手机那头的「一句话队列」：一个会把长 utterance 截尾的合成器（真机的形状：超过 150 字的只合成出
    /// 前一截），按 `SpeechSegmentPlan` 一段一段喂。改前整段交出去，结尾必丢；现在结尾在。
    func testWithATruncatingSynthesizerTheClosingIsStillSpoken() {
        func truncatingSynth(_ text: String) -> String { text.count > 150 ? String(text.prefix(60)) : text }

        let before = truncatingSynth(script)
        XCTAssertFalse(before.hasSuffix("汇报完毕。"), "改前：整段交给系统语音，结尾没了（就是真机上那个样子）")

        var plan = SpeechSegmentPlan(text: script, segmented: true)
        var spoken = ""
        while let text = plan.current {
            spoken += truncatingSynth(text)
            if plan.advance() == nil { break }
        }
        XCTAssertTrue(spoken.hasSuffix("汇报完毕。"))
        XCTAssertTrue(spoken.contains("后面还有，看屏幕吧。"))
        XCTAssertTrue(plan.isLast)
    }

    // ── 系统语音的收尾 ──

    func testAnEmptyBlockMidStreamNoLongerEndsTheUtterance() {
        var tail = SystemSynthesisTail()
        for _ in 0..<3 { XCTAssertTrue(tail.audio()) }
        let armedAt = tail.audioBlocks
        XCTAssertEqual(tail.empty(), SystemSynthesisTail.emptyOnlySettle)
        // 改前：这一块之后的全扔掉。现在照收。
        XCTAssertTrue(tail.audio())
        XCTAssertTrue(tail.audio())
        XCTAssertEqual(tail.check(armedAt: armedAt), .wait(SystemSynthesisTail.emptyOnlySettle), "空块之后还在来块：接着等")
        XCTAssertEqual(tail.delegate(cancelled: false), SystemSynthesisTail.delegateSettle)
        XCTAssertEqual(tail.check(armedAt: tail.audioBlocks), .end(.finished))
        XCTAssertEqual(tail.audioBlocks, 5)
        XCTAssertEqual(tail.blocksAfterSignal, 2)
        XCTAssertEqual(tail.droppedAfterEnd, 0)
    }

    func testBlocksArrivingAfterTheDelegateAreStillKept() {
        var tail = SystemSynthesisTail()
        XCTAssertTrue(tail.audio())
        let wait = tail.delegate(cancelled: false)
        XCTAssertEqual(wait, SystemSynthesisTail.delegateSettle)
        let armedAt = tail.audioBlocks
        XCTAssertTrue(tail.audio(), "代理比最后几块先到：晚到的照收")
        XCTAssertEqual(tail.check(armedAt: armedAt), .wait(SystemSynthesisTail.delegateSettle))
        XCTAssertEqual(tail.check(armedAt: tail.audioBlocks), .end(.finished))
        XCTAssertFalse(tail.audio(), "真收尾之后来的才扔，并且记数")
        XCTAssertEqual(tail.droppedAfterEnd, 1)
        XCTAssertEqual(tail.check(armedAt: tail.audioBlocks), .nothing)
    }

    func testTheMacOrderEndsOnceAndCancelIsTold() {
        // Mac 实测的顺序：…音频、空块、空块、didFinish。
        var tail = SystemSynthesisTail()
        XCTAssertTrue(tail.audio())
        XCTAssertNotNil(tail.empty())
        XCTAssertNil(tail.empty(), "第二个空块不再排")
        XCTAssertEqual(tail.delegate(cancelled: false), SystemSynthesisTail.delegateSettle)
        XCTAssertEqual(tail.check(armedAt: 1), .end(.finished))
        XCTAssertEqual(tail.check(armedAt: 1), .nothing, "空块排的那一次晚到：不再收第二次尾")

        var cancelled = SystemSynthesisTail()
        XCTAssertTrue(cancelled.audio())
        _ = cancelled.delegate(cancelled: true)
        XCTAssertEqual(cancelled.check(armedAt: 1), .end(.cancelled), "系统掐掉的单独记，不和念完混在一起")

        var emptyOnly = SystemSynthesisTail()
        XCTAssertTrue(emptyOnly.audio())
        _ = emptyOnly.empty()
        XCTAssertEqual(emptyOnly.check(armedAt: 1), .end(.emptyBuffer), "代理一直不来：空块之后安静够久也算完")
    }
}
