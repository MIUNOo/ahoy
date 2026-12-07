// SPDX-License-Identifier: AGPL-3.0-only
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

    /// 等了 30 秒没连回来、控制器查出是网关的端口被别人占着：说这个（指向「高级设置…」），不说「检查设置页的地址和 token」。
    func testGaveUpWaitingSaysPortTakenWhenKnown() {
        var console = GatewayConsole()
        console.begin(.start)
        console.finished(exitCode: 0)
        XCTAssertTrue(console.isWaitingForReconnect)
        console.gaveUpWaiting(serviceDetail: .portTaken(8092))
        XCTAssertTrue(console.isIdle)
        XCTAssertEqual(console.failure?.text, ServiceDetail.portTaken(8092).userText)
        XCTAssertTrue(console.failure?.text.contains("高级设置") == true)
        XCTAssertFalse(console.failure?.text.contains("token") == true)

        // 查不出原因：还是原来那句。
        var plain = GatewayConsole()
        plain.begin(.restart)
        plain.finished(exitCode: 0)
        plain.gaveUpWaiting()
        XCTAssertEqual(plain.failure?.text, GatewayConsole.Action.restart.gaveUpText)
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
        // 脚本退 0 之后还在转，等一次脚本之后才发出的查询确认（2026-10-05）。
        XCTAssertEqual(console.switchState, .busy("正在关…"))
        console.observed(exitCode: 1, token: console.token)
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

    // ── 点一次关闭会回弹（2026-10-05）──────────────────────

    /// 刷新循环在按下之前发出去的那次查询（那时网关还在跑），在停止脚本跑完之后
    /// 才回来——以前它会把开关拨回「开」，用户只好再按一次。
    func testAStatusQuerySentBeforeTheStopCannotFlipItBack() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        let stale = console.token          // 刷新循环：发出查询
        console.begin(.stop)               // 用户按下关闭
        console.finished(exitCode: 0)      // 脚本二十几毫秒就退了
        XCTAssertFalse(console.observed(exitCode: 0, token: stale), "按下之前发的查询，回来时不算数")
        XCTAssertEqual(console.switchState, .busy("正在关…"))
        console.observed(exitCode: 1, token: console.token)
        XCTAssertEqual(console.switchState, .off)
        // 确认之后再来一个更老的「在跑」也一样作废。
        XCTAssertFalse(console.observed(exitCode: 0, token: stale))
        XCTAssertEqual(console.switchState, .off)
    }

    /// 脚本退出之后进程还在收尾一两秒：这段时间查到「在跑」不回弹，继续「正在关…」。
    func testTheProcessLingeringAfterTheScriptDoesNotBounce() {
        var console = GatewayConsole()
        let t0 = Date(timeIntervalSince1970: 1_000)
        console.observed(exitCode: 0)
        console.begin(.stop)
        console.finished(exitCode: 0, now: t0)
        for step in 1...5 {   // 0.3 秒一次、查了 1.5 秒都说在跑
            console.observed(exitCode: 0, token: console.token, now: t0.addingTimeInterval(0.3 * Double(step)))
            XCTAssertEqual(console.switchState, .busy("正在关…"))
            XCTAssertEqual(console.run, .stopped, "确认期里一直不拨回去")
        }
        console.observed(exitCode: 1, token: console.token, now: t0.addingTimeInterval(1.8))
        XCTAssertEqual(console.switchState, .off)
        XCTAssertNil(console.failure)
    }

    /// 还没察觉断线的自己那条 WS（停止之前就连着）不能把开关拨回去；催重连也不催。
    func testTheOldConnectionDoesNotCountAfterAStop() {
        var console = GatewayConsole()
        console.observedOwnConnection()
        let connectedAt = console.token
        console.begin(.stop)
        console.finished(exitCode: 0)
        XCTAssertFalse(console.observedOwnConnection(token: connectedAt))
        XCTAssertFalse(console.shouldKick(link: .waiting), "确认期里不催重连")
        console.observed(exitCode: 1, token: console.token)
        XCTAssertFalse(console.observedOwnConnection(token: connectedAt), "确认之后，老连接照样不算")
        XCTAssertEqual(console.switchState, .off)
        XCTAssertFalse(console.shouldKick(link: .waiting))
        // 之后真有人把网关开起来、连接重新连上（新鲜的），才算在跑。
        XCTAssertTrue(console.observedOwnConnection())
        XCTAssertEqual(console.switchState, .on)
    }

    /// 真没关掉：一直说在跑，到点了才回滚，并说清楚。
    func testAStopThatReallyFailedRollsBackWithAReason() {
        var console = GatewayConsole()
        let t0 = Date(timeIntervalSince1970: 1_000)
        console.observed(exitCode: 0)
        console.begin(.stop)
        console.finished(exitCode: 0, now: t0)
        console.observed(exitCode: 0, token: console.token, now: t0.addingTimeInterval(GatewayConsole.stopConfirmSeconds - 0.1))
        XCTAssertEqual(console.switchState, .busy("正在关…"))
        console.observed(exitCode: 0, token: console.token, now: t0.addingTimeInterval(GatewayConsole.stopConfirmSeconds))
        XCTAssertEqual(console.switchState, .on)
        XCTAssertTrue((console.failure?.text ?? "").contains("没能关掉"))
        XCTAssertFalse((console.failure?.text ?? "").contains("Library/Logs"), "日志路径换成了「打开日志」按钮")
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("\(Int(GatewayConsole.stopConfirmSeconds)) 秒"))
        XCTAssertEqual(console.failure?.log, .gateway)
    }

    /// 脚本自己退非 0（`gatewayctl stop` 等了 10 秒进程还在）：当场回滚。默认一句人话；
    /// 退出码和脚本那句话在诊断明细里（2026-11-30，「诊断信息」打开才显示）。
    func testAStopScriptFailureRollsBackAndQuotesTheScript() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.stop)
        console.finished(exitCode: 1, detail: "WS 网关 没关掉：bootout 之后 10 秒进程还在")
        XCTAssertEqual(console.switchState, .on)
        XCTAssertEqual(console.failure?.text, "网关没能关掉。稍等再拨一次开关，还不行就看看日志。")
        XCTAssertFalse((console.failure?.text ?? "").contains("10 秒进程还在"), "脚本原话不进默认那句")
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("停止失败（退出码 1）"))
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("10 秒进程还在"))
    }

    /// 脚本根本没跑起来（仓库路径不对）：默认那句说去设置里改路径，打开的是日志文件夹。
    func testAScriptThatCouldNotRunPointsAtTheRepoPath() {
        var console = GatewayConsole()
        console.begin(.start)
        console.finished(exitCode: ConsoleProblem.scriptNotRunExitCode, detail: "起不来 /nope/scripts/gatewayctl.sh：…")
        XCTAssertTrue((console.failure?.text ?? "").contains("仓库路径"))
        XCTAssertEqual(console.failure?.log, .folder)
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("/nope/scripts/gatewayctl.sh"))
    }

    /// 「打开日志」指向哪份：LaunchAgent 的 label 就是文件名；没有对应的就是文件夹。
    func testOpenLogTargets() {
        let home = URL(fileURLWithPath: "/Users/someone")
        XCTAssertEqual(ConsoleProblem.Log.gateway.url(home: home).path,
                       "/Users/someone/Library/Logs/speech2agent/com.speech2agent.wsgateway.log")
        XCTAssertEqual(ConsoleProblem.Log.taskServer.url(home: home).lastPathComponent, "com.speech2agent.taskserver.log")
        XCTAssertEqual(ConsoleProblem.Log.remote.url(home: home).lastPathComponent, "com.speech2agent.irohbridge.log")
        XCTAssertEqual(ConsoleProblem.Log.folder.url(home: home).path, "/Users/someone/Library/Logs/speech2agent")
    }

    /// 远程服务那一行同一个形状。
    func testRemoteServiceFailureIsPlainWithDetailBehindDiagnostics() {
        let problem = ConsoleProblem.scriptFailed(
            plain: GatewayConsole.Action.start.remoteFailedPlain,
            exitText: GatewayConsole.Action.start.remoteFailedText(exitCode: 1),
            exitCode: 1, detail: "没设 WS_AUTH_TOKEN", log: .remote
        )
        XCTAssertEqual(problem.text, "远程服务没能打开。在「…」菜单里再试一次，还不行就看看日志。")
        XCTAssertEqual(problem.diagnostic, "远程服务启动失败（退出码 1）：没设 WS_AUTH_TOKEN")
        XCTAssertEqual(problem.log, .remote)
    }

    /// 打开同理：按下之前发出的查询（那时还关着）在打开完成之后才回来，不能拨回「关」。
    func testAStaleStoppedReadingCannotUndoAStart() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        let stale = console.token
        console.begin(.start)
        console.reconnected()              // 脚本还没退 WS 就连上了
        console.finished(exitCode: 0)
        XCTAssertEqual(console.switchState, .on)
        XCTAssertFalse(console.observed(exitCode: 1, token: stale))
        XCTAssertEqual(console.switchState, .on)
        // 脚本之后发出的查询照常权威。
        XCTAssertTrue(console.observed(exitCode: 0, token: console.token))
        XCTAssertEqual(console.switchState, .on)
    }

    /// 打开过程中（脚本在跑 / 等重连）查到「关着」也不回弹。
    func testAStartDoesNotBounceWhileItIsComingUp() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        console.begin(.start)
        console.observed(exitCode: 1, token: console.token)
        XCTAssertEqual(console.switchState, .busy("正在开…"))
        console.finished(exitCode: 0)
        console.observed(exitCode: 1, token: console.token)
        XCTAssertEqual(console.switchState, .busy("已开，正在连上…"))
        console.reconnected()
        XCTAssertEqual(console.switchState, .on)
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
        XCTAssertEqual(AttentionSummary.lines(for: sessions), ["2 个会话等你批准", "2 条汇报还没看"])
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
    private let host = "your-mac.your-tailnet.ts.net"

    func testRoundTrip() {
        let link = PairingLink(host: host, port: 8092, token: "abc-DEF_123")
        XCTAssertEqual(
            link.url.absoluteString,
            "speech2agent://pair?v=1&host=your-mac.your-tailnet.ts.net&port=8092&token=abc-DEF_123"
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
        XCTAssertEqual(link.gatewayURL, "ws://your-mac.your-tailnet.ts.net:8092")
    }

    func testShortNameAndSuffix() {
        let link = PairingLink(host: host, port: 8092, token: "t")
        XCTAssertEqual(link.shortName, "your-mac")
        XCTAssertEqual(link.domainSuffix, "your-tailnet.ts.net")
        XCTAssertEqual(PairingLink.shortName(ofGatewayURL: "ws://your-mac.your-tailnet.ts.net:8092"), "your-mac")
        XCTAssertEqual(PairingLink.shortName(ofGatewayURL: "ws://192.168.1.5:8092"), "192.168.1.5")
        XCTAssertNil(PairingLink.shortName(ofGatewayURL: ""))
    }

    func testHostWhitelist() {
        XCTAssertEqual(PairingLink.hostKind(host), .tailnet)
        XCTAssertEqual(PairingLink.hostKind("Your-Mac.Your-Tailnet.TS.NET."), .tailnet)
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
        XCTAssertNil(PairingLink.hostKind("100.101.102.103"))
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
        dnsName: "your-mac.your-tailnet.ts.net",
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
        let json = #"{"BackendState":"Running","Self":{"DNSName":"your-mac.your-tailnet.ts.net.","HostName":"x"},"CurrentTailnet":{"MagicDNSEnabled":true}}"#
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

    /// Tailscale 不在、这台 Mac 也没连局域网：两条路都没有，才挡着不出码（2026-10-25，D9）。
    func testNoTailscaleAndNoLANNoCode() {
        let env = ["WS_AUTH_TOKEN": "t"]
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .notInstalled, env: env, appToken: "t")))
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .failed("x"), env: env, appToken: "t")))
        var stopped = running
        stopped.backendState = "NeedsLogin"
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .status(stopped), env: env, appToken: "t")))
        var noDNS = running
        noDNS.magicDNSEnabled = false
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .status(noDNS), env: env, appToken: "t")))
        // 只有虚拟机网卡和 Tailscale 的 utun：也不算连了局域网。
        let onlyVirtual = LANProbe(localHostName: "your-mac", primaryInterface: "utun3", interfaces: [
            NetworkInterfaceAddress(name: "utun3", ipv4: "100.101.102.103"),
            NetworkInterfaceAddress(name: "vmnet8", ipv4: "192.168.64.1"),
        ])
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .notInstalled, lan: onlyVirtual, env: env, appToken: "t")))
    }

    // ── 局域网码（2026-10-25，D9）────────────────────────

    private let home = LANProbe(
        localHostName: "Your-Mac",
        primaryInterface: "en0",
        interfaces: [
            NetworkInterfaceAddress(name: "lo0", ipv4: "127.0.0.1"),
            NetworkInterfaceAddress(name: "en0", ipv4: "192.168.1.20"),
            NetworkInterfaceAddress(name: "bridge100", ipv4: "192.168.2.1"),
        ]
    )

    /// 没装 / 没开 / 没登录 / MagicDNS 没开 / 读不到状态：都退到局域网码，写 `.local` 名字，
    /// 第一条提醒说清「只在同一个 Wi-Fi 下能用」和要在外面用该怎么办。
    func testWithoutTailscaleTheCodeFallsBackToTheBonjourName() {
        var stopped = running
        stopped.backendState = "NeedsLogin"
        var noDNS = running
        noDNS.magicDNSEnabled = false
        var badName = running
        badName.dnsName = "your-mac"
        let probes: [TailscaleProbe] = [.notInstalled, .failed("x"), .status(stopped), .status(noDNS), .status(badName)]
        for probe in probes {
            let offer = PairingReadiness.evaluate(tailscale: probe, lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok")
            guard case .ready(let link, let notes) = offer else { XCTFail("\(probe) → \(offer)"); continue }
            XCTAssertEqual(link, PairingLink(host: "your-mac.local", port: 8092, token: "tok"))
            XCTAssertEqual(PairingLink.hostKind(link.host), .lan)
            XCTAssertEqual(notes.count, 1)
            XCTAssertTrue(notes[0].contains("只在同一个 Wi-Fi 下能用"), notes[0])
            XCTAssertTrue(notes[0].contains("要在外面也能用"), notes[0])
        }
    }

    // ── 不为了出码去叫醒 Tailscale（2026-12-07）──────────────

    /// 只有这台 Mac 连着 tailnet（有一块开着的网卡拿着 100.64/10 的地址）才去执行 Tailscale 的命令行。
    /// 真机：全新账号、装了没登录，Ahoy 一启动 / 一出码 Tailscale 就弹登录——以前每次都执行它。
    func testTailscaleIsOnlyAskedWhenTheTailnetIsUp() {
        XCTAssertTrue(TailscalePresence.isTailnetIPv4("100.64.0.1"))
        XCTAssertTrue(TailscalePresence.isTailnetIPv4("100.101.102.103"))
        XCTAssertTrue(TailscalePresence.isTailnetIPv4("100.127.255.254"))
        for other in ["100.63.0.1", "100.128.0.1", "192.168.1.20", "10.0.0.2", "169.254.3.4", "100.64.0", "", "100.64.0.999", "a.b.c.d"] {
            XCTAssertFalse(TailscalePresence.isTailnetIPv4(other), other)
        }
        // 没装：不问。
        XCTAssertEqual(TailscalePresence.passive(interfaces: home.interfaces, installed: false), .notInstalled)
        // 装了但没开 / 没登录（只有局域网地址）：不问。
        XCTAssertEqual(TailscalePresence.passive(interfaces: home.interfaces, installed: true), .inactive)
        XCTAssertEqual(TailscalePresence.passive(interfaces: [], installed: true), .inactive)
        // 那块网卡没开着：不算。
        let down = [NetworkInterfaceAddress(name: "utun3", ipv4: "100.101.102.103", isUp: false)]
        XCTAssertEqual(TailscalePresence.passive(interfaces: down, installed: true), .inactive)
        // 连着 tailnet：nil = 可以去问（这时它已经登录，不会弹东西）。
        let up = home.interfaces + [NetworkInterfaceAddress(name: "utun3", ipv4: "100.101.102.103")]
        XCTAssertNil(TailscalePresence.passive(interfaces: up, installed: true))
        // 有地址但没装 Tailscale.app（别家的 CGNAT 网卡）：没东西可问。
        XCTAssertEqual(TailscalePresence.passive(interfaces: up, installed: false), .notInstalled)
    }

    /// 仓库模式、装了没开：和以前「Tailscale 没开」同一句（只是说不出它具体的状态了），照样退到局域网码。
    func testAnInactiveTailscaleReadsLikeAStoppedOneInRepositoryMode() {
        XCTAssertEqual(PairingReadiness.address(tailscale: .inactive, env: [:]), .unavailable("Tailscale 没开，也没连局域网"))
        let offer = PairingReadiness.evaluate(tailscale: .inactive, lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok")
        guard case .ready(let link, let notes) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.host, "your-mac.local")
        XCTAssertEqual(notes.count, 1)
        XCTAssertTrue(notes[0].contains("Tailscale 没开"), notes[0])
    }

    /// 打包模式、没在用 Tailscale（没装 / 装了没登录）：码照出（局域网名字 + 远程服务的 id），
    /// 码下面、挡住时、地址那一行都**一个字不提 Tailscale**。
    func testBundledModeNeverMentionsTailscaleWhenItIsNotInUse() {
        let env = ["WS_AUTH_TOKEN": "tok"]
        let id = String(repeating: "ab", count: 32)
        let remotes: [IrohRemote] = [
            .absent, .starting(id: id), .online(id: id, homeRelay: "https://r/"), .down(id: id, why: nil), .down(id: nil, why: "x"),
        ]
        for probe in [TailscaleProbe.notInstalled, .inactive] {
            for iroh in remotes {
                let offer = PairingReadiness.evaluate(tailscale: probe, lan: home, env: env, appToken: "tok", iroh: iroh, mode: .bundled)
                guard case .ready(let link, let notes) = offer else { XCTFail("\(probe) \(iroh) → \(offer)"); continue }
                XCTAssertEqual(link.host, "your-mac.local")
                XCTAssertEqual(link.irohID, iroh.endpointID)
                XCTAssertEqual(notes.count, iroh.isOnline ? 0 : 1, "\(iroh)")
                for note in notes {
                    XCTAssertFalse(note.localizedCaseInsensitiveContains("tailscale"), note)
                    XCTAssertTrue(note.contains("远程服务"), note)
                }
            }
            // 没连局域网：挡住，原因里也不提。
            let blocked = PairingReadiness.evaluate(tailscale: probe, env: env, appToken: "tok", mode: .bundled)
            guard case .blocked(let title, let detail) = blocked else { XCTFail("\(blocked)"); continue }
            XCTAssertFalse((title + detail).localizedCaseInsensitiveContains("tailscale"), title + detail)
            // 网关绑在别的地址上：同上。
            let bound = PairingReadiness.evaluate(tailscale: probe, lan: home, env: ["WS_AUTH_TOKEN": "tok", "WS_HOST": "10.9.9.9"],
                                                  appToken: "tok", mode: .bundled)
            guard case .blocked(let boundTitle, let boundDetail) = bound else { XCTFail("\(bound)"); continue }
            XCTAssertFalse((boundTitle + boundDetail).localizedCaseInsensitiveContains("tailscale"), boundTitle + boundDetail)
            // 控制台「地址」那一行。
            XCTAssertEqual(PairingReadiness.address(tailscale: probe, lan: home, env: [:], mode: .bundled), .lan("your-mac.local:8092"))
            XCTAssertEqual(PairingReadiness.address(tailscale: probe, env: [:], mode: .bundled), .unavailable("这台 Mac 没连局域网"))
        }
        // 码不用重扫 / 要再点一次：看码里有没有 id。
        XCTAssertTrue(PairingReadiness.remoteNotOnlineNote(.down(id: id, why: nil)).contains("码不用重扫"))
        XCTAssertTrue(PairingReadiness.remoteNotOnlineNote(.absent).contains("再点一次显示配对码"))
    }

    /// 打包模式里真在用 Tailscale 的人（连着 tailnet）：和仓库模式一样出 MagicDNS 码；它出毛病时照旧说是它的事。
    func testBundledModeKeepsTailscaleForPeopleWhoUseIt() {
        let env = ["WS_AUTH_TOKEN": "tok"]
        let ok = PairingReadiness.evaluate(tailscale: .status(running), lan: home, env: env, appToken: "tok", mode: .bundled)
        XCTAssertEqual(ok, .ready(PairingLink(host: running.dnsName, port: 8092, token: "tok"), notes: []))
        var noDNS = running
        noDNS.magicDNSEnabled = false
        guard case .ready(_, let notes) = PairingReadiness.evaluate(tailscale: .status(noDNS), lan: home, env: env, appToken: "tok", mode: .bundled)
        else { return XCTFail() }
        XCTAssertTrue(notes[0].contains("MagicDNS"), notes[0])
    }

    /// Tailscale 好好的时候，局域网信息再全也不用：和以前一模一样出 MagicDNS 码。
    func testAHealthyTailscaleStillWins() {
        let offer = PairingReadiness.evaluate(tailscale: .status(running), lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok")
        XCTAssertEqual(offer, .ready(PairingLink(host: running.dnsName, port: 8092, token: "tok"), notes: []))
    }

    func testNoBonjourNameFallsBackToTheIP() {
        var lan = home
        lan.localHostName = nil
        let offer = PairingReadiness.evaluate(tailscale: .notInstalled, lan: lan, env: ["WS_AUTH_TOKEN": "tok", "WS_PORT": "9000"], appToken: "tok")
        guard case .ready(let link, _) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.host, "192.168.1.20")
        XCTAssertEqual(link.port, 9000)
    }

    /// Tailscale 以外的拦路条件照旧：没 token、只绑回环。
    func testTheOtherBlockersStillBlockTheLANCode() {
        XCTAssertTrue(isBlocked(PairingReadiness.evaluate(tailscale: .notInstalled, lan: home, env: [:], appToken: "")))
        let offer = PairingReadiness.evaluate(
            tailscale: .notInstalled, lan: home, env: ["WS_AUTH_TOKEN": "t", "WS_HOST": "127.0.0.1"], appToken: "t"
        )
        guard case .blocked(_, let detail) = offer else { return XCTFail("\(offer)") }
        XCTAssertTrue(detail.contains("0.0.0.0"), detail)
    }

    /// 网关绑在 Tailscale 地址（`.env.example` 教的写法）或 `::` 上：局域网的 IPv4 进不来。
    /// 绑 0.0.0.0 照常；正好绑这块网卡的 IP 就写 IP。
    func testTheLANCodeChecksWhereTheGatewayListens() {
        func offer(_ bind: String) -> PairingOffer {
            PairingReadiness.evaluate(tailscale: .notInstalled, lan: home, env: ["WS_AUTH_TOKEN": "t", "WS_HOST": bind], appToken: "t")
        }
        XCTAssertTrue(isBlocked(offer("100.101.102.103")))
        XCTAssertTrue(isBlocked(offer("::")))
        guard case .ready(let any, _) = offer("0.0.0.0") else { return XCTFail() }
        XCTAssertEqual(any.host, "your-mac.local")
        guard case .ready(let exact, _) = offer("192.168.1.20") else { return XCTFail() }
        XCTAssertEqual(exact.host, "192.168.1.20")
    }

    func testTheConsoleAddressRowFallsBackToTheLAN() {
        XCTAssertEqual(PairingReadiness.address(tailscale: .status(running), lan: home, env: [:]), .ready("\(running.dnsName):8092"))
        XCTAssertEqual(PairingReadiness.address(tailscale: .notInstalled, lan: home, env: ["WS_PORT": "9000"]), .lan("your-mac.local:9000"))
        guard case .unavailable = PairingReadiness.address(tailscale: .notInstalled, lan: .none, env: [:]) else { return XCTFail() }
    }

    func testTheLANCodeRoundTrips() {
        for host in ["your-mac.local", "192.168.1.20"] {
            let link = PairingLink(host: host, port: 8092, token: "a+b/c=")
            XCTAssertEqual(try PairingLink.parse(link.url).get(), link)
            XCTAssertEqual(link.gatewayURL, "ws://\(host):8092")
        }
    }

    func testTheBlockedTextNeverContainsTheToken() {
        let offer = PairingReadiness.evaluate(tailscale: .notInstalled, env: ["WS_AUTH_TOKEN": "SECRET123"], appToken: "")
        guard case .blocked(let title, let detail) = offer else { return XCTFail() }
        XCTAssertFalse((title + detail).contains("SECRET123"))
    }
}

