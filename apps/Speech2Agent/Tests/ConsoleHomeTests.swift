// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-09-24 第二轮：控制台从菜单栏挪进 Mac 主窗口首页。这里钉住首页上的
/// 纯判断——侧栏、时长、服务状态、手机那一节、配对码什么时候收、菜单栏那一行。

final class ConsoleSectionTests: XCTestCase {
    func testTheConsoleIsTheDefaultAndComesFirst() {
        XCTAssertEqual(ConsoleSection.initial, .console)
        XCTAssertEqual(ConsoleSection.allCases, [.console, .sessions])
        XCTAssertEqual(ConsoleSection.console.title, "控制台")
        XCTAssertEqual(ConsoleSection.sessions.title, "会话")
    }

    /// 侧栏「会话」的数字按会话数，不按事件数；归档的不算。
    func testTheSessionsBadgeCountsSessionsNotEvents() {
        let sessions = [
            AgentSessionInfo(json: ["id": .string("a"), "pending_permissions": .number(2), "unread_reports": .number(3)]),
            AgentSessionInfo(json: ["id": .string("b"), "status": .string("waiting")]),
            AgentSessionInfo(json: ["id": .string("c")]),
            AgentSessionInfo(json: ["id": .string("d"), "unread_reports": .number(1), "archived": .bool(true)]),
        ]
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou(sessions), 2)
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou([]), 0)
    }
}

final class ConsoleTextTests: XCTestCase {
    func testDurations() {
        XCTAssertEqual(ConsoleText.duration(seconds: -5), "不到 1 分钟")
        XCTAssertEqual(ConsoleText.duration(seconds: 59), "不到 1 分钟")
        XCTAssertEqual(ConsoleText.duration(seconds: 12 * 60 + 30), "12 分钟")
        XCTAssertEqual(ConsoleText.duration(seconds: 3 * 3600), "3 小时")
        XCTAssertEqual(ConsoleText.duration(seconds: 3 * 3600 + 5 * 60), "3 小时 5 分钟")
        XCTAssertEqual(ConsoleText.duration(seconds: 2 * 86_400 + 3 * 3600 + 59), "2 天 3 小时")
        XCTAssertEqual(ConsoleText.duration(seconds: 86_400), "1 天")
    }

    func testTheGatewayLine() {
        XCTAssertEqual(ConsoleText.gatewayLine(.on, uptimeSeconds: 3 * 3600), "运行中 · 已运行 3 小时")
        // 拿不到时长就不编
        XCTAssertEqual(ConsoleText.gatewayLine(.on, uptimeSeconds: nil), "运行中")
        XCTAssertEqual(ConsoleText.gatewayLine(.off, uptimeSeconds: 100), "已关闭")
        XCTAssertEqual(ConsoleText.gatewayLine(.busy("正在开…"), uptimeSeconds: nil), "正在开…")
        XCTAssertEqual(ConsoleText.gatewayLine(.busy("正在关…"), uptimeSeconds: nil), "正在关…")
        XCTAssertEqual(ConsoleText.gatewayLine(.unknown, uptimeSeconds: nil), "查询中…")
    }

    func testTheCostOfTurningItOffIsSpelledOut() {
        XCTAssertEqual(ConsoleText.gatewayCost(.off), "手机连不上，干完活也不会回拨")
        XCTAssertNotNil(ConsoleText.gatewayCost(.on))
        XCTAssertNil(ConsoleText.gatewayCost(.unknown))
    }

    func testClockIsShortTodayAndDatedOtherwise() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Asia/Shanghai")!
        let now = calendar.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 18))!
        let today = calendar.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 14, minute: 32))!
        let earlier = calendar.date(from: DateComponents(year: 2026, month: 9, day: 22, hour: 9, minute: 5))!
        XCTAssertEqual(ConsoleText.clock(today, now: now, calendar: calendar), "14:32")
        XCTAssertEqual(ConsoleText.clock(earlier, now: now, calendar: calendar), "9月22日 09:05")
    }
}

final class ServiceHealthTests: XCTestCase {
    func testTaskServer() {
        XCTAssertEqual(ServiceHealth.taskServer(healthy: true).label, "正常")
        XCTAssertEqual(ServiceHealth.taskServer(healthy: false).tone, .bad)
        XCTAssertEqual(ServiceHealth.taskServer(healthy: false).label, "异常")
        // 没查过不是正常
        XCTAssertEqual(ServiceHealth.taskServer(healthy: nil), ServiceHealth(tone: .unknown, label: "未知"))
    }

