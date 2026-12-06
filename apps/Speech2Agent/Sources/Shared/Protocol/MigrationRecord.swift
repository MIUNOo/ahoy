// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 从仓库模式搬过来：记录、步骤、导入时的配置（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §5，WP9/WP11）──
//
// 纯逻辑，编进单测。真正动手的是 `Support/MigrationExecutor.swift`（所有系统动作都经注入的接口）。

/// `<根>/migration.json`：搬过一次之后留下的记录（0600）。只有路径、时间、键名，**没有任何值**。
struct MigrationRecord: Codable, Equatable, Sendable {
    static let fileName = "migration.json"

    enum Kind: String, Codable, Sendable {
        /// 导入（保留配对和会话）。
        case importIt = "import"
        /// 全新开始（旧的停下，不搬东西）。
        case startFresh = "fresh"
    }

    var kind: Kind
    /// 从哪个仓库搬的（全新开始且找不到仓库 = nil）。
    var sourceRepo: String?
    /// ISO 8601。
    var at: String
    /// 做了哪几步（`MigrationPlan.Item.rawValue`）。
    var items: [String]
    /// 停掉的旧服务（切回去时按这个重新装上）。
    var stoppedAgents: [String]
    /// `ALLOWED_DIRS` 里被任务服务拒绝、没带过来的文件夹（只有路径）。
    var rejectedDirs: [String]
    /// 改写了哪些键（值不记）。
    var changedKeys: [String]
    /// 任务服务原来不是只听本机，被改成了只听本机。
    var forcedLoopback: Bool
    /// 用户点了「一切正常」：旧服务的 plist 已经挪进备份。
    var confirmed: Bool
    /// 用户切回了仓库模式。
    var rolledBack: Bool

    init(kind: Kind, sourceRepo: String?, at: String, items: [String] = [], stoppedAgents: [String] = [],
         rejectedDirs: [String] = [], changedKeys: [String] = [], forcedLoopback: Bool = false,
         confirmed: Bool = false, rolledBack: Bool = false) {
        self.kind = kind
        self.sourceRepo = sourceRepo
        self.at = at
        self.items = items
        self.stoppedAgents = stoppedAgents
        self.rejectedDirs = rejectedDirs
        self.changedKeys = changedKeys
        self.forcedLoopback = forcedLoopback
        self.confirmed = confirmed
        self.rolledBack = rolledBack
    }

    /// 还在等用户说「一切正常」（旧服务停着、plist 还留在原处，随时能切回去）。
    var awaitingConfirmation: Bool { !confirmed && !rolledBack }

    static func parse(_ data: Data) -> MigrationRecord? {
        try? JSONDecoder().decode(MigrationRecord.self, from: data)
    }

    func encoded() -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        return (try? encoder.encode(self)) ?? Data("{}".utf8)
    }

    static func timestamp(_ date: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.string(from: date)
    }

    /// 清单卡片底下那段（等确认时）。
    var confirmText: String {
        switch kind {
        case .importIt:
            return String(localized: "已经从之前的安装导入。用一阵子，一切正常的话点「一切正常」，清掉旧的那套；有问题可以切回去。")
        case .startFresh:
            return String(localized: "之前那套已经停下（还留着）。一切正常的话点「一切正常」，清掉旧的那套；想回去也可以切回去。")
        }
    }

    /// 导入时没带过来的文件夹（任务服务说不能允许的）。
    var rejectedText: String? {
        guard !rejectedDirs.isEmpty else { return nil }
        return String(localized: "这几个文件夹不能再允许，没有带过来：\(rejectedDirs.joined(separator: "、"))")
    }
}

/// 搬的过程走到哪了（界面上那一行）。
enum MigrationStep: String, CaseIterable, Sendable {
    case stoppingOld
    case copyingConfig
    case copyingData
    case copyingIrohKey
    case startingServices
    case checkingFolders
    case writingRecord
    case rollingBack

