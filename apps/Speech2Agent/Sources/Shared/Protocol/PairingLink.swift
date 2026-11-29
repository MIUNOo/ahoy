// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 配对链接：`speech2agent://pair?v=1&host=<MagicDNS 名>&port=8092&token=<WS_AUTH_TOKEN>`。
///
/// Mac 控制台把它画成二维码，iPhone 用**系统相机**扫，iOS 按已注册的
/// `speech2agent://` 唤起 App，`AppModel.handleOpenURL` 的 `pair` 分支交给这里
/// 解析（方案见 `docs/2026-09-24-面板重设计与自动配对方案.md`「二维码配对」）。
///
/// **拆成 host + port，不塞整条 `ws://` URL**：App 自己拼 `ws://host:port`，
/// 于是校验只需要看 host——`speech2agent://` 这个 scheme 谁都能调（网页上一个
/// 链接、别的 App 一次 `open`），不设白名单的话，一次点击就能把 App 的网关改指
/// 到别处。白名单挡一部分，确认框兜剩下的（确认框在 iOS 那边）。
///
/// **远程连接（2026-10-30）**：可选再带两个键——`iroh=<Mac 的 iroh endpoint id>`，以及只在
/// 用了自建中继时才有的 `relay=<https://…>`。手机连不上 `host` 时经 iroh 连（`TransportLadder`）。
/// **版本号不升，仍是 v=1**：老 App 的 `parse` 只认它要的那几个键、别的键不看（下面那个循环
/// 只拒绝**重复**的键），所以老 App 扫新码照样能在同一个 Wi-Fi / Tailscale 下用，只是不会
/// 走 iroh；新 App 扫老码就是没有 iroh，只走直连。升到 v=2 的话老 App 会直接拒收新码，
/// 换来的只是一句「先更新 App」——没有任何一方因为这两个新键而连错地方，不值得。
///
/// 纯值类型、只依赖 Foundation，编进单测 target。
struct PairingLink: Equatable, Sendable {
    static let scheme = "speech2agent"
    static let action = "pair"
    static let version = "1"

    /// 已经规整过：小写、去掉末尾的点。
    let host: String
    let port: Int
    let token: String
    /// Mac 的 iroh endpoint id（64 位小写十六进制）。nil = 码里没有（老 Mac / 远程服务没跑过）。
    let irohID: String?
    /// 自建中继。nil = n0 公共中继。只在 `irohID` 有值时有意义。
    let relayURL: String?

    /// host 属于哪一类。只有这两类放行——正好也是 iOS 的 ATS 放行的两类
    /// （`project.yml` iOS 段：`ts.net` 域名例外 + `NSAllowsLocalNetworking`），
    /// 别的地址就算收下了也会被 ATS 静默拦掉。
    enum HostKind: Equatable, Sendable {
        /// `*.ts.net`：Tailscale 的 MagicDNS 名字。
        case tailnet
        /// RFC1918 私网 IPv4，或 `*.local`。
        case lan
    }

    enum Failure: Error, Equatable, Sendable {
        /// 不是 `speech2agent://pair`。
        case notPairLink
        /// `v` 不是 1（以后改格式时老 App 会走到这儿）。
        case unsupportedVersion
        /// 缺字段、字段重复、host 不是合法主机名、iroh id / 中继地址的格式不对。
        case malformed
        /// host 合法但不在白名单里。
        case hostNotAllowed(String)
        case badPort
        case missingToken

        /// 给用户看的那句话。
        var message: String {
            switch self {
            case .notPairLink: return String(localized: "这不是 Ahoy 的配对码")
            case .unsupportedVersion: return String(localized: "配对码的版本太新，先把 App 更新一下")
            case .malformed: return String(localized: "配对码不完整，重新在 Mac 上点一次「显示配对码」")
            case .hostNotAllowed(let host): return String(localized: "配对码里的地址 \(host) 不是 Tailscale 或局域网地址，不接受")
            case .badPort: return String(localized: "配对码里的端口不对")
            case .missingToken: return String(localized: "配对码里没有连接密钥")
            }
        }
    }

