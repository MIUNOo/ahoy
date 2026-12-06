// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import Security

// ── 服务配置：首启生成、端口挑选、改了要重启谁（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §3.1 / §4.2）──
//
// 全是纯函数，编进单测。真正读写文件在 `Support/ServiceConfigFile.swift`。

/// 网关对谁开放（§3.1，首启时问）。
enum NetworkExposure: String, Sendable, CaseIterable {
    /// 「同一个 Wi-Fi 和任何地方」：网关绑 0.0.0.0（局域网直连）+ 远程服务。
    case lan
    /// 「只走 Ahoy 的加密远程连接」：网关只绑 127.0.0.1。（配对码还不支持「只有 iroh」，phase 1 先不提供，见 §3.1。）
    case loopbackOnly

    var wsHost: String {
        switch self {
        case .lan: return "0.0.0.0"
        case .loopbackOnly: return "127.0.0.1"
        }
    }
}

/// 网关和 task-server 用哪两个端口。
struct PortPlan: Equatable, Sendable {
    var ws: Int
    var task: Int

    static let wsCandidates = [8092, 18092, 28092]
    static let taskCandidates = [8091, 18091, 28091]
    static let standard = PortPlan(ws: 8092, task: 8091)

    var taskServerURL: String { "http://127.0.0.1:\(task)" }

    enum Choice: Equatable, Sendable {
        case ports(PortPlan)
        /// 默认端口被仓库模式的 LaunchAgent 占着：去走迁移（§5），**不**换别的端口。
        case migrate
        /// 候选端口全被占了。
        case exhausted
    }

    /// 各挑第一个没被占的候选。`heldByScriptAgents`：8091/8092 是被老的仓库模式服务占的。
    static func choose(busy: Set<Int>, heldByScriptAgents: Bool = false) -> Choice {
        if heldByScriptAgents, busy.contains(standard.ws) || busy.contains(standard.task) { return .migrate }
        guard let ws = wsCandidates.first(where: { !busy.contains($0) }),
              let task = taskCandidates.first(where: { !busy.contains($0) && $0 != ws }) else { return .exhausted }
        return .ports(PortPlan(ws: ws, task: task))
    }
}

/// 打包模式首启生成的 `.env`（§3.1 那张表）。**只写这些键**；火山、Bark、SIP/ARI 的键不写（代码默认 = 关），
/// `ALLOWED_DIRS` 不写（文件夹在控制台里管）。
enum ServiceConfigSchema {
    static let header = "# Managed by Ahoy; edits to other lines are kept."

    /// 生成时写的键，按文件里的顺序。
    static let firstRunKeys = [
        "WS_HOST", "WS_PORT", "WS_AUTH_TOKEN",
        "TASK_SERVER_HOST", "TASK_SERVER_PORT", "TASK_SERVER_URL", "TASK_DB_PATH",
        "IROH_RELAY_URL", "PUSH_ENABLED",
        "ASR_DAILY_SECONDS_CAP", "TTS_DAILY_CHARS_CAP", "TASK_MODEL",
        "LOG_LEVEL", "LOG_CONVERSATION", "AUDIOSOCKET_HOST",
    ]

    static func firstRunValues(token: String, ports: PortPlan, exposure: NetworkExposure) -> [String: String] {
        [
            "WS_HOST": exposure.wsHost,
            "WS_PORT": String(ports.ws),
            "WS_AUTH_TOKEN": token,
            "TASK_SERVER_HOST": "127.0.0.1",
            "TASK_SERVER_PORT": String(ports.task),
            "TASK_SERVER_URL": ports.taskServerURL,
            "TASK_DB_PATH": "./data/tasks.db",
            "IROH_RELAY_URL": "",
            "PUSH_ENABLED": "true",
            "ASR_DAILY_SECONDS_CAP": "3600",
            "TTS_DAILY_CHARS_CAP": "20000",
            "TASK_MODEL": "opus",
            "LOG_LEVEL": "INFO",
            "LOG_CONVERSATION": "false",
            "AUDIOSOCKET_HOST": "127.0.0.1",
        ]
    }

    static func firstRun(token: String, ports: PortPlan, exposure: NetworkExposure) -> String {
        let values = firstRunValues(token: token, ports: ports, exposure: exposure)
        let lines = firstRunKeys.map { "\($0)=\(values[$0] ?? "")" }
        return ([header] + lines).joined(separator: "\n") + "\n"
    }

