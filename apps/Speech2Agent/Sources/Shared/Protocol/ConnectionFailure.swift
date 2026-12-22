// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 手机连不上 Mac 的时候，**为什么**连不上（2026-09-24）。
///
/// 以前界面上只有一句「断线，30s 后重连（第 9 次）」外加一串 `ws://…:8092`，
/// 用户分不清是 Mac 关着、Tailscale 没开，还是配对失效。这几种在网络层其实
/// 分得开（方案「连不上的时候：区分原因」一节）：
///
/// | 情况 | 判据 |
/// |---|---|
/// | Mac 网关关着 | `URLError.cannotConnectToHost`（-1004）：TCP 被对端拒掉 |
/// | iPhone 上 Tailscale 没开 | -1003 且 host 是 `*.ts.net`：MagicDNS 名字只有 Tailscale 的 DNS 答得上来 |
/// | 找不到 Mac（局域网） | -1003 或 -1001 超时，且 host 是局域网地址 |
/// | Mac 睡了 / 断网 / Mac 上 Tailscale 没开 | -1001 超时（三个子原因分不开，合并说） |
/// | token 不对 | close code 4003，或握手期 `error {code: "unauthorized"}` |
/// | 手机没网 | -1009 |
///
/// 纯判断，只依赖 Foundation，编进单测 target。副作用（停不停重试）在
/// `GatewayClient`，文案怎么摆在 iOS 的状态卡片。
enum ConnectionFailure: Equatable, Sendable {
    case macGatewayOff
    case tailscaleOff
    case macNotFound
    case macUnreachable
    case unauthorized
    case phoneOffline
    case other(String)

    /// 一次断线归到哪一类。
    ///
    /// - `urlErrorCode`：`NSURLErrorDomain` 的错误码（不是这个域就传 nil）。
    /// - `closeCode`：`URLSessionWebSocketTask.closeCode.rawValue`（没有就 nil / 0）。
    /// - `sawUnauthorizedFrame`：这条连接上收到过 `error {code: "unauthorized"}`。
    ///   close code 在 URLSession 那边偶尔拿不到（连接被系统先一步收掉），所以
    ///   两样任一个看到都算数。
    /// - `host`：连的是哪个主机，区分「Tailscale 没开」和「找不到 Mac」。
    /// - `viaTunnel`：这条 WS 连的是手机本地的 iroh 隧道口（127.0.0.1），不是 Mac。那时
    ///   「连接被拒」说的是手机自己的隧道口没了，**不是** Mac 的网关关着（2026-12-22，
    ///   见 `TunnelRepair`）。
    static func classify(
        urlErrorCode: Int?,
        closeCode: Int?,
        sawUnauthorizedFrame: Bool,
        host: String,
        fallback: String,
        viaTunnel: Bool = false
    ) -> ConnectionFailure {
        if sawUnauthorizedFrame || closeCode == ServerFrame.unauthorizedCloseCode {
            return .unauthorized
        }
        switch urlErrorCode {
        case NSURLErrorCannotConnectToHost:
            return viaTunnel ? .other(fallback) : .macGatewayOff
        case NSURLErrorCannotFindHost, NSURLErrorDNSLookupFailed:
            return PairingLink.hostKind(host) == .tailnet ? .tailscaleOff : .macNotFound
        case NSURLErrorTimedOut:
            return unresponsive(host: host)
        case NSURLErrorNotConnectedToInternet, NSURLErrorDataNotAllowed:
            return .phoneOffline
        default:
            return .other(fallback)
        }
    }

    /// 连接没回音（握手超时、心跳没回）归哪类。局域网码（Tailscale 不在时出的，
    /// 2026-10-25，D9）离开那个 Wi-Fi 后最常见的就是这个：192.168.x.x 在蜂窝网上
    /// 没人应，等到超时。那时说「Mac 上的 Tailscale 没开」是误导，要说「只能在同一个
    /// Wi-Fi 下用」。
    static func unresponsive(host: String) -> ConnectionFailure {
        PairingLink.hostKind(host) == .lan ? .macNotFound : .macUnreachable
    }

    /// 要不要自动重试。**token 不对就停**：同一个 token 重试多少次都是同一个
    /// 结果，以前的表现是每秒重连一次、界面在「已连接」和「断线」之间闪。
    /// 等用户重新配对或手动点重试。
    var retriesAutomatically: Bool { self != .unauthorized }

    /// 状态卡片上的下一步按钮。
    enum Action: Equatable, Sendable {
        case retry
        case repair
    }

    var action: Action { self == .unauthorized ? .repair : .retry }