    var text: String {
        switch self {
        case .stoppingOld: return String(localized: "正在停下之前那套服务…")
        case .copyingConfig: return String(localized: "正在搬设置…")
        case .copyingData: return String(localized: "正在搬会话记录…")
        case .copyingIrohKey: return String(localized: "正在搬远程连接的身份…")
        case .startingServices: return String(localized: "正在启动 Ahoy 的后台服务…")
        case .checkingFolders: return String(localized: "正在检查允许的文件夹…")
        case .writingRecord: return String(localized: "快好了…")
        case .rollingBack: return String(localized: "没成功，正在恢复原样…")
        }
    }
}

/// 界面上「搬」这件事的状态（`AppModel.migrationRun`）。
enum MigrationRunState: Equatable, Sendable {
    case running(MigrationStep)
    /// 没成功。`rolledBack`：已经恢复原样（旧的那套重新跑起来了）。
    case failed(reason: String, rolledBack: Bool)
    /// 刚切回仓库模式。
    case switchedBack
}

extension MigrationPlan {
    /// 导入时拷过去的配置：`rewriteEnv` 的规则（§5 第 2 步），再加一条——`TASK_SERVER_HOST` 没写的补成 127.0.0.1
    /// （代码默认是 0.0.0.0，`task_server/config.py`；打包模式的任务服务绝不能对局域网开放，§3.1）。
    static func importedConfig(_ text: String, repoRoot: String) -> EnvRewrite {
        var rewrite = rewriteEnv(text, repoRoot: repoRoot)
        let host = DotEnv.values(in: rewrite.text, keys: ["TASK_SERVER_HOST"])["TASK_SERVER_HOST"] ?? ""
        if host.trimmingCharacters(in: .whitespaces).isEmpty {
            rewrite.text = DotEnvEdit.setting(["TASK_SERVER_HOST": "127.0.0.1"], in: rewrite.text)
            rewrite.changedKeys = Array(Set(rewrite.changedKeys + ["TASK_SERVER_HOST"])).sorted()
        }
        return rewrite
    }

    /// 去掉被拒绝的那几个之后的 `ALLOWED_DIRS`（分号分隔，和 `task_server/config.py` 一样）。
    static func allowedDirs(_ dirs: [String], without rejected: [String]) -> String {
        let drop = Set(rejected)
        return dirs.filter { !drop.contains($0) }.joined(separator: ";")
    }

    /// 手工起的旧实例（`python -m …` / `speech2agent-iroh serve`）：和 `install-launchagents.sh` 的 `kill_manual`
    /// 一字不差（ERE，给 `pkill -f`）。打包模式的进程跑的是 `-m ahoy_entry`，不会被它们误伤。
    static let manualProcessPatterns = [
        "[[:space:]]-m[[:space:]]+voice_gateway([[:space:]]|$)",
        "[[:space:]]-m[[:space:]]+voice_gateway\\.ws_server([[:space:]]|$)",
        "[[:space:]]-m[[:space:]]+task_server([[:space:]]|$)",
        "speech2agent-iroh[[:space:]]+serve",
    ]

    /// 确认之后旧 plist 挪去的地方（§5 第 6 步）。
    static func backupDirectory(root: URL) -> URL {
        root.appendingPathComponent("migration/LaunchAgents-backup", isDirectory: true)
    }
}

extension LaunchctlCommand {
    /// `gatewayctl stop` 的第一步：记进 launchd 的数据库，重新登录也不自启。
    static func disable(_ label: String, uid: UInt32) -> [String] { ["disable", target(label, uid: uid)] }

    /// 切回去时（`install-launchagents.sh` 的 `install_one`）：先 enable 再 bootstrap。
    static func enable(_ label: String, uid: UInt32) -> [String] { ["enable", target(label, uid: uid)] }

    static func bootstrap(plist: String, uid: UInt32) -> [String] { ["bootstrap", domain(uid: uid), plist] }
}
