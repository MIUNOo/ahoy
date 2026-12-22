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

    /// 经 iroh 时连的是手机本地的隧道口：被拒是手机自己的隧道口没了（切到别的 App 再回来），
    /// 不能说成「Mac 端没开」（2026-12-22）。token 不对照旧认得、照旧停手。
    func testRefusedOnTheLocalTunnelPortIsNotTheMacGatewayBeingOff() {
        let refused = ConnectionFailure.classify(
            urlErrorCode: NSURLErrorCannotConnectToHost, closeCode: nil, sawUnauthorizedFrame: false,
            host: tailnetHost, fallback: "系统给的原因", viaTunnel: true)
        XCTAssertEqual(refused, .other("系统给的原因"))
        XCTAssertTrue(refused.retriesAutomatically)
        let badToken = ConnectionFailure.classify(
            urlErrorCode: NSURLErrorCannotConnectToHost, closeCode: ServerFrame.unauthorizedCloseCode,
            sawUnauthorizedFrame: false, host: tailnetHost, fallback: "", viaTunnel: true)
        XCTAssertEqual(badToken, .unauthorized)
        XCTAssertFalse(badToken.retriesAutomatically)
        // 别的错误码不受影响。
        XCTAssertEqual(ConnectionFailure.classify(
            urlErrorCode: NSURLErrorTimedOut, closeCode: nil, sawUnauthorizedFrame: false,
            host: tailnetHost, fallback: "", viaTunnel: true), .macUnreachable)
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

    /// 局域网码（2026-10-25，D9）离开那个 Wi-Fi：192.168.x.x 没人应、`.local` 查不到，
    /// 都说「只能在同一个 Wi-Fi 下用」，不说「Tailscale 没开」。
    func testALanHostOffTheWiFiSaysSameWiFiOnly() {
        for host in ["192.168.1.20", "your-mac.local"] {
            XCTAssertEqual(classify(url: NSURLErrorTimedOut, host: host), .macNotFound, host)
            XCTAssertEqual(classify(url: NSURLErrorCannotFindHost, host: host), .macNotFound, host)
            XCTAssertEqual(ConnectionFailure.unresponsive(host: host), .macNotFound, host)
        }
        XCTAssertEqual(ConnectionFailure.unresponsive(host: tailnetHost), .macUnreachable)
        let detail = ConnectionFailure.macNotFound.detail(macName: "your-mac")
        XCTAssertTrue(detail.contains("只能在同一个 Wi-Fi 下用"), detail)
        XCTAssertFalse(detail.contains("Tailscale 没开"), detail)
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

    /// 有地址但还没同意（2026-12-09，`AIConsent`）：不管连接状态是什么，卡片说的都是「要你确认」。
    func testMissingConsentWinsOverEverythingButNotPaired() {
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: false, isUnauthorized: false, failure: nil, consentMissing: true),
            .needsConsent(macName: "your-mac")
        )
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: url, isConnected: false, isUnauthorized: true, failure: .macGatewayOff, consentMissing: true),
            .needsConsent(macName: "your-mac")
        )
        XCTAssertEqual(
            ConnectionCard.make(gatewayURL: "", isConnected: false, isUnauthorized: false, failure: nil, consentMissing: true),
            .notPaired, "没配对的照旧说没配对"
        )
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

/// 上行音频背压（2026-10-19，远程连接不稳）：走 DERP 中继时链路慢，
/// 以前音频无限排队，心跳排在几秒音频后面超时，通话每 ~42 秒断一次。
final class AudioBackpressureTests: XCTestCase {
    func testFramesAreSentUntilTheLimitThenDropped() {
        let gate = AudioBackpressure(limit: 3, warnInterval: 5)
        for _ in 0..<3 {
            XCTAssertEqual(gate.admit(now: 0), .send(generation: 0))
        }
        XCTAssertEqual(gate.inFlightCount, 3)
        // 第 4 帧：丢，而且是这一轮第一次丢，要记一条告警。
        XCTAssertEqual(gate.admit(now: 0), .drop(report: 1))
        XCTAssertEqual(gate.inFlightCount, 3, "丢掉的帧不算在途")
    }

    func testACompletionFreesASlot() {
        let gate = AudioBackpressure(limit: 1, warnInterval: 5)
        guard case .send(let generation) = gate.admit(now: 0) else { return XCTFail() }
        XCTAssertEqual(gate.admit(now: 0), .drop(report: 1))
        gate.completed(generation: generation)
        XCTAssertEqual(gate.inFlightCount, 0)
        XCTAssertEqual(gate.admit(now: 0), .send(generation: generation))
    }

