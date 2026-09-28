import XCTest

/// 2026-09-24 面板重设计与自动配对：Mac 面板的开关 / 图标 / 手机识别，
/// 以及配对码的编解码、主机白名单、出码条件。方案见
/// `docs/2026-09-24-面板重设计与自动配对方案.md`。

final class GatewaySwitchTests: XCTestCase {
    func testUnknownBeforeTheFirstQuery() {
        let console = GatewayConsole()
        XCTAssertEqual(console.switchState, .unknown)
        XCTAssertEqual(console.switchSentence, "查询中…")
    }

    func testRunningIsOnAndStoppedIsOff() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        XCTAssertEqual(console.switchState, .on)
        XCTAssertEqual(console.switchSentence, "运行中 · 手机和回拨都靠它")
        console.observed(exitCode: 1)
        XCTAssertEqual(console.switchState, .off)
        XCTAssertEqual(console.switchSentence, "已关闭 · 手机连不上，干完活也不会回拨")
    }

    /// 按下去之后开关原地转圈，不提前跳到目标位置。
    func testPressingTurnsTheSwitchIntoASpinner() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        console.begin(.start)
        XCTAssertEqual(console.switchState, .busy("正在开…"))
        console.finished(exitCode: 0)
        XCTAssertEqual(console.switchState, .busy("已开，正在连上…"))
        console.reconnected()
        XCTAssertEqual(console.switchState, .on)
    }

    /// 脚本还在跑，Mac 的 WS 就已经连上了（真机 19:43:31 连上、19:43:32 脚本才退）：
    /// 脚本退出时不该再「等重连」，30 秒后也不该误报没连上。
    func testReconnectingBeforeTheScriptExitsCounts() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        console.begin(.start)
        console.reconnected()
        console.finished(exitCode: 0)
        XCTAssertFalse(console.isWaitingForReconnect)
        XCTAssertEqual(console.switchState, .on)
        console.gaveUpWaiting()
        XCTAssertNil(console.failure)
    }

    /// 那个记号只管一次：下一次启动照常要等。
    func testEarlyReconnectDoesNotLeakIntoTheNextAction() {
        var console = GatewayConsole()
        console.begin(.start)
        console.reconnected()
        console.finished(exitCode: 0)
        console.begin(.restart)
        console.finished(exitCode: 0)
        XCTAssertTrue(console.isWaitingForReconnect)
    }

    /// 网关在跑、自己躺在退避里 → 该催；别的情况不催。
    func testKickOnlyWhenRunningButBackingOff() {
        XCTAssertTrue(GatewayConsole.shouldKick(run: .running, link: .waiting))
        XCTAssertFalse(GatewayConsole.shouldKick(run: .running, link: .connected))
        XCTAssertFalse(GatewayConsole.shouldKick(run: .running, link: .connecting))
        XCTAssertFalse(GatewayConsole.shouldKick(run: .running, link: .broken), "token 不对别乱催")
        XCTAssertFalse(GatewayConsole.shouldKick(run: .stopped, link: .waiting))
    }

    func testStoppingSpinsThenLandsOnOff() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.stop)
        XCTAssertEqual(console.switchState, .busy("正在关…"))
        console.finished(exitCode: 0)
        XCTAssertEqual(console.switchState, .off)
    }

    func testRestartSaysRestarting() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.restart)
        XCTAssertEqual(console.switchState, .busy("重启中…"))
    }

    /// 失败了开关回到 `run` 对应的位置，红字另起一行（`failure`）。
    func testAFailedStartFallsBackToWhereItWas() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        console.begin(.start)
        console.finished(exitCode: 1)
        XCTAssertEqual(console.switchState, .off)
        XCTAssertNotNil(console.failure)
    }

    /// Mac 自己那条 WS 连着 = 网关在跑；但我正在动它的时候不算数。
    func testOwnConnectionMeansRunningButNotWhileActing() {
        var console = GatewayConsole()
        console.observedOwnConnection()
        XCTAssertEqual(console.switchState, .on)

        console.begin(.stop)
        console.observedOwnConnection()
        XCTAssertEqual(console.switchState, .busy("正在关…"))
    }

    func testMenuBarIconFollowsTheSwitch() {
        XCTAssertEqual(MenuBarIcon.name(ringing: false, switchState: .on), "waveform.circle.fill")
        XCTAssertEqual(MenuBarIcon.name(ringing: false, switchState: .off), "waveform.slash")
        XCTAssertEqual(MenuBarIcon.name(ringing: false, switchState: .unknown), "waveform.circle")
        XCTAssertEqual(MenuBarIcon.name(ringing: false, switchState: .busy("正在开…")), "waveform.circle")
    }

    func testARingingBellBeatsEverything() {
        XCTAssertEqual(MenuBarIcon.name(ringing: true, switchState: .off), "bell.badge.fill")
    }
}

