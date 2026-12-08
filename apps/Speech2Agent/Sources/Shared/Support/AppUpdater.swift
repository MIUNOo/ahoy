// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Combine
import Foundation
import Sparkle

/// Mac App 的自动更新（2026-12-07，Sparkle 2）。
///
/// - 开不开只看 `UpdaterGate`（打包模式 + 包里配了更新地址和公钥 + 不是 Debug）。不开时**不建更新器**：
///   不联网、不读 Sparkle 的任何设置，菜单里也没有「检查更新…」。
/// - 界面是 Sparkle 自带的那套窗口（`SPUStandardUpdaterController`），入口只有「Ahoy」菜单里的「检查更新…」。
/// - 每天自动查一次；**从不静默安装**：Info.plist 里 `SUAutomaticallyUpdate` = NO、`SUAllowsAutomaticUpdates` = NO
///   （后者把更新窗口里「以后自动下载并安装」那个勾也拿掉），所以每次安装都是用户在窗口里点了才装
///   ——正在通话时不会被悄悄重启。
///
/// **更新和后台服务**：三个 LaunchAgent 在包被换掉之后还跑着旧代码。这里**不**在安装前停它们：
/// 「停止」在打包模式里是注销（下次启动不会自己注册回来），而且会打断没做完的任务；万一安装中途失败，
/// 回拨就没人接了。换新交给重启后的版本检查（`AppModel.checkServiceVersions`，`ServiceVersionCheck`）：
/// 新 App 一启动，报的版本和包里不一样的服务挨个重启，正在通话 / 有任务没做完的等它完。
@MainActor
final class AppUpdater: NSObject, ObservableObject, SPUUpdaterDelegate {
    /// 这份 App 有没有更新功能（菜单项跟着它显示 / 隐藏）。启动时定，之后不变。
    let isAvailable: Bool
    /// 现在能不能点「检查更新…」（正在查 / 正在装时 Sparkle 会把它关掉）。
    @Published private(set) var canCheckForUpdates = false

    private var controller: SPUStandardUpdaterController?

    init(decision: UpdaterGate.Decision) {
        isAvailable = decision.source != nil
        super.init()
        AppLog.info(UpdaterGate.logLine(decision))
        guard isAvailable else { return }
        // 更新地址、公钥、查的间隔都从 Info.plist 读（SUFeedURL / SUPublicEDKey / SUScheduledCheckInterval…）。
        let controller = SPUStandardUpdaterController(startingUpdater: true, updaterDelegate: self, userDriverDelegate: nil)
        self.controller = controller
        controller.updater.publisher(for: \.canCheckForUpdates)
            .receive(on: DispatchQueue.main)
            .assign(to: &$canCheckForUpdates)
    }

    /// 这份 App 自己的判断：看 Info.plist、包里的运行时清单和开发者覆盖。
    static func live(bundle: Bundle = .main) -> AppUpdater {
        #if DEBUG
        let debug = true
        #else
        let debug = false
        #endif
        return AppUpdater(decision: UpdaterGate.decide(
            isMac: true,
            isDebugBuild: debug,
            modeOverride: ServiceHomes.modeOverride(),
            hasRuntimeManifest: ServiceHomes.hasRuntimeManifest(bundle),
            info: bundle.infoDictionary
        ))
    }

    /// 菜单里的「检查更新…」。
    func checkForUpdates() {
        AppLog.info("自动更新：用户点了检查更新")
        controller?.checkForUpdates(nil)
    }

    // ── SPUUpdaterDelegate：只记日志，不改 Sparkle 的任何默认行为 ──────────────

    nonisolated func updater(_ updater: SPUUpdater, didFindValidUpdate item: SUAppcastItem) {
        let (version, build) = (item.displayVersionString, item.versionString)
        Task { @MainActor in AppLog.info("自动更新：有新版本 \(version)（\(build)）") }
    }

    nonisolated func updater(_ updater: SPUUpdater, willInstallUpdate item: SUAppcastItem) {
        let (version, build) = (item.displayVersionString, item.versionString)
        Task { @MainActor in
            AppLog.info("自动更新：用户确认了，即将安装 \(version)（\(build)）并重启；后台服务不停，重启后按版本检查换新")
        }
    }

    nonisolated func updater(_ updater: SPUUpdater, didAbortWithError error: Error) {
        let ns = error as NSError
        // 1001 = 已经是最新（SUNoUpdateError）：不是故障。
        guard !(ns.domain == SUSparkleErrorDomain && ns.code == 1001) else { return }
        Task { @MainActor in AppLog.warn("自动更新：没成（\(ns.domain) \(ns.code)）\(ns.localizedDescription)") }
    }
}
#endif
