// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

// ── 后台服务的家（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1）──────────────
//
// Mac 控制台碰配置、数据目录、日志、本机口令、启停服务，**全走这里**，不再自己拼 `<仓库>/.env`、
// 不再自己跑 `gatewayctl.sh`。仓库模式是 `RepositoryServiceHome`（行为和以前一字不差，只多了一道「另一种模式
// 占着就不启动」，§1.2）；打包模式是 `BundledServiceHome`（`BundledServiceHome.swift`，SMAppService，WP7），
// 由 `ServiceHomes.make` 按 `ServiceModeChoice` 挑。
//
// 只 import Foundation，编进单测（`ServiceHomeTests` 用假的命令执行器）。

/// 读写服务配置。
protocol ServiceConfigStore: Sendable {
    /// 只读这几个键（`DotEnv.values`）。文件不在就是空字典。
    func read(_ keys: Set<String>) -> [String: String]
    /// 原子写、权限保持、只动这几行（`ServiceConfigFile`）。
    @discardableResult
    func write(_ changes: [String: String]) throws -> ConfigWriteResult
}

/// 启停 / 查状态。
protocol ServiceController: Sendable {
    func perform(_ action: ServiceAction, _ service: ServiceID) async -> ServiceOutcome
}

protocol ServiceHome: ServiceConfigStore, ServiceController {
    var mode: ServiceMode { get }
    var layout: ServiceLayout { get }
    /// `TASK_SERVER_URL`，没配就是默认地址。（`AppModel` 照旧按根目录缓存它。）
    func taskServerURL() -> String
    /// 本机口令文件。每次现读 `TASK_DB_PATH`（`ConsoleAPI` 每个请求都调）。
    func consoleTokenFile() -> URL
    /// `WS_AUTH_TOKEN`（没配 / 空 = nil）。打包模式里它是 Mac 自己那条连接的口令来源（§1.3 H）；
    /// 仓库模式里 Mac 仍用设置里手填的 token，这个值只给配对检查对照。
    func gatewayToken() -> String?
}

extension ServiceHome {
    func taskServerURL() -> String {
        read(["TASK_SERVER_URL"])["TASK_SERVER_URL"].flatMap { $0.isEmpty ? nil : $0 } ?? ServiceLayout.defaultTaskServerURL
    }

    func consoleTokenFile() -> URL {
        layout.consoleTokenFile(taskDBPath: read(["TASK_DB_PATH"])["TASK_DB_PATH"])
    }

    func gatewayToken() -> String? {
        read(["WS_AUTH_TOKEN"])["WS_AUTH_TOKEN"].flatMap { $0.isEmpty ? nil : $0 }
    }
}

/// `AppModel.serviceHome` 背后的缓存（2026-12-06 修）：按（仓库路径、模式覆盖）记住建好的那个，任何一样变了才重建；
/// 顺带按根目录缓存 `TASK_SERVER_URL`（面板开着时每 3 秒查一次健康，不值得每次都去读装着凭据的 `.env`）。
///
/// **是个独立的引用盒子，不是 `AppModel` 的存储属性**：视图 body 里读 `model.serviceHome` 时，变的只是
/// 这个盒子里面，`AppModel`（ObservableObject）自己的存储一个字节都不动——读它对 SwiftUI 完全没有副作用。
/// 只在主线程用（`AppModel` 是 `@MainActor`）。
final class ServiceHomeCache {
    typealias Factory = (_ repoRoot: String, _ override: String?) -> any ServiceHome

    private let factory: Factory
    private var current: (repoRoot: String, override: String?, home: any ServiceHome)?
    private var taskURL: (root: String, url: String)?
    /// 建过几次（单测看「输入不变就不重建」）。
    private(set) var builds = 0

    init(factory: @escaping Factory) {
        self.factory = factory
    }

    func home(repoRoot: String, override: String?) -> any ServiceHome {
        if let current, current.repoRoot == repoRoot, current.override == override { return current.home }
        let home = factory(repoRoot, override)
        builds += 1
        current = (repoRoot, override, home)
        return home
    }

    /// `TASK_SERVER_URL`（没配 = 默认地址），按这个家的根目录缓存（和以前按 `settings.repoRoot` 缓存一样）。
    func taskServerURL(of home: any ServiceHome) -> String {
        if let taskURL, taskURL.root == home.layout.rootPath { return taskURL.url }
        let url = home.taskServerURL()
        taskURL = (home.layout.rootPath, url)
        return url
    }

    /// 配置文件刚生成 / 改过（打包模式首启挑了别的端口，2026-12-06）：下次现读。
    func invalidateTaskServerURL() {
        taskURL = nil
    }
}

/// 跑一次 `/bin/launchctl`（同步、阻塞）。单测换成假的。
struct LaunchctlResult: Equatable, Sendable {
    var exitCode: Int32
    var output: String
}

protocol LaunchctlRunner: Sendable {
    func run(_ arguments: [String]) -> LaunchctlResult
}

extension LaunchctlRunner {
    /// `launchctl print gui/<uid>/<label>` 的结论（只读）。
    func lookup(_ label: String, uid: UInt32) -> LaunchdLookup {
        let result = run(LaunchctlCommand.print(label, uid: uid))
        return LaunchdLookup.from(exitCode: result.exitCode, output: result.output)
    }
}