    init(host: String, port: Int, token: String, irohID: String? = nil, relayURL: String? = nil) {
        self.host = Self.normalize(host)
        self.port = port
        self.token = token
        self.irohID = irohID.flatMap(IrohEndpointID.normalize)
        // 没有 id 时中继地址没用，不带。
        if self.irohID != nil, case .custom(let url)? = relayURL.map(RelayAddress.check) {
            self.relayURL = url
        } else {
            self.relayURL = nil
        }
    }

    /// 手机经 iroh 连 Mac 要的那两样。
    var irohPeer: IrohPeer? {
        irohID.map { IrohPeer(endpointID: $0, relayURL: relayURL) }
    }

    // ── 编码（Mac 端出码）────────────────────────────────

    /// 编成配对链接。token 做百分号编码：`token_urlsafe` 生成的本来就安全，
    /// 但别指望用户的 token 一定是这么生成的（`+` 在有些解析器里会变成空格）。
    var url: URL {
        var items = [
            ("v", Self.version),
            ("host", host),
            ("port", String(port)),
            ("token", token),
        ]
        if let irohID {
            items.append(("iroh", irohID))
            if let relayURL { items.append(("relay", relayURL)) }
        }
        let query = items.map { "\($0.0)=\(Self.encode($0.1))" }.joined(separator: "&")
        // 拼出来的每一段都只含非保留字符，这个 URL 一定解析得出来。
        return URL(string: "\(Self.scheme)://\(Self.action)?\(query)")!
    }

    /// App 拿它去连。
    var gatewayURL: String { "ws://\(host):\(port)" }

    /// 确认框、状态卡片上的短名：`your-mac.your-tailnet.ts.net` → `your-mac`。
    var shortName: String { Self.shortName(ofHost: host) }

    /// 短名之后那一截（`your-tailnet.ts.net`）。IP 地址没有这一截，返回 nil。
    var domainSuffix: String? {
        guard !Self.isIPv4(host), let dot = host.firstIndex(of: ".") else { return nil }
        return String(host[host.index(after: dot)...])
    }

    // ── 解码（iPhone 端扫码）─────────────────────────────

    static func parse(_ url: URL) -> Result<PairingLink, Failure> {
        guard url.scheme?.lowercased() == scheme, url.host?.lowercased() == action else {
            return .failure(.notPairLink)
        }
        let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        // 同一个键出现两次一律不收：「取第一个」还是「取最后一个」各家解析器
        // 不一致，这种含糊正是拼一条恶意链接的人想要的。
        var fields: [String: String] = [:]
        for item in items {
            guard fields[item.name] == nil else { return .failure(.malformed) }
            fields[item.name] = item.value ?? ""
        }
        guard fields["v"] == version else { return .failure(.unsupportedVersion) }
        guard let rawHost = fields["host"], !rawHost.isEmpty else { return .failure(.malformed) }
        let host = normalize(rawHost)
        guard isHostname(host) || isIPv4(host) else { return .failure(.malformed) }
        guard hostKind(host) != nil else { return .failure(.hostNotAllowed(host)) }
        guard let portText = fields["port"], let port = Int(portText), (1...65535).contains(port) else {
            return .failure(.badPort)
        }
        guard let token = fields["token"], !token.isEmpty else { return .failure(.missingToken) }
        // 远程连接的两个键都是可选的；带了就必须合法——一个写坏的 id 留着只会让手机在
        // 外面白等 10 秒，一个奇怪的中继地址更不该悄悄收下。
        var irohID: String?
        if let raw = fields["iroh"] {
            guard let id = IrohEndpointID.normalize(raw) else { return .failure(.malformed) }
            irohID = id
        }
        var relayURL: String?
        if let raw = fields["relay"] {
            guard irohID != nil, case .custom(let url) = RelayAddress.check(raw) else { return .failure(.malformed) }
            relayURL = url
        }
        return .success(PairingLink(host: host, port: port, token: token, irohID: irohID, relayURL: relayURL))
    }

