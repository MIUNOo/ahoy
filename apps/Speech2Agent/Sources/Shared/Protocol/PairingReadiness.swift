// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 配对码能不能出（Mac 端，2026-09-24）─────────────────────────
//
// 出码要三样东西：这台 Mac 的地址（连着 tailnet 才问 Tailscale CLI 要 MagicDNS 名字，见 `TailscalePresence`；
// 否则用局域网名字 + 远程服务的 id）、网关端口和
// token（读 `<repoRoot>/.env`）。真正跑命令、读文件在 `PairingSource`（macOS
// only）；这里只放**纯判断**，好编进单测：`.env` 怎么解析、Tailscale 的 JSON
// 怎么读、什么情况下不出码、出码时要附带什么提醒。
//
// Tailscale 不在时退到局域网码（2026-10-25，D9）：挑哪个地址在 `LANAddress`，
// 「什么时候退、退了码下面写什么」在这里。

/// `.env` 里只取指定的几个键。
///
/// **不把其他内容读进内存留着**：`.env` 里还躺着火山的 access token、SIP 密码，
/// 调用方要什么就只拿什么，其余的行解析完就丢。也不写日志。
enum DotEnv {
    static func values(in text: String, keys: Set<String>) -> [String: String] {
        var result: [String: String] = [:]
        for rawLine in text.components(separatedBy: .newlines) {
            var line = rawLine.trimmingCharacters(in: .whitespaces)
            guard !line.isEmpty, !line.hasPrefix("#") else { continue }
            if line.hasPrefix("export ") { line = String(line.dropFirst("export ".count)) }
            guard let eq = line.firstIndex(of: "=") else { continue }
            let key = line[..<eq].trimmingCharacters(in: .whitespaces)
            guard keys.contains(key) else { continue }
            // 后出现的覆盖先出现的，和 python-dotenv 一致。
            result[key] = unquote(String(line[line.index(after: eq)...]))
        }
        return result
    }

    private static func unquote(_ raw: String) -> String {
        let value = raw.trimmingCharacters(in: .whitespaces)
        for quote in ["\"", "'"] where value.count >= 2 && value.hasPrefix(quote) {
            if let end = value.dropFirst().firstIndex(of: Character(quote)) {
                return String(value[value.index(after: value.startIndex)..<end])
            }
        }
        // 没加引号时 ` #` 之后是注释（python-dotenv 的规矩）。
        if let hash = value.range(of: " #") {
            return value[..<hash.lowerBound].trimmingCharacters(in: .whitespaces)
        }
        return value
    }
}

/// `tailscale status --json` 里用得上的三个字段。
struct TailscaleSelf: Equatable, Sendable {
    /// `Running` 才算开着；`NeedsLogin` / `Stopped` 都不算。
    var backendState: String
    /// `Self.DNSName`，已去掉末尾的点。
    var dnsName: String
    /// `CurrentTailnet.MagicDNSEnabled`。关着的话手机解析不了这个名字。
    var magicDNSEnabled: Bool

    static func parse(_ data: Data) -> TailscaleSelf? {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        let me = root["Self"] as? [String: Any] ?? [:]
        let tailnet = root["CurrentTailnet"] as? [String: Any] ?? [:]
        var name = (me["DNSName"] as? String) ?? ""
        while name.hasSuffix(".") { name.removeLast() }
        return TailscaleSelf(
            backendState: (root["BackendState"] as? String) ?? "",
            dnsName: name,
            magicDNSEnabled: (tailnet["MagicDNSEnabled"] as? Bool) ?? false
        )
    }
}

/// 问 Tailscale 的结果。
enum TailscaleProbe: Equatable, Sendable {
    /// `/Applications/Tailscale.app` 不在。
    case notInstalled
    /// 装了，但这台 Mac 此刻没有 tailnet 地址（没开 / 没登录）：**没去问它**（2026-12-07，见 `TailscalePresence`）。
    case inactive
    /// 装了，但命令跑失败了 / 输出解析不了。
    case failed(String)
    case status(TailscaleSelf)
}

extension TailscaleProbe {
    /// 这台 Mac 上压根没在用 Tailscale（没装，或装了但没开 / 没登录）。打包模式下这时界面上一个字都不提它。
    var isAbsent: Bool {
        switch self {
        case .notInstalled, .inactive: return true
        case .failed, .status: return false
        }
    }
}

