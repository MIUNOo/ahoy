// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 打包模式怎么启停（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §2.4，WP7）──────────────
//
// 打包模式的服务是 App 自带、`SMAppService.agent(plistName:)` 注册的 LaunchAgent。控制台照旧只看**退出码**
// （`GatewayConsole` 的状态机一行不动），这里把「SMAppService 怎么说 + launchd 怎么说」翻成和
// `gatewayctl.sh` 同一套退出码：
//
// | 控制台动作 | 打包模式 | 退出码 |
// |---|---|---|
// | start | 位置不对 / 另一种模式占着 / 没配置 → 拒绝；没注册 → `register()`；注册了没加载 → 注销再注册；加载了没跑 → `kickstart`；等它 `state = running`（≤5 秒） | 0 = 在跑；1 = 没起来 / 被拒（`detail` 说为什么）；-1 = 包里没这个 plist（**看文件在不在**，不看 SMAppService 的 `.notFound`，见 `resolveRegistration`） |
// | stop | 注册着 → `unregister()`（之后登录也不会再起，= 「一直关到你再打开」）；等 launchd 手上的进程没了（≤10 秒，5 秒还在就 `bootout` 兜底） | 0 = 真没了；1 = 还在 |
// | restart | 没注册 / 要批准 → 拒绝（关着的不偷偷打开，同 `gatewayctl restart`）；否则 `kickstart -k` | `kickstart` 的退出码 |
// | status | 注册状态不是 enabled → 1；launchd 说 `state = running` → 0；否则 1 | 0 / 1 |
//
// 判断全在这里（纯函数），有副作用的 SMAppService / launchctl 调用在 `Support/BundledServiceHome.swift`，单测换成假的。
//
// `output` 那句会上屏（2026-12-15）：没成的时候，「诊断信息」打开着，控制台把它接在红字下面那行明细里
// （`ConsoleProblem.scriptFailed`），所以每一句都查字符串表。写法：先一句人话（想做什么、结果怎样、下一步），
// label / 退出码 / launchd 的原话放后面。

/// 一次 `SMAppService.register()` 的结果（Support 里按错误码 + 调用之后的 `status` 归类）。
enum RegisterResult: Equatable, Sendable {
    case registered
    case requiresApproval
    case notFound
    case failed(String)
}

/// 一次 `SMAppService.unregister()` 的结果。
enum UnregisterResult: Equatable, Sendable {
    case unregistered
    /// 本来就没注册（`kSMErrorJobNotFound`）：对「停止」来说也算成了。
    case notRegistered
    case failed(String)
}

enum BundledControl {
    /// `start` 之后等 `state = running` 多久（`gatewayctl start` 是 sleep 2 再看一次；这里每 0.25 秒看一次，最多 5 秒）。
    static let startWaitSeconds: Double = 5
    static let startPollInterval: Double = 0.25
    /// `stop` 之后等进程没了多久（和 `gatewayctl stop` 的 10 秒一样）。过了 `stopBootoutAfter` 还在就 `bootout` 兜底。
    static let stopWaitSeconds: Double = 10
    static let stopPollInterval: Double = 0.2
    static let stopBootoutAfter: Double = 5

    // ServiceManagement 的错误码（`SMErrors.h`）。只当提示用，归类以调用之后的 `status` 为准。
    static let jobNotFoundCode = 6
    static let launchDeniedByUserCode = 11
    static let alreadyRegisteredCode = 12

    // ── 「包里有没有这个 plist」看文件，不看 SMAppService ────────────

    /// App 包里放 LaunchAgent plist 的地方（`SMAppService.agent(plistName:)` 就从这里找）。
    static let launchAgentsSubpath = "Contents/Library/LaunchAgents"

    static func bundledPlistPath(bundlePath: String, plistName: String) -> String {
        URL(fileURLWithPath: bundlePath, isDirectory: true)
            .appendingPathComponent(launchAgentsSubpath, isDirectory: true)
            .appendingPathComponent(plistName).path
    }

    /// 把 SMAppService 报的状态和「plist 文件在不在包里」合成我们的状态（2026-12-07，真机日志）。
    ///
    /// **从来没注册过的服务，`SMAppService.status` 报的是 `.notFound`**，不是 `.notRegistered`（后者一般要注册、
    /// 注销过一轮才出现）。以前把 `.notFound` 当成「包坏了」，于是全新安装永远不去 `register()`。所以：
    /// - 文件在：`.notFound` 就是「没注册」，照常去注册；注册抛了错就报那个真错。
    /// - 文件不在：才是「包坏了」（`.notFound`），哪怕 SMAppService 说的是 `.notRegistered`。
    /// - `.enabled` / `.requiresApproval`：launchd 手上已经有它，照原样。
    static func resolveRegistration(reported: ServiceRegistration, plistInBundle: Bool) -> ServiceRegistration {
        switch reported {
        case .enabled, .requiresApproval: return reported
        case .notRegistered, .notFound: return plistInBundle ? .notRegistered : .notFound
        }
    }

    // ── register / unregister 归类 ──────────────────────────

