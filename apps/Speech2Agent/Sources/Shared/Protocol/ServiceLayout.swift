// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 后台服务「住在哪、怎么管」（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1）─────────
//
// Mac 控制台碰配置、数据目录、日志、本机口令、启停服务，全经 `ServiceHome`（实现在
// `Support/ServiceHome.swift`；同名文件在一个 target 里会撞，所以这份叫 ServiceLayout.swift）。这里只放**纯的值类型**：哪个服务、什么动作、东西在哪、
// 仓库模式下跑哪条命令——编进单测，钉住「仓库模式 = 今天的路径和命令，一个字不差」。
//
// 两种模式：
// - 仓库模式（`.repository`，今天唯一能用的）：配置是 `<仓库>/.env`，服务由
//   `scripts/install-launchagents.sh` 装成 LaunchAgent，启停跑 `scripts/gatewayctl.sh`。
// - 打包模式（`.bundled`，WP7 才实现）：配置在 `~/Library/Application Support/Ahoy/.env`，
//   服务是 App 自带、`SMAppService` 注册的 LaunchAgent。这里先把它的布局写下来（纯数据），
//   控制它的 `BundledServiceHome` 还不存在。

/// 三个后台服务。原始值就是 `gatewayctl.sh` 的服务名参数。
enum ServiceID: String, CaseIterable, Sendable {
    case gateway = "ws"
    case taskServer = "task"
    case remote = "iroh"
}

/// 对一个服务做什么。原始值就是 `gatewayctl.sh` 的动作参数（= `GatewayConsole.Action` + status）。
enum ServiceAction: String, CaseIterable, Sendable {
    case start
    case stop
    case restart
    case status

    init(_ action: GatewayConsole.Action) {
        switch action {
        case .start: self = .start
        case .stop: self = .stop
        case .restart: self = .restart
        }
    }
}

enum ServiceMode: String, Sendable {
    case bundled
    case repository
}

/// 一次控制的结果。和以前的 `GatewayCtl.Outcome` 同一个形状：**判断只看 `exitCode`**，
/// `output` 只进日志（`GatewayConsole` 的退出码状态机不用动）。
struct ServiceOutcome: Equatable, Sendable {
    /// 退出码。`ConsoleProblem.scriptNotRunExitCode`（-1）= 控制命令压根没起来。
    var exitCode: Int32
    /// stdout + stderr 合起来。只进日志。
    var output: String
    /// 打包模式才会有的附加原因（仓库模式恒为 nil）。
    var detail: ServiceDetail?

    init(exitCode: Int32, output: String, detail: ServiceDetail? = nil) {
        self.exitCode = exitCode
        self.output = output
        self.detail = detail
    }
}

/// 「为什么没成」的那几种（WP7）。打包模式的控制器给；仓库模式只会给 `.foreignOwner`（两种模式抢同一个角色时，§1.2）。
/// 给人看的那句在 `ServiceDetail.userText`（`BundledServiceControl.swift`）。
enum ServiceDetail: Equatable, Sendable {
    /// 用户在「系统设置 › 通用 › 登录项」里把 Ahoy 的后台项关了。
    case requiresApproval
    /// 这个服务没注册（被「停止」关掉的，或还没装好）。
    case notRegistered
    /// 这台 Mac 上另有一份 Ahoy 登记了服务（那一份的路径）。
    case wrongCopy(String)
    /// App 被系统随机化路径（App Translocation）了。
    case translocated
    /// App 不在「应用程序」文件夹里（2026-12-06 加：和 `.translocated` 分开，以后的引导界面要分开说）。
    case notInApplications
    /// 另一种模式的同一个服务已经加载着（那个 label）。
    case foreignOwner(String)
    /// 配置文件还没生成（首启没走完：发现了老安装、端口全被占……），先不启动（2026-12-06 加）。
    case notConfigured
    /// 这个服务要用的端口被别的进程占着（另一份 Ahoy、这台 Mac 上别的用户开着的 Ahoy……），自己起不来（2026-12-07 加）。
    case portTaken(Int)
}

/// 东西都在哪。纯数据，由（模式、根目录、家目录）算出来。
///
/// **仓库模式的每个路径都照抄以前散在各处的写法**（`ServiceHomeTests` 逐条钉着）：
/// - `.env`：`URL(fileURLWithPath: repoRoot).appendingPathComponent(".env")`（原 `PairingSource.readEnv`）
/// - 日志：`~/Library/Logs/speech2agent/<label>.log`（原 `ConsoleProblem.Log`）
/// - iroh 状态文件：`~/Library/Application Support/speech2agent/iroh-status.json`（原 `PairingSource.irohStatusFile`）
/// - 本机口令：`ConsoleToken.fileURL(repoRoot:taskDBPath:)`（原 `ConsoleAPI.tokenURL`）
/// - 控制脚本：`<repoRoot>/scripts/gatewayctl.sh`（原 `AppSettings.gatewayctlPath`）
struct ServiceLayout: Equatable, Sendable {
    var mode: ServiceMode
    /// 根目录的原样字符串（仓库模式 = 设置里填的「仓库路径」，不做任何规整，和以前一样）。
    var rootPath: String
    var configFile: URL
    var logDirectory: URL
    var irohKeyFile: URL
    var irohStatusFile: URL
    /// 仓库模式的控制脚本；打包模式没有（nil）。
    var controlScript: URL?

