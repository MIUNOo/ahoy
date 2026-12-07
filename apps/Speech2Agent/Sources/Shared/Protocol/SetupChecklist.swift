// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 首启清单（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §3.2，WP9）────────────────────
//
// 控制台首页最上面那张「开始使用」卡片（主人定的位置：网关那一节上面，只在打包模式出现）。
// **一步走到哪全从事实算**（`SetupProgress.evaluate`），不存「做到第几步」：关掉 App 再打开，
// 卡片照样停在该停的地方。唯一存下来的是「全做完后点了 ×」（`dismissedKey`）。
//
// 纯逻辑，编进单测（`SetupChecklistTests`）。界面在 `Views/Console/SetupChecklistCard.swift`。

/// 首启清单要的、`BundledSetupReport` 里没有的几样（问 task-server 得来；问不到 = nil）。
struct SetupLiveFacts: Equatable, Sendable {
    /// 已登录的本机 AI（Claude / Codex）的名字。没有 = nil。
    var localAgentName: String?
    /// 另外配好了别的 AI 接口（填了 Key 的兼容接口）。
    var otherProviderConfigured = false
    /// 允许的文件夹有几个（问不到 = nil）。
    var allowedFolderCount: Int?

    /// 从「AI 接口」那份列表里看：本机那两家有没有已登录的；别家有没有填好的。
    static func ai(from board: ProviderBoard) -> (localName: String?, otherConfigured: Bool) {
        let local = board.rows.first { $0.local?.state == .connected }?.name
        let other = board.rows.contains { $0.local == nil && $0.configured }
        return (local, other)
    }
}

enum SetupChecklist {
    /// 「全做完了」那一行被收起来了（`UserDefaults`，只存这一个）。
    static let dismissedKey = "setupChecklistDismissed"

    enum RowID: String, CaseIterable, Sendable {
        case location, services, ai, folders, phone
    }

    /// 一行没做完时那个按钮干什么（都打开现成的那一页 / 那一步）。
    enum Action: Equatable, Sendable {
        /// 在访达里指出这一份 App（自己拖进「应用程序」）。
        case revealApp
        /// 把没在跑的后台服务再启动一次。
        case retryStart
        /// 打开「AI 接口」那一页。
        case openAIProviders
        /// 打开「允许的文件夹」那一页。
        case openAllowedFolders
        /// 控制台上的「显示配对码」。
        case showPairing
    }

    struct Row: Equatable, Identifiable, Sendable {
        var id: RowID
        var title: String
        var done: Bool
        /// 做完了的行没有按钮。
        var action: Action?
        var actionTitle: String?
        /// 这一行是 `SetupProgress` 说的「现在该做的这一步」（按钮用醒目样式）。
        var current: Bool
        /// 第二行小字（服务哪个没在跑）。
        var detail: String?
    }

    /// 不是清单、而是要先解决的那件事：占掉整张卡片。
    enum Special: Equatable, Sendable {
        /// App 放的位置不对（被随机化路径 / 不在「应用程序」/ 另有一份在管服务）。
        case location(BundleLocation)
        /// 用户在「登录项」里把 Ahoy 关了。
        case needsApproval
        /// 发现了以前从源代码装的那一套。`repoRoot` = nil：端口被它占着，却找不到它的文件夹（只能「全新开始」）。
        case existingInstall(repoRoot: String?)
        /// 候选端口全被占了。
        case portsExhausted
        /// 拿不到随机数生成连接口令。
        case noRandomness
        /// App 包里没有后台服务的文件（包坏了）。
        case brokenInstall
    }

    enum Card: Equatable, Sendable {
        /// 不显示（仓库模式、还没查完、全做完后被收起）。
        case hidden
        case special(Special)
        case list(rows: [Row], done: Int)
        /// 全做完了：收成一行，能点 × 收起。
        case allDone
    }

    struct Input: Equatable, Sendable {
        /// `BundledSetupReport.facts`（位置、老安装、配置、注册）。
        var base: SetupFacts
        var blocker: FirstRunPlan.Blocker?
        var gatewayRunning = false
        var taskReachable = false
        var remoteOnline = false
        var live: SetupLiveFacts?
        var phoneEverSeen = false
        var dismissed = false
    }

