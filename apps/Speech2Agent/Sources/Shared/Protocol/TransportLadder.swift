// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 手机连 Mac 的那几条路（2026-10-30，`docs/2026-10-30-远程连接iroh.md`）──────
//
// 梯子：先试配对码里的地址（同一个 Wi-Fi 的 `.local`、或 Tailscale 的 `*.ts.net`），这条最快、
// 不经任何第三方；连不上、而码里有 Mac 的 iroh id，就走 iroh——能打洞就直连，打不通走中继。
// 上次哪条通了，下次先试哪条。真正去连的是 `GatewayClient` / `IrohTunnel`（iOS）；
// 这里只放纯判断，编进单测：先试哪条、每条等多久、设置页那一行怎么写。

/// 一条路。存进 UserDefaults（`AppSettings.lastRoute`），所以用字符串 rawValue。
enum TransportRoute: String, Equatable, Sendable, CaseIterable {
    /// 直接连配对码里的 `ws://host:port`。
    case direct
    /// 经 iroh：手机本地开一个 127.0.0.1 口，`URLSessionWebSocketTask` 连它，字节搬进 iroh 流。
    case iroh
}

/// 配对码里 Mac 的 iroh 身份。
struct IrohPeer: Equatable, Sendable {
    var endpointID: String
    /// 自建中继；nil = n0 公共中继（手机靠 n0 的发现服务找到 Mac 的中继）。
    var relayURL: String?
}

enum TransportLadder {
    /// 直连探一下（TCP 握手）最多等多久。局域网里几毫秒，Tailscale 开着时几十到几百毫秒；
    /// 离开那个 Wi-Fi 时 `.local` 的 mDNS 解析会一直挂着，等满这么久才认输。
    /// 2.5 秒：比 Tailscale DERP 中继下最慢的一次握手（实测 1.3 秒）宽，又不至于让人干等。
    static let directProbeTimeout: TimeInterval = 2.5
    /// iroh 拨号最多等多久。实测：带中继地址握手 1.4–2.3 秒，只给 id 靠 n0 发现 3.6–4 秒；
    /// 蜂窝上偶尔更慢。10 秒还没通就当这条路不通，退到下一条（或进正常的退避重连）。
    static let irohTimeout: TimeInterval = 10

    /// 这一次按什么顺序试。
    ///
    /// - 码里没有 iroh id（老 Mac、远程服务从没跑过）：只有直连，和以前一模一样。
    /// - 上次 iroh 通了：先 iroh。人在外面时直连那 2.5 秒注定白等；回到家 iroh 也会打洞
    ///   成局域网直连（实测 5 ms），不吃亏。
    /// - 否则先直连。
    static func order(hasIroh: Bool, lastWorked: TransportRoute?) -> [TransportRoute] {
        guard hasIroh else { return [.direct] }
        return lastWorked == .iroh ? [.iroh, .direct] : [.direct, .iroh]
    }

    /// 这条路等多久。
    static func timeout(for route: TransportRoute) -> TimeInterval {
        switch route {
        case .direct: return directProbeTimeout
        case .iroh: return irohTimeout
        }
    }
}

/// 经 iroh 的那条 WS 断了之后，手机里的隧道要不要修、修多少（2026-12-22）。
///
/// **为什么要它**：经 iroh 时 WS 连的是手机自己的 `127.0.0.1:<端口>`。App 被系统挂起过之后，
/// 那个监听口可能已经被收走而 `NWListener` 没报 failed——回前台重连拿到的还是那个旧端口，
/// 每一次都是「连接被拒」，以前被说成「Mac 端没开」而且永远好不了（真机：切到别的 App 再
/// 回来，网关明明开着）。本地口被拒说的是**手机自己的隧道**坏了，和 Mac 的网关开没开无关。
enum TunnelRepair: Int, Equatable, Sendable, Comparable {
    case none
    /// 换一个本地监听口（毫秒级，iroh 连接留着）。
    case listener
    /// 连 iroh 连接和 endpoint 一起重来（要重拨，1.4–4 秒）。
    case everything

    static func < (a: TunnelRepair, b: TunnelRepair) -> Bool { a.rawValue < b.rawValue }

    /// - `refused`：这次 WS 是不是「连接被拒」（-1004）。
    /// - `strikes`：经 iroh 连续第几次没连上（连上一次就清零；含这一次）。
    ///
    /// 被拒：头一次换监听口，再被拒就整条重来。不是被拒（流开了又被关——Mac 的网关真关着时
    /// 就是这样）：只在连续第 2 次时整条重来**一次**，之后不再折腾，免得网关真关着时每 5 秒重拨。
    static func afterFailure(route: TransportRoute, refused: Bool, strikes: Int) -> TunnelRepair {
        guard route == .iroh else { return .none }
        if refused { return strikes >= 2 ? .everything : .listener }
        return strikes == 2 ? .everything : .none
    }

    /// 这次失败要不要换掉界面上那句原因。本地口头一次被拒先不说话——换个口重连多半就好了，
    /// 界面留在「正在连接」；再不行才照实说连不上。
    static func showsFailure(route: TransportRoute, refused: Bool, strikes: Int) -> Bool {
        !(route == .iroh && refused && strikes < 2)
    }
}

/// 设置页 ▸ 连接里「当前路径」那一行（用户定的：只在这里显示，别处不加东西）。
enum TransportPath: Equatable, Sendable {
    /// 直连局域网地址（`.local` / 192.168.x.x）。
    case lan
    /// 直连 Tailscale 的 MagicDNS 名字。
    case tailnet
    /// 经 iroh，打洞成功、走的是直连路径。
    case irohDirect
    /// 经 iroh 的中继。`host`：中继的主机名。
    case irohRelay(host: String)

    /// 直连时按地址认是局域网还是 Tailscale。
    static func direct(host: String) -> TransportPath {
        PairingLink.hostKind(host) == .tailnet ? .tailnet : .lan
    }

    /// iroh 的路径：`selectedIsRelay` 是此刻选中的那条路径是不是中继（还没选定时 nil，
    /// 按中继算——iroh 总是先经中继握手，再升级到直连）。
    static func iroh(selectedIsRelay: Bool?, relayAddr: String?) -> TransportPath {
        if selectedIsRelay == false { return .irohDirect }
        return .irohRelay(host: relayAddr.map(RelayAddress.host(of:)) ?? "")
    }

    var label: String {
        switch self {
        case .lan: return String(localized: "直连（局域网）")
        case .tailnet: return String(localized: "直连（Tailscale）")
        case .irohDirect: return String(localized: "直连（iroh）")
        case .irohRelay(let host): return host.isEmpty ? String(localized: "中转") : String(localized: "中转（\(host)）")
        }
    }

    /// 整行：`当前路径：直连（局域网）· 延迟 5 ms`。没连上就是「未连接」。
    static func line(_ path: TransportPath?, rttMs: Int?) -> String {
        guard let path else { return String(localized: "当前路径：未连接") }
        var text = String(localized: "当前路径：\(path.label)")
        if let rttMs, rttMs >= 0 { text += String(localized: " · 延迟 \(String(rttMs)) ms") }
        return text
    }
}