    /// 没配 `TASK_SERVER_URL` 时 task-server 的地址（两种模式一样）。
    static let defaultTaskServerURL = "http://127.0.0.1:8091"

    var root: URL { URL(fileURLWithPath: rootPath) }

    /// LaunchAgent 的 label。仓库模式是 `install-launchagents.sh` 定的那三个；打包模式多一段 `.app`
    /// （§2.1：label 不同，两种模式的 launchd 记录、日志才互不相干）。
    func label(_ service: ServiceID) -> String {
        Self.label(service, mode: mode)
    }

    static func label(_ service: ServiceID, mode: ServiceMode) -> String {
        let prefix = mode == .bundled ? "com.speech2agent.app." : "com.speech2agent."
        switch service {
        case .gateway: return prefix + "wsgateway"
        case .taskServer: return prefix + "taskserver"
        case .remote: return prefix + "irohbridge"
        }
    }

    /// 这个服务的日志文件：`<logDirectory>/<label>.log`。
    func logFile(_ service: ServiceID) -> URL {
        logDirectory.appendingPathComponent(label(service) + ".log")
    }

    /// task-server 的数据目录（`TASK_DB_PATH` 所在目录，相对路径相对根目录）。
    func dataDirectory(taskDBPath: String?) -> URL {
        ConsoleToken.dataDirectory(repoRoot: rootPath, taskDBPath: taskDBPath)
    }

    /// 本机口令文件（`<数据目录>/console_token`）。
    func consoleTokenFile(taskDBPath: String?) -> URL {
        ConsoleToken.fileURL(repoRoot: rootPath, taskDBPath: taskDBPath)
    }

    /// 日志文件夹：两种模式都是 `~/Library/Logs/speech2agent`（App 自己的 `app.log` 也在这儿）。
    static func logDirectory(home: URL) -> URL {
        home.appendingPathComponent("Library/Logs/speech2agent", isDirectory: true)
    }

    /// 仓库模式：今天的样子。`root` 原样用（设置页填什么就是什么）。
    static func repository(root: String, home: URL) -> ServiceLayout {
        let irohDir = home.appendingPathComponent("Library/Application Support/speech2agent")
        return ServiceLayout(
            mode: .repository,
            rootPath: root,
            configFile: URL(fileURLWithPath: root).appendingPathComponent(".env"),
            logDirectory: logDirectory(home: home),
            irohKeyFile: irohDir.appendingPathComponent("iroh.key"),
            irohStatusFile: irohDir.appendingPathComponent("iroh-status.json"),
            controlScript: URL(fileURLWithPath: root).appendingPathComponent("scripts/gatewayctl.sh")
        )
    }

    /// 打包模式（§1.1 / §3.1）：根目录 `~/Library/Application Support/Ahoy`，iroh 的钥匙和状态文件
    /// 搬进 `<根>/iroh/`。**只是布局**——控制它的实现在 WP7。
    static func bundled(home: URL) -> ServiceLayout {
        let root = home.appendingPathComponent("Library/Application Support/Ahoy", isDirectory: true)
        let irohDir = root.appendingPathComponent("iroh", isDirectory: true)
        return ServiceLayout(
            mode: .bundled,
            rootPath: root.path,
            configFile: root.appendingPathComponent(".env"),
            logDirectory: logDirectory(home: home),
            irohKeyFile: irohDir.appendingPathComponent("iroh.key"),
            irohStatusFile: irohDir.appendingPathComponent("iroh-status.json"),
            controlScript: nil
        )
    }
}

/// 仓库模式下真正跑的那条命令（纯描述，跑在 `Support/ServiceHome.swift` 的 `ProcessServiceCommandRunner`）。
///
/// 照抄以前的 `GatewayCtl.runBlocking`：
/// - 走 `/bin/bash <脚本>` 而不是直接执行脚本：脚本对 bash 只是数据，不需要 +x 位，也绕开
///   「脚本带 com.apple.quarantine 时首次执行可能弹 Gatekeeper」。
/// - 工作目录是仓库根。
/// - `PATH` 显式给全：从 Finder 双击起来的 App 环境极简，脚本里的 launchctl / lsof / pgrep / ps
///   一个都找不到——找不到的表现是「退出码非 0」，和「网关没在跑」长得一模一样。
struct ServiceCommand: Equatable, Sendable {
    var executable: String
    var arguments: [String]
    var workingDirectory: URL
    /// 覆盖进程环境里的 `PATH`。
    var path: String

    static let controlPATH = "/usr/bin:/bin:/usr/sbin:/sbin"

    /// 起不来时报错文本里提的那个（脚本路径）。
    var displayName: String { arguments.first ?? executable }

    /// `gatewayctl.sh <action> <service>`。没有控制脚本的布局（打包模式）给 nil。
    static func repository(_ action: ServiceAction, _ service: ServiceID, layout: ServiceLayout) -> ServiceCommand? {
        guard let script = layout.controlScript else { return nil }
        return ServiceCommand(
            executable: "/bin/bash",
            arguments: [script.path, action.rawValue, service.rawValue],
            workingDirectory: URL(fileURLWithPath: layout.rootPath),
            path: controlPATH
        )
    }
}
