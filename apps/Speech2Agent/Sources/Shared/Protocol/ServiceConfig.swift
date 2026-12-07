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

/// 任务服务的端口被别人占了：自动换一个（打包模式，2026-12-07）。
///
/// 真机上出过：端口只在第一次生成配置时挑（`BundledServiceHome.prepareNow`）。之后另一个进程（快速用户切换下
/// 另一个 macOS 账号的任务服务）占了 127.0.0.1:8091——自己这份任务服务起不来、被 launchd 一遍遍拉起，App 却照常和
/// 端口上那一份说话（`/health` 回 200），控制台的每个请求都被它拒掉（`console_only`）。
///
/// 任务服务的端口是**内部的**：只有网关（`TASK_SERVER_URL`）和 Mac App 用，不在配对码里，换了不用重新配对。
/// 所以能自动修：挑一个空着的候选端口，只改 `TASK_SERVER_PORT` / `TASK_SERVER_URL` 两行，重启任务服务和网关。
/// **网关的端口（`WS_PORT`）在配对码里，从不自动换**——那个只给一句实话（`ServiceDetail.portTaken`，指到「高级设置…」）。
/// 仓库模式从不做这件事（`.env` 是开发者自己的）。
///
/// 这里全是判断（纯函数 + 一个纯值的状态机）；看 launchd、试端口、写配置、重启在 `BundledServiceHome` / `AppModel`。
enum TaskPortRepair {
    /// 看一眼得到的事实。
    struct Observation: Equatable, Sendable {
        var mode: ServiceMode
        /// 自己这份任务服务在 SMAppService 那里的注册状态（用户「停止」= 注销，那时什么都不做）。
        var registration: ServiceRegistration
        /// launchd 说自己这份在不在跑；nil = 查不出。
        var ownRunning: Bool?
        /// 配置里的任务端口此刻有人占着（绑不上）。
        var portBusy: Bool
        /// 仓库模式的任务服务（`com.speech2agent.taskserver`）加载着：那是「两种模式不抢」的事（§1.2），不换端口。
        var scriptAgentLoaded: Bool
        /// App 自己正在动任务服务（重启、首启注册、搬家）：这时「没在跑」是正常的一瞬间。
        var busy: Bool

        init(mode: ServiceMode, registration: ServiceRegistration, ownRunning: Bool?, portBusy: Bool,
             scriptAgentLoaded: Bool = false, busy: Bool = false) {
            self.mode = mode
            self.registration = registration
            self.ownRunning = ownRunning
            self.portBusy = portBusy
            self.scriptAgentLoaded = scriptAgentLoaded
            self.busy = busy
        }

        /// 端口上是别人：自己这份注册着、launchd 说没在跑，端口却被占着。
        var foreignResponder: Bool {
            mode == .bundled && registration == .enabled && ownRunning == false && portBusy
                && !scriptAgentLoaded && !busy
        }
    }

    enum Step: Equatable, Sendable {
        /// 没事（或者不归这里管）。
        case none
        /// 看着像被占了，过几秒再看一次（launchd 正在拉起 / 刚重启的那一瞬间也长这样）。
        case watch
        /// 连着两次都是：换端口。
        case repair
        /// 这次启动已经换过一次了还是不行：不再换，界面照实说（`ConsoleRejection`）。
        case gaveUp
    }

    /// 防来回折腾的状态机（纯值，`AppModel` 里放一份）：隔 `confirmAfter` 秒的两次观察都说「是别人」才换；
    /// 每次启动 App 最多自动换 `maxAttempts` 次。
    struct Tracker: Equatable, Sendable {
        static let confirmAfter: TimeInterval = 6
        static let maxAttempts = 1

        private(set) var suspectedSince: Date?
        private(set) var attempts = 0

        /// 端口上此刻是别人（最近一次观察）。界面拿它决定「任务服务」那一行信不信 `/health`。
        private(set) var foreign = false

        mutating func observe(_ observation: Observation, now: Date) -> Step {
            foreign = observation.foreignResponder
            guard foreign else {
                suspectedSince = nil
                return .none
            }
            guard let since = suspectedSince else {
                suspectedSince = now
                return attempts >= Self.maxAttempts ? .gaveUp : .watch
            }
            if attempts >= Self.maxAttempts { return .gaveUp }
            return now.timeIntervalSince(since) >= Self.confirmAfter ? .repair : .watch
        }

        /// 真的动手换了一次（不管成没成）。
        mutating func attempted() {
            attempts += 1
            suspectedSince = nil
        }
    }

    /// 要读的键。
    static let keys: Set<String> = ["TASK_SERVER_PORT", "TASK_SERVER_URL", "WS_PORT"]

    /// 配置里的任务端口：`TASK_SERVER_PORT`，没有 / 不合法就看 `TASK_SERVER_URL`，再没有就是默认的 8091。
    static func currentPort(config: [String: String]) -> Int {
        if let raw = config["TASK_SERVER_PORT"]?.trimmingCharacters(in: .whitespaces), let port = Int(raw),
           (1...65535).contains(port) { return port }
        if let url = config["TASK_SERVER_URL"], let port = URLComponents(string: url)?.port { return port }
        return PortPlan.standard.task
    }

    /// 换到哪个：第一个没被占、不是现在这个、也不是网关端口的候选。nil = 候选全被占了。
    static func newPort(current: Int, config: [String: String], busy: Set<Int>) -> Int? {
        let ws = config["WS_PORT"].flatMap { Int($0.trimmingCharacters(in: .whitespaces)) }
        return PortPlan.taskCandidates.first { $0 != current && $0 != ws && !busy.contains($0) }
    }

    /// 要写的两行（任务服务读 `TASK_SERVER_PORT`，网关读 `TASK_SERVER_URL`）。**不碰 `WS_*`。**
    static func changes(port: Int) -> [String: String] {
        ["TASK_SERVER_PORT": String(port), "TASK_SERVER_URL": PortPlan(ws: 0, task: port).taskServerURL]
    }

    /// 写什么、重启谁：走 `ConfigChangePlan`（键 → 服务的那张表）。任务服务一定重启（它正被 launchd 反复拉起，
    /// 让它马上读新端口）；网关在跑才重启。不用确认：自己这份任务服务没在跑，手上没有会被打断的活。
    static func plan(port: Int, current: [String: String], gatewayRunning: Bool) -> ConfigChangePlan {
        var running: Set<ServiceID> = [.taskServer]
        if gatewayRunning { running.insert(.gateway) }
        return ConfigChangePlan.plan(changes: changes(port: port), current: current, running: running, taskProbe: nil)
    }

    /// 进日志的那一行（端口号不是秘密）。
    static func logLine(from: Int, to: Int, restarts: [ServiceID]) -> String {
        "任务服务的端口 \(from) 被别的进程占着（自己这份起不来），自动换成 \(to)；重启 "
            + restarts.map(\.rawValue).joined(separator: ",") + "。配对码不受影响（网关端口没动）"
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
