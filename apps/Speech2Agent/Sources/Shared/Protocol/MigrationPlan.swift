// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 从仓库模式搬到打包模式（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §5）的纯逻辑：
/// 看到了什么 → 要不要搬、从哪搬、搬哪些；`.env` 拷过去时哪些路径要改写。
/// 收集事实（读 plist、`launchctl print`、看端口）和真正搬（WP11）都不在这里。
struct MigrationFacts: Equatable, Sendable {
    /// `~/Library/LaunchAgents/` 里找到的仓库模式 plist。
    struct Agent: Equatable, Sendable {
        var label: String
        /// plist 的 `WorkingDirectory`（`install-launchagents.sh` 写的是仓库根）。
        var workingDirectory: String?
        var loaded: Bool
        var disabled: Bool
    }

    var agents: [Agent] = []
    /// 设置里填的仓库路径（plist 里没有 WorkingDirectory 时用它）。
    var settingsRepoRoot: String?
    /// 这几样在候选仓库里在不在（由收集方按 `repoRoot` 去看）。
    var envExists = false
    var dataExists = false
    /// `~/Library/Application Support/speech2agent/iroh.key`。
    var irohKeyExists = false
    var busyPorts: Set<Int> = []
}

struct MigrationPlan: Equatable, Sendable {
    enum Item: String, CaseIterable, Sendable {
        case stopOldAgents
        case copyConfig
        case copyData
        case copyIrohKey
    }

    /// 仓库模式能认出来的 label（含老的 gateway / asterisk）。
    static let knownLabels = [
        "com.speech2agent.wsgateway", "com.speech2agent.taskserver", "com.speech2agent.irohbridge",
        "com.speech2agent.gateway", "com.speech2agent.asterisk",
    ]

    /// 从哪个仓库搬。
    var repoRoot: String
    var items: [Item]
    /// 在跑（loaded）的老服务的 label：搬之前要先停（`launchctl disable` + `bootout`，和 `gatewayctl stop` 一样）。
    var agentsToStop: [String]

    /// 没东西可搬就是 nil（全新安装）。
    static func make(_ facts: MigrationFacts) -> MigrationPlan? {
        let agents = facts.agents.filter { knownLabels.contains($0.label) }
        let fromPlist = agents.lazy.compactMap { $0.workingDirectory }.first { !$0.isEmpty }
        let fallback = facts.settingsRepoRoot.flatMap { $0.isEmpty ? nil : $0 }
        guard let root = fromPlist ?? fallback else { return nil }
        guard !agents.isEmpty || facts.envExists || facts.dataExists else { return nil }
        let toStop = agents.filter(\.loaded).map(\.label)
        var items: [Item] = []
        if !toStop.isEmpty { items.append(.stopOldAgents) }
        if facts.envExists { items.append(.copyConfig) }
        if facts.dataExists { items.append(.copyData) }
        if facts.irohKeyExists { items.append(.copyIrohKey) }
        guard !items.isEmpty else { return nil }
        return MigrationPlan(repoRoot: root, items: items, agentsToStop: toStop)
    }

    // ── `.env` 改写 ─────────────────────────────────────────

    /// 指向数据的路径键：仓库里的绝对路径要改写。
    static let pathKeys = ["TASK_DB_PATH", "USAGE_DIR", "TTS_CACHE_DIR", "PUSH_STORE_DIR", "RECORDINGS_DIR"]

    struct EnvRewrite: Equatable, Sendable {
        var text: String
        /// 改了哪些键（值不进来——里面可能有凭据）。
        var changedKeys: [String]
        /// 要告诉用户的：task-server 原来不是只听本机。
        var forcedLoopback: Bool
        /// 留给 task-server `check_addable` 去验的 `ALLOWED_DIRS`（§8 第 4 条：老 `.env` 里的这些没验过）。
        var allowedDirsToValidate: [String]
    }

    /// 改写拷过去的 `.env`。其余行一个字节不动（`DotEnvEdit`）：`WS_AUTH_TOKEN`、`WS_PORT`、`WS_HOST`、
    /// `IROH_RELAY_URL`、火山的键都原样留着——手机靠它们保持配对。
    static func rewriteEnv(_ text: String, repoRoot: String) -> EnvRewrite {
        let keys = Set(pathKeys + ["TASK_SERVER_HOST", "TASK_SERVER_URL", "TASK_SERVER_PORT", "ALLOWED_DIRS"])
        let values = DotEnv.values(in: text, keys: keys)
        var changes: [String: String] = [:]
        for key in pathKeys {
            guard let value = values[key], let rebased = rebase(value, repoRoot: repoRoot), rebased != value else { continue }
            changes[key] = rebased
        }
        var forced = false
        if let host = values["TASK_SERVER_HOST"], !host.isEmpty, host != "127.0.0.1" {
            changes["TASK_SERVER_HOST"] = "127.0.0.1"
            forced = true
        }
        if let raw = values["TASK_SERVER_URL"], !raw.isEmpty, let fixed = loopbackURL(raw), fixed != raw {
            changes["TASK_SERVER_URL"] = fixed
            forced = true
        }
        // 分号分隔，和 `task_server/config.py` 的 `allowed_dir_list` 一样。
        let dirs = (values["ALLOWED_DIRS"] ?? "")
            .split(separator: ";")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        return EnvRewrite(
            text: DotEnvEdit.setting(changes, in: text),
            changedKeys: changes.keys.sorted(),
            forcedLoopback: forced,
            allowedDirsToValidate: dirs
        )
    }

    /// 仓库里的绝对路径 → 新根目录下的相对路径；`<仓库>/data/...` 变成 `./data/...`，仓库里别处的清空（用代码默认值）。
    /// 相对路径、仓库外的绝对路径不动（返回原值）。
    static func rebase(_ value: String, repoRoot: String) -> String? {
        let trimmed = value.trimmingCharacters(in: .whitespaces)
        guard trimmed.hasPrefix("/") || trimmed.hasPrefix("~") else { return value }
        let path = ((trimmed as NSString).expandingTildeInPath as NSString).standardizingPath
        var root = (repoRoot as NSString).standardizingPath
        while root.count > 1, root.hasSuffix("/") { root.removeLast() }
        guard path.hasPrefix(root + "/") else { return value }
        let inside = String(path.dropFirst(root.count + 1))
        if inside == "data" || inside.hasPrefix("data/") { return "./" + inside }
        return ""
    }

    /// 把 `TASK_SERVER_URL` 的主机换成 127.0.0.1（端口、路径不动）。解析不了就 nil（不动它）。
    static func loopbackURL(_ raw: String) -> String? {
        guard var parts = URLComponents(string: raw), parts.host != nil else { return nil }
        if parts.host == "127.0.0.1" { return raw }
        parts.host = "127.0.0.1"
        return parts.string
    }
}
