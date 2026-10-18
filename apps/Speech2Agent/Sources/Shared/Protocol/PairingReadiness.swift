// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 配对码能不能出（Mac 端，2026-09-24）─────────────────────────
//
// 出码要三样东西：这台 Mac 的 MagicDNS 名字（问 Tailscale CLI）、网关端口和
// token（读 `<repoRoot>/.env`）。真正跑命令、读文件在 `PairingSource`（macOS
// only）；这里只放**纯判断**，好编进单测：`.env` 怎么解析、Tailscale 的 JSON
// 怎么读、什么情况下不出码、出码时要附带什么提醒。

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
    /// 装了，但命令跑失败了 / 输出解析不了。
    case failed(String)
    case status(TailscaleSelf)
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
    case unavailable(String)
}

enum PairingReadiness {
    static let defaultPort = 8092
    /// `.env` 里要读的键。只这几个。
    static let envKeys: Set<String> = ["WS_AUTH_TOKEN", "WS_PORT", "WS_HOST"]
    /// 和 `ws_server._insecure_bind_reason` 里给的那条一样。
    static let tokenCommand =
        #"python3 -c 'import secrets; print("WS_AUTH_TOKEN=" + secrets.token_urlsafe(32))' >> .env"#

    static func evaluate(
        tailscale: TailscaleProbe,
        env: [String: String],
        appToken: String
    ) -> PairingOffer {
        let token = env["WS_AUTH_TOKEN"] ?? ""
        guard !token.isEmpty else {
            return .blocked(
                title: "网关没设连接密钥",
                detail: "手机从外面连进来必须有 token。在仓库根目录跑：\n\(tokenCommand)\n然后在「更多」里重启网关，再点一次显示配对码。"
            )
        }
        if let bind = env["WS_HOST"], isLoopback(bind) {
            return .blocked(
                title: "网关只监听本机，手机连不上",
                detail: "把 .env 里的 WS_HOST=\(bind) 那一行删掉或改掉，再在「更多」里重启网关。"
            )
        }
        let port: Int
        if let raw = env["WS_PORT"], !raw.isEmpty {
            guard let value = Int(raw), (1...65535).contains(value) else {
                return .blocked(title: ".env 里的 WS_PORT 不对", detail: "现在是 \(raw)，应该是一个端口号，比如 8092。")
            }
            port = value
        } else {
            port = defaultPort
        }

        let me: TailscaleSelf
        switch tailscale {
        case .notInstalled:
            return .blocked(
                title: "没装 Tailscale",
                detail: "手机在外面连 Mac 靠 Tailscale。先在 Mac 和 iPhone 上都装好、登录同一个账号。"
            )
        case .failed(let why):
            return .blocked(title: "读不到 Tailscale 的状态", detail: why)
        case .status(let status):
            me = status
        }
        guard me.backendState == "Running" else {
            return .blocked(
                title: "Tailscale 没开",
                detail: "先在菜单栏打开 Tailscale 并登录（现在是 \(me.backendState.isEmpty ? "未知" : me.backendState)）。"
            )
        }
        guard PairingLink.hostKind(me.dnsName) == .tailnet else {
            return .blocked(
                title: "拿不到这台 Mac 的 Tailscale 名字",
                detail: "Tailscale 报的名字是「\(me.dnsName)」，不是 *.ts.net 形式。"
            )
        }
        guard me.magicDNSEnabled else {
            return .blocked(
                title: "MagicDNS 没开",
                detail: "去 Tailscale 管理后台的 DNS 页打开 MagicDNS，手机才解析得了 Mac 的名字。"
            )
        }

        var notes: [String] = []
        if appToken != token {
            // 顺手把 Mac 自己连不上的原因也抓出来：设置页那个 token 是手填的
            // 副本，可能是旧的；`.env` 才是网关真正在比对的那份。
            notes.append("Mac app 自己设置页里的 token 和 .env 不一样，Mac 这边会连不上网关。")
        }
        return .ready(PairingLink(host: me.dnsName, port: port, token: token), notes: notes)
    }

    /// 控制台「手机」一节那行「地址」：手机该连的 MagicDNS 名 + 端口。**不含
    /// token**，所以可以常驻显示。拿不到就说为什么（显示成「未知」那一类）。
    static func address(tailscale: TailscaleProbe, env: [String: String]) -> ConsoleAddress {
        var port = defaultPort
        if let raw = env["WS_PORT"], !raw.isEmpty {
            guard let value = Int(raw), (1...65535).contains(value) else {
                return .unavailable(".env 里的 WS_PORT 不对")
            }
            port = value
        }
        switch tailscale {
        case .notInstalled:
            return .unavailable("没装 Tailscale")
        case .failed:
            return .unavailable("读不到 Tailscale 的状态")
        case .status(let me):
            guard me.backendState == "Running" else { return .unavailable("Tailscale 没开") }
            guard PairingLink.hostKind(me.dnsName) == .tailnet else {
                return .unavailable("拿不到这台 Mac 的 Tailscale 名字")
            }
            return .ready("\(me.dnsName):\(port)")
        }
    }

    private static func isLoopback(_ host: String) -> Bool {
        let host = host.trimmingCharacters(in: .whitespaces).lowercased()
        return host.hasPrefix("127.") || host == "localhost" || host == "::1"
    }
}
