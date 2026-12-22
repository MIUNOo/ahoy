// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 2026-10-30 远程连接（iroh）：配对码里的两个新键、Mac 端读桥的状态文件、`.env` 只改一个键、
/// 手机端先试哪条路、设置页「当前路径」那一行。方案见 `docs/2026-10-30-远程连接iroh.md`。

private let macID = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

final class PairingLinkIrohTests: XCTestCase {
    func testRoundTripWithIrohIDAndCustomRelay() throws {
        let link = PairingLink(host: "your-mac.local", port: 8092, token: "t", irohID: macID, relayURL: "https://relay.example.hk")
        let text = link.url.absoluteString
        XCTAssertTrue(text.contains("iroh=\(macID)"), text)
        XCTAssertTrue(text.contains("relay=https%3A%2F%2Frelay.example.hk"), text)
        XCTAssertEqual(try PairingLink.parse(link.url).get(), link)
        XCTAssertEqual(link.irohPeer, IrohPeer(endpointID: macID, relayURL: "https://relay.example.hk"))
    }

    /// 公共中继不进码：手机靠 n0 的发现服务找到 Mac 的中继。
    func testPublicRelayIsNotInTheCode() throws {
        let link = PairingLink(host: "your-mac.local", port: 8092, token: "t", irohID: macID, relayURL: "")
        XCTAssertFalse(link.url.absoluteString.contains("relay="))
        XCTAssertEqual(try PairingLink.parse(link.url).get().irohPeer, IrohPeer(endpointID: macID, relayURL: nil))
    }

    /// 没有 iroh 的码（老 Mac 出的）照收，就是只走直连。
    func testOldCodesStillParse() throws {
        let url = URL(string: "speech2agent://pair?v=1&host=your-mac.local&port=8092&token=t")!
        let link = try PairingLink.parse(url).get()
        XCTAssertNil(link.irohID)
        XCTAssertNil(link.irohPeer)
        XCTAssertFalse(link.url.absoluteString.contains("iroh="))
    }

    /// 版本号没升：老 App 的解析器只认它要的键，新键不会让它拒收（这里用同样的规则验一遍：
    /// 只取 v/host/port/token 的话，新码照样是一个合法的 v=1 码）。
    func testNewCodesStayVersionOne() {
        let link = PairingLink(host: "your-mac.local", port: 8092, token: "t", irohID: macID, relayURL: "https://r.example")
        let items = URLComponents(url: link.url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        XCTAssertEqual(items.first { $0.name == "v" }?.value, "1")
        XCTAssertEqual(Set(items.map(\.name)), ["v", "host", "port", "token", "iroh", "relay"])
    }

    func testUppercaseIDIsNormalized() throws {
        let url = URL(string: "speech2agent://pair?v=1&host=your-mac.local&port=8092&token=t&iroh=\(macID.uppercased())")!
        XCTAssertEqual(try PairingLink.parse(url).get().irohID, macID)
    }

    func testBrokenRemoteFieldsAreRejected() {
        let base = "speech2agent://pair?v=1&host=your-mac.local&port=8092&token=t"
        for tail in [
            "&iroh=abc",                                     // 太短
            "&iroh=\(String(repeating: "z", count: 64))",    // 不是十六进制
            "&iroh=\(macID)&relay=http://r.example",         // 中继不是 https
            "&iroh=\(macID)&relay=https://r.example/?a=1",   // 带查询串
            "&relay=https://r.example",                      // 有中继没 id
            "&iroh=\(macID)&iroh=\(macID)",                  // 重复
        ] {
            XCTAssertEqual(PairingLink.parse(URL(string: base + tail)!), .failure(.malformed), tail)
        }
    }

    /// 日志里的脱敏不受新键影响：token 照样打码，id 和中继是公开的，留着。
    func testRedactionStillHidesTheToken() {
        let link = PairingLink(host: "your-mac.local", port: 8092, token: "SECRET123", irohID: macID)
        let text = PairingLink.redacted(link.url)
        XCTAssertFalse(text.contains("SECRET123"))
        XCTAssertTrue(text.contains(macID))
    }
}

final class IrohRemoteTests: XCTestCase {
    /// 和桥那边 `BridgeStatusTests.testJSONKeysAreTheContractWithTheApp` 同一份样例。
    private let sample = """
    {
      "direct_addrs" : ["192.168.1.2:5555"],
      "endpoint_id" : "\(macID)",
      "error" : "",
      "home_relay" : "https://aps1-1.relay.n0.iroh.link./",
      "online" : true,
      "pid" : 42,
      "relay_url" : "",
      "updated_at" : 1790000000,
      "version" : 1
    }
    """

