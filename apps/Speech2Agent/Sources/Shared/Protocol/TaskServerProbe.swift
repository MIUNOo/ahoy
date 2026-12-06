// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 任务服务是不是旧版、能不能重启（2026-09-28 晚）─────────────────
//
// 真机上按住打断一路 404：常驻的 task-server 是三天前起的进程，取消接口是今天
// 才加的——拉了代码不等于进程换了新。控制台以前只看 `/health` 回没回 200，
// 看不出这件事，用户也没有办法自己让新代码生效。
//
// 现在 `/health` 带 `capabilities`（服务端 `task_server.api.CAPABILITIES`），
// 控制台照它判断「旧版，需要重启才能用打断」，「…」菜单里多一项「重启任务服务」
// （`gatewayctl.sh restart task`）。有任务在跑时重启会把它打断，先弹确认。
//
// 放在 Protocol 目录是为了编进单测 target：解码、判定、措辞都是纯函数。

/// `GET /health` 的解读。
struct TaskServerProbe: Equatable, Sendable {
    /// 回没回 200。
    var reachable: Bool
    /// 这个进程会什么。nil = 老进程压根没报这个键（那必然是旧版）。
    var capabilities: [String]?
    /// 还没走完的任务（排队、在跑、等你决定）。
    var active: Int
    /// 此刻有任务在跑的会话。
    var runningSessions: [String]
    /// 进程跑了多久。老进程不报就是 nil。
    var uptimeSeconds: Int?
    /// 这个进程是哪一版、哪次构建（2026-12-06，`/health` 的 `version` / `build`；老进程不报就是 nil）。
    /// 打包模式拿它和包里的比（`ServiceVersionCheck`）。
    var version: String?
    var build: String?

    /// 控制台要靠它的那些能力。缺任何一个就是旧版。
    static let required: [String] = ["cancel"]

    static let unreachable = TaskServerProbe(reachable: false)

    init(
        reachable: Bool, capabilities: [String]? = nil, active: Int = 0,
        runningSessions: [String] = [], uptimeSeconds: Int? = nil,
        version: String? = nil, build: String? = nil
    ) {
        self.reachable = reachable
        self.capabilities = capabilities
        self.active = active
        self.runningSessions = runningSessions
        self.uptimeSeconds = uptimeSeconds
        self.version = version
        self.build = build
    }

    /// 从 `/health` 的 JSON 解出来（HTTP 200 的前提下）。
    init(json: [String: JSONValue]) {
        reachable = true
        capabilities = json["capabilities"]?.arrayValue?.compactMap(\.stringValue)
        active = json["active"]?.intValue ?? 0
        runningSessions = json["running_sessions"]?.arrayValue?.compactMap(\.stringValue) ?? []
        uptimeSeconds = json["uptime_seconds"]?.intValue
        version = json["version"]?.stringValue
        build = json["build"]?.stringValue
    }

    /// 从响应体解。解不开（不是 JSON）也算连上了，只是什么都不知道——
    /// 当旧版处理：宁可提示一句「需要重启」，也不装成新版。
    init(body: Data) {
        if let value = try? JSONDecoder().decode(JSONValue.self, from: body),
           let object = value.objectValue {
            self.init(json: object)
        } else {
            self.init(reachable: true)
        }
    }

    /// 连得上，但缺了控制台要的能力：旧代码，重启才会换新。
    var needsRestart: Bool {
        guard reachable else { return false }
        guard let capabilities else { return true }
        return !Self.required.allSatisfy { capabilities.contains($0) }
    }

    /// 有活在跑：此刻重启会把它们打断。
    var busy: Bool { active > 0 || !runningSessions.isEmpty }
}

extension ServiceHealth {
    /// 「服务状态」里任务服务那一行。旧版直接在这一行说「需要重启才能用打断」。
    static func taskServer(_ probe: TaskServerProbe?) -> ServiceHealth {
        guard let probe else { return ServiceHealth(tone: .unknown, label: String(localized: "未知")) }
        guard probe.reachable else {
            return ServiceHealth(tone: .bad, label: String(localized: "异常"), detail: String(localized: "没在跑，网关开着也派不了活"))
        }
        if probe.needsRestart {
            return ServiceHealth(
                tone: .bad,
                label: String(localized: "需要重启才能用打断"),
                detail: String(localized: "在跑的是旧版本（没有打断接口）。点右上角「…」里的「重启任务服务」")
            )
        }
        return ServiceHealth(tone: .ok, label: String(localized: "正常"))
    }
}

/// 「…」菜单里的「重启任务服务」。
enum TaskServerRestart {
    static let menuLabel = String(localized: "重启任务服务")

    /// 按下去之前要不要先问一句。nil = 不用问，直接重启。
    ///
    /// 有任务在跑（`active > 0` 或者 `running_sessions` 非空）时要问：
    /// 进程一重启，正在跑的 agent 跟着没了，重启后记成「因为服务重启中断了」。
    static func confirmation(for probe: TaskServerProbe?) -> String? {
        guard let probe, probe.reachable, probe.busy else { return nil }
        let count = max(probe.active, probe.runningSessions.count)
        return String(localized: "现在有 \(count) 个任务没做完。重启任务服务会把它们打断（记成「因服务重启中断」），需要的话之后再派一次。")
    }

    /// 重启成功时接在「任务服务」那一行后面的那句话。没成功是 nil（那时看 `problem`）。
    static func outcome(exitCode: Int32) -> String? {
        exitCode == 0 ? String(localized: "任务服务已重启") : nil
    }

    /// 重启没成：一句人话 +「打开日志」；退出码和脚本输出只在「诊断信息」里（2026-11-30）。
    static func problem(exitCode: Int32, detail: String? = nil, mode: ServiceMode = .repository,
                        serviceDetail: ServiceDetail? = nil) -> ConsoleProblem? {
        guard exitCode != 0 else { return nil }
        return ConsoleProblem.scriptFailed(
            plain: String(localized: "任务服务没能重启。稍后再试一次，还不行就看看日志。"),
            exitText: String(localized: "退出码 \(String(exitCode))"),
            exitCode: exitCode,
            detail: detail,
            log: .taskServer,
            mode: mode,
            serviceDetail: serviceDetail
        )
    }
}
