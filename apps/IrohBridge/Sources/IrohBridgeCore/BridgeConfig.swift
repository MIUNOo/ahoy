// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 桥的配置：全部来自仓库根目录的 `.env`（2026-10-30）────────────────
//
// 和网关读同一份 `.env`，不另起配置文件：端口、token、绑定地址只有一份真相，
// 改了网关的端口，桥下次启动自然跟上。只取下面几个键，**token 只看有没有，不留值、
// 不写日志**——桥本身不校验 token，那是网关的事（见 `BridgeConfig.from` 的注释）。

/// `.env` 里只取指定的几个键。和 App 里的 `DotEnv`（`PairingReadiness.swift`）同一套规矩：
/// `#` 开头是注释、可带 `export `、后出现的覆盖先出现的（python-dotenv 的行为）、
/// 引号去掉、没引号时 ` #` 之后是注释。两边各一份是因为这个包不链 App 的源码；
/// 规矩改了两边一起改。
public enum DotEnv {
    public static func values(in text: String, keys: Set<String>) -> [String: String] {
        var result: [String: String] = [:]
        for rawLine in text.components(separatedBy: .newlines) {
            var line = rawLine.trimmingCharacters(in: .whitespaces)
            guard !line.isEmpty, !line.hasPrefix("#") else { continue }
            if line.hasPrefix("export ") { line = String(line.dropFirst("export ".count)) }
            guard let eq = line.firstIndex(of: "=") else { continue }
            let key = line[..<eq].trimmingCharacters(in: .whitespaces)
            guard keys.contains(key) else { continue }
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
        if let hash = value.range(of: " #") {
            return value[..<hash.lowerBound].trimmingCharacters(in: .whitespaces)
        }
        return value
    }
}

/// 自建中继地址的规整与校验。只收 `https://主机[:端口][/路径]`：iroh 的中继走 HTTPS，
/// 而这个值会被塞进配对码，不能让一条奇怪的字符串混进去（App 那边 `RelayAddress` 同一套）。
public enum RelayAddress {
    /// 空 = 用 n0 公共中继（返回 nil，不算错）。不合法抛 `BridgeConfigError.badRelay`。
    public static func normalize(_ raw: String) throws -> String? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        guard text.count <= 200,
              !text.contains(where: { $0.isWhitespace || $0 == "\"" || $0 == "'" || $0 == "#" }),
              let components = URLComponents(string: text),
              components.scheme?.lowercased() == "https",
              let host = components.host, !host.isEmpty,
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil
        else {
            throw BridgeConfigError.badRelay(text)
        }
        return text
    }
}

public enum BridgeConfigError: Error, Equatable {
    /// `.env` 里没设 WS_AUTH_TOKEN。
    case noToken
    case badPort(String)
    case badRelay(String)

    /// 日志和状态文件里那句话。控制台原样显示给人看。
    public var message: String {
        switch self {
        case .noToken:
            return "网关没设连接密钥（.env 里的 WS_AUTH_TOKEN 是空的），远程服务不开：没有密钥时谁拿到这台 Mac 的远程 id 都能直接派活。设好 token 再启动远程服务。"
        case .badPort(let raw):
            return ".env 里的 WS_PORT 不对（现在是 \(raw)），远程服务不知道网关在哪个端口。"
        case .badRelay(let raw):
            return ".env 里的 IROH_RELAY_URL 不对（现在是 \(raw)），要写成 https://你的中继地址。"
        }
    }
}

public struct BridgeConfig: Equatable {
    /// 桥把每条 iroh 流接到哪儿。通常是 127.0.0.1；网关只绑了一个具体地址时就是那个地址。
    public var gatewayHost: String
    public var gatewayPort: UInt16
    /// 自建中继。nil = n0 公共中继。
    public var relayURL: String?

    public static let envKeys: Set<String> = ["WS_HOST", "WS_PORT", "WS_AUTH_TOKEN", "IROH_RELAY_URL"]
    public static let defaultPort: UInt16 = 8092

    public init(gatewayHost: String, gatewayPort: UInt16, relayURL: String?) {
        self.gatewayHost = gatewayHost
        self.gatewayPort = gatewayPort
        self.relayURL = relayURL
    }

    /// 从 `.env` 的值算出配置。
    ///
    /// **没有 token 就不开**：网关在 `WS_HOST=127.0.0.1` 且 token 为空时是放行的（「回环地址
    /// 不要求 token」，见 `ws_server._insecure_bind_reason`）——那条豁免的前提是只有本机进得来。
    /// 桥从 127.0.0.1 连网关，等于把这个前提拆了：任何知道 endpoint id 的人都成了「本机」。
    /// 网关那边的 token 校验只看 `.env`、不看对端地址（`test_ws_server.py` 里钉着），所以
    /// token 设了，经桥进来的连接照样要过 token；没设，就只能由桥自己拒绝开张。
    public static func from(env: [String: String]) -> Result<BridgeConfig, BridgeConfigError> {
        guard let token = env["WS_AUTH_TOKEN"], !token.trimmingCharacters(in: .whitespaces).isEmpty else {
            return .failure(.noToken)
        }
        var port = defaultPort
        if let raw = env["WS_PORT"], !raw.isEmpty {
            guard let value = UInt16(raw), value > 0 else { return .failure(.badPort(raw)) }
            port = value
        }
        let relay: String?
        do {
            relay = try RelayAddress.normalize(env["IROH_RELAY_URL"] ?? "")
        } catch let error as BridgeConfigError {
            return .failure(error)
        } catch {
            return .failure(.badRelay(env["IROH_RELAY_URL"] ?? ""))
        }
        return .success(BridgeConfig(gatewayHost: gatewayHost(wsHost: env["WS_HOST"]), gatewayPort: port, relayURL: relay))
    }

    /// 网关在哪个地址上听。`WS_HOST` 没写、写的是 0.0.0.0 / `::` / 回环 → 127.0.0.1；
    /// 写的是一个具体地址（`.env.example` 曾经教过绑 `tailscale ip -4`）→ 就连那个地址，
    /// 否则 127.0.0.1 上根本没人听，桥接进来的每条流都是「连接被拒」。
    public static func gatewayHost(wsHost: String?) -> String {
        let host = (wsHost ?? "").trimmingCharacters(in: .whitespaces)
        if host.isEmpty || host == "0.0.0.0" || host == "::" || host == "[::]" || host == "localhost"
            || host.hasPrefix("127.") || host == "::1" {
            return "127.0.0.1"
        }
        return host
    }
}