    func testParsesTheBridgeStatusFile() throws {
        let status = try XCTUnwrap(IrohServiceStatus.parse(Data(sample.utf8)))
        XCTAssertEqual(status.endpointID, macID)
        XCTAssertTrue(status.online)
        XCTAssertEqual(status.homeRelay, "https://aps1-1.relay.n0.iroh.link./")
        XCTAssertEqual(status.directAddrs, ["192.168.1.2:5555"])
        XCTAssertEqual(status.pid, 42)
        XCTAssertEqual(status.updatedAt, Date(timeIntervalSince1970: 1_790_000_000))
        XCTAssertNil(IrohServiceStatus.parse(Data("不是 JSON".utf8)))
    }

    func testOnlineOnlyWhileTheProcessIsAlive() throws {
        let status = try XCTUnwrap(IrohServiceStatus.parse(Data(sample.utf8)))
        XCTAssertEqual(IrohRemote.evaluate(status: status, processAlive: true),
                       .online(id: macID, homeRelay: "https://aps1-1.relay.n0.iroh.link./"))
        // 进程被 kill -9 了，文件还写着 online：不信。
        XCTAssertEqual(IrohRemote.evaluate(status: status, processAlive: false), .down(id: macID, why: nil))
        XCTAssertEqual(IrohRemote.evaluate(status: nil, processAlive: false), .absent)
    }

    func testStartingUntilItHasARelay() throws {
        var status = try XCTUnwrap(IrohServiceStatus.parse(Data(sample.utf8)))
        status.online = false
        status.homeRelay = ""
        XCTAssertEqual(IrohRemote.evaluate(status: status, processAlive: true), .starting(id: macID))
    }

    func testRefusedToOpenSaysWhy() {
        let status = IrohServiceStatus(endpointID: "", relayURL: "", homeRelay: "", online: false, directAddrs: [],
                                       updatedAt: Date(), pid: 1, error: "网关没设连接密钥")
        let remote = IrohRemote.evaluate(status: status, processAlive: false)
        XCTAssertEqual(remote, .down(id: nil, why: "网关没设连接密钥"))
        XCTAssertNil(remote.endpointID)
        XCTAssertEqual(remote.statusLine, "远程服务：没在跑")
    }