    /// `errorCode == nil` = 没抛错。`statusAfter` = 调用之后再读一次的 `SMAppService.status`，**已经过
    /// `resolveRegistration`**：这里的 `.notFound` 只表示 plist 文件真的不在包里。文件在而注册抛了错，
    /// `statusAfter` 是 `.notRegistered`，走下面那条把真错（错误码 + 文字）报出去。
    static func classifyRegister(errorCode: Int?, errorText: String?, statusAfter: ServiceRegistration) -> RegisterResult {
        guard let errorCode else {
            switch statusAfter {
            case .requiresApproval: return .requiresApproval
            case .notFound: return .notFound  // 没抛错但文件不在：还是包坏了，别当成注册成了
            case .enabled, .notRegistered: return .registered
            }
        }
        switch statusAfter {
        case .enabled: return .registered  // 已经注册过（kSMErrorAlreadyRegistered）：对「打开」来说就是成了
        case .requiresApproval: return .requiresApproval
        case .notFound: return .notFound
        case .notRegistered:
            if errorCode == alreadyRegisteredCode { return .registered }
            if errorCode == launchDeniedByUserCode { return .requiresApproval }
            return .failed(errorText ?? "SMAppService error \(errorCode)")
        }
    }

    static func classifyUnregister(errorCode: Int?, errorText: String?, statusAfter: ServiceRegistration) -> UnregisterResult {
        guard let errorCode else { return .unregistered }
        if errorCode == jobNotFoundCode || statusAfter == .notRegistered || statusAfter == .notFound { return .notRegistered }
        return .failed(errorText ?? "SMAppService error \(errorCode)")
    }

    // ── 启动之前的拒绝 ─────────────────────────────────────

    /// 位置不对（§2.5）：被随机化路径、不在「应用程序」、另有一份登记过 → 不注册。
    static func locationRefusal(_ location: BundleLocation) -> ServiceOutcome? {
        let detail: ServiceDetail
        switch location {
        case .ok, .moved: return nil
        case .translocated: detail = .translocated
        case .notInApplications: detail = .notInApplications
        case .otherCopy(let path): detail = .wrongCopy(path)
        }
        return ServiceOutcome(exitCode: 1, output: String(localized: "App 的位置不对（\(String(describing: location))），不注册后台服务"), detail: detail)
    }

    /// 另一种模式的同一个服务已经加载着（§1.2）：不去抢。`foreignLabel` = 加载着的那个 label。
    static func foreignOwnerRefusal(_ foreignLabel: String?) -> ServiceOutcome? {
        guard let foreignLabel else { return nil }
        return ServiceOutcome(exitCode: 1, output: String(localized: "\(foreignLabel) 已经加载着（另一种模式在管这个服务），不去抢"),
                              detail: .foreignOwner(foreignLabel))
    }

    /// 配置文件还没生成（首启没走完）：服务起来也读不到口令和端口，先不启动。
    static func notConfiguredRefusal(configExists: Bool) -> ServiceOutcome? {
        configExists ? nil : ServiceOutcome(exitCode: 1, output: String(localized: "配置文件还没生成，先不启动"), detail: .notConfigured)
    }

    /// 包里没有这个 plist（文件真的不在，见 `resolveRegistration`）：和「控制脚本没能运行」一样是 -1
    /// （控制台说「后台服务没法控制」，打开日志文件夹）。
    static func notFoundOutcome(_ label: String) -> ServiceOutcome {
        ServiceOutcome(exitCode: ConsoleProblem.scriptNotRunExitCode,
                       output: String(localized: "App 包里没有 \(label).plist（\(launchAgentsSubpath) 下找不到这个文件）"))
    }

    // ── start ─────────────────────────────────────────────

    enum StartStep: Equatable, Sendable {
        case refuse(ServiceOutcome)
        /// 没注册：`register()`（RunAtLoad 会把它拉起来）。
        case register
        /// SMAppService 说注册着，launchd 手上却没有：注销再注册。
        case reRegister
        /// 加载着但没在跑：`kickstart`（不带 -k）。
        case kickstart
        /// 已经在跑。
        case alreadyRunning
    }

    static func startStep(registration: ServiceRegistration, lookup: LaunchdLookup, label: String) -> StartStep {
        switch registration {
        case .notFound: return .refuse(notFoundOutcome(label))
        case .requiresApproval:
            return .refuse(ServiceOutcome(exitCode: 1, output: String(localized: "\(label)：要在「登录项」里允许"), detail: .requiresApproval))
        case .notRegistered: return .register
        case .enabled:
            switch lookup {
            case .loaded(let job): return job.isRunning ? .alreadyRunning : .kickstart
            case .notLoaded: return .reRegister
            case .failed: return .kickstart
            }
        }
    }

    /// 注册没成时给控制台的结果。
    static func registerFailure(_ result: RegisterResult, label: String) -> ServiceOutcome? {
        switch result {
        case .registered: return nil
        case .requiresApproval:
            return ServiceOutcome(exitCode: 1, output: String(localized: "\(label)：要在「登录项」里允许"), detail: .requiresApproval)
        case .notFound: return notFoundOutcome(label)
        case .failed(let why):
            return ServiceOutcome(exitCode: 1, output: String(localized: "\(label) 注册失败：\(why)"))
        }
    }

