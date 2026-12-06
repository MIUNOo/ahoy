// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── launchd 怎么说（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §2.4，WP7）────────────
//
// 打包模式查服务状态不再跑 `gatewayctl.sh`，而是直接跑一次 `launchctl print gui/<uid>/<label>`（一次 fork，
// 几毫秒）。这里只放**纯解析**：输出长什么样、怎么判「在跑」「还活着」，编进单测（样本是这台 Mac 上
// 只读抓的真输出，见 `LaunchdStatusTests`）。真正跑命令在 `Support/ServiceHome.swift` 的 `ProcessLaunchctlRunner`。

/// `launchctl print` 里顶层那几行（只认一个 TAB 开头的 `key = value`；嵌套段落里的 `state = active` 不算，
/// 和 `gatewayctl.sh` 的 `launchd_alive` 一样）。
struct LaunchdJob: Equatable, Sendable {
    /// `running` / `not running` / `SIGTERMed` / `spawn scheduled`……
    var state: String?
    var pid: Int32?
    /// `last exit code = 1`、`(never exited)`……原样留着，进诊断明细。
    var lastExitCode: String?
    /// plist 路径；SMAppService 注册的是 `(submitted by smd.<pid>)` 这类。
    var path: String?
    var type: String?
    /// SMAppService 注册的有 `managed_by = com.apple.xpc.ServiceManagement`。
    var managedBy: String?
    var parentBundleIdentifier: String?
    var parentBundleVersion: String?
    var program: String?

    init(state: String? = nil, pid: Int32? = nil, lastExitCode: String? = nil, path: String? = nil,
         type: String? = nil, managedBy: String? = nil, parentBundleIdentifier: String? = nil,
         parentBundleVersion: String? = nil, program: String? = nil) {
        self.state = state
        self.pid = pid
        self.lastExitCode = lastExitCode
        self.path = path
        self.type = type
        self.managedBy = managedBy
        self.parentBundleIdentifier = parentBundleIdentifier
        self.parentBundleVersion = parentBundleVersion
        self.program = program
    }

    /// `gatewayctl.sh` 的 `launchd_running`：`state = running`。
    var isRunning: Bool { state == "running" }

    /// `gatewayctl.sh` 的 `launchd_alive`：有 state 且不是 `not running`（`SIGTERMed` 这种收尾中的也算活着）。
    var isAlive: Bool {
        guard let state, !state.isEmpty else { return false }
        return state != "not running"
    }

    /// 解析一次 `launchctl print <domain>/<label>` 的输出。不是那个形状（第一行不以 `= {` 结尾）就是 nil。
    static func parse(_ output: String) -> LaunchdJob? {
        let lines = output.components(separatedBy: "\n")
        guard let header = lines.first(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }),
              header.trimmingCharacters(in: .whitespaces).hasSuffix("= {") else { return nil }
        var fields: [String: String] = [:]
        for line in lines {
            guard line.hasPrefix("\t"), !line.hasPrefix("\t\t") else { continue }
            let body = line.dropFirst()
            guard let range = body.range(of: " = ") else { continue }
            let key = String(body[..<range.lowerBound])
            let value = String(body[range.upperBound...]).trimmingCharacters(in: .whitespaces)
            // 嵌套段落的开头（`environment = {`）不是值。同名键第一次出现的算。
            if value == "{" || fields[key] != nil { continue }
            fields[key] = value
        }
        return LaunchdJob(
            state: fields["state"],
            pid: fields["pid"].flatMap { Int32($0) },
            lastExitCode: fields["last exit code"],
            path: fields["path"],
            type: fields["type"],
            managedBy: fields["managed_by"],
            parentBundleIdentifier: fields["parent bundle identifier"],
            parentBundleVersion: fields["parent bundle version"],
            program: fields["program"]
        )
    }

    /// 给日志 / 诊断明细的一句（不含路径以外的东西）。
    var summary: String {
        var parts = ["state=\(state ?? "?")"]
        if let pid { parts.append("pid=\(pid)") }
        if let lastExitCode { parts.append("last exit code=\(lastExitCode)") }
        return parts.joined(separator: " ")
    }
}