    func testMenuLines() {
        let online = IrohRemote.online(id: macID, homeRelay: "https://aps1-1.relay.n0.iroh.link./")
        XCTAssertEqual(online.statusLine, "远程服务：已上线 · 0123456789")

        // 仓库模式：和以前一字不差。
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .repository), "远程服务：没装")
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .repository, busy: true, failed: true), "远程服务：没装")
        XCTAssertEqual(IrohRemote.down(id: macID, why: nil).statusLine(mode: .repository), "远程服务：没在跑")
        // 打包模式（2026-12-07）：它一直带在包里，从不说「没装」；按服务此刻的状态说。
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .bundled), "远程服务：没在跑")
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .bundled, busy: true), "远程服务：正在启动…")
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .bundled, failed: true), "远程服务：没能启动")
        XCTAssertEqual(IrohRemote.absent.statusLine(mode: .bundled, busy: true, failed: true), "远程服务：正在启动…")
        XCTAssertEqual(IrohRemote.down(id: nil, why: nil).statusLine(mode: .bundled, failed: true), "远程服务：没能启动")
        XCTAssertEqual(online.statusLine(mode: .bundled, busy: true, failed: true), online.statusLine)
        XCTAssertEqual(IrohRemote.starting(id: macID).statusLine(mode: .bundled), IrohRemote.starting(id: macID).statusLine)
        XCTAssertEqual(IrohRemote.absent.pairingSummary(tailnet: false, mode: .bundled),
                       PairingSummary(text: "只在同一个 Wi-Fi 下能用（远程服务没在跑）", ok: false))
        XCTAssertEqual(online.relayLine(configured: ""), "中继：aps1-1.relay.n0.iroh.link")
        XCTAssertEqual(IrohRemote.down(id: macID, why: nil).relayLine(configured: "https://relay.example.hk"), "中继：relay.example.hk（自建）")
        XCTAssertEqual(IrohRemote.absent.relayLine(configured: ""), "中继：n0 公共中继")
    }

    /// 配对卡片只有一行（用户定的）。
    func testPairingSummaryIsOneHonestLine() {
        let online = IrohRemote.online(id: macID, homeRelay: "https://r/")
        XCTAssertEqual(online.pairingSummary(tailnet: false), PairingSummary(text: "同一 Wi-Fi 和在外面都能连", ok: true))
        XCTAssertEqual(online.pairingSummary(tailnet: true), PairingSummary(text: "同一 Wi-Fi 和在外面都能连", ok: true))
        XCTAssertEqual(IrohRemote.down(id: macID, why: nil).pairingSummary(tailnet: false),
                       PairingSummary(text: "只在同一个 Wi-Fi 下能用（远程服务没在跑）", ok: false))
        XCTAssertEqual(IrohRemote.absent.pairingSummary(tailnet: false),
                       PairingSummary(text: "只在同一个 Wi-Fi 下能用（远程服务没装）", ok: false))
        XCTAssertEqual(IrohRemote.down(id: macID, why: nil).pairingSummary(tailnet: true).text,
                       "在外面要手机开着 Tailscale 才能连（远程服务没在跑）")
    }

    func testRelayAddressCheck() {
        XCTAssertEqual(RelayAddress.check(""), .publicRelay)
        XCTAssertEqual(RelayAddress.check("  "), .publicRelay)
        XCTAssertEqual(RelayAddress.check(" https://relay.example.hk "), .custom("https://relay.example.hk"))
        XCTAssertEqual(RelayAddress.check("https://relay.example.hk:8443/r"), .custom("https://relay.example.hk:8443/r"))
        for bad in ["relay.example.hk", "http://relay.example.hk", "https://", "https://a b", "https://x\"y", "https://r.example#x"] {
            XCTAssertEqual(RelayAddress.check(bad), .invalid, bad)
        }
    }
}

final class PairingReadinessIrohTests: XCTestCase {
    private let home = LANProbe(
        localHostName: "Your-Mac",
        primaryInterface: "en0",
        interfaces: [NetworkInterfaceAddress(name: "en0", ipv4: "192.168.1.20")]
    )
    private let running = TailscaleSelf(backendState: "Running", dnsName: "your-mac.your-tailnet.ts.net", magicDNSEnabled: true)

    func testOnlineRemoteGoesIntoTheCodeAndDropsTheWiFiOnlyNote() {
        let offer = PairingReadiness.evaluate(
            tailscale: .notInstalled, lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok",
            iroh: .online(id: macID, homeRelay: "https://r/")
        )
        guard case .ready(let link, let notes) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.host, "your-mac.local")
        XCTAssertEqual(link.irohID, macID)
        XCTAssertNil(link.relayURL)
        XCTAssertEqual(notes, [])
    }

    func testCustomRelayFromEnvTravelsInTheCode() {
        let offer = PairingReadiness.evaluate(
            tailscale: .status(running), env: ["WS_AUTH_TOKEN": "tok", "IROH_RELAY_URL": "https://relay.example.hk"],
            appToken: "tok", iroh: .online(id: macID, homeRelay: "https://relay.example.hk/")
        )
        guard case .ready(let link, _) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.relayURL, "https://relay.example.hk")
    }

    /// 服务没在跑：id 照放（私钥固定，起来之后不用重扫），提醒照旧，办法里先说远程服务。
    func testDownRemoteKeepsTheIDAndTheNote() {
        let offer = PairingReadiness.evaluate(
            tailscale: .notInstalled, lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok",
            iroh: .down(id: macID, why: nil)
        )
        guard case .ready(let link, let notes) = offer else { return XCTFail("\(offer)") }
        XCTAssertEqual(link.irohID, macID)
        XCTAssertEqual(notes.count, 1)
        XCTAssertTrue(notes[0].contains("只在同一个 Wi-Fi 下能用"), notes[0])
        XCTAssertTrue(notes[0].contains("启动远程服务（码不用重扫）"), notes[0])
    }

    /// 没装远程服务：和以前（D9）逐字一样。
    func testAbsentRemoteChangesNothing() {
        let offer = PairingReadiness.evaluate(tailscale: .notInstalled, lan: home, env: ["WS_AUTH_TOKEN": "tok"], appToken: "tok")
        guard case .ready(let link, let notes) = offer else { return XCTFail("\(offer)") }
        XCTAssertNil(link.irohID)
        XCTAssertFalse(notes[0].contains("远程服务"), notes[0])
    }
}