    /// 卡片标题（粗体那一句）。
    var title: String {
        switch self {
        case .macGatewayOff: return String(localized: "Mac 端没开")
        case .tailscaleOff: return String(localized: "Tailscale 没开")
        case .macNotFound: return String(localized: "找不到 Mac")
        case .macUnreachable: return String(localized: "Mac 没响应")
        case .unauthorized: return String(localized: "配对已失效")
        case .phoneOffline: return String(localized: "手机没联网")
        case .other: return String(localized: "连不上 Mac")
        }
    }

    /// 标题下面那句人话。`macName` 是短名（`your-mac`）。
    func detail(macName: String) -> String {
        switch self {
        case .macGatewayOff:
            return String(localized: "在 Mac 菜单栏打开网关，打开后这里会自己连上。")
        case .tailscaleOff:
            return String(localized: "打开 iPhone 上的 Tailscale，连上之后这里会自己接上。")
        case .macNotFound:
            // 只有局域网地址会归到这一类（2026-10-25，D9）。最后半句是 iOS「本地网络」
            // 授权被拒时的样子——症状和不在同一个 Wi-Fi 下分不开，一起说。
            return Sentences.join(
                String(localized: "这个配对码只能在同一个 Wi-Fi 下用：手机和 \(macName) 连的是同一个 Wi-Fi 吗？"),
                String(localized: "回到那个 Wi-Fi 这里会自己连上；要在外面也能用，Mac 和 iPhone 都装上 Tailscale 再重新配对。"),
                String(localized: "明明在同一个 Wi-Fi 下还连不上，看看「设置 › 隐私与安全性 › 本地网络」里 Ahoy 开着没有。"))
        case .macUnreachable:
            return String(localized: "\(macName) 可能睡着了、断网了，或 Mac 上的 Tailscale 没开。")
        case .unauthorized:
            return String(localized: "Mac 上的密钥换过了，在 Mac 菜单栏点「显示配对码」，重新扫一次。")
        case .phoneOffline:
            return String(localized: "网络恢复后这里会自己连上。")
        case .other(let why):
            return why.isEmpty ? String(localized: "正在重试。") : why
        }
    }
}

/// 重连退避（2026-09-24）：1、2、4…秒，**前台封顶 5 秒，后台封顶 30 秒**。
///
/// 前台就是用户正盯着看的时候，5 秒一次对一个被拒的端口只是一个 SYN，成本
/// 可以忽略；「Mac 开了之后手机多久连上」前台最坏 5 秒。后台（值班模式下
/// 进程还活着）才需要省电，保持以前的 30 秒。
enum ReconnectBackoff {
    static let foregroundCap = 5
    static let backgroundCap = 30

    static func delay(attempt: Int, foreground: Bool) -> Int {
        let cap = foreground ? foregroundCap : backgroundCap
        let exponent = min(max(attempt - 1, 0), 5)
        return min(cap, 1 << exponent)
    }
}

/// iOS 列表页顶上那张连接状态卡片该显示哪一种（替掉以前那条红横幅）。
///
/// 网关地址不再原样钉在文案里：配对之后用户没亲手填过地址，给他看一串
/// `ws://…:8092` 没有帮助，主机的短名就够了。
enum ConnectionCard: Equatable, Sendable {
    /// 地址是空的：还没配对。
    case notPaired
    case connected(macName: String)
    /// 正在连，而且还没失败过。
    case connecting(macName: String)
    /// 连不上。`retrying == false` 就是停手了（token 不对）。
    case failed(ConnectionFailure, macName: String, retrying: Bool)
    /// 有地址，但还没同意（`AIConsent`）：没在连，等用户在同意页上点「同意并连接」。
    case needsConsent(macName: String)

    static func make(
        gatewayURL: String,
        isConnected: Bool,
        isUnauthorized: Bool,
        failure: ConnectionFailure?,
        consentMissing: Bool = false
    ) -> ConnectionCard {
        guard !gatewayURL.trimmingCharacters(in: .whitespaces).isEmpty else { return .notPaired }
        let name = PairingLink.shortName(ofGatewayURL: gatewayURL) ?? "Mac"
        if consentMissing { return .needsConsent(macName: name) }
        if isConnected { return .connected(macName: name) }
        if isUnauthorized { return .failed(.unauthorized, macName: name, retrying: false) }
        guard let failure else { return .connecting(macName: name) }
        return .failed(failure, macName: name, retrying: failure.retriesAutomatically)
    }
}

