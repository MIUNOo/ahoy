// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

/// 建 `ServiceHome`：按 `ServiceModeChoice` 定模式（§1.2）。`AppModel.serviceHome` 在「仓库路径」或
/// 模式覆盖变了时重建。
enum ServiceHomes {
    /// 开发者覆盖（只可能是 "repository"，见 `ServiceModeChoice`）。
    static func modeOverride(_ defaults: UserDefaults = .standard) -> String? {
        defaults.string(forKey: ServiceModeChoice.overrideKey)
    }

    /// 这个 App 包里有没有自带运行时的清单。
    static func hasRuntimeManifest(_ bundle: Bundle = .main) -> Bool {
        guard let resources = bundle.resourceURL else { return false }
        return FileManager.default.fileExists(atPath: ServiceModeChoice.manifestURL(resources: resources).path)
    }

    static func make(repoRoot: String, override: String?, bundle: Bundle = .main) -> any ServiceHome {
        let mode = ServiceModeChoice.resolve(override: override, hasRuntimeManifest: hasRuntimeManifest(bundle))
        switch mode {
        case .repository:
            return RepositoryServiceHome(repoRoot: repoRoot)
        case .bundled:
            // WP7 的接口：`BundledServiceHome(bundle:home:)`（SMAppService 注册、launchctl 查状态）放这里。
            // 这一版还没有它——包里出现了运行时清单也只能按仓库模式管，并且说出来，不假装能管自带的服务。
            AppLog.warn("App 包里有运行时清单，但这个版本还不会管自带的服务：按仓库模式处理")
            return RepositoryServiceHome(repoRoot: repoRoot)
        }
    }
}
#endif
