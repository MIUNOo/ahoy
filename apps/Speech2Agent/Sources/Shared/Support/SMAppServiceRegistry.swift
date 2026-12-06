// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation
import ServiceManagement

/// 真的 `SMAppService.agent(plistName:)`（2026-12-06，WP7）。**只进 App，不进单测**：单测用假的 `AgentRegistry`，
/// 任何测试都不会在这台 Mac 上注册 / 注销任何东西。
///
/// - 归类以「调用之后再读一次 `status`」为准，错误码只作提示（`BundledControl.classifyRegister`）。
/// - 需要 App 有签名（ad-hoc 能不能注册要真机验证，见 WP7 报告）；不需要任何 entitlement。
struct SMAppServiceRegistry: AgentRegistry {
    func status(_ plistName: String) -> ServiceRegistration {
        Self.map(SMAppService.agent(plistName: plistName).status)
    }

    func register(_ plistName: String) -> RegisterResult {
        let service = SMAppService.agent(plistName: plistName)
        do {
            try service.register()
            return BundledControl.classifyRegister(errorCode: nil, errorText: nil, statusAfter: Self.map(service.status))
        } catch {
            let ns = error as NSError
            return BundledControl.classifyRegister(errorCode: ns.code, errorText: "\(ns.domain) \(ns.code): \(ns.localizedDescription)",
                                                   statusAfter: Self.map(service.status))
        }
    }

    func unregister(_ plistName: String) async -> UnregisterResult {
        let service = SMAppService.agent(plistName: plistName)
        do {
            try await service.unregister()
            return .unregistered
        } catch {
            let ns = error as NSError
            return BundledControl.classifyUnregister(errorCode: ns.code, errorText: "\(ns.domain) \(ns.code): \(ns.localizedDescription)",
                                                     statusAfter: Self.map(service.status))
        }
    }

    static func map(_ status: SMAppService.Status) -> ServiceRegistration {
        switch status {
        case .enabled: return .enabled
        case .requiresApproval: return .requiresApproval
        case .notFound: return .notFound
        case .notRegistered: return .notRegistered
        @unknown default: return .notRegistered
        }
    }

    /// 「系统设置 › 通用 › 登录项」（以后的「要在登录项里允许」卡片用；界面放哪还没定）。
    static func openLoginItemsSettings() {
        SMAppService.openSystemSettingsLoginItems()
    }
}

extension BundledServiceEnvironment {
    /// App 里真用的那一套。
    static func live() -> BundledServiceEnvironment {
        BundledServiceEnvironment(
            registry: SMAppServiceRegistry(),
            launchctl: ProcessLaunchctlRunner(),
            uid: getuid(),
            sleep: { seconds in try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000)) },
            bundleIdentifier: { path in Bundle(path: path)?.bundleIdentifier },
            busyPorts: { PortProbe.busy($0) },
            randomToken: { ServiceConfigSchema.randomToken() }
        )
    }
}

extension BundledServiceHome {
    /// 这一份 App（`Bundle.main`）的打包模式的家。
    static func live(bundle: Bundle = .main,
                     home: URL = FileManager.default.homeDirectoryForCurrentUser) -> BundledServiceHome {
        let manifest = bundle.resourceURL
            .map { ServiceModeChoice.manifestURL(resources: $0) }
            .flatMap { try? Data(contentsOf: $0) }
            .flatMap(RuntimeManifest.parse)
        return BundledServiceHome(bundlePath: bundle.bundleURL.path, bundleIdentifier: bundle.bundleIdentifier,
                                  manifest: manifest, home: home, environment: .live())
    }
}
#endif