final class PhoneRecognitionTests: XCTestCase {
    private func status(_ json: String) throws -> GatewayStatus {
        guard case .status(let snapshot)? = ServerFrame.decode(json) else {
            XCTFail("不是 status 帧")
            throw XCTSkip()
        }
        return snapshot
    }

    func testPlatformComesThroughTheStatusFrame() throws {
        let snapshot = try status(#"{"type":"status","count":1,"clients":[{"peer":"100.64.0.7:50000","platform":"ios","connected_seconds":720}]}"#)
        XCTAssertEqual(snapshot.clients.first?.platform, "ios")
    }

    /// 「N 个客户端连着」把 Mac app 自己也数进去——这正是要修的那个 bug。
    func testTheMacAppItselfIsNotAPhone() throws {
        let snapshot = try status(#"{"type":"status","count":1,"clients":[{"peer":"127.0.0.1:61000","platform":"macos","connected_seconds":5}]}"#)
        XCTAssertTrue(snapshot.phones.isEmpty)
        XCTAssertNil(snapshot.phoneLine)
    }

    func testAnIPhoneIsAPhone() throws {
        let snapshot = try status(#"{"type":"status","count":2,"clients":[{"peer":"127.0.0.1:61000","platform":"macos","connected_seconds":900},{"peer":"100.64.0.7:50000","platform":"ios","connected_seconds":720}]}"#)
        XCTAssertEqual(snapshot.phones.map(\.peer), ["100.64.0.7:50000"])
        XCTAssertEqual(snapshot.phoneLine, "iPhone 已连上 · 12 分")
    }

    /// 老客户端不报平台：退回按地址猜，回环是本机、别的算手机。
    func testOldClientsFallBackToTheAddress() {
        XCTAssertFalse(GatewayPeer(peer: "127.0.0.1:61000").isPhone)
        XCTAssertFalse(GatewayPeer(peer: "::1:61000").isPhone)
        XCTAssertTrue(GatewayPeer(peer: "192.168.1.20:50000").isPhone)
    }

    /// 报了平台就信平台，哪怕地址是回环（模拟器连 127.0.0.1 就是这样）。
    func testAReportedPlatformWinsOverTheAddress() {
        XCTAssertTrue(GatewayPeer(peer: "127.0.0.1:50000", platform: "ios").isPhone)
        XCTAssertFalse(GatewayPeer(peer: "100.64.0.9:50000", platform: "macos").isPhone)
    }

    func testTheLongestConnectedPhoneIsReported() {
        let snapshot = GatewayStatus(count: 2, clients: [
            GatewayPeer(peer: "a:1", platform: "ios", connectedSeconds: 30),
            GatewayPeer(peer: "b:2", platform: "ios", connectedSeconds: 3700),
        ])
        XCTAssertEqual(snapshot.phoneLine, "iPhone 已连上 · 1 小时 1 分")
    }
}

final class AttentionSummaryTests: XCTestCase {
    private func session(_ fields: [String: JSONValue]) -> AgentSessionInfo {
        AgentSessionInfo(json: fields)
    }

    func testNothingWaiting() {
        XCTAssertEqual(AttentionSummary.lines(for: [session(["id": .string("a")])]), [])
    }

    /// 权限和播报分开说，不给一个笼统的总数。
    func testPermissionsAndReportsAreCountedSeparately() {
        let sessions = [
            session(["id": .string("a"), "pending_permissions": .number(2)]),
            session(["id": .string("b"), "status": .string("waiting")]),
            session(["id": .string("c"), "unread_reports": .number(2)]),
        ]
        XCTAssertEqual(AttentionSummary.lines(for: sessions), ["2 个会话等你批准", "2 条播报还没听"])
    }

    func testArchivedSessionsDoNotCount() {
        let sessions = [session(["id": .string("a"), "archived": .bool(true), "unread_reports": .number(1)])]
        XCTAssertEqual(AttentionSummary.lines(for: sessions), [])
    }
}

final class HelloPlatformTests: XCTestCase {
    func testHelloCarriesThePlatform() throws {
        let text = try ClientFrame.hello(token: nil, deviceToken: nil, platform: "ios").jsonString()
        XCTAssertTrue(text.contains(#""platform":"ios""#))
    }

    func testNoPlatformNoField() throws {
        let text = try ClientFrame.hello(token: nil, deviceToken: nil).jsonString()
        XCTAssertFalse(text.contains("platform"))
    }

    func testThisBuildReportsMacOS() {
        // 单测 target 是 macOS。
        XCTAssertEqual(ClientPlatform.current, "macos")
    }

    func testAnUnauthorizedErrorIsItsOwnFrame() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"error","code":"unauthorized","message":"token 不匹配"}"#),
            .unauthorized(message: "token 不匹配")
        )
        // 不带 code 的 error 照旧（会话异常、取不到列表之类，不影响重试）。
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"error","message":"会话异常"}"#),
            .error(message: "会话异常")
        )
    }
}

