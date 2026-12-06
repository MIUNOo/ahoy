// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// App 包放得对不对（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §2.5）。纯判断，WP7 / 首启引导用。
///
/// - 被系统「随机化路径」（App Translocation）的：路径里有 `/AppTranslocation/`
///   （`SecTranslocateIsTranslocatedURL` 不在公开 SDK 里，只能看路径）。
/// - 已经有一份在别处登记过、那份还在：这是**第二份**，只读提示「去开那一份」，不注册服务。
/// - 登记过的那份不在了：App 被挪过，要在这里重新注册（`.moved`）。
/// - 只允许从 `/Applications` 或 `~/Applications` 注册服务。
enum BundleLocation: Equatable, Sendable {
    case ok
    case translocated
    case notInApplications
    case otherCopy(String)
    /// 能用，但服务登记在旧路径上：先注销再从这里注册。
    case moved(from: String)

    /// 能不能从这里注册后台服务。
    var mayRegister: Bool {
        switch self {
        case .ok, .moved: return true
        case .translocated, .notInApplications, .otherCopy: return false
        }
    }

    /// - `bundlePath`：这一份的路径。
    /// - `home`：家目录（`~/Applications` 用）。
    /// - `registeredPath`：`service-state.json` 里记的上次注册服务的那一份（没有 = nil）。
    /// - `registeredStillExists`：那条路径上还有没有同一个 bundle id 的 App。
    static func evaluate(bundlePath: String, home: String, registeredPath: String?,
                         registeredStillExists: Bool) -> BundleLocation {
        let here = normalize(bundlePath)
        if here.contains("/AppTranslocation/") { return .translocated }
        let inApplications = isUnder(here, "/Applications") || isUnder(here, normalize(home) + "/Applications")
        if let registeredPath, !registeredPath.isEmpty {
            let registered = normalize(registeredPath)
            if registered != here {
                if registeredStillExists { return .otherCopy(registered) }
                return inApplications ? .moved(from: registered) : .notInApplications
            }
        }
        return inApplications ? .ok : .notInApplications
    }

    private static func normalize(_ path: String) -> String {
        var p = (path as NSString).standardizingPath
        while p.count > 1, p.hasSuffix("/") { p.removeLast() }
        return p
    }

    /// `path` 是 `dir` 里（任意深度）的东西。`/ApplicationsX/...` 不算。
    private static func isUnder(_ path: String, _ dir: String) -> Bool {
        path.hasPrefix(dir + "/")
    }
}