/// 真的跑 `/bin/launchctl`。和 `ProcessServiceCommandRunner` 一样：显式 `PATH`、**先读干管道再等退出**。
/// 起不来（几乎不可能：系统自带的绝对路径）是退出码 -1。
struct ProcessLaunchctlRunner: LaunchctlRunner {
    func run(_ arguments: [String]) -> LaunchctlResult {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: LaunchctlCommand.executable)
        process.arguments = arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = ServiceCommand.controlPATH
        process.environment = environment
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        do {
            try process.run()
        } catch {
            return LaunchctlResult(exitCode: ConsoleProblem.scriptNotRunExitCode, output: error.localizedDescription)
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return LaunchctlResult(exitCode: process.terminationStatus, output: String(data: data, encoding: .utf8) ?? "")
    }
}

/// 跑一条控制命令（同步、阻塞）。单测换成假的。
protocol ServiceCommandRunner: Sendable {
    func run(_ command: ServiceCommand) -> ServiceOutcome
}

/// 仓库模式：配置是 `<仓库>/.env`，启停跑 `scripts/gatewayctl.sh`。就是以前的
/// `PairingSource.readEnv` / `writeRelay` / `GatewayCtl` 挪到一处。
final class RepositoryServiceHome: ServiceHome {
    let mode = ServiceMode.repository
    let layout: ServiceLayout
    private let config: ServiceConfigFile
    private let runner: any ServiceCommandRunner
    /// 只用来 `launchctl print` 看打包模式的同名服务有没有加载（§1.2 的「不抢」）。只读。
    private let launchctl: any LaunchctlRunner
    private let uid: UInt32

    init(repoRoot: String,
         home: URL = FileManager.default.homeDirectoryForCurrentUser,
         runner: any ServiceCommandRunner = ProcessServiceCommandRunner(),
         launchctl: any LaunchctlRunner = ProcessLaunchctlRunner(),
         uid: UInt32 = getuid()) {
        layout = ServiceLayout.repository(root: repoRoot, home: home)
        config = ServiceConfigFile(url: layout.configFile)
        self.runner = runner
        self.launchctl = launchctl
        self.uid = uid
    }

    func read(_ keys: Set<String>) -> [String: String] {
        config.read(keys)
    }

    @discardableResult
    func write(_ changes: [String: String]) throws -> ConfigWriteResult {
        try config.write(changes)
    }

    /// `gatewayctl.sh <action> <service>`。`restart` 那一下要两三秒，绝不能压在主线程上——菜单栏面板会
    /// 整个卡住，而用户刚按完按钮，卡住看起来就像没反应。所以整段挪到 detached 任务里。
    ///
    /// 2026-12-06（§1.2）：`start` 之前先看 Ahoy.app 自带的同一个服务（`com.speech2agent.app.*`）有没有加载着
    /// ——有就不启动（退出码 1，`detail = .foreignOwner`）：两套抢同一个端口，谁也起不好。没加载（这台 Mac
    /// 平时的样子）时和以前一模一样。只在 `start` 时多一次只读的 `launchctl print`。
    func perform(_ action: ServiceAction, _ service: ServiceID) async -> ServiceOutcome {
        guard let command = ServiceCommand.repository(action, service, layout: layout) else {
            // 仓库布局一定有控制脚本；走到这里是布局被换成了别的模式。
            return ServiceOutcome(exitCode: ConsoleProblem.scriptNotRunExitCode, output: "no control script")
        }
        let runner = self.runner
        let launchctl = self.launchctl
        let uid = self.uid
        return await Task.detached(priority: .userInitiated) {
            if action == .start {
                let foreign = ForeignOwner.label(for: service, mode: .repository)
                if launchctl.lookup(foreign, uid: uid).isLoaded,
                   let refusal = BundledControl.foreignOwnerRefusal(foreign) {
                    return refusal
                }
            }
            return runner.run(command)
        }.value
    }
}

/// 真的起进程（原 `GatewayCtl.runBlocking`，2026-09-16）。讲究都在这儿：
///
/// - **只看退出码。** 脚本打印的是「运行中（launchd，登录自启）」这类给人读的中文，改一个字，任何
///   字符串匹配都会静默失效——不报错，只是从此永远显示错的。`output` 只进日志，不参与任何判断。
/// - **不需要 sudo。** `gatewayctl.sh` 操作的是 `gui/$(id -u)/<label>`，用户级 LaunchAgent。
/// - **前提是 App 没沙盒。** `project.yml` 里 macOS target 的 `ENABLE_APP_SANDBOX: NO` /
///   `ENABLE_HARDENED_RUNTIME: NO`。哪天为了上架把这两行改了，这条路当场失效，得改走 XPC / Helper Tool。
struct ProcessServiceCommandRunner: ServiceCommandRunner {
    func run(_ command: ServiceCommand) -> ServiceOutcome {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: command.executable)
        process.arguments = command.arguments
        process.currentDirectoryURL = command.workingDirectory
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = command.path
        process.environment = environment

        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        do {
            try process.run()
        } catch {
            let script = command.displayName
            return ServiceOutcome(
                exitCode: ConsoleProblem.scriptNotRunExitCode,
                output: String(localized: "起不来 \(script)：\(error.localizedDescription)（去设置页确认仓库路径）")
            )
        }
        // **先读干净，再等它退出。** 反过来的话：管道缓冲区（64KB）满了脚本会阻塞在 write 上，而我们
        // 阻塞在 waitUntilExit 上，两边互等，界面永远停在「重启中」。`start` 失败时会 `tail -20` 日志，输出不小。
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return ServiceOutcome(
            exitCode: process.terminationStatus,
            output: String(data: data, encoding: .utf8) ?? ""
        )
    }
}
#endif