final class PairingLinkTests: XCTestCase {
    private let host = "your-mac.tailnet-name.ts.net"

    func testRoundTrip() {
        let link = PairingLink(host: host, port: 8092, token: "abc-DEF_123")
        XCTAssertEqual(
            link.url.absoluteString,
            "speech2agent://pair?v=1&host=your-mac.tailnet-name.ts.net&port=8092&token=abc-DEF_123"
        )
        XCTAssertEqual(try PairingLink.parse(link.url).get(), link)
    }

    /// 别指望 token 一定是 `token_urlsafe` 生成的：`+`、`&`、`=` 都得原样回来。
    func testAwkwardTokensSurviveTheRoundTrip() throws {
        let token = "a+b/c=d&e f%g"
        let link = PairingLink(host: host, port: 8092, token: token)
        XCTAssertEqual(try PairingLink.parse(link.url).get().token, token)
    }

    func testTheTrailingDotFromTailscaleIsDropped() {
        let link = PairingLink(host: host + ".", port: 8092, token: "t")
        XCTAssertEqual(link.host, host)
        XCTAssertEqual(link.gatewayURL, "ws://your-mac.tailnet-name.ts.net:8092")
    }

    func testShortNameAndSuffix() {
        let link = PairingLink(host: host, port: 8092, token: "t")
        XCTAssertEqual(link.shortName, "your-mac")
        XCTAssertEqual(link.domainSuffix, "tailnet-name.ts.net")
        XCTAssertEqual(PairingLink.shortName(ofGatewayURL: "ws://your-mac.tailnet-name.ts.net:8092"), "your-mac")
        XCTAssertEqual(PairingLink.shortName(ofGatewayURL: "ws://192.168.1.5:8092"), "192.168.1.5")
        XCTAssertNil(PairingLink.shortName(ofGatewayURL: ""))
    }