    /// 把现场的状态补进 `SetupFacts`（服务健康、AI、文件夹、手机）。
    static func facts(_ input: Input) -> SetupFacts {
        var facts = input.base
        facts.healthy = [.gateway: input.gatewayRunning, .taskServer: input.taskReachable, .remote: input.remoteOnline]
        facts.localAgentReady = input.live?.localAgentName != nil
        facts.otherProviderConfigured = input.live?.otherProviderConfigured ?? false
        // 清单里「另外配好了别的接口」就算这一步做完（`SetupProgress` 里那是「可以跳过」）。
        facts.aiSkipped = facts.otherProviderConfigured
        facts.allowedFolderCount = input.live?.allowedFolderCount ?? 0
        facts.phoneEverSeen = input.phoneEverSeen
        return facts
    }

    static func card(_ input: Input) -> Card {
        let facts = facts(input)
        let progress = SetupProgress.evaluate(facts)
        if progress.repositoryMode { return .hidden }
        switch input.blocker {
        case .portsExhausted?: return .special(.portsExhausted)
        case .noRandomness?: return .special(.noRandomness)
        default: break
        }
        switch progress.step {
        case .location:
            return .special(.location(facts.location))
        case .existingInstall:
            if case .existingInstall(let plan)? = input.blocker { return .special(.existingInstall(repoRoot: plan?.repoRoot)) }
            return .special(.existingInstall(repoRoot: nil))
        case .createServices where progress.needsApproval:
            return .special(.needsApproval)
        default:
            break
        }
        // `.notFound` = plist 文件真的不在包里（`BundledControl.resolveRegistration`），不是 SMAppService 的 `.notFound`。
        if facts.registration == .notFound { return .special(.brokenInstall) }

        let rows = rows(facts: facts, progress: progress, localName: input.live?.localAgentName)
        let done = rows.filter(\.done).count
        if done == rows.count { return input.dismissed ? .hidden : .allDone }
        // 收起之后不再拿清单打扰人（上面那些要先解决的事照样出现）。
        if input.dismissed { return .hidden }
        return .list(rows: rows, done: done)
    }

    /// `SetupProgress` 的这一步落在清单的哪一行。
    static func row(for step: SetupStep) -> RowID? {
        switch step {
        case .location: return .location
        case .existingInstall, .networkChoice, .createServices, .servicesHealthy: return .services
        case .aiProvider: return .ai
        case .allowedFolders: return .folders
        case .pairPhone: return .phone
        case .done: return nil
        }
    }

    static func rows(facts: SetupFacts, progress: SetupProgress, localName: String?) -> [Row] {
        let current = row(for: progress.step)
        let unhealthy = ServiceID.allCases.filter { facts.healthy[$0] != true }
        let servicesDone = facts.configExists && facts.registration == .enabled && unhealthy.isEmpty
        let aiDone = facts.localAgentReady || facts.otherProviderConfigured
        let foldersDone = facts.allowedFolderCount > 0

        func make(_ id: RowID, done: Bool, title: String, todo: String, action: Action, actionTitle: String,
                  detail: String? = nil) -> Row {
            Row(id: id, title: done ? title : todo, done: done, action: done ? nil : action,
                actionTitle: done ? nil : actionTitle, current: !done && current == id, detail: done ? nil : detail)
        }

        return [
            make(.location, done: facts.location.mayRegister,
                 title: String(localized: "已放进「应用程序」"), todo: String(localized: "放进「应用程序」"),
                 action: .revealApp, actionTitle: String(localized: "在访达中显示")),
            make(.services, done: servicesDone,
                 title: String(localized: "后台服务已允许并启动"), todo: String(localized: "允许并启动后台服务"),
                 action: .retryStart, actionTitle: String(localized: "重试"),
                 detail: servicesDetail(facts: facts, unhealthy: unhealthy)),
            make(.ai, done: aiDone,
                 title: localName.map { String(localized: "已连接 \($0)") } ?? String(localized: "已配好 AI 接口"),
                 todo: String(localized: "连接 Claude 或 Codex"),
                 action: .openAIProviders, actionTitle: String(localized: "连接…")),
            make(.folders, done: foldersDone,
                 title: String(localized: "已加允许的文件夹"), todo: String(localized: "加一个允许的文件夹"),
                 action: .openAllowedFolders, actionTitle: String(localized: "添加…")),
            make(.phone, done: facts.phoneEverSeen,
                 title: String(localized: "已配对 iPhone"), todo: String(localized: "配对 iPhone"),
                 action: .showPairing, actionTitle: String(localized: "显示配对码")),
        ]
    }