    /// 慢链路上每秒丢几十帧：几秒才记一条，带上这段时间累计丢了多少。
    func testDropWarningsAreThrottledAndCountTheFramesInBetween() {
        let gate = AudioBackpressure(limit: 0, warnInterval: 5)
        XCTAssertEqual(gate.admit(now: 100), .drop(report: 1))
        XCTAssertEqual(gate.admit(now: 101), .drop(report: nil))
        XCTAssertEqual(gate.admit(now: 102), .drop(report: nil))
        XCTAssertEqual(gate.admit(now: 104.9), .drop(report: nil))
        XCTAssertEqual(gate.admit(now: 105), .drop(report: 4))
        XCTAssertEqual(gate.admit(now: 106), .drop(report: nil))
    }

    /// 换了 socket 就从 0 数起；旧连接迟到的完成回调不能把新连接的计数减掉。
    func testResetStartsOverAndIgnoresLateCompletionsFromTheOldSocket() {
        let gate = AudioBackpressure(limit: 2, warnInterval: 5)
        guard case .send(let old) = gate.admit(now: 0) else { return XCTFail() }
        _ = gate.admit(now: 0)
        XCTAssertEqual(gate.admit(now: 0), .drop(report: 1))

        gate.reset()
        XCTAssertEqual(gate.inFlightCount, 0)
        guard case .send(let new) = gate.admit(now: 0) else { return XCTFail() }
        XCTAssertNotEqual(old, new)

        gate.completed(generation: old)
        XCTAssertEqual(gate.inFlightCount, 1, "旧 socket 的完成回调不算")
        gate.completed(generation: new)
        XCTAssertEqual(gate.inFlightCount, 0)
        // 多回一次（不该发生）也不会减成负数。
        gate.completed(generation: new)
        XCTAssertEqual(gate.inFlightCount, 0)
    }

    func testTheDefaultLimitIsAboutHalfASecondOfAudio() {
        // 20ms 一帧。
        XCTAssertEqual(AudioBackpressure.maxInFlight * 20, 500)
    }
}

/// 断线横幅在重连后撤掉，但只撤断线那条（2026-10-19）。
final class HandshakeFailureFrameTests: XCTestCase {
    func testHandshakeCodeIsConnectionScoped() {
        XCTAssertTrue(ServerFrame.isHandshakeFailure(message: "握手超时", code: "handshake"))
    }

    func testOldGatewayWithoutCodeIsRecognisedByText() {
        XCTAssertTrue(ServerFrame.isHandshakeFailure(message: "握手超时", code: nil))
        XCTAssertTrue(ServerFrame.isHandshakeFailure(message: "握手期间连接被关闭", code: nil))
    }

    func testOtherErrorsStillRaiseTheBanner() {
        XCTAssertFalse(ServerFrame.isHandshakeFailure(message: "额度用完了", code: nil))
        XCTAssertFalse(ServerFrame.isHandshakeFailure(message: "通话里没收到声音", code: "no_audio"))
    }
}

final class DisconnectBannerTests: XCTestCase {
    func testReconnectClearsTheBannerTheDisconnectRaised() {
        XCTAssertTrue(DisconnectBanner.clearsOnReconnect(
            serverError: DisconnectBanner.callDropped, raised: DisconnectBanner.callDropped))
    }

    func testReconnectLeavesAnUnrelatedErrorAlone() {
        // 断线之后又来了一条别的错误，把断线横幅顶掉了：重连不该把它也抹了。
        XCTAssertFalse(DisconnectBanner.clearsOnReconnect(
            serverError: "额度用完了", raised: DisconnectBanner.callDropped))
        // 根本没因为断线挂过横幅。
        XCTAssertFalse(DisconnectBanner.clearsOnReconnect(serverError: "额度用完了", raised: nil))
    }

    func testNothingToClear() {
        XCTAssertFalse(DisconnectBanner.clearsOnReconnect(serverError: nil, raised: DisconnectBanner.callDropped))
        XCTAssertFalse(DisconnectBanner.clearsOnReconnect(serverError: nil, raised: nil))
    }
}

/// 「没连上」横幅（2026-11-30，开源前）：默认是 Mac 的名字 + 原因，地址和重连次数只在诊断明细里。
/// **还得明说没连上**——M4 那次用户把网关没起来看成了「没有历史会话」。
final class ConnectionBannerTextTests: XCTestCase {
    private let tailnet = "ws://your-mac.your-tailnet.ts.net:8092"