/// 要不要去跑 Tailscale 的命令行（2026-12-07）。
///
/// 真机（全新账号、装了 Tailscale 但没登录）：Ahoy 一启动、一出配对码，Tailscale 就弹出来要登录。原因是
/// `PairingSource.probeTailscale` 每次都去执行 `Tailscale.app` 里的命令行——那个可执行文件就是 Tailscale 的
/// 图形程序本身，跑它会把程序叫起来，没登录的账号上它就弹登录。
///
/// 现在先**被动**看一眼网卡（`getifaddrs`，不执行任何东西）：有一块开着的网卡拿着 100.64.0.0/10 的地址
/// （Tailscale 给每台设备分的那段），说明 tailnet 已经连着、账号已经登录，这时候再去问名字不会弹任何东西。
/// 没有这样的地址就不问：没装、没开、没登录在出码这件事上是一回事（都走 iroh + 局域网）。
enum TailscalePresence {
    /// 100.64.0.0/10（RFC 6598）。
    static func isTailnetIPv4(_ address: String) -> Bool {
        let parts = address.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return false }
        var octets: [Int] = []
        for part in parts {
            guard !part.isEmpty, part.count <= 3, part.allSatisfy({ $0.isASCII && $0.isNumber }),
                  let value = Int(part), value <= 255 else { return false }
            octets.append(value)
        }
        return octets[0] == 100 && (64...127).contains(octets[1])
    }

    /// 这台 Mac 此刻连着 tailnet（可以去问它的 MagicDNS 名字）。
    static func isActive(_ interfaces: [NetworkInterfaceAddress]) -> Bool {
        interfaces.contains { $0.isUp && isTailnetIPv4($0.ipv4) }
    }

    /// 不执行命令行时的结论：`installed` = `Tailscale.app` 在不在（只看文件，不执行）。
    /// 返回 nil = 连着 tailnet，可以去问。
    static func passive(interfaces: [NetworkInterfaceAddress], installed: Bool) -> TailscaleProbe? {
        guard installed else { return .notInstalled }
        return isActive(interfaces) ? nil : .inactive
    }
}

/// 面板上「显示配对码」按下去之后显示什么。
enum PairingOffer: Equatable, Sendable {
    /// 可以出码。`notes` 是码下面附带的提醒（不挡出码）。
    case ready(PairingLink, notes: [String])
    /// 不出码：出一个注定连不上的码比不出更糟。
    case blocked(title: String, detail: String)
}

/// 控制台上那行地址。
enum ConsoleAddress: Equatable, Sendable {
    case ready(String)
    /// 只在同一个 Wi-Fi 下能用的局域网地址（Tailscale 不在，2026-10-25，D9）。
    case lan(String)
    case unavailable(String)
}

enum PairingReadiness {
    static let defaultPort = 8092
    /// `.env` 里要读的键。只这几个。
    /// `IROH_RELAY_URL`（2026-10-30）：自建中继，跟着码走到手机。
    static let envKeys: Set<String> = ["WS_AUTH_TOKEN", "WS_PORT", "WS_HOST", "IROH_RELAY_URL"]
    /// 和 `ws_server._insecure_bind_reason` 里给的那条一样。
    static let tokenCommand =
        #"python3 -c 'import secrets; print("WS_AUTH_TOKEN=" + secrets.token_urlsafe(32))' >> .env"#