    /// 「允许并启动后台服务」下面那句：还在设置 / 哪几个没在跑。
    static func servicesDetail(facts: SetupFacts, unhealthy: [ServiceID]) -> String? {
        if !facts.configExists || facts.registration == .notRegistered {
            return String(localized: "正在设置后台服务…")
        }
        guard !unhealthy.isEmpty else { return nil }
        let names = unhealthy.map(serviceName).joined(separator: String(localized: "、"))
        return String(localized: "没在运行：\(names)")
    }

    static func serviceName(_ service: ServiceID) -> String {
        switch service {
        case .gateway: return String(localized: "网关")
        case .taskServer: return String(localized: "任务服务")
        case .remote: return String(localized: "远程服务")
        }
    }

    // ── 卡片上的字 ─────────────────────────────────────

    static var title: String { String(localized: "开始使用") }

    static func countText(done: Int, total: Int) -> String {
        String(localized: "\(done) / \(total) 完成")
    }

    static var allDoneText: String { String(localized: "都设置好了。") }

    static func specialTitle(_ special: Special) -> String {
        switch special {
        case .location(.otherCopy): return String(localized: "另一份 Ahoy 在管后台服务")
        case .location: return String(localized: "先把 Ahoy 放进「应用程序」")
        case .needsApproval: return String(localized: "允许 Ahoy 的后台服务")
        case .existingInstall: return String(localized: "发现了之前装的 Ahoy")
        case .portsExhausted: return String(localized: "需要的端口都被占用了")
        case .noRandomness: return String(localized: "没法生成连接口令")
        case .brokenInstall: return String(localized: "Ahoy 的安装不完整")
        }
    }

    static func specialBody(_ special: Special) -> String {
        switch special {
        case .location(.translocated):
            return String(localized: "Ahoy 现在是从下载的位置直接打开的，后台服务不能从这里启动。把 Ahoy 拖进「应用程序」文件夹，再从那里打开。")
        case .location(.otherCopy(let path)):
            return String(localized: "这台 Mac 上已经有一份 Ahoy 在管后台服务（\(path)）。请打开那一份，这一份可以删掉。")
        case .location:
            return String(localized: "Ahoy 不在「应用程序」文件夹里，后台服务不能从这里启动。把 Ahoy 拖进「应用程序」文件夹，再从那里打开。")
        case .needsApproval:
            return String(localized: "Ahoy 的后台服务在「系统设置 › 通用 › 登录项与扩展」里被关掉了。在那里打开 Ahoy，回到这里就会接着设置。")
        case .existingInstall(let root?):
            return String(localized: "这台 Mac 上已经有一套从源代码装的 Ahoy 服务（\(root)）。两套不能同时运行，选一个：")
        case .existingInstall(nil):
            return String(localized: "这台 Mac 上已经有一套之前装的 Ahoy 服务在运行，但找不到它的文件夹，没法导入。选一个：")
        case .portsExhausted:
            return String(localized: "Ahoy 要用的几个端口（8091、8092 附近）都被别的程序占着。关掉占用它们的程序，再退出 Ahoy 重新打开。")
        case .noRandomness:
            return String(localized: "这台 Mac 这会儿给不出随机数。退出 Ahoy 再打开试试。")
        case .brokenInstall:
            return String(localized: "App 里找不到后台服务的文件。重新下载并安装 Ahoy。")
        }
    }

    /// 「发现了之前装的」那三个选择：按钮字和下面那句解释。
    static func choiceTitle(_ choice: ExistingInstallChoice) -> String {
        switch choice {
        case .importIt: return String(localized: "导入（保留配对和会话）")
        case .startFresh: return String(localized: "全新开始")
        case .useRepositoryMode: return String(localized: "继续用仓库模式（开发者）")
        }
    }

    static func choiceDetail(_ choice: ExistingInstallChoice) -> String {
        switch choice {
        case .importIt:
            return String(localized: "把设置、会话记录和远程连接的身份搬过来，iPhone 不用重新配对。旧的那套会停下，但先留着，随时能切回去。")
        case .startFresh:
            return String(localized: "旧的那套停下（先留着），Ahoy 从头设置。iPhone 要重新配对，以前的会话在这里看不到。")
        case .useRepositoryMode:
            return String(localized: "Ahoy 不管后台服务，照旧用仓库里的脚本启停。")
        }
    }
}