/// 列表页（Mac）/ 会话页顶上那条「没连上」红横幅的字（2026-11-30，开源前）。
///
/// 以前写的是「未连接网关 ws://…:8092，第 3 次重连」：地址钉在字里是有原因的——M4 验收时网关没起来，
/// 用户看着空列表以为是「没有历史会话」。**这层保护不能丢**：横幅照旧明说「没连上」，并说出为什么
/// （`ConnectionFailure.title`，状态卡片用的同一句人话）。只是默认不再给人看地址和重连次数——那是
/// 排查用的，设置里打开「诊断信息」才出现在第二行（`diagnostic`）。
///
/// 这一层不读设置：两样都给出来，视图按 `AppSettings.showDiagnostics` 决定显不显示第二行。
enum ConnectionBannerText {
    /// `GatewayClient.Status` 去掉「已连接」之后的那几档（那个类型在 Net 目录、不进单测）。
    enum Phase: Equatable, Sendable {
        case idle
        case connecting
        case retrying(attempt: Int, seconds: Int)
        case failed(String)
        case unauthorized
    }

    /// 横幅上怎么称呼那台 Mac。
    enum Target: Equatable, Sendable {
        /// 配对码里的主机名取出来的短名（`your-mac.tail….ts.net` → `your-mac`）。
        case named(String)
        /// 只有一个数字地址：不知道它叫什么，就说「Mac」。
        case unnamed
        /// 连的是本机回环（Mac App 自己）：说「本机网关」。
        case local
    }

    static func target(gatewayURL: String) -> Target {
        guard let host = URL(string: gatewayURL.trimmingCharacters(in: .whitespaces))?.host, !host.isEmpty else {
            return .unnamed
        }
        if LogPrivacy.hostKind(of: host) == "loopback" { return .local }
        let name = PairingLink.shortName(ofHost: host)
        // 数字地址（192.168.x.x、IPv6）不是名字。
        if name.isEmpty || name.contains(":") || name.allSatisfy({ $0.isNumber || $0 == "." }) { return .unnamed }
        return .named(name)
    }

    /// 默认那一行：没连上 + 为什么。
    static func plain(_ phase: Phase, target: Target, failure: ConnectionFailure?) -> String {
        let reason: String?
        switch phase {
        case .unauthorized:
            reason = String(localized: "配对已失效，已停止重试")
        case .failed(let message):
            reason = failure.map { self.reason($0, target: target) } ?? message
        case .idle, .connecting, .retrying:
            reason = failure.map { self.reason($0, target: target) }
        }
        if let reason {
            switch target {
            case .named(let name): return String(localized: "未连接 \(name)：\(reason)")
            case .unnamed: return String(localized: "未连接 Mac：\(reason)")
            case .local: return String(localized: "未连接本机网关：\(reason)")
            }
        }
        if phase == .idle {
            switch target {
            case .named(let name): return String(localized: "未连接 \(name)")
            case .unnamed: return String(localized: "未连接 Mac")
            case .local: return String(localized: "未连接本机网关")
            }
        }
        switch target {
        case .named(let name): return String(localized: "未连接 \(name)，正在连接…")
        case .unnamed: return String(localized: "未连接 Mac，正在连接…")
        case .local: return String(localized: "未连接本机网关，正在连接…")
        }
    }

    /// 「诊断信息」打开时的第二行：连的哪个地址、第几次重连、系统给的原话。
    static func diagnostic(_ phase: Phase, gatewayURL: String, failure: ConnectionFailure?) -> String {
        var parts = [gatewayURL]
        if case .retrying(let attempt, let seconds) = phase {
            parts.append(String(localized: "第 \(String(attempt)) 次重连，\(String(seconds)) 秒后"))
        }
        if case .other(let why)? = failure, !why.isEmpty { parts.append(why) }
        return parts.joined(separator: " · ")
    }

    /// 本机网关关着时说「网关关着」，别说「Mac 端没开」（人就坐在这台 Mac 前面）。
    private static func reason(_ failure: ConnectionFailure, target: Target) -> String {
        if target == .local, failure == .macGatewayOff { return String(localized: "网关关着") }
        return failure.title
    }
}

/// 断线时挂上的那条红横幅，连接回来时要不要撤（2026-10-19）。
///
/// 通话中 WS 断了会挂「和 Mac 的连接断了，通话已挂断。」——那一刻说的是实话；
/// 可 `serverError` 没有别的地方会清，连接回来之后它还一直挂在会话页和列表页
/// 顶上，看着像「现在还断着」（离开局域网走 Tailscale DERP 中继时断线重连是常事）。
/// 和 `MuteAlarm` 同一个套路：只撤**我们断线时挂上的那一条**——横幅这期间被
/// 别的错误（配额没了之类）顶掉的话，那条不归重连管。
enum DisconnectBanner {
    static let callDropped = String(localized: "和 Mac 的连接断了，通话已挂断。")

    static func clearsOnReconnect(serverError: String?, raised: String?) -> Bool {
        guard let serverError, let raised else { return false }
        return serverError == raised
    }
}
