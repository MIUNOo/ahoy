// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 桥写给 Mac 控制台看的状态文件（2026-10-30）。
///
/// **为什么是一个文件、不是一个端口**：控制台只在要用的时候（打开「…」菜单、按「显示配对码」）
/// 看一眼，不轮询；桥也只在状态变的时候写（启动、上线、地址变化、退出）。为这点事开个
/// HTTP 口子，等于在这台 Mac 上多一个能被人敲的门。
///
/// 键名是和 App 的约定（`IrohServiceStatus.parse`，`apps/Speech2Agent/Sources/Shared/Protocol/IrohRemote.swift`），
/// 改一边要改另一边；两边的单测各钉一份同样的样例。
public struct BridgeStatus: Equatable {
    public static let formatVersion = 1

    /// 这台 Mac 的 iroh endpoint id（完整字符串）。私钥固定，所以它不变。没起来时为空。
    public var endpointID: String
    /// `.env` 里配的自建中继；空 = n0 公共中继。
    public var relayURL: String
    /// 此刻的 home relay（真正连着的那个中继）。还没上线时为空。
    public var homeRelay: String
    /// 拿到 home relay 了 = 手机从外面找得到它。
    public var online: Bool
    public var directAddrs: [String]
    public var updatedAt: Date
    public var pid: Int32
    /// 没开起来的原因（人话）。正常时为空。
    public var error: String
    /// 写这个文件的桥是哪一版、哪次构建（2026-12-06，`BridgeVersion`）。Mac App 拿 `service_build` 和自己
    /// 包里的比，不一样就重启桥。nil = 不写这个键（`version` 键是**文件格式**的版本，不是这个）。
    public var serviceVersion: String?
    public var serviceBuild: String?

    public init(endpointID: String = "", relayURL: String = "", homeRelay: String = "", online: Bool = false,
                directAddrs: [String] = [], updatedAt: Date = Date(), pid: Int32 = getpid(), error: String = "",
                serviceVersion: String? = nil, serviceBuild: String? = nil) {
        self.endpointID = endpointID
        self.relayURL = relayURL
        self.homeRelay = homeRelay
        self.online = online
        self.directAddrs = directAddrs
        self.updatedAt = updatedAt
        self.pid = pid
        self.error = error
        self.serviceVersion = serviceVersion
        self.serviceBuild = serviceBuild
    }

    public func jsonData() -> Data {
        var object: [String: Any] = [
            "version": Self.formatVersion,
            "endpoint_id": endpointID,
            "relay_url": relayURL,
            "home_relay": homeRelay,
            "online": online,
            "direct_addrs": directAddrs,
            "updated_at": Int(updatedAt.timeIntervalSince1970),
            "pid": Int(pid),
            "error": error,
        ]
        if let serviceVersion { object["service_version"] = serviceVersion }
        if let serviceBuild { object["service_build"] = serviceBuild }
        // sortedKeys：文件内容稳定，diff / 肉眼看都方便。
        return (try? JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])) ?? Data()
    }

    /// 原子写：控制台读到的要么是旧的、要么是新的，不会是写了一半的。
    public func write(to url: URL) throws {
        try BridgePaths.ensureDirectory(url.deletingLastPathComponent())
        try jsonData().write(to: url, options: .atomic)
    }
}

/// 桥用到的几个路径。都在 `~/Library/Application Support/speech2agent/` 下，App 和桥约定同一处。
/// 这是脚本装的那一份（不带 `--root` / `--bundled`）的位置；打包版的在 `<root>/iroh/` 下，见 `BridgeLaunch`。
public enum BridgePaths {
    public static var supportDirectory: URL { supportDirectory(home: FileManager.default.homeDirectoryForCurrentUser) }

    public static func supportDirectory(home: URL) -> URL {
        home.appendingPathComponent("Library/Application Support/speech2agent", isDirectory: true)
    }

    /// 32 字节私钥。endpoint id 由它派生——丢了就得重新扫码配对，所以不放 /tmp。
    public static var keyFile: URL { supportDirectory.appendingPathComponent("iroh.key") }
    public static var statusFile: URL { supportDirectory.appendingPathComponent("iroh-status.json") }
    public static func keyFile(home: URL) -> URL { supportDirectory(home: home).appendingPathComponent("iroh.key") }
    public static func statusFile(home: URL) -> URL { supportDirectory(home: home).appendingPathComponent("iroh-status.json") }

    /// 目录 0700：私钥在里面。
    public static func ensureDirectory(_ url: URL) throws {
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
    }
}
