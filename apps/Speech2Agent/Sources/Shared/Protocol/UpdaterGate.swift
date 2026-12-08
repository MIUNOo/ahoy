// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── App 自动更新开不开（2026-12-07，Sparkle 2）──────────────────────────
//
// 纯规则，编进单测。真正的更新器（`import Sparkle`）在 `Support/AppUpdater.swift`，只进 Mac App。

/// 包里配的更新来源：Info.plist 的 `SUFeedURL`（appcast 地址）和 `SUPublicEDKey`（验更新包签名的 EdDSA 公钥）。
/// 两个键是 Sparkle 自己认的名字，值来自构建设置 `AHOY_UPDATE_FEED_URL` / `AHOY_UPDATE_PUBLIC_KEY`
/// （默认都是空，见 `Configs/Signing.xcconfig`；官方包由 `scripts/release-mac.sh` 出包时给）。
struct UpdateSource: Equatable, Sendable {
    static let feedKey = "SUFeedURL"
    static let publicKeyKey = "SUPublicEDKey"

    var feedURL: URL
    var publicKey: String

    /// 两样都在、都像样才有值：
    /// - 地址：https，有主机，没有没展开的 `$(…)`；
    /// - 公钥：base64，解出来正好 32 字节（Ed25519 公钥的长度）。
    /// 少一样就是 nil——只有地址没有公钥的包不能更新（没法验包），宁可不查。
    static func from(info: [String: Any]?) -> UpdateSource? {
        guard let feed = feedURL(from: info?[feedKey] as? String ?? ""),
              let key = publicKey(from: info?[publicKeyKey] as? String ?? "") else { return nil }
        return UpdateSource(feedURL: feed, publicKey: key)
    }

    static func feedURL(from raw: String) -> URL? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, !text.contains("$("),
              let comps = URLComponents(string: text),
              comps.scheme?.lowercased() == "https",
              let host = comps.host, !host.isEmpty,
              comps.user == nil, comps.password == nil,
              let url = comps.url else { return nil }
        return url
    }

    static func publicKey(from raw: String) -> String? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.contains("$("), let data = Data(base64Encoded: text), data.count == 32 else { return nil }
        return text
    }
}

/// 这份 App 查不查更新。**全部**成立才查：
///
/// ```
/// macOS
/// 不是 Debug 构建
/// 打包模式（包里有运行时清单，而且没被开发者指定成仓库模式）—— `ServiceModeChoice`
/// Info.plist 里更新地址和公钥都有（`UpdateSource`）
/// ```
///
/// 少一条：更新器不建、不联网，菜单里也没有「检查更新…」。
/// 为什么这么严：贡献者的 Debug 包、自己用 `release-mac.sh` 出的包和官方包是同一个 bundle id，
/// 让它们去查官方的 appcast，就会被「更新」成官方包（或者反过来验签失败、天天弹错）。
enum UpdaterGate {
    enum Off: Equatable, Sendable {
        case notMac
        case debugBuild
        /// 仓库模式：包里没有运行时，或者开发者指定了仓库模式。
        case repositoryMode
        /// Info.plist 里没有（像样的）更新地址和公钥：自己出的包。
        case notConfigured
    }

    enum Decision: Equatable, Sendable {
        case active(UpdateSource)
        case off(Off)

        var source: UpdateSource? {
            if case .active(let source) = self { return source }
            return nil
        }
    }

    static func decide(isMac: Bool, isDebugBuild: Bool, modeOverride: String?, hasRuntimeManifest: Bool,
                       info: [String: Any]?) -> Decision {
        guard isMac else { return .off(.notMac) }
        guard !isDebugBuild else { return .off(.debugBuild) }
        guard ServiceModeChoice.resolve(override: modeOverride, hasRuntimeManifest: hasRuntimeManifest) == .bundled else {
            return .off(.repositoryMode)
        }
        guard let source = UpdateSource.from(info: info) else { return .off(.notConfigured) }
        return .active(source)
    }

    /// 启动日志里的那一句（地址只记主机）。
    static func logLine(_ decision: Decision) -> String {
        switch decision {
        case .active(let source): return "自动更新：开（\(source.feedURL.host ?? "?")）"
        case .off(.notMac): return "自动更新：关（不是 Mac）"
        case .off(.debugBuild): return "自动更新：关（Debug 构建）"
        case .off(.repositoryMode): return "自动更新：关（仓库模式）"
        case .off(.notConfigured): return "自动更新：关（这个包没配更新地址和公钥）"
        }
    }
}
