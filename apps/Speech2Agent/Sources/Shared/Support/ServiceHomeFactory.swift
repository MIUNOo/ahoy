// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

/// 建 `ServiceHome`：按 `ServiceModeChoice` 定模式（§1.2）。`AppModel.serviceHome` 在「仓库路径」或
/// 模式覆盖变了时重建。
///
/// - App 包里有运行时清单（`Contents/Resources/ahoy-runtime/ahoy-runtime.json`，只有 `scripts/release-mac.sh`
///   拼出来的包才有）且没被开发者指定仓库模式 → 打包模式（`BundledServiceHome`，2026-12-06，WP7）。
/// - 其余（Xcode 编的 Debug / Release 包、CI）→ 仓库模式，和以前一模一样。
enum ServiceHomes {
    /// 开发者覆盖（只可能是 "repository"，见 `ServiceModeChoice`）。
    static func modeOverride(_ defaults: UserDefaults = .standard) -> String? {
        defaults.string(forKey: ServiceModeChoice.overrideKey)
    }

    /// 开发者覆盖：「这个带运行时的包也按仓库模式管」。只存不展示（界面放哪还没定）。关掉 = 删键，从不存「打包」。
    static func setRepositoryOverride(_ on: Bool, _ defaults: UserDefaults = .standard) {
        if let value = ServiceModeChoice.storedOverride(repositoryMode: on) {
            defaults.set(value, forKey: ServiceModeChoice.overrideKey)
        } else {
            defaults.removeObject(forKey: ServiceModeChoice.overrideKey)
        }
    }

    /// 这个 App 包里有没有自带运行时的清单。
    static func hasRuntimeManifest(_ bundle: Bundle = .main) -> Bool {
        guard let resources = bundle.resourceURL else { return false }
        return FileManager.default.fileExists(atPath: ServiceModeChoice.manifestURL(resources: resources).path)
    }

    static func mode(override: String?, bundle: Bundle = .main) -> ServiceMode {
        ServiceModeChoice.resolve(override: override, resources: bundle.resourceURL,
                                  fileExists: { FileManager.default.fileExists(atPath: $0) })
    }

    static func make(repoRoot: String, override: String?, bundle: Bundle = .main) -> any ServiceHome {
        switch mode(override: override, bundle: bundle) {
        case .repository:
            return RepositoryServiceHome(repoRoot: repoRoot)
        case .bundled:
            return BundledServiceHome.live(bundle: bundle)
        }
    }
}
#endif