    /// 32 字节 → base64url、不带填充（和 `secrets.token_urlsafe(32)` 一样强，43 个字符）。
    static func token(from bytes: [UInt8]) -> String {
        Data(bytes).base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    /// 新的网关口令（`SecRandomCopyBytes`）。拿不到随机数就是 nil——宁可不生成，也不给弱口令。
    static func randomToken(byteCount: Int = 32) -> String? {
        var bytes = [UInt8](repeating: 0, count: byteCount)
        guard SecRandomCopyBytes(kSecRandomDefault, byteCount, &bytes) == errSecSuccess else { return nil }
        return token(from: bytes)
    }
}

/// 改了配置要重启谁（§4.2）。
struct ConfigChangePlan: Equatable, Sendable {
    /// 要写的键值（原样传给 `ServiceConfigStore.write`）。
    var writes: [String: String]
    /// 要 `restart` 的服务：只含此刻在跑的，按 `ServiceID.allCases` 的顺序。
    var restarts: [ServiceID]
    /// 要先问一句（重启 task-server 会打断在跑的任务，`TaskServerRestart.confirmation`）。nil = 不用问。
    var needsConfirm: String?
    /// 改完手机要重新扫配对码（口令、端口、中继、网关绑定变了）。
    var repairPhones: Bool

    /// 键 → 读它的服务。
    ///
    /// | 键 | 重启 |
    /// |---|---|
    /// | `WS_*` | ws + iroh（桥读 `WS_HOST/PORT/AUTH_TOKEN`） |
    /// | `VOLC_*`、两个每日上限、`BARK_*`、`PUSH_*` | ws |
    /// | `TASK_SERVER_URL` | ws + task（网关靠它找 task-server） |
    /// | 其余 `TASK_*`、`CLAUDE_BIN`、`CODEX_BIN`、`DIFF_*` | task |
    /// | `LOG_*` | ws + task |
    /// | `IROH_RELAY_URL` | iroh |
    /// | 别的（不认识的键） | ws + task（两边都读 `.env`，保守） |
    static func services(for key: String) -> Set<ServiceID> {
        if key == "IROH_RELAY_URL" { return [.remote] }
        if key == "TASK_SERVER_URL" { return [.gateway, .taskServer] }
        if key.hasPrefix("WS_") { return [.gateway, .remote] }
        if key.hasPrefix("VOLC_") || key.hasPrefix("BARK_") || key.hasPrefix("PUSH_")
            || key == "ASR_DAILY_SECONDS_CAP" || key == "TTS_DAILY_CHARS_CAP" { return [.gateway] }
        if key.hasPrefix("TASK_") || key.hasPrefix("DIFF_") || key == "CLAUDE_BIN" || key == "CODEX_BIN" {
            return [.taskServer]
        }
        if key.hasPrefix("LOG_") { return [.gateway, .taskServer] }
        return [.gateway, .taskServer]
    }

    /// 改了这些，手机手里的配对码就作废了。
    static let pairingKeys: Set<String> = ["WS_AUTH_TOKEN", "WS_PORT", "WS_HOST", "IROH_RELAY_URL"]

    /// `current`：文件里此刻的值（只要 `changes` 里那几个键）。值没变的键不写、不重启。
    /// `running`：此刻在跑的服务（没在跑的不重启，下次启动自然读新值）。
    static func plan(changes: [String: String], current: [String: String] = [:], running: Set<ServiceID>,
                     taskProbe: TaskServerProbe?) -> ConfigChangePlan {
        let writes = changes.filter { current[$0.key] != $0.value }
        let affected = writes.keys.reduce(into: Set<ServiceID>()) { $0.formUnion(services(for: $1)) }
        let restarts = ServiceID.allCases.filter { affected.contains($0) && running.contains($0) }
        let confirm = restarts.contains(.taskServer) ? TaskServerRestart.confirmation(for: taskProbe) : nil
        return ConfigChangePlan(
            writes: writes,
            restarts: restarts,
            needsConfirm: confirm,
            repairPhones: !pairingKeys.isDisjoint(with: writes.keys)
        )
    }
}