    func testHostWhitelist() {
        XCTAssertEqual(PairingLink.hostKind(host), .tailnet)
        XCTAssertEqual(PairingLink.hostKind("Your-Mac.tailnet-name.TS.NET."), .tailnet)
        XCTAssertEqual(PairingLink.hostKind("mac.local"), .lan)
        XCTAssertEqual(PairingLink.hostKind("192.168.1.20"), .lan)
        XCTAssertEqual(PairingLink.hostKind("10.0.0.3"), .lan)
        XCTAssertEqual(PairingLink.hostKind("172.16.0.1"), .lan)
        XCTAssertEqual(PairingLink.hostKind("172.31.255.255"), .lan)

        XCTAssertNil(PairingLink.hostKind("evil.example.com"))
        XCTAssertNil(PairingLink.hostKind("ts.net"))
        XCTAssertNil(PairingLink.hostKind("evil-ts.net"))
        XCTAssertNil(PairingLink.hostKind("ts.net.evil.com"))
        XCTAssertNil(PairingLink.hostKind("172.32.0.1"))
        XCTAssertNil(PairingLink.hostKind("8.8.8.8"))
        // Tailscale 的裸 IP：ATS 不放行，收下了也连不上。
        XCTAssertNil(PairingLink.hostKind("100.64.0.1"))
        XCTAssertNil(PairingLink.hostKind("192.168.1.256"))
        XCTAssertNil(PairingLink.hostKind("mac.local:80"))
        XCTAssertNil(PairingLink.hostKind(""))
    }

    private func parse(_ text: String) -> Result<PairingLink, PairingLink.Failure> {
        PairingLink.parse(URL(string: text)!)
    }

    func testRejectsLinksThatAreNotPairLinks() {
        XCTAssertEqual(parse("speech2agent://report?task=t1"), .failure(.notPairLink))
        XCTAssertEqual(parse("https://pair?v=1"), .failure(.notPairLink))
    }

    func testRejectsAnotherVersion() {
        XCTAssertEqual(parse("speech2agent://pair?v=2&host=\(host)&port=8092&token=t"), .failure(.unsupportedVersion))
        XCTAssertEqual(parse("speech2agent://pair?host=\(host)&port=8092&token=t"), .failure(.unsupportedVersion))
    }

    func testRejectsAHostOutsideTheWhitelist() {
        XCTAssertEqual(
            parse("speech2agent://pair?v=1&host=evil.example.com&port=8092&token=t"),
            .failure(.hostNotAllowed("evil.example.com"))
        )
    }

    func testRejectsAMalformedHost() {
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=a%2Fb.ts.net&port=8092&token=t"), .failure(.malformed))
        XCTAssertEqual(parse("speech2agent://pair?v=1&port=8092&token=t"), .failure(.malformed))
    }

    /// 同一个键出现两次：取哪个各家解析器不一致，一律不收。
    func testRejectsDuplicatedFields() {
        XCTAssertEqual(
            parse("speech2agent://pair?v=1&host=\(host)&host=evil.example.com&port=8092&token=t"),
            .failure(.malformed)
        )
    }

    func testRejectsABadPort() {
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=\(host)&port=0&token=t"), .failure(.badPort))
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=\(host)&port=70000&token=t"), .failure(.badPort))
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=\(host)&port=abc&token=t"), .failure(.badPort))
    }

    func testRejectsAMissingToken() {
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=\(host)&port=8092"), .failure(.missingToken))
        XCTAssertEqual(parse("speech2agent://pair?v=1&host=\(host)&port=8092&token="), .failure(.missingToken))
    }

    /// 日志里不能出现 token。
    func testRedactionHidesTheToken() {
        let url = PairingLink(host: host, port: 8092, token: "SECRET123").url
        let text = PairingLink.redacted(url)
        XCTAssertFalse(text.contains("SECRET123"))
        XCTAssertTrue(text.contains("token=***"))
        XCTAssertTrue(text.contains(host))
    }
}

