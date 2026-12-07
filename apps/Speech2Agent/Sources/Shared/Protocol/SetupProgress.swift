// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 首启引导走到哪一步（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §3.2）。纯状态机：输入是
/// 一组事实，输出是「现在该做哪一步」，像 `GatewayConsole` 一样编进单测。界面放哪还要主人定（WP9）。
enum SetupStep: Int, CaseIterable, Comparable, Sendable {
    /// 0：App 放的位置不对（被随机化路径 / 不在「应用程序」/ 另有一份）→「移到应用程序」。
    case location
    /// 1：发现仓库模式的老安装 → 导入 / 重新开始 / 用仓库模式（开发者）。
    case existingInstall
    /// 2：网络怎么开放（只在全新安装时问）。
    case networkChoice
    /// 3：生成配置 + 注册三个服务（静默；要用户在「登录项」里允许时才露面）。
    case createServices
    /// 4：服务都健康：task `/health`、网关在听、远程服务上线。
    case servicesHealthy
    /// 5：AI：找到 Claude 或 Codex 且已登录（另外配了别的接口时可以跳过）。
    case aiProvider
    /// 6：至少一个允许的文件夹（列表空着时 task-server 是锁着的）。
    case allowedFolders
    /// 7：配对 iPhone（见过手机连上来就算完成）。
    case pairPhone
    /// 都好了。（第 8 步「云端语音」是可选的，不挡这里。）
    case done

    static func < (lhs: SetupStep, rhs: SetupStep) -> Bool { lhs.rawValue < rhs.rawValue }
}

/// 第 1 步的三个选择。
enum ExistingInstallChoice: String, Sendable {
    case importIt
    case startFresh
    case useRepositoryMode
}

/// 后台服务在系统里的登记状态（`SMAppService.status` 的简化）。
enum ServiceRegistration: Equatable, Sendable {
    case notRegistered
    /// 用户在「系统设置 › 登录项」里把 Ahoy 关了。
    case requiresApproval
    case enabled
    /// App 包里没有这个 plist（包坏了 / 不是带运行时的包）。**按文件在不在定**，不是 `SMAppService.Status.notFound`
    /// ——那个状态从没注册过的服务也会报（`BundledControl.resolveRegistration`）。
    case notFound
}

struct SetupFacts: Equatable, Sendable {
    var location: BundleLocation = .ok
    /// 发现了仓库模式的老安装（`MigrationPlan` 说有东西可导）。
    var existingInstallFound = false
    var existingInstallChoice: ExistingInstallChoice?
    /// 配置文件已经在了。
    var configExists = false
    /// 第 2 步答过了。
    var exposureChosen = false
    var registration: ServiceRegistration = .notRegistered
    /// 每个服务健康没有（没列出来的当不健康）。
    var healthy: [ServiceID: Bool] = [:]
    /// Claude 或 Codex 找到并已登录。
    var localAgentReady = false
    /// 另外配好了别的 AI 接口（这时 AI 这一步可以跳过）。
    var otherProviderConfigured = false
    /// 用户按了「跳过」（只在 `otherProviderConfigured` 时算数）。
    var aiSkipped = false
    var allowedFolderCount = 0
    /// 见过手机连上来（`AppModel.phoneEverSeen`）。
    var phoneEverSeen = false
}

struct SetupProgress: Equatable, Sendable {
    var step: SetupStep
    /// 第 3 步卡在「去登录项里允许」。
    var needsApproval = false
    /// 第 4 步里还没好的服务（按 `ServiceID.allCases` 顺序）。
    var unhealthy: [ServiceID] = []
    /// 用户选了仓库模式：引导不适用（走开发者那一套）。
    var repositoryMode = false

    static func evaluate(_ facts: SetupFacts) -> SetupProgress {
        if facts.location != .ok, !isMoved(facts.location) { return SetupProgress(step: .location) }
        if facts.existingInstallFound {
            switch facts.existingInstallChoice {
            case nil: return SetupProgress(step: .existingInstall)
            case .useRepositoryMode: return SetupProgress(step: .done, repositoryMode: true)
            case .importIt, .startFresh: break
            }
        }
        // 网络选择只在全新安装时问：导入的配置里本来就有 WS_HOST。
        let fresh = !(facts.existingInstallFound && facts.existingInstallChoice == .importIt)
        if !facts.configExists, fresh, !facts.exposureChosen { return SetupProgress(step: .networkChoice) }
        if !facts.configExists || facts.registration != .enabled {
            return SetupProgress(step: .createServices, needsApproval: facts.registration == .requiresApproval)
        }
        let unhealthy = ServiceID.allCases.filter { facts.healthy[$0] != true }
        if !unhealthy.isEmpty { return SetupProgress(step: .servicesHealthy, unhealthy: unhealthy) }
        let aiDone = facts.localAgentReady || (facts.otherProviderConfigured && facts.aiSkipped)
        if !aiDone { return SetupProgress(step: .aiProvider) }
        if facts.allowedFolderCount < 1 { return SetupProgress(step: .allowedFolders) }
        if !facts.phoneEverSeen { return SetupProgress(step: .pairPhone) }
        return SetupProgress(step: .done)
    }

    /// AI 这一步能不能跳过。
    static func canSkipAI(_ facts: SetupFacts) -> Bool {
        facts.otherProviderConfigured
    }

    private static func isMoved(_ location: BundleLocation) -> Bool {
        if case .moved = location { return true }
        return false
    }
}