    /// 等完之后：在跑 = 0，没起来 = 1（带 launchd 最后那点信息，进诊断明细）。
    static func startResult(_ lookup: LaunchdLookup, label: String) -> ServiceOutcome {
        if lookup.isRunning {
            return ServiceOutcome(exitCode: 0, output: String(localized: "\(label) 已启动（SMAppService，登录自启）"))
        }
        let why = lookup.job?.summary ?? String(localized: "launchd 手上没有它")
        return ServiceOutcome(exitCode: 1, output: String(localized: "\(label) 没起来：\(why)"))
    }

    // ── stop ──────────────────────────────────────────────

    enum StopStep: Equatable, Sendable {
        case refuse(ServiceOutcome)
        case unregister
        /// 本来就没注册：只确认进程没了。
        case waitOnly
    }

    static func stopStep(registration: ServiceRegistration, label: String) -> StopStep {
        switch registration {
        case .notFound: return .refuse(notFoundOutcome(label))
        case .enabled, .requiresApproval: return .unregister
        case .notRegistered: return .waitOnly
        }
    }

    static func unregisterFailure(_ result: UnregisterResult, label: String) -> ServiceOutcome? {
        guard case .failed(let why) = result else { return nil }
        return ServiceOutcome(exitCode: 1, output: String(localized: "\(label) 注销失败：\(why)"))
    }

    /// 等完之后：没了 = 0（之后登录也不会再起），还在 = 1。
    static func stopResult(_ lookup: LaunchdLookup, label: String, waited: Double) -> ServiceOutcome {
        if lookup.isAlive {
            return ServiceOutcome(exitCode: 1, output: String(localized: "\(label) 没关掉：注销之后 \(Int(waited)) 秒进程还在（\(lookup.job?.summary ?? "")）"))
        }
        return ServiceOutcome(exitCode: 0, output: String(localized: "\(label) 已关闭（已注销；之后登录也不会自启，打开用 start）"))
    }

    // ── restart ───────────────────────────────────────────

    /// nil = 可以 `kickstart -k`。关着的服务不给「重启」偷偷打开：那是 start 的事。
    static func restartRefusal(registration: ServiceRegistration, label: String) -> ServiceOutcome? {
        switch registration {
        case .enabled: return nil
        case .notFound: return notFoundOutcome(label)
        case .requiresApproval:
            return ServiceOutcome(exitCode: 1, output: String(localized: "\(label)：要在「登录项」里允许"), detail: .requiresApproval)
        case .notRegistered:
            return ServiceOutcome(exitCode: 1, output: String(localized: "\(label) 是关着的，要打开用 start"), detail: .notRegistered)
        }
    }

    static func restartResult(exitCode: Int32, output: String, label: String) -> ServiceOutcome {
        if exitCode == 0 { return ServiceOutcome(exitCode: 0, output: String(localized: "\(label) 已重启（launchd）")) }
        let detail: ServiceDetail? = exitCode == LaunchdLookup.notFoundExitCode ? .notRegistered : nil
        return ServiceOutcome(exitCode: exitCode, output: String(localized: "\(label) 重启失败：\(output)"), detail: detail)
    }

    // ── status ────────────────────────────────────────────

    static func status(registration: ServiceRegistration, lookup: LaunchdLookup, label: String) -> ServiceOutcome {
        switch registration {
        case .notFound: return notFoundOutcome(label)
        case .requiresApproval:
            return ServiceOutcome(exitCode: 1, output: String(localized: "要在「登录项」里允许"), detail: .requiresApproval)
        case .notRegistered:
            return ServiceOutcome(exitCode: 1, output: String(localized: "已关闭（没注册；之后登录也不会自启，打开用 start）"), detail: .notRegistered)
        case .enabled:
            switch lookup {
            case .loaded(let job) where job.isRunning:
                return ServiceOutcome(exitCode: 0, output: String(localized: "运行中（SMAppService，登录自启）pid \(job.pid.map(String.init) ?? "?")"))
            case .loaded(let job):
                return ServiceOutcome(exitCode: 1, output: String(localized: "未运行（已注册但没起来）：\(job.summary)"))
            case .notLoaded:
                return ServiceOutcome(exitCode: 1, output: String(localized: "未运行（已注册，launchd 手上没有它）"))
            case .failed(let code):
                return ServiceOutcome(exitCode: 1, output: String(localized: "查不到状态（launchctl 退出码 \(code)）"))
            }
        }
    }
}

/// 两种模式不抢同一个服务（§1.2）：仓库模式启动前看打包模式的 label 有没有加载，反过来也一样。
enum ForeignOwner {
    /// 另一种模式下这个服务的 label。
    static func label(for service: ServiceID, mode: ServiceMode) -> String {
        ServiceLayout.label(service, mode: mode == .bundled ? .repository : .bundled)
    }

    /// 是不是打包模式的 label（`com.speech2agent.app.*`）。
    static func isBundledLabel(_ label: String) -> Bool {
        label.hasPrefix("com.speech2agent.app.")
    }
}