final class PairingReadinessTests: XCTestCase {
    private let running = TailscaleSelf(
        backendState: "Running",
        dnsName: "your-mac.tailnet-name.ts.net",
        magicDNSEnabled: true
    )

    func testDotEnvOnlyReturnsTheAskedKeys() {
        let text = """
        # 注释
        VOLC_ACCESS_TOKEN=should-not-leak
        WS_AUTH_TOKEN="quoted value"
        export WS_PORT=9000
        WS_HOST=0.0.0.0 # 行尾注释
        """
        let values = DotEnv.values(in: text, keys: PairingReadiness.envKeys)
        XCTAssertEqual(values, ["WS_AUTH_TOKEN": "quoted value", "WS_PORT": "9000", "WS_HOST": "0.0.0.0"])
        XCTAssertNil(values["VOLC_ACCESS_TOKEN"])
    }

    func testDotEnvSingleQuotesAndLastWins() {
        let values = DotEnv.values(in: "WS_AUTH_TOKEN=first\nWS_AUTH_TOKEN='second # not a comment'", keys: ["WS_AUTH_TOKEN"])
        XCTAssertEqual(values["WS_AUTH_TOKEN"], "second # not a comment")
    }

    func testTailscaleStatusParsing() {
        let json = #"{"BackendState":"Running","Self":{"DNSName":"your-mac.tailnet-name.ts.net.","HostName":"x"},"CurrentTailnet":{"MagicDNSEnabled":true}}"#
        XCTAssertEqual(TailscaleSelf.parse(Data(json.utf8)), running)
        XCTAssertNil(TailscaleSelf.parse(Data("not json".utf8)))
    }

    func testReadyWhenEverythingIsInPlace() {
        let offer = PairingReadiness.evaluate(tailscale: .status(running), env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok")
        XCTAssertEqual(offer, .ready(PairingLink(host: running.dnsName, port: 8092, token: "tok"), notes: []))
    }

    func testThePortComesFromDotEnv() {
        let offer = PairingReadiness.evaluate(tailscale: .status(running), env: ["WS_AUTH_TOKEN": "tok", "WS_PORT": "9000"], appToken: "tok")
        guard case .ready(let link, _) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.port, 9000)
    }

    /// Mac app 自己的 token 和 `.env` 不一样：照样出码，但提醒一句。
    func testAStaleAppTokenIsFlaggedButDoesNotBlock() {
        let offer = PairingReadiness.evaluate(tailscale: .status(running), env: ["WS_AUTH_TOKEN": "tok"], appToken: "old")
        guard case .ready(_, let notes) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(notes.count, 1)
    }

    private func isBlocked(_ offer: PairingOffer) -> Bool {
        if case .blocked = offer { return true }
        return false
    }

    func testNoTokenNoCode() {
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .status(running), env: [:], appToken: "")))
    }

    func testALoopbackBindNoCode() {
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(
            tailscale: .status(running), env: ["WS_AUTH_TOKEN": "t", "WS_HOST": "127.0.0.1"], appToken: "t"
        )))
    }

    func testTailscaleNotInstalledNotRunningOrNoMagicDNS() {
        let env = ["WS_AUTH_TOKEN": "t"]
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .notInstalled, env: env, appToken: "t")))
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .failed("x"), env: env, appToken: "t")))
        var stopped = running
        stopped.backendState = "NeedsLogin"
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .status(stopped), env: env, appToken: "t")))
        var noDNS = running
        noDNS.magicDNSEnabled = false
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .status(noDNS), env: env, appToken: "t")))
    }

    func testTheBlockedTextNeverContainsTheToken() {
        let offer = PairingReadiness.evaluate(tailscale: .notInstalled, env: ["WS_AUTH_TOKEN": "SECRET123"], appToken: "")
        guard case .blocked(let title, let detail) = offer else { return XCTFail() }
        XCTAssertFalse((title + detail).contains("SECRET123"))
    }
}
