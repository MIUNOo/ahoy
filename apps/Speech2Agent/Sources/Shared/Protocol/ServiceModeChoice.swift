// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 仓库模式还是打包模式（§1.2）。纯规则：
///
/// ```
/// mode = .repository   UserDefaults "serviceMode" == "repository"（开发者手动指定）
///      = .repository   App 包里没有运行时清单（Contents/Resources/ahoy-runtime/ahoy-runtime.json）
///      = .bundled      其余
/// ```
///
/// - 清单是「有没有自带运行时」的唯一判据。贡献者的 Debug 包、Xcode Archive 都没有它，于是永远是仓库模式。
/// - **只存「指定仓库模式」这一个值**，从不存「自动」或「打包」：Debug 和 Release 共用 bundle id、共用
///   UserDefaults，存下的「打包」会漏进一个没有运行时的 Debug 包。
///
/// 2026-12-06：还没有任何构建带运行时，所以实际上总是仓库模式（打包模式的实现在 WP7）。
enum ServiceModeChoice {
    /// UserDefaults 里开发者覆盖用的键。
    static let overrideKey = "serviceMode"
    /// 覆盖值里唯一认的一个。
    static let repositoryOverride = ServiceMode.repository.rawValue

    /// 运行时目录（在 `Contents/Resources` 下）和清单文件名。
    static let runtimeDirectory = "ahoy-runtime"
    static let manifestName = "ahoy-runtime.json"

    /// 清单应在的位置。`resources` = `Bundle.resourceURL`（`Contents/Resources`）。
    static func manifestURL(resources: URL) -> URL {
        resources.appendingPathComponent(runtimeDirectory, isDirectory: true).appendingPathComponent(manifestName)
    }

    static func resolve(override: String?, hasRuntimeManifest: Bool) -> ServiceMode {
        if override == repositoryOverride { return .repository }
        return hasRuntimeManifest ? .bundled : .repository
    }
}