    func testAsrOkShowsTheProvider() {
        let health = ServiceHealth.asr(AsrHealthReport(state: .ok, provider: "豆包 2.0"), gateway: .on)
        XCTAssertEqual(health, ServiceHealth(tone: .ok, label: "正常", detail: "豆包 2.0"))
    }

    func testAsrWithoutAKnownProviderShowsNone() {
        let health = ServiceHealth.asr(AsrHealthReport(state: .ok, provider: nil), gateway: .on)
        XCTAssertNil(health.detail)
    }

    func testAsrErrorCarriesTheHumanMessageAndTime() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Asia/Shanghai")!
        let now = calendar.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 18))!
        let at = calendar.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 14, minute: 32))!
        let report = AsrHealthReport(state: .error, provider: "豆包 2.0", error: "语音识别的额度用完了。", errorAt: at)
        let health = ServiceHealth.asr(report, gateway: .on, now: now, calendar: calendar)
        XCTAssertEqual(health.tone, .bad)
        XCTAssertEqual(health.label, "异常")
        XCTAssertEqual(health.detail, "豆包 2.0 · 语音识别的额度用完了。（14:32）")
    }

    /// 拿不到就是「未知」，绝不是「正常」。
    func testAnythingWeCannotSeeIsUnknown() {
        XCTAssertEqual(ServiceHealth.asr(nil, gateway: .on).label, "未知")
        XCTAssertEqual(ServiceHealth.asr(AsrHealthReport(state: .ok), gateway: .off).label, "未知")
        XCTAssertEqual(ServiceHealth.asr(AsrHealthReport(state: .ok), gateway: .unknown).label, "未知")
        XCTAssertEqual(ServiceHealth.asr(AsrHealthReport(state: .ok), gateway: .busy("正在开…")).label, "未知")
        let untested = ServiceHealth.asr(AsrHealthReport(state: .unknown, provider: "豆包 2.0"), gateway: .on)
        XCTAssertEqual(untested.tone, .unknown)
        XCTAssertEqual(untested.detail, "豆包 2.0 · 网关启动后还没识别过")
    }

    func testTheStatusFrameDecodesUptimeAndAsr() throws {
        let frame = try XCTUnwrap(ServerFrame.decode(#"""
        {"type":"status","count":0,"clients":[],"uptime_seconds":10800,
         "asr":{"state":"error","provider":"豆包 2.0","error":"额度用完了","error_at":1700000000}}
        """#))
        guard case .status(let status) = frame else { return XCTFail("\(frame)") }
        XCTAssertEqual(status.uptimeSeconds, 10800)
        XCTAssertEqual(status.asr?.state, .error)
        XCTAssertEqual(status.asr?.provider, "豆包 2.0")
        XCTAssertEqual(status.asr?.error, "额度用完了")
        XCTAssertEqual(status.asr?.errorAt, Date(timeIntervalSince1970: 1_700_000_000))
    }

    /// 老网关不带这两样：对应字段是 nil，控制台显示「未知」。
    func testAnOldGatewayHasNeither() throws {
        let frame = try XCTUnwrap(ServerFrame.decode(#"{"type":"status","count":0,"clients":[]}"#))
        guard case .status(let status) = frame else { return XCTFail("\(frame)") }
        XCTAssertNil(status.uptimeSeconds)
        XCTAssertNil(status.asr)
    }

    /// 语音合成那一行（2026-10-03）：和语音识别同一个判法，「没用过」的说法不同。
    func testTtsRow() throws {
        let frame = try XCTUnwrap(ServerFrame.decode(#"""
        {"type":"status","count":0,"clients":[],
         "tts":{"state":"error","provider":"豆包 2.0","error":"语音合成的额度用完了，去火山引擎控制台看一下。文字在 App 里能看到。","error_at":1700000000}}
        """#))
        guard case .status(let status) = frame else { return XCTFail("\(frame)") }
        XCTAssertNil(status.asr)
        let health = ServiceHealth.tts(status.tts, gateway: .on)
        XCTAssertEqual(health.tone, .bad)
        XCTAssertEqual(health.label, "异常")
        XCTAssertTrue(health.detail?.hasPrefix("豆包 2.0 · 语音合成的额度用完了") ?? false, "\(String(describing: health.detail))")

        let untested = ServiceHealth.tts(AsrHealthReport(state: .unknown, provider: "豆包 2.0"), gateway: .on)
        XCTAssertEqual(untested.detail, "豆包 2.0 · 网关启动后还没合成过")
        XCTAssertEqual(ServiceHealth.tts(nil, gateway: .on).label, "未知")
        XCTAssertEqual(ServiceHealth.tts(AsrHealthReport(state: .ok, provider: "豆包 2.0"), gateway: .on),
                       ServiceHealth(tone: .ok, label: "正常", detail: "豆包 2.0"))
    }

    func testAnUnrecognisedAsrStateIsUnknown() {
        let report = AsrHealthReport(json: ["state": .string("weird")])
        XCTAssertEqual(report?.state, .unknown)
    }
}

final class PhoneSummaryTests: XCTestCase {
    private let phone = GatewayPeer(peer: "100.64.0.7:50000", platform: "ios", connectedSeconds: 12 * 60)
    private let mac = GatewayPeer(peer: "127.0.0.1:50001", platform: "macos", connectedSeconds: 9999)

    func testConnected() {
        let status = GatewayStatus(count: 2, clients: [mac, phone])
        let summary = PhoneSummary.make(gateway: .on, status: status, phoneEverSeen: true)
        XCTAssertEqual(summary.tone, .connected)
        XCTAssertEqual(summary.headline, "iPhone 已连上 · 12 分钟")
    }

    func testNeverPairedVersusPairedButAway() {
        let status = GatewayStatus(count: 1, clients: [mac])
        XCTAssertEqual(PhoneSummary.make(gateway: .on, status: status, phoneEverSeen: false).headline, "还没配过对")
        XCTAssertEqual(PhoneSummary.make(gateway: .on, status: status, phoneEverSeen: true).headline, "已配对，但现在没连上")
    }

    func testOffAndUnknown() {
        XCTAssertEqual(PhoneSummary.make(gateway: .off, status: nil, phoneEverSeen: true).headline, "网关关着，手机连不上")
        XCTAssertEqual(PhoneSummary.make(gateway: .unknown, status: nil, phoneEverSeen: true).tone, .unknown)
        XCTAssertEqual(PhoneSummary.make(gateway: .on, status: nil, phoneEverSeen: true).tone, .unknown)
    }
}

/// 网关刚打开那几秒：Mac 还在连，别说成「没连上」（2026-09-28）。
final class ConsoleLinkTextTests: XCTestCase {
    func testTransitionSaysConnecting() {
        for link in [ConsoleLink.connecting, .waiting, .idle] {
            let summary = PhoneSummary.make(gateway: .on, status: nil, phoneEverSeen: true, link: link)
            XCTAssertEqual(summary.headline, "正在连接网关…")
            XCTAssertEqual(summary.tone, .unknown)
            XCTAssertFalse(summary.headline.contains("没连上"))
        }
        XCTAssertEqual(
            PhoneSummary.make(gateway: .on, status: nil, phoneEverSeen: true, link: .connected).headline,
            "正在问网关谁连着…"
        )
    }

    func testOnlyABrokenLinkSaysCannotConnect() {
        let summary = PhoneSummary.make(gateway: .on, status: nil, phoneEverSeen: true, link: .broken)
        XCTAssertEqual(summary.headline, "Mac 这边连不上网关，看不到手机")
        XCTAssertNotNil(summary.hint)
    }

    func testMenuBarDuringTransition() {
        XCTAssertEqual(MenuBarSummary.line(gateway: .on, status: nil, link: .waiting), "网关运行中 · 正在连接…")
        XCTAssertEqual(MenuBarSummary.line(gateway: .on, status: nil, link: .broken), "网关运行中 · Mac 连不上")
    }
}

final class PairingCodeGuardTests: XCTestCase {
    func testOnlyStayingOnTheConsoleKeepsTheCode() {
        XCTAssertTrue(PairingCodeGuard.keepsShowing(after: .sectionChanged(to: .console)))
        XCTAssertFalse(PairingCodeGuard.keepsShowing(after: .sectionChanged(to: .sessions)))
        XCTAssertFalse(PairingCodeGuard.keepsShowing(after: .windowResignedKey))
        XCTAssertFalse(PairingCodeGuard.keepsShowing(after: .disappeared))
        XCTAssertFalse(PairingCodeGuard.keepsShowing(after: .expired))
        XCTAssertFalse(PairingCodeGuard.keepsShowing(after: .dismissed))
    }

    func testTwoMinutes() {
        XCTAssertEqual(PairingCodeGuard.lifetime, 120)
    }
}

final class MenuBarSummaryTests: XCTestCase {
    func testOneLineNoNumbers() {
        let phone = GatewayPeer(peer: "100.64.0.7:50000", platform: "ios")
        let mac = GatewayPeer(peer: "127.0.0.1:50001", platform: "macos")
        XCTAssertEqual(MenuBarSummary.line(gateway: .on, status: GatewayStatus(count: 2, clients: [phone, mac])), "网关运行中 · iPhone 已连上")
        XCTAssertEqual(MenuBarSummary.line(gateway: .on, status: GatewayStatus(count: 1, clients: [mac])), "网关运行中 · 手机没连上")
        XCTAssertEqual(MenuBarSummary.line(gateway: .on, status: nil), "网关运行中 · 手机状态未知")
        XCTAssertEqual(MenuBarSummary.line(gateway: .off, status: nil), "网关已关闭")
        XCTAssertEqual(MenuBarSummary.line(gateway: .busy("正在开…"), status: nil), "网关 · 正在开…")
    }
}

/// 「范围很大」的确认排队（2026-12-07）：一次拖进来几个，一个个问，不再后来的盖掉先来的。
final class BroadConfirmQueueTests: XCTestCase {
    func testAsksOneAtATimeInArrivalOrder() {
        var queue = BroadConfirmQueue()
        XCTAssertNil(queue.current)
        XCTAssertTrue(queue.isEmpty)
        queue.enqueue(.init(path: "/Users/u/Desktop/a", display: "~/Desktop/a"))
        queue.enqueue(.init(path: "/Users/u/Documents/b", display: "~/Documents/b"))
        queue.enqueue(.init(path: "/Users/u/Downloads/c"))
        // 后来的不盖掉先来的。
        XCTAssertEqual(queue.current?.path, "/Users/u/Desktop/a")
        XCTAssertEqual(queue.waiting, 2)
        XCTAssertNotNil(queue.waitingNote)

        // 允许 / 取消都是「这个有答案了」：拿走它，轮到下一个。
        XCTAssertEqual(queue.resolveCurrent()?.path, "/Users/u/Desktop/a")
        XCTAssertEqual(queue.current?.path, "/Users/u/Documents/b")
        XCTAssertEqual(queue.waiting, 1)
        XCTAssertEqual(queue.resolveCurrent()?.path, "/Users/u/Documents/b")
        XCTAssertEqual(queue.current?.display, "/Users/u/Downloads/c", "预检没给显示名就用路径")
        XCTAssertEqual(queue.waiting, 0)
        XCTAssertNil(queue.waitingNote)
        XCTAssertEqual(queue.resolveCurrent()?.path, "/Users/u/Downloads/c")
        XCTAssertNil(queue.current)
        XCTAssertNil(queue.resolveCurrent())
    }

    /// 同一个文件夹拖了两次：只问一次。问完之后再拖进来，照常再问。
    func testSamePathIsNotQueuedTwice() {
        var queue = BroadConfirmQueue()
        queue.enqueue(.init(path: "/Users/u/Desktop/a", display: "~/Desktop/a"))
        queue.enqueue(.init(path: "/Users/u/Desktop/a", display: "~/Desktop/a"))
        XCTAssertEqual(queue.items.count, 1)
        queue.resolveCurrent()
        queue.enqueue(.init(path: "/Users/u/Desktop/a"))
        XCTAssertEqual(queue.items.count, 1)
    }

    /// 新来的排在正在问的那个后面，不打断它。
    func testEnqueueWhileAskingKeepsCurrent() {
        var queue = BroadConfirmQueue()
        queue.enqueue(.init(path: "/a/1"))
        let asking = queue.current
        queue.enqueue(.init(path: "/a/2"))
        XCTAssertEqual(queue.current, asking)
        queue.clear()
        XCTAssertTrue(queue.isEmpty)
    }

    /// 卡片上的话是「再确认一次」：说得出是哪个文件夹、允许了会怎样、主按钮叫什么；不是一句「范围很大」的拒绝。
    func testCardReadsAsAConfirmation() {
        let item = BroadConfirmQueue.Item(path: "/Users/u/Desktop/demo", display: "~/Desktop/demo")
        XCTAssertTrue(item.title.contains("~/Desktop/demo"))
        XCTAssertTrue(item.message.contains("仍然允许"))
        XCTAssertTrue(item.message.contains("读写"))
        XCTAssertEqual(BroadConfirmQueue.Item(path: "/x", display: "").display, "/x")
    }
}

final class ConsoleAddressTests: XCTestCase {
    private func running(_ name: String = "your-mac.your-tailnet.ts.net") -> TailscaleProbe {
        .status(TailscaleSelf(backendState: "Running", dnsName: name, magicDNSEnabled: true))
    }

    func testMagicDNSNameAndPort() {
        XCTAssertEqual(PairingReadiness.address(tailscale: running(), env: [:]), .ready("your-mac.your-tailnet.ts.net:8092"))
        XCTAssertEqual(PairingReadiness.address(tailscale: running(), env: ["WS_PORT": "9000"]), .ready("your-mac.your-tailnet.ts.net:9000"))
    }

    /// Tailscale 不在、也没有局域网地址才是「未知」（有局域网地址时给 `.lan`，见
    /// `PairingReadinessTests`，2026-10-25，D9）。
    func testWhyItIsUnavailable() {
        XCTAssertEqual(PairingReadiness.address(tailscale: .notInstalled, env: [:]), .unavailable("没装 Tailscale，也没连局域网"))
        let stopped = TailscaleProbe.status(TailscaleSelf(backendState: "Stopped", dnsName: "", magicDNSEnabled: true))
        XCTAssertEqual(PairingReadiness.address(tailscale: stopped, env: [:]), .unavailable("Tailscale 没开，也没连局域网"))
        XCTAssertEqual(PairingReadiness.address(tailscale: running(), env: ["WS_PORT": "abc"]), .unavailable(".env 里的 WS_PORT 不对"))
    }
}

/// 云端语音没配（2026-11-30）：语音识别 / 合成两行是中性的「未配置（可选）」，不是「未知 · 还没识别过」。
final class CloudSpeechHealthTests: XCTestCase {
    func testNotConfiguredIsANeutralOptionalState() {
        let off = CloudSpeechReport(configured: false, missing: ["VOLC_APP_ID", "VOLC_ACCESS_TOKEN"])
        for health in [ServiceHealth.asr(AsrHealthReport(state: .unknown), gateway: .on, cloudSpeech: off),
                       ServiceHealth.tts(AsrHealthReport(state: .unknown), gateway: .on, cloudSpeech: off)] {
            XCTAssertEqual(health.tone, .unknown, "灰点，不是红的")
            XCTAssertEqual(health.label, "未配置（可选）")
            XCTAssertEqual(health.detail, "云端语音没配，iPhone 的本机识别和本机播报不用它")
        }
    }

    func testConfiguredOrOldGatewayBehavesAsBefore() {
        let on = CloudSpeechReport(configured: true)
        XCTAssertEqual(ServiceHealth.asr(AsrHealthReport(state: .ok, provider: "豆包 2.0"), gateway: .on, cloudSpeech: on).label, "正常")
        let old = ServiceHealth.asr(AsrHealthReport(state: .unknown), gateway: .on, cloudSpeech: nil)
        XCTAssertEqual(old.label, "未知")
        XCTAssertEqual(old.detail, "网关启动后还没识别过")
        // 网关关着：报告是旧的，照旧「未知 · 网关关着」。
        XCTAssertEqual(ServiceHealth.tts(nil, gateway: .off, cloudSpeech: CloudSpeechReport(configured: false)).detail, "网关关着")
    }

    func testTheStatusFrameDecodesCloudSpeech() throws {
        let frame = try XCTUnwrap(ServerFrame.decode(#"""
        {"type":"status","count":0,"clients":[],"cloud_speech":{"configured":false,"missing":["VOLC_ACCESS_TOKEN"]}}
        """#))
        guard case .status(let status) = frame else { return XCTFail("\(frame)") }
        XCTAssertEqual(status.cloudSpeech, CloudSpeechReport(configured: false, missing: ["VOLC_ACCESS_TOKEN"]))
        XCTAssertNil(GatewayStatus(json: [:]).cloudSpeech, "老网关不带这个键")
    }
}
