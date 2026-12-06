// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 协议版本（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §6）─────────────────
//
// `capabilities` 仍是功能开关；协议版本**只在不兼容的改动时加一**。两边的常量对着仓库根的
// `protocol/version.json`（网关那头是 `voice_gateway/protocol_version.py`），单测核对。
//
// - C→S：`hello.app = {version, build, protocol}`。老网关只按名字取它认识的键（`ws_server.py`
//   `WsConnection.handshake` 一律 `msg.get(...)`），多出来的 `app` 不看、不报错。
// - S→C：`capabilities.server = {version, build, protocol, min_client_protocol}`。老网关不带。

enum ProtocolVersion {
    /// 这个 App 说的协议版本。
    static let current = 1
    /// 能接受的最老的网关协议版本。
    static let minimumServer = 1
}

/// `hello.app`：这个 App 是哪个版本。
struct AppVersionInfo: Equatable, Sendable {
    var version: String
    var build: String
    var protocolVersion: Int

    var json: [String: JSONValue] {
        [
            "version": .string(version),
            "build": .string(build),
            "protocol": .number(Double(protocolVersion)),
        ]
    }

    /// 从 Info.plist 读（`CFBundleShortVersionString` / `CFBundleVersion`）。读不到写空串。
    static func current(info: [String: Any]? = Bundle.main.infoDictionary) -> AppVersionInfo {
        AppVersionInfo(
            version: info?["CFBundleShortVersionString"] as? String ?? "",
            build: info?["CFBundleVersion"] as? String ?? "",
            protocolVersion: ProtocolVersion.current
        )
    }
}

/// `capabilities.server`：网关是哪个版本。
struct ServerVersionInfo: Equatable, Sendable {
    var version: String?
    var build: String?
    var protocolVersion: Int
    /// 网关接受的最老客户端协议。没写 = 0（全收）。
    var minClientProtocol: Int

    /// 没有这个对象 / 没有 `protocol` 字段 → nil（老网关）。
    init?(json: JSONValue?) {
        guard let object = json?.objectValue, let proto = object["protocol"]?.intValue else { return nil }
        version = object["version"]?.stringValue
        build = object["build"]?.stringValue
        protocolVersion = proto
        minClientProtocol = object["min_client_protocol"]?.intValue ?? 0
    }

    init(version: String?, build: String?, protocolVersion: Int, minClientProtocol: Int) {
        self.version = version
        self.build = build
        self.protocolVersion = protocolVersion
        self.minClientProtocol = minClientProtocol
    }
}

/// 握手后对上了没有（§6.2）。界面（横幅 / 卡片放哪还要主人定）只读这个；现在只记日志。
enum ProtocolCompatibility: Equatable, Sendable {
    /// 版本对得上，其余看 capabilities。
    case compatible
    /// 网关没报版本（这个改动之前的网关）：当作兼容，照旧只看 capabilities。
    case legacyServer
    /// Mac 比手机新：不挡，提示「更新 iPhone 上的 Ahoy」。
    case serverNewer(server: Int)
    /// Mac 太老：挡住，提示「更新 Mac 上的 Ahoy」。
    case serverTooOld(server: Int)
    /// 网关说这个 App 太老（网关随后会以 4005 关连接）：挡住，提示更新这一端。
    case clientTooOld(minimum: Int)

    /// 要不要挡住（卡片而不是横幅）。
    var isBlocking: Bool {
        switch self {
        case .compatible, .legacyServer, .serverNewer: return false
        case .serverTooOld, .clientTooOld: return true
        }
    }

    /// 给日志看的一句。
    var logText: String {
        switch self {
        case .compatible: return "协议版本对得上"
        case .legacyServer: return "网关没报协议版本（老网关），按能力清单走"
        case .serverNewer(let server): return "网关协议 \(server) 比本机 \(ProtocolVersion.current) 新：该更新这一端"
        case .serverTooOld(let server): return "网关协议 \(server) 低于本机要求的 \(ProtocolVersion.minimumServer)：该更新 Mac"
        case .clientTooOld(let minimum): return "网关要求客户端协议至少 \(minimum)，本机是 \(ProtocolVersion.current)"
        }
    }

    static func evaluate(server: ServerVersionInfo?,
                         client: Int = ProtocolVersion.current,
                         minimumServer: Int = ProtocolVersion.minimumServer) -> ProtocolCompatibility {
        guard let server else { return .legacyServer }
        if server.protocolVersion < minimumServer { return .serverTooOld(server: server.protocolVersion) }
        if client < server.minClientProtocol { return .clientTooOld(minimum: server.minClientProtocol) }
        if server.protocolVersion > client { return .serverNewer(server: server.protocolVersion) }
        return .compatible
    }
}