/// 没装 Tailscale 时挑哪个局域网地址（2026-10-25，D9）。
final class LANAddressTests: XCTestCase {
    private func iface(_ name: String, _ ip: String, up: Bool = true) -> NetworkInterfaceAddress {
        NetworkInterfaceAddress(name: name, ipv4: ip, isUp: up)
    }

    func testOnlyEnInterfacesCount() {
        for name in ["en0", "en1", "en12"] { XCTAssertTrue(LANAddress.isCandidateInterface(name), name) }
        for name in ["lo0", "utun3", "bridge100", "ap1", "awdl0", "llw0", "vmnet8", "en", "enx", "anpi0"] {
            XCTAssertFalse(LANAddress.isCandidateInterface(name), name)
        }
    }

    /// 只要 RFC1918：链路本地、Tailscale 的 100.64/10、公网地址都不要；网卡得开着。
    func testSkipsTailscaleLinkLocalBridgesAndDownInterfaces() {
        let all = [
            iface("utun3", "100.101.102.103"),
            iface("bridge100", "192.168.2.1"),
            iface("vmnet8", "192.168.64.1"),
            iface("en0", "169.254.10.20"),
            iface("en1", "10.0.0.5", up: false),
            iface("en2", "203.0.113.9"),
            iface("en7", "172.16.4.2"),
        ]
        XCTAssertEqual(LANAddress.primaryIPv4(all, primaryInterface: "utun3")?.ipv4, "172.16.4.2")
        XCTAssertNil(LANAddress.primaryIPv4(Array(all.dropLast()), primaryInterface: nil))
    }

    /// 系统认的主网卡优先（插着网线时是有线网卡），其次 en0，再其次编号最小的。
    func testPreferenceOrder() {
        let wifiAndCable = [iface("en0", "192.168.1.20"), iface("en5", "192.168.1.30"), iface("en3", "10.0.0.8")]
        XCTAssertEqual(LANAddress.primaryIPv4(wifiAndCable, primaryInterface: "en5")?.name, "en5")
        XCTAssertEqual(LANAddress.primaryIPv4(wifiAndCable, primaryInterface: nil)?.name, "en0")
        XCTAssertEqual(LANAddress.primaryIPv4(Array(wifiAndCable.dropFirst()), primaryInterface: "utun2")?.name, "en3")
    }

    func testBonjourHost() {
        XCTAssertEqual(LANAddress.bonjourHost(localHostName: "Alices-MacBook-Pro"), "alices-macbook-pro.local")
        XCTAssertEqual(LANAddress.bonjourHost(localHostName: "your-mac.local"), "your-mac.local")
        XCTAssertNil(LANAddress.bonjourHost(localHostName: nil))
        XCTAssertNil(LANAddress.bonjourHost(localHostName: ""))
        XCTAssertNil(LANAddress.bonjourHost(localHostName: "has space"))
    }
}