    func testWhoTheMacIs() {
        XCTAssertEqual(ConnectionBannerText.target(gatewayURL: tailnet), .named("your-mac"))
        XCTAssertEqual(ConnectionBannerText.target(gatewayURL: "ws://studio.local:8092"), .named("studio"))
        XCTAssertEqual(ConnectionBannerText.target(gatewayURL: "ws://192.168.1.20:8092"), .unnamed, "数字地址不是名字")
        XCTAssertEqual(ConnectionBannerText.target(gatewayURL: "ws://127.0.0.1:8092"), .local)
        XCTAssertEqual(ConnectionBannerText.target(gatewayURL: ""), .unnamed)
    }

    func testPlainLineSaysNotConnectedAndWhy() {
        let name = ConnectionBannerText.Target.named("your-mac")
        XCTAssertEqual(ConnectionBannerText.plain(.retrying(attempt: 3, seconds: 5), target: name, failure: .macGatewayOff),
                       "未连接 your-mac：Mac 端没开")
        XCTAssertEqual(ConnectionBannerText.plain(.connecting, target: .unnamed, failure: .macNotFound),
                       "未连接 Mac：找不到 Mac")
        XCTAssertEqual(ConnectionBannerText.plain(.connecting, target: name, failure: nil), "未连接 your-mac，正在连接…")
        XCTAssertEqual(ConnectionBannerText.plain(.idle, target: name, failure: nil), "未连接 your-mac")
        XCTAssertEqual(ConnectionBannerText.plain(.unauthorized, target: name, failure: nil),
                       "未连接 your-mac：配对已失效，已停止重试")
        // Mac 自己：网关关着就说网关关着。
        XCTAssertEqual(ConnectionBannerText.plain(.retrying(attempt: 1, seconds: 1), target: .local, failure: .macGatewayOff),
                       "未连接本机网关：网关关着")
    }

    func testThePlainLineCarriesNoAddressOrAttemptCount() {
        for phase: ConnectionBannerText.Phase in [.idle, .connecting, .retrying(attempt: 7, seconds: 30), .unauthorized] {
            let text = ConnectionBannerText.plain(phase, target: ConnectionBannerText.target(gatewayURL: tailnet), failure: .macUnreachable)
            XCTAssertTrue(text.hasPrefix("未连接"), text)
            XCTAssertFalse(text.contains("ws://"), text)
            XCTAssertFalse(text.contains("7"), text)
        }
    }

    func testDiagnosticLineHasAddressAndAttempt() {
        XCTAssertEqual(ConnectionBannerText.diagnostic(.retrying(attempt: 3, seconds: 5), gatewayURL: tailnet, failure: .macGatewayOff),
                       "\(tailnet) · 第 3 次重连，5 秒后")
        XCTAssertEqual(ConnectionBannerText.diagnostic(.connecting, gatewayURL: tailnet, failure: .other("The request timed out.")),
                       "\(tailnet) · The request timed out.")
        XCTAssertEqual(ConnectionBannerText.diagnostic(.idle, gatewayURL: tailnet, failure: nil), tailnet)
    }
}

/// 「这台 Mac 没配云端语音」那条提示带不带「开启本机语音」（2026-11-30）。
final class CloudSpeechNoticeTests: XCTestCase {
    private func shows(
        isPhone: Bool = true, system: Bool = true, status: OnDeviceASRStatus = .idle,
        recognition: RecognitionChoice = .volcano, output: SpeechOutputChoice = .mac
    ) -> Bool {
        CloudSpeechNotice.showsEnableButton(isPhone: isPhone, systemSupportsOnDevice: system, status: status,
                                            recognition: recognition, speechOutput: output)
    }

    func testButtonOnlyWhenThePhoneCanReallyDoItAndIsNotAlready() {
        XCTAssertTrue(shows())
        XCTAssertTrue(shows(status: .ready, recognition: .onDevice, output: .mac), "播报还在网关那边")
        XCTAssertFalse(shows(isPhone: false), "Mac 上没有本机语音")
        XCTAssertFalse(shows(system: false), "低于 iOS 26")
        XCTAssertFalse(shows(status: .unavailable(.deviceUnsupported)))
        XCTAssertFalse(shows(status: .unavailable(.localeUnsupported)))
        XCTAssertTrue(shows(status: .unavailable(.assetsUnavailable("没网"))), "模型能再下：按钮还有用")
        XCTAssertFalse(shows(recognition: .onDevice, output: .onDevice), "两样都选了本机，按钮帮不上")
    }

    func testCodeMatchesTheGateway() {
        XCTAssertEqual(CloudSpeechNotice.code, "cloud_speech_unavailable")
    }
}
