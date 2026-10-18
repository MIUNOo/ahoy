// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-28：Mac 控制台「服务状态」里的今日花费。
final class SpendTests: XCTestCase {
    func testStatusFrameCarriesUsage() {
        let frame = ServerFrame.decode(#"""
        {"type":"status","count":0,"clients":[],"usage":{"date":"2026-09-28","asr_seconds":192,
        "tts_chars":1840,"estimated_yuan":1.16,"asr_cap_seconds":3600,"tts_cap_chars":20000,
        "near_cap":false,"asr_blocked":false,"tts_blocked":false}}
        """#)
        guard case .status(let status)? = frame else { return XCTFail("不是 status 帧") }
        XCTAssertEqual(status.usage, UsageReport(asrSeconds: 192, ttsChars: 1840, estimatedYuan: 1.16))
    }

    func testOldGatewayHasNoUsage() {
        XCTAssertNil(GatewayStatus(json: [:]).usage)
    }

    func testTheLine() {
        let health = ServiceHealth.spend(
            UsageReport(asrSeconds: 192, ttsChars: 1840, estimatedYuan: 0.42), gateway: .on
        )
        XCTAssertEqual(health.tone, .ok)
        XCTAssertEqual(health.label, "今日 ≈ ¥0.42")
        XCTAssertEqual(health.detail, "识别 3 分 12 秒 · 合成 1840 字")
    }

    func testNearCapIsFlagged() {
        let health = ServiceHealth.spend(
            UsageReport(asrSeconds: 3000, ttsChars: 100, estimatedYuan: 3.8, nearCap: true), gateway: .on
        )
        XCTAssertEqual(health.tone, .bad)
        XCTAssertEqual(health.detail, "识别 50 分 · 合成 100 字 · 接近今日上限（识别 1 小时 / 合成 20000 字）")
    }

    func testBlockedSaysStopped() {
        let health = ServiceHealth.spend(
            UsageReport(asrSeconds: 3600, ttsChars: 100, estimatedYuan: 4.5, nearCap: true, asrBlocked: true),
            gateway: .on
        )
        XCTAssertEqual(health.tone, .bad)
        XCTAssertTrue(health.detail?.contains("识别已到今日上限，已停用，明天自动恢复") ?? false)
    }

    func testUnknownWhenGatewayIsOffOrOld() {
        XCTAssertEqual(ServiceHealth.spend(nil, gateway: .on), ServiceHealth(tone: .unknown, label: "未知"))
        XCTAssertEqual(
            ServiceHealth.spend(UsageReport(asrSeconds: 1, ttsChars: 1, estimatedYuan: 0), gateway: .off),
            ServiceHealth(tone: .unknown, label: "未知", detail: "网关关着")
        )
    }

    func testSpeechDuration() {
        XCTAssertEqual(ConsoleText.speechDuration(seconds: 0), "0 秒")
        XCTAssertEqual(ConsoleText.speechDuration(seconds: 45), "45 秒")
        XCTAssertEqual(ConsoleText.speechDuration(seconds: 120), "2 分")
        XCTAssertEqual(ConsoleText.speechDuration(seconds: 3900), "1 小时 5 分")
    }
}