    /// `iroh`：远程服务此刻怎么样（2026-10-30）。知道它的 endpoint id 就塞进码里（中继是自建的
    /// 话连中继地址一起），手机在外面连不上 `host` 时经它连。
    ///
    /// `mode`（2026-12-06，§1.3 F）：「怎么修」那几句按模式说。仓库模式和以前一字不差（`.env`、python 那一行）；
    /// 打包模式不提仓库和脚本。打包模式里 Mac 自己的口令就是从配置文件同步的（§1.3 H），「设置页里的 token
    /// 和 .env 不一样」那条提醒不会出现。
    static func evaluate(
        tailscale: TailscaleProbe,
        lan: LANProbe = .none,
        env: [String: String],
        appToken: String,
        iroh: IrohRemote = .absent,
        mode: ServiceMode = .repository
    ) -> PairingOffer {
        let token = env["WS_AUTH_TOKEN"] ?? ""
        guard !token.isEmpty else {
            return .blocked(
                title: String(localized: "网关没设连接密钥"),
                detail: mode == .bundled
                    ? String(localized: "Ahoy 的设置里缺了连接密钥。退出 Ahoy 再打开一次（会自动补上），然后在「更多」里重启网关，再点一次显示配对码。")
                    : String(localized: "手机从外面连进来必须有 token。在仓库根目录跑：\n\(tokenCommand)\n然后在「更多」里重启网关，再点一次显示配对码。")
            )
        }
        if let bind = env["WS_HOST"], isLoopback(bind) {
            return .blocked(
                title: String(localized: "网关只监听本机，手机连不上"),
                // 删掉这一行也行：代码默认 0.0.0.0，局域网和 Tailscale 两边都进得来（2026-10-25，D9）。
                detail: mode == .bundled
                    ? Sentences.join(String(localized: "Ahoy 现在设成了只让这台 Mac 自己连（网络范围是 \(bind)），手机连不进来。"), networkRangeFix)
                    : String(localized: "把 .env 里的 WS_HOST=\(bind) 改成 WS_HOST=0.0.0.0（或删掉这一行，代码默认就是 0.0.0.0），再在「更多」里重启网关。")
            )
        }
        let port: Int
        if let raw = env["WS_PORT"], !raw.isEmpty {
            guard let value = Int(raw), (1...65535).contains(value) else {
                return .blocked(title: badPortTitle(mode), detail: badPortDetail(raw, mode))
            }
            port = value
        } else {
            port = defaultPort
        }

        var notes: [String] = []
        if mode == .repository, appToken != token {
            // 顺手把 Mac 自己连不上的原因也抓出来：设置页那个 token 是手填的
            // 副本，可能是旧的；`.env` 才是网关真正在比对的那份。
            notes.append(String(localized: "Mac app 自己设置页里的 token 和 .env 不一样，Mac 这边会连不上网关。"))
        }

        let irohID = iroh.endpointID
        let relay = env["IROH_RELAY_URL"]
        func link(_ host: String) -> PairingLink {
            PairingLink(host: host, port: port, token: token, irohID: irohID, relayURL: relay)
        }

        // Tailscale 好好的：和以前一模一样，出 MagicDNS 码。
        let why: TailnetGap
        switch tailnet(tailscale) {
        case .ready(let dnsName):
            return .ready(link(dnsName), notes: notes)
        case .unavailable(let gap):
            why = gap
        }
        // 打包模式、这台 Mac 上没在用 Tailscale（2026-12-07）：不需要它（在外面走远程服务），界面上一个字都不提。
        let quiet = mode == .bundled && tailscale.isAbsent

        // Tailscale 不在（2026-10-25，D9）：以前这里一律挡着不出码；现在退到局域网码，
        // 码下面写明「只在同一个 Wi-Fi 下能用」和怎么换成在外面也能用的码。
        guard let lanIP = LANAddress.primaryIPv4(lan.interfaces, primaryInterface: lan.primaryInterface) else {
            if quiet {
                return .blocked(
                    title: String(localized: "这台 Mac 没连局域网"),
                    detail: String(localized: "Mac 现在没有局域网地址（Wi-Fi、网线都没连上），配对码出不了。连上和 iPhone 同一个 Wi-Fi 再点一次显示配对码。")
                )
            }
            return .blocked(
                title: String(localized: "\(why.title)，这台 Mac 也没连局域网"),
                detail: Sentences.join(
                    String(localized: "Mac 现在没有局域网地址（Wi-Fi、网线都没连上），同一个 Wi-Fi 下的码也出不了。"),
                    String(localized: "连上和 iPhone 同一个 Wi-Fi 再点一次显示配对码；要在外面也能用，\(why.fix)"))
            )
        }
        var host = LANAddress.bonjourHost(localHostName: lan.localHostName) ?? lanIP.ipv4
        if let rawBind = env["WS_HOST"]?.trimmingCharacters(in: .whitespaces), !rawBind.isEmpty,
           !isWildcard(rawBind) {
            // 网关只绑了一个具体地址（`.env.example` 教的是绑 `tailscale ip -4`）：
            // 绑的正好是这块网卡就照它写 IP；绑的是别处，局域网里的手机注定连不上。
            guard rawBind == lanIP.ipv4 else {
                return .blocked(
                    title: String(localized: "网关只监听 \(rawBind)，同一个 Wi-Fi 下的手机连不上"),
                    detail: Sentences.join(
                        quiet
                            ? String(localized: "网关没在这台 Mac 的局域网地址 \(lanIP.ipv4) 上听。")
                            : String(localized: "\(why.title)，只能出局域网码，可网关没在这台 Mac 的局域网地址 \(lanIP.ipv4) 上听。"),
                        mode == .bundled
                            ? networkRangeFix
                            : String(localized: "把 .env 里的 WS_HOST 改成 0.0.0.0（或删掉这一行，代码默认就是 0.0.0.0），再在「更多」里重启网关。"))
                )
            }
            host = lanIP.ipv4
        }
        // 远程服务在线（2026-10-30）：在外面也能连，「只在同一个 Wi-Fi 下能用」那条提醒就是错的，不加。
        // 不在线：照旧提醒，办法里先说远程服务（不用两头都装 Tailscale）。
        if !iroh.isOnline {
            if quiet {
                notes.insert(remoteNotOnlineNote(iroh), at: 0)
            } else {
                let fix: String
                // 仓库模式的「没装」：只能说 Tailscale。打包模式远程服务一直带着，没状态文件 = 还没启动过，照样说怎么启动。
                if iroh == .absent, mode == .repository {
                    fix = why.fix
                } else {
                    // 码里已经有 id：服务起来之后手机自己就走得通，不用重扫。
                    // 两句整句各查各的表（2026-12-12）：以前把「，再点一次显示配对码」/「（码不用重扫）」当半句
                    // 插进去，英文拼不顺。中文拼出来和以前一字不差。
                    fix = irohID == nil
                        ? String(localized: "在「…」菜单里启动远程服务，再点一次显示配对码；或者\(why.fix)")
                        : String(localized: "在「…」菜单里启动远程服务（码不用重扫）；或者\(why.fix)")
                }
                notes.insert(String(localized: "\(why.title)，这个码只在同一个 Wi-Fi 下能用（在家里）。要在外面也能用，\(fix)"), at: 0)
            }
        }
        return .ready(link(host), notes: notes)
    }

