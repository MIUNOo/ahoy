// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 没装 Tailscale 时，配对码写这台 Mac 的哪个局域网地址（2026-10-25，D9）──
//
// 面板方案决策 8：Tailscale 不在（没装 / 没开 / 没登录 / MagicDNS 没开）时不再
// 挡着不出码，改出一张**只在同一个 Wi-Fi 下能用**的码。这里只放纯判断（编进单测）：
// 从一串网卡里挑哪个 IPv4、Bonjour 名字怎么规整。真去读网卡、读系统的
// LocalHostName 在 `PairingSource`（macOS only）。
//
// **码里写 `<LocalHostName>.local`，不写 IP**（IP 只在拿不到 Bonjour 名字时兜底）：
//
// - 家用路由器的 DHCP 租约会变（路由器重启、租约到期、换了路由器），写死 IP 的码
//   哪天就悄悄失效了，用户得回到 Mac 前面重扫；`.local` 名字跟着这台 Mac 走，
//   IP 换了也照样解析得到。
// - 手机解析 `.local` 走的是 mDNS（系统 mDNSResponder，URLSession 原生支持，
//   不用写一行 Bonjour 代码）；连同一个网段里的 IP 和解析 `.local` 一样都要 iOS 的
//   「本地网络」授权，所以选名字不多一道权限。
// - 代价：mDNS 要组播。少数网络（访客 Wi-Fi、开了 AP 隔离的路由器）会挡组播——
//   但那种网络通常连单播的设备互访也一起挡了，写 IP 也救不回来。
//
// 以后加别的通路（中继 / iroh，见架构调研 §3.5）是 `PairingLink.HostKind` 再多一类、
// `PairingReadiness` 再多一个分支，这里不用动。

/// 一块网卡上的一个 IPv4 地址（`getifaddrs` 里的一行）。
struct NetworkInterfaceAddress: Equatable, Sendable {
    /// BSD 名字：`en0`、`utun3`、`bridge100`……
    var name: String
    /// 点分十进制。
    var ipv4: String
    /// `IFF_UP && IFF_RUNNING`。
    var isUp: Bool = true
}

/// 读这台 Mac 局域网身份的结果。
struct LANProbe: Equatable, Sendable {
    /// `SCDynamicStoreCopyLocalHostName`，系统设置「共享 › 本地主机名」那个，
    /// **不带** `.local`。读不到是 nil。
    var localHostName: String?
    /// 系统认的主网卡（`State:/Network/Global/IPv4` 的 `PrimaryInterface`）。
    var primaryInterface: String?
    var interfaces: [NetworkInterfaceAddress]

    /// 什么都没读到（测试里当「这台 Mac 没连局域网」用）。
    static let none = LANProbe(localHostName: nil, primaryInterface: nil, interfaces: [])
}

enum LANAddress {
    /// 只认 `en<数字>`。Mac 上的 Wi-Fi、内置网口、USB / 雷雳网卡都是这个名字；
    /// 别的都不是「手机所在的那个 Wi-Fi」：
    ///
    /// - `utun*`：Tailscale 和别的 VPN（Tailscale 的 100.64/10 也不在 RFC1918 里）；
    /// - `bridge*`：「互联网共享」/ 雷雳网桥，Mac 自己当路由器的那一侧（常见 192.168.2.1）；
    /// - `ap*`：Mac 开的热点；`awdl*` / `llw*`：隔空投送；
    /// - `vmnet*` / `vboxnet*`：虚拟机的私网（也是 192.168.x.x，最容易误选）；
    /// - `lo*`、`gif*`、`stf*`、`anpi*`、`ipsec*`、`ppp*`。
    static func isCandidateInterface(_ name: String) -> Bool {
        guard name.hasPrefix("en") else { return false }
        let digits = name.dropFirst(2)
        return !digits.isEmpty && digits.allSatisfy(\.isASCII) && digits.allSatisfy(\.isNumber)
    }

    /// 挑一个手机能连的 IPv4：只要 RFC1918 私网（链路本地 169.254、Tailscale 的
    /// 100.64/10 一律不要），网卡得开着。先挑系统认的主网卡，其次 `en0`（MacBook 的
    /// Wi-Fi、带网口的 Mac 的内置网口），再其次编号最小的 `en*`。
    static func primaryIPv4(
        _ interfaces: [NetworkInterfaceAddress],
        primaryInterface: String?
    ) -> NetworkInterfaceAddress? {
        let usable = interfaces.filter {
            $0.isUp && isCandidateInterface($0.name) && PairingLink.hostKind($0.ipv4) == .lan
        }
        if let primaryInterface, let hit = usable.first(where: { $0.name == primaryInterface }) {
            return hit
        }
        if let hit = usable.first(where: { $0.name == "en0" }) { return hit }
        return usable.min { number(of: $0.name) < number(of: $1.name) }
    }

    /// `Alices-MacBook-Pro` → `alices-macbook-pro.local`。系统给的 LocalHostName 本来就
    /// 只有字母数字和连字符，但还是过一遍配对链接的白名单：不合格就当没有，退回 IP。
    static func bonjourHost(localHostName: String?) -> String? {
        guard var name = localHostName?.trimmingCharacters(in: .whitespaces), !name.isEmpty else {
            return nil
        }
        if !name.lowercased().hasSuffix(".local") { name += ".local" }
        let host = name.lowercased()
        return PairingLink.hostKind(host) == .lan ? host : nil
    }

    private static func number(of name: String) -> Int {
        Int(name.dropFirst(2)) ?? Int.max
    }
}