final class DotEnvEditTests: XCTestCase {
    func testReplacesOnlyThatLineAndKeepsEveryOtherByte() {
        let text = "# 注释 IROH_RELAY_URL=不是这行\nVOLC_ACCESS_TOKEN=\"s e c r e t\"  # 带空格\nIROH_RELAY_URL=https://old.example\n\nWS_PORT=8092"
        let updated = DotEnvEdit.setting("IROH_RELAY_URL", to: "https://new.example", in: text)
        XCTAssertEqual(updated, "# 注释 IROH_RELAY_URL=不是这行\nVOLC_ACCESS_TOKEN=\"s e c r e t\"  # 带空格\nIROH_RELAY_URL=https://new.example\n\nWS_PORT=8092")
    }

    /// 定义了两次：改最后那个（生效的那个），前面那行原样。
    func testChangesTheEffectiveDefinition() {
        let text = "IROH_RELAY_URL=a\nX=1\nexport IROH_RELAY_URL=b\n"
        XCTAssertEqual(DotEnvEdit.setting("IROH_RELAY_URL", to: "", in: text), "IROH_RELAY_URL=a\nX=1\nexport IROH_RELAY_URL=\n")
    }

    func testAppendsWhenMissing() {
        XCTAssertEqual(DotEnvEdit.setting("IROH_RELAY_URL", to: "https://r", in: "A=1\n"), "A=1\nIROH_RELAY_URL=https://r\n")
        XCTAssertEqual(DotEnvEdit.setting("IROH_RELAY_URL", to: "https://r", in: "A=1"), "A=1\nIROH_RELAY_URL=https://r\n")
        XCTAssertEqual(DotEnvEdit.setting("IROH_RELAY_URL", to: "", in: ""), "IROH_RELAY_URL=\n")
    }

    func testKeepsCRLF() {
        XCTAssertEqual(DotEnvEdit.setting("K", to: "2", in: "A=1\r\nK=1\r\nB=3\r\n"), "A=1\r\nK=2\r\nB=3\r\n")
        XCTAssertEqual(DotEnvEdit.setting("K", to: "2", in: "A=1\r\n"), "A=1\r\nK=2\r\n")
    }

    /// 改完再按网关 / 桥的规矩读回来，读到的就是新值。
    func testReadsBackTheNewValue() {
        let updated = DotEnvEdit.setting("IROH_RELAY_URL", to: "https://new.example", in: "IROH_RELAY_URL=https://old\n")
        XCTAssertEqual(DotEnv.values(in: updated, keys: ["IROH_RELAY_URL"]), ["IROH_RELAY_URL": "https://new.example"])
    }
}

final class TransportLadderTests: XCTestCase {
    func testWithoutIrohOnlyDirect() {
        XCTAssertEqual(TransportLadder.order(hasIroh: false, lastWorked: nil), [.direct])
        XCTAssertEqual(TransportLadder.order(hasIroh: false, lastWorked: .iroh), [.direct])
    }

    func testDirectFirstUnlessIrohWorkedLastTime() {
        XCTAssertEqual(TransportLadder.order(hasIroh: true, lastWorked: nil), [.direct, .iroh])
        XCTAssertEqual(TransportLadder.order(hasIroh: true, lastWorked: .direct), [.direct, .iroh])
        XCTAssertEqual(TransportLadder.order(hasIroh: true, lastWorked: .iroh), [.iroh, .direct])
    }