    /// 日志里能写的样子：token 换成 `***`。`AppModel.handleOpenURL` 以前把
    /// 不认识的 URL 原样写进 `app.log`——配对链接走那条路的话，token 就落盘了。
    static func redacted(_ url: URL) -> String {
        guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return "\(url.scheme ?? "?")://\(url.host ?? "?")（解析不了，不记内容）"
        }
        if let items = components.queryItems {
            components.queryItems = items.map { item in
                item.name.lowercased() == "token" ? URLQueryItem(name: item.name, value: "***") : item
            }
        }
        return components.string ?? "\(url.scheme ?? "?")://\(url.host ?? "?")"
    }

    // ── host 白名单 ─────────────────────────────────────

    static func hostKind(_ rawHost: String) -> HostKind? {
        let host = normalize(rawHost)
        if isIPv4(host) {
            return isPrivateIPv4(host) ? .lan : nil
        }
        guard isHostname(host) else { return nil }
        // 至少要有一段在 `.ts.net` 前面：光一个 `ts.net` 不是哪台机器。
        if host.hasSuffix(".ts.net"), host.count > ".ts.net".count { return .tailnet }
        if host.hasSuffix(".local"), host.count > ".local".count { return .lan }
        return nil
    }

    static func shortName(ofHost rawHost: String) -> String {
        let host = normalize(rawHost)
        if isIPv4(host) { return host }
        return host.split(separator: ".").first.map(String.init) ?? host
    }

    /// 从已存的网关地址（`ws://host:port`）里取短名。设置页「已配对：xxx」用。
    static func shortName(ofGatewayURL gatewayURL: String) -> String? {
        guard let host = URL(string: gatewayURL)?.host, !host.isEmpty else { return nil }
        return shortName(ofHost: host)
    }

    // ── 内部 ────────────────────────────────────────────

    private static func normalize(_ host: String) -> String {
        var host = host.trimmingCharacters(in: .whitespaces).lowercased()
        // Tailscale 给的 `Self.DNSName` 末尾有个点（FQDN 写法）。
        while host.hasSuffix(".") { host.removeLast() }
        return host
    }

    private static func isHostname(_ host: String) -> Bool {
        guard !host.isEmpty, host.count <= 253 else { return false }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        let allowed = Set("abcdefghijklmnopqrstuvwxyz0123456789-")
        return labels.allSatisfy { label in
            !label.isEmpty && label.count <= 63
                && label.first != "-" && label.last != "-"
                && label.allSatisfy { allowed.contains($0) }
        }
    }

    private static func octets(_ host: String) -> [Int]? {
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return nil }
        var result: [Int] = []
        for part in parts {
            guard !part.isEmpty, part.count <= 3, part.allSatisfy(\.isASCII),
                  part.allSatisfy(\.isNumber), let value = Int(part), value <= 255
            else { return nil }
            result.append(value)
        }
        return result
    }

    private static func isIPv4(_ host: String) -> Bool { octets(host) != nil }

    /// RFC1918：10/8、172.16/12、192.168/16。Tailscale 的 100.64/10 **不在里面**，
    /// 也不该在——ATS 不放行裸 IP，收下了也连不上（见 `project.yml` 的注释）。
    private static func isPrivateIPv4(_ host: String) -> Bool {
        guard let o = octets(host) else { return false }
        if o[0] == 10 { return true }
        if o[0] == 172, (16...31).contains(o[1]) { return true }
        if o[0] == 192, o[1] == 168 { return true }
        return false
    }

    private static let unreserved: CharacterSet = {
        var set = CharacterSet()
        set.insert(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
        return set
    }()

    private static func encode(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: unreserved) ?? ""
    }
}