/// 一次 `launchctl print` 的结论。
enum LaunchdLookup: Equatable, Sendable {
    /// launchd 手上有这个 label（不一定在跑）。
    case loaded(LaunchdJob)
    /// 没加载（`Could not find service`，退出码 113）。
    case notLoaded
    /// launchctl 本身没跑成 / 输出看不懂。退出码原样带着。
    case failed(Int32)

    /// 「找不到这个服务」的退出码（这台 Mac 上 `launchctl print` 实测 113）。
    static let notFoundExitCode: Int32 = 113

    static func from(exitCode: Int32, output: String) -> LaunchdLookup {
        if exitCode == 0, let job = LaunchdJob.parse(output) { return .loaded(job) }
        if exitCode == notFoundExitCode || output.contains("Could not find service") { return .notLoaded }
        return .failed(exitCode)
    }

    var job: LaunchdJob? {
        if case .loaded(let job) = self { return job }
        return nil
    }

    var isLoaded: Bool { job != nil }
    var isRunning: Bool { job?.isRunning ?? false }
    var isAlive: Bool { job?.isAlive ?? false }
}

/// `launchctl print-disabled gui/<uid>` 的 `"label" => disabled|enabled`（老系统 `true|false`）。
enum LaunchdDisabled {
    /// label → 是否被 disable。
    static func parse(_ output: String) -> [String: Bool] {
        var result: [String: Bool] = [:]
        for line in output.components(separatedBy: "\n") {
            let text = line.trimmingCharacters(in: .whitespaces)
            guard text.hasPrefix("\""), let close = text.dropFirst().firstIndex(of: "\""),
                  let arrow = text.range(of: "=>", range: close..<text.endIndex) else { continue }
            let label = String(text[text.index(after: text.startIndex)..<close])
            let value = text[arrow.upperBound...].trimmingCharacters(in: .whitespaces)
            switch value {
            case "disabled", "true": result[label] = true
            case "enabled", "false": result[label] = false
            default: continue
            }
        }
        return result
    }
}

/// 打包模式会跑的那几条 `launchctl`（纯描述）。**只对 `gui/<uid>` 下自己的 label**，不要 root、不要 entitlement。
/// 不用 `enable` / `disable`（§2.4：持久的开关交给 SMAppService 的 register / unregister，避免和 BTM 打架）。
enum LaunchctlCommand {
    static let executable = "/bin/launchctl"

    static func domain(uid: UInt32) -> String { "gui/\(uid)" }

    static func target(_ label: String, uid: UInt32) -> String { "\(domain(uid: uid))/\(label)" }

    static func print(_ label: String, uid: UInt32) -> [String] { ["print", target(label, uid: uid)] }

    /// `kickstart -k`：杀掉再拉起（= `gatewayctl restart`）；不带 `-k`：没在跑才拉起。
    static func kickstart(_ label: String, uid: UInt32, kill: Bool) -> [String] {
        kill ? ["kickstart", "-k", target(label, uid: uid)] : ["kickstart", target(label, uid: uid)]
    }

    /// 只在 `unregister()` 之后进程还赖着时兜底用（§2.4 [VERIFY]）。
    static func bootout(_ label: String, uid: UInt32) -> [String] { ["bootout", target(label, uid: uid)] }

    static func printDisabled(uid: UInt32) -> [String] { ["print-disabled", domain(uid: uid)] }

    /// 会改状态的动词（单测拿它确认「只读路径」上没有它们）。
    static let mutatingVerbs: Set<String> = ["bootstrap", "bootout", "kickstart", "enable", "disable", "kill", "load", "unload", "remove", "submit"]
}