    /// 直连探测要比 iroh 拨号短得多：人在外面时这一截是白等的。
    func testTimeouts() {
        XCTAssertLessThan(TransportLadder.timeout(for: .direct), 3)
        XCTAssertGreaterThan(TransportLadder.timeout(for: .iroh), 4)  // n0 发现首拨实测 3.6–4 秒
    }

    func testPathLabels() {
        XCTAssertEqual(TransportPath.line(nil, rttMs: nil), "当前路径：未连接")
        XCTAssertEqual(TransportPath.line(.direct(host: "your-mac.local"), rttMs: 5), "当前路径：直连（局域网） · 延迟 5 ms")
        XCTAssertEqual(TransportPath.line(.direct(host: "192.168.1.20"), rttMs: nil), "当前路径：直连（局域网）")
        XCTAssertEqual(TransportPath.line(.direct(host: "your-mac.your-tailnet.ts.net"), rttMs: 40), "当前路径：直连（Tailscale） · 延迟 40 ms")
        XCTAssertEqual(TransportPath.line(.iroh(selectedIsRelay: false, relayAddr: nil), rttMs: 6), "当前路径：直连（iroh） · 延迟 6 ms")
        XCTAssertEqual(TransportPath.line(.iroh(selectedIsRelay: true, relayAddr: "https://aps1-1.relay.n0.iroh.link./"), rttMs: 480),
                       "当前路径：中转（aps1-1.relay.n0.iroh.link） · 延迟 480 ms")
        // 还没选定路径：iroh 总是先经中继握手，按中继说。
        XCTAssertEqual(TransportPath.iroh(selectedIsRelay: nil, relayAddr: nil).label, "中转")
    }
}

/// 经 iroh 的 WS 断了之后隧道修多少（2026-12-22，切到别的 App 再回来一直说「Mac 端没开」）。
final class TunnelRepairTests: XCTestCase {
    func testDirectRouteNeverTouchesTheTunnel() {
        for strikes in 0...5 {
            XCTAssertEqual(TunnelRepair.afterFailure(route: .direct, refused: true, strikes: strikes), .none)
            XCTAssertEqual(TunnelRepair.afterFailure(route: .direct, refused: false, strikes: strikes), .none)
            // 直连被拒照旧马上说（那才是真的「Mac 端没开」）。
            XCTAssertTrue(TunnelRepair.showsFailure(route: .direct, refused: true, strikes: strikes))
        }
    }

    func testRefusedLocalPortGetsANewListenerThenAFullReset() {
        XCTAssertEqual(TunnelRepair.afterFailure(route: .iroh, refused: true, strikes: 1), .listener)
        XCTAssertEqual(TunnelRepair.afterFailure(route: .iroh, refused: true, strikes: 2), .everything)
        XCTAssertEqual(TunnelRepair.afterFailure(route: .iroh, refused: true, strikes: 7), .everything)
    }

    /// 流开了又被关（Mac 的网关真关着时就是这样）：只整条重来一次，不是每次重连都重拨。
    func testOtherFailuresResetTheTunnelOnlyOnce() {
        let repairs = (1...8).map { TunnelRepair.afterFailure(route: .iroh, refused: false, strikes: $0) }
        XCTAssertEqual(repairs.filter { $0 != .none }, [.everything])
        XCTAssertEqual(repairs[1], .everything)
    }

    func testFirstRefusalOnTheLocalPortStaysQuiet() {
        XCTAssertFalse(TunnelRepair.showsFailure(route: .iroh, refused: true, strikes: 1))
        XCTAssertTrue(TunnelRepair.showsFailure(route: .iroh, refused: true, strikes: 2))
        XCTAssertTrue(TunnelRepair.showsFailure(route: .iroh, refused: false, strikes: 1))
    }

    func testRepairsAreOrderedSoTheBiggerOneWins() {
        XCTAssertEqual(max(TunnelRepair.listener, .everything), .everything)
        XCTAssertEqual(max(TunnelRepair.none, .listener), .listener)
    }
}