    /// 打包模式、没在用 Tailscale 时码下面那条提醒（2026-12-07）：只说远程服务，不提 Tailscale。
    static func remoteNotOnlineNote(_ iroh: IrohRemote) -> String {
        switch iroh {
        case .starting:
            return String(localized: "远程服务正在上线：这个码现在只在同一个 Wi-Fi 下能用，过一会儿在外面也能用（码不用重扫）。")
        case .down(let id, _) where id != nil:
            return String(localized: "远程服务没在跑，这个码只在同一个 Wi-Fi 下能用（在家里）。要在外面也能用，在「…」菜单里启动远程服务（码不用重扫）。")
        case .absent, .down, .online:
            return String(localized: "远程服务没在跑，这个码只在同一个 Wi-Fi 下能用（在家里）。要在外面也能用，在「…」菜单里启动远程服务，再点一次显示配对码。")
        }
    }

    /// 「WS_PORT 不对」那句（2026-12-06：按模式说）。打包模式不提设置文件（2026-12-07）：端口在「高级设置…」里改。
    static func badPortTitle(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository: return String(localized: ".env 里的 WS_PORT 不对")
        case .bundled: return String(localized: "网关端口不对")
        }
    }

    static func badPortDetail(_ raw: String, _ mode: ServiceMode) -> String {
        let what = String(localized: "现在是 \(raw)，应该是一个端口号，比如 8092。")
        switch mode {
        case .repository: return what
        case .bundled: return Sentences.join(what, String(localized: "在「…」菜单的「高级设置…」里改「网关端口」，保存后再点一次显示配对码。"))
        }
    }

    /// 打包模式里「网关没对局域网开放」怎么修（2026-12-07）：以前叫人去手改 `~/Library/Application Support/Ahoy/.env`
    /// 里的 `WS_HOST`——那个设置在「高级设置…」里就有（「网络范围」），保存时网关会自己重启。
    static var networkRangeFix: String {
        String(localized: "在「…」菜单的「高级设置…」里把「网络范围」改成「\(NetworkRange.lan.label)」，保存后网关会自动重启，再点一次显示配对码。")
    }

    /// Tailscale 为什么出不了 MagicDNS 码。`title` 是一句状态，`fix` 接在
    /// 「要在外面也能用，」后面。
    struct TailnetGap: Equatable, Sendable {
        var title: String
        var fix: String
    }

    enum Tailnet: Equatable, Sendable {
        /// MagicDNS 名字，可以出码。
        case ready(String)
        case unavailable(TailnetGap)
    }

    static func tailnet(_ tailscale: TailscaleProbe) -> Tailnet {
        let install = String(localized: "先在 Mac 和 iPhone 上都装好 Tailscale、登录同一个账号，再点一次显示配对码。")
        switch tailscale {
        case .notInstalled:
            return .unavailable(TailnetGap(title: String(localized: "没装 Tailscale"), fix: install))
        case .inactive:
            // 被动看出来的（没执行命令行），所以说不出它具体是 Stopped 还是 NeedsLogin。
            return .unavailable(TailnetGap(
                title: String(localized: "Tailscale 没开"),
                fix: String(localized: "先在菜单栏打开 Tailscale 并登录，再点一次显示配对码。")
            ))
        case .failed(let why):
            return .unavailable(TailnetGap(title: String(localized: "读不到 Tailscale 的状态"), fix: String(localized: "先看看 Tailscale 怎么了（\(why)），好了再点一次显示配对码。")))
        case .status(let me):
            guard me.backendState == "Running" else {
                let state = me.backendState.isEmpty ? String(localized: "未知") : me.backendState
                return .unavailable(TailnetGap(
                    title: String(localized: "Tailscale 没开"),
                    fix: String(localized: "先在菜单栏打开 Tailscale 并登录（现在是 \(state)），再点一次显示配对码。")
                ))
            }
            guard PairingLink.hostKind(me.dnsName) == .tailnet else {
                return .unavailable(TailnetGap(
                    title: String(localized: "拿不到这台 Mac 的 Tailscale 名字"),
                    fix: String(localized: "Tailscale 报的名字是「\(me.dnsName)」，不是 *.ts.net 形式，先在 Tailscale 里看看这台 Mac 的设置。")
                ))
            }
            guard me.magicDNSEnabled else {
                return .unavailable(TailnetGap(
                    title: String(localized: "Tailscale 的 MagicDNS 没开"),
                    fix: String(localized: "去 Tailscale 管理后台的 DNS 页打开 MagicDNS，再点一次显示配对码。")
                ))
            }
            return .ready(me.dnsName)
        }
    }

    /// 控制台「手机」一节那行「地址」：手机该连的 MagicDNS 名 + 端口。**不含
    /// token**，所以可以常驻显示。Tailscale 不在时给局域网地址（`.lan`，界面上
    /// 标「仅同一 Wi-Fi」，2026-10-25，D9）；两样都没有就说为什么。
    static func address(
        tailscale: TailscaleProbe,
        lan: LANProbe = .none,
        env: [String: String],
        mode: ServiceMode = .repository
    ) -> ConsoleAddress {
        var port = defaultPort
        if let raw = env["WS_PORT"], !raw.isEmpty {
            guard let value = Int(raw), (1...65535).contains(value) else {
                return .unavailable(badPortTitle(mode))
            }
            port = value
        }
        let why: TailnetGap
        switch tailnet(tailscale) {
        case .ready(let dnsName):
            return .ready("\(dnsName):\(port)")
        case .unavailable(let gap):
            why = gap
        }
        guard let ip = LANAddress.primaryIPv4(lan.interfaces, primaryInterface: lan.primaryInterface) else {
            // 打包模式、没在用 Tailscale：不提它（2026-12-07）。
            if mode == .bundled, tailscale.isAbsent { return .unavailable(String(localized: "这台 Mac 没连局域网")) }
            return .unavailable(String(localized: "\(why.title)，也没连局域网"))
        }
        return .lan("\(LANAddress.bonjourHost(localHostName: lan.localHostName) ?? ip.ipv4):\(port)")
    }

    /// 监听所有 IPv4 网卡的写法：局域网和 Tailscale 都进得来。**`::` 不算**：
    /// asyncio 给 IPv6 监听口设了 `IPV6_V6ONLY`，绑 `::` 的网关收不到 IPv4 的
    /// 192.168.x.x 连接。
    private static func isWildcard(_ host: String) -> Bool {
        host == "0.0.0.0"
    }

    private static func isLoopback(_ host: String) -> Bool {
        let host = host.trimmingCharacters(in: .whitespaces).lowercased()
        return host.hasPrefix("127.") || host == "localhost" || host == "::1"
    }
}
