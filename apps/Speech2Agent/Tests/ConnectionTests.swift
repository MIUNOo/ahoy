// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 手机连不上时的归类、重连退避、iOS 状态卡片（2026-09-24）。
final class ConnectionFailureTests: XCTestCase {
    private let tailnetHost = "your-mac.your-tailnet.ts.net"

    private func classify(
        url: Int? = nil,
        close: Int? = nil,
        unauthorizedFrame: Bool = false,
        host: String = "your-mac.your-tailnet.ts.net"
    ) -> ConnectionFailure {
        ConnectionFailure.classify(
            urlErrorCode: url, closeCode: close, sawUnauthorizedFrame: unauthorizedFrame,
            host: host, fallback: "系统给的原因"
        )
    }

    func testRefusedMeansTheMacGatewayIsOff() {
        XCTAssertEqual(classify(url: NSURLErrorCannotConnectToHost), .macGatewayOff)
    }

    /// MagicDNS 名字只有 Tailscale 的 DNS 答得上来：查不到 = 手机上 Tailscale 没开。
    func testCannotFindATailnetHostMeansTailscaleIsOff() {
        XCTAssertEqual(classify(url: NSURLErrorCannotFindHost), .tailscaleOff)
        XCTAssertEqual(classify(url: NSURLErrorDNSLookupFailed), .tailscaleOff)
    }

    func testCannotFindALanHostMeansNotOnTheSameWiFi() {
        XCTAssertEqual(classify(url: NSURLErrorCannotFindHost, host: "mac.local"), .macNotFound)
    }

    func testTimeoutMeansTheMacIsNotAnswering() {
        XCTAssertEqual(classify(url: NSURLErrorTimedOut), .macUnreachable)
    }

    func testNoInternet() {
        XCTAssertEqual(classify(url: NSURLErrorNotConnectedToInternet), .phoneOffline)
    }

    func testAnythingElseKeepsTheSystemReason() {
        XCTAssertEqual(classify(url: NSURLErrorNetworkConnectionLost), .other("系统给的原因"))
        XCTAssertEqual(classify(), .other("系统给的原因"))
    }

    /// 服务端两样都给：close code 4003，以及 `error {code: "unauthorized"}`。
    /// 任一个到了都算——close code 在 URLSession 那边偶尔拿不到。
    func testUnauthorizedByCloseCodeOrByFrame() {
        XCTAssertEqual(classify(close: 4003), .unauthorized)
        XCTAssertEqual(classify(url: NSURLErrorNetworkConnectionLost, unauthorizedFrame: true), .unauthorized)
    }

    /// 其他握手失败是 4001：照常重试，不当成鉴权失败。
    func testTheOtherHandshakeCloseCodeIsNotUnauthorized() {
        XCTAssertNotEqual(classify(close: 4001), .unauthorized)
    }

    /// token 不对是唯一不自动重试的一种——以前每秒重连一次、永不停止。
    func testOnlyUnauthorizedStopsRetrying() {
        let all: [ConnectionFailure] = [
            .macGatewayOff, .tailscaleOff, .macNotFound, .macUnreachable, .phoneOffline, .other("x"),
        ]
        XCTAssertTrue(all.allSatisfy(\.retriesAutomatically))
        XCTAssertFalse(ConnectionFailure.unauthorized.retriesAutomatically)
        XCTAssertEqual(ConnectionFailure.unauthorized.action, .repair)
        XCTAssertEqual(ConnectionFailure.macGatewayOff.action, .retry)
    }

    func testTheWordingFollowsTheTable() {
        XCTAssertEqual(ConnectionFailure.macGatewayOff.title, "Mac 端没开")
        XCTAssertEqual(ConnectionFailure.tailscaleOff.title, "Tailscale 没开")
        XCTAssertEqual(ConnectionFailure.unauthorized.title, "配对已失效")
        XCTAssertTrue(ConnectionFailure.macUnreachable.detail(macName: "your-mac").contains("your-mac"))
    }

    func testTheUnauthorizedFrameCodeMatchesTheServer() {
        // 和 `ws_server.ERROR_CODE_UNAUTHORIZED` / `CLOSE_UNAUTHORIZED` 一字不差。
        XCTAssertEqual(ServerFrame.unauthorizedCode, "unauthorized")
        XCTAssertEqual(ServerFrame.unauthorizedCloseCode, 4003)
    }
}

final class ReconnectBackoffTests: XCTestCase {
    func testForegroundCapsAtFiveSeconds() {
        XCTAssertEqual((1...8).map { ReconnectBackoff.delay(attempt: $0, foreground: true) }, [1, 2, 4, 5, 5, 5, 5, 5])
    }

    /// 后台和以前一样：1、2、4、8、16、30、30……
    func testBackgroundCapsAtThirtySeconds() {
        XCTAssertEqual((1...8).map { ReconnectBackoff.delay(attempt: $0, foreground: false) }, [1, 2, 4, 8, 16, 30, 30, 30])
    }

    func testSillyAttemptsDoNotBreakIt() {
        XCTAssertEqual(ReconnectBackoff.delay(attempt: 0, foreground: true), 1)
        XCTAssertEqual(ReconnectBackoff.delay(attempt: 10_000, foreground: false), 30)
    }
}

final class ConnectionCardTests: XCTestCase {
    private let url = "ws://your-mac.your-tailnet.ts.net:8092"

    func testNoAddressMeansNotPaired() {
        XCTAssertEqual(ConnectionCard.make(gatewayURL: "", isConnected: false, isUnauthorized: false, failure: nil), .notPaired)
        XCTAssertEqual(ConnectionCard.make(gatewayURL: "  ", isConnected: true, isUnauthorized: false, failure: nil), .notPaired)
    }

    func testConnectedShowsTheShortName() {
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: true, isUnauthorized: false, failure: .macGatewayOff),
            .connected(macName: "your-mac")
        )
    }

    func testConnectingBeforeAnyFailure() {
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: false, isUnauthorized: false, failure: nil),
            .connecting(macName: "your-mac")
        )
    }

    func testAFailureKeepsRetrying() {
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: false, isUnauthorized: false, failure: .macGatewayOff),
            .failed(.macGatewayOff, macName: "your-mac", retrying: true)
        )
    }

    func testUnauthorizedHasStopped() {
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: false, isUnauthorized: true, failure: nil),
            .failed(.unauthorized, macName: "your-mac", retrying: false)
        )
    }
}
