// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 后台服务的家（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1）。
///
/// **钉的是「仓库模式 = 以前的样子，一个字不差」**：下面的字面量路径和命令，是重构前散在
/// `PairingSource` / `ConsoleAPI` / `GatewayConsole` / `AppSettings.gatewayctlPath` / `GatewayCtl` 里的写法。
final class ServiceLayoutTests: XCTestCase {
    private let home = URL(fileURLWithPath: "/Users/someone")

    func testRepositoryLayoutMatchesTodaysPaths() {
        let layout = ServiceLayout.repository(root: "/Users/someone/Projects/speech2agent", home: home)
        XCTAssertEqual(layout.mode, .repository)
        XCTAssertEqual(layout.rootPath, "/Users/someone/Projects/speech2agent")
        // 原 `PairingSource.readEnv` / `writeRelay`
        XCTAssertEqual(layout.configFile.path, "/Users/someone/Projects/speech2agent/.env")
        XCTAssertEqual(layout.configFile, URL(fileURLWithPath: "/Users/someone/Projects/speech2agent").appendingPathComponent(".env"))
        // 原 `AppSettings.gatewayctlPath`
        XCTAssertEqual(layout.controlScript?.path, "/Users/someone/Projects/speech2agent/scripts/gatewayctl.sh")
        // 原 `PairingSource.irohStatusFile`（和 `apps/IrohBridge` 的 `BridgePaths` 约定）
        XCTAssertEqual(layout.irohStatusFile.path, "/Users/someone/Library/Application Support/speech2agent/iroh-status.json")
        XCTAssertEqual(layout.irohKeyFile.path, "/Users/someone/Library/Application Support/speech2agent/iroh.key")
        // 原 `ConsoleProblem.Log`
        XCTAssertEqual(layout.logDirectory.path, "/Users/someone/Library/Logs/speech2agent")
    }

    func testRepositoryLabelsAndLogFiles() {
        let layout = ServiceLayout.repository(root: "/r", home: home)
        XCTAssertEqual(layout.label(.gateway), "com.speech2agent.wsgateway")
        XCTAssertEqual(layout.label(.taskServer), "com.speech2agent.taskserver")
        XCTAssertEqual(layout.label(.remote), "com.speech2agent.irohbridge")
        XCTAssertEqual(layout.logFile(.gateway).path, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.wsgateway.log")
        XCTAssertEqual(layout.logFile(.taskServer).path, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.taskserver.log")
        XCTAssertEqual(layout.logFile(.remote).path, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.irohbridge.log")
    }

    /// 「打开日志」：按布局取的位置和以前 `url(home:)` 的一模一样。
    func testConsoleProblemLogFollowsLayout() {
        let layout = ServiceLayout.repository(root: "/r", home: home)
        for log in [ConsoleProblem.Log.gateway, .taskServer, .remote, .folder] {
            XCTAssertEqual(log.url(in: layout), log.url(home: home), "\(log)")
        }
        XCTAssertEqual(ConsoleProblem.Log.gateway.fileName, "com.speech2agent.wsgateway.log")
        XCTAssertEqual(ConsoleProblem.Log.taskServer.fileName, "com.speech2agent.taskserver.log")
        XCTAssertEqual(ConsoleProblem.Log.remote.fileName, "com.speech2agent.irohbridge.log")
        XCTAssertNil(ConsoleProblem.Log.folder.fileName)
        XCTAssertNil(ConsoleProblem.Log.folder.service)
    }

    /// 本机口令：和 `ConsoleToken.fileURL(repoRoot:taskDBPath:)` 同一个结果（原 `ConsoleAPI.tokenURL`）。
    func testConsoleTokenFileMatchesConsoleToken() {
        let layout = ServiceLayout.repository(root: "/r/x", home: home)
        for db in [nil, "./var/t.db", "/abs/d/t.db", "  ", "~/elsewhere/t.db"] as [String?] {
            XCTAssertEqual(layout.consoleTokenFile(taskDBPath: db), ConsoleToken.fileURL(repoRoot: "/r/x", taskDBPath: db))
            XCTAssertEqual(layout.dataDirectory(taskDBPath: db), ConsoleToken.dataDirectory(repoRoot: "/r/x", taskDBPath: db))
        }
        XCTAssertEqual(layout.consoleTokenFile(taskDBPath: nil).path, "/r/x/data/console_token")
    }

    /// 设置里填什么就是什么：结尾斜杠、相对写法都不规整（和以前逐处拼的结果一样）。
    func testRootIsUsedVerbatim() {
        for root in ["/r/x/", "/r/x", "relative/repo"] {
            let layout = ServiceLayout.repository(root: root, home: home)
            XCTAssertEqual(layout.rootPath, root)
            XCTAssertEqual(layout.configFile, URL(fileURLWithPath: root).appendingPathComponent(".env"))
            XCTAssertEqual(layout.controlScript, URL(fileURLWithPath: root).appendingPathComponent("scripts/gatewayctl.sh"))
        }
    }

    func testBundledLayout() {
        let layout = ServiceLayout.bundled(home: home)
        XCTAssertEqual(layout.mode, .bundled)
        XCTAssertEqual(layout.rootPath, "/Users/someone/Library/Application Support/Ahoy")
        XCTAssertEqual(layout.configFile.path, "/Users/someone/Library/Application Support/Ahoy/.env")
        XCTAssertEqual(layout.irohKeyFile.path, "/Users/someone/Library/Application Support/Ahoy/iroh/iroh.key")
        XCTAssertEqual(layout.irohStatusFile.path, "/Users/someone/Library/Application Support/Ahoy/iroh/iroh-status.json")
        XCTAssertEqual(layout.logDirectory.path, "/Users/someone/Library/Logs/speech2agent")
        XCTAssertNil(layout.controlScript)
        XCTAssertEqual(layout.label(.gateway), "com.speech2agent.app.wsgateway")
        XCTAssertEqual(layout.label(.taskServer), "com.speech2agent.app.taskserver")
        XCTAssertEqual(layout.label(.remote), "com.speech2agent.app.irohbridge")
        XCTAssertEqual(layout.logFile(.gateway).lastPathComponent, "com.speech2agent.app.wsgateway.log")
        XCTAssertEqual(layout.consoleTokenFile(taskDBPath: "./data/tasks.db").path,
                       "/Users/someone/Library/Application Support/Ahoy/data/console_token")
        XCTAssertNil(ServiceCommand.repository(.status, .gateway, layout: layout))
    }

    func testServiceRawValuesAreGatewayctlArguments() {
        XCTAssertEqual(ServiceID.allCases.map(\.rawValue), ["ws", "task", "iroh"])
        XCTAssertEqual(ServiceAction.allCases.map(\.rawValue), ["start", "stop", "restart", "status"])
        for action in GatewayConsole.Action.allCases {
            XCTAssertEqual(ServiceAction(action).rawValue, action.rawValue)
        }
    }

    func testTaskServerDefaultURLUnchanged() {
        XCTAssertEqual(ServiceLayout.defaultTaskServerURL, "http://127.0.0.1:8091")
    }
}

/// 仓库模式跑的命令：和以前的 `GatewayCtl.runBlocking` 一字不差。
final class ServiceCommandTests: XCTestCase {
    private let layout = ServiceLayout.repository(root: "/Users/someone/Projects/speech2agent",
                                                  home: URL(fileURLWithPath: "/Users/someone"))

    private func command(_ action: ServiceAction, _ service: ServiceID) throws -> ServiceCommand {
        try XCTUnwrap(ServiceCommand.repository(action, service, layout: layout))
    }

    func testCommandShape() throws {
        let c = try command(.status, .gateway)
        XCTAssertEqual(c.executable, "/bin/bash")
        XCTAssertEqual(c.arguments, ["/Users/someone/Projects/speech2agent/scripts/gatewayctl.sh", "status", "ws"])
        XCTAssertEqual(c.workingDirectory, URL(fileURLWithPath: "/Users/someone/Projects/speech2agent"))
        XCTAssertEqual(c.path, "/usr/bin:/bin:/usr/sbin:/sbin")
        XCTAssertEqual(c.displayName, "/Users/someone/Projects/speech2agent/scripts/gatewayctl.sh")
    }

    /// 迁过来的五处调用各自跑的那条（`AppModel` 的 controlGateway / restartTaskServer / queryGatewayStatus /
    /// controlIroh / saveRelay）。
    func testMigratedCallSites() throws {
        let script = "/Users/someone/Projects/speech2agent/scripts/gatewayctl.sh"
        XCTAssertEqual(try command(.start, .gateway).arguments, [script, "start", "ws"])
        XCTAssertEqual(try command(.stop, .gateway).arguments, [script, "stop", "ws"])
        XCTAssertEqual(try command(.restart, .gateway).arguments, [script, "restart", "ws"])
        XCTAssertEqual(try command(.restart, .taskServer).arguments, [script, "restart", "task"])
        XCTAssertEqual(try command(.status, .gateway).arguments, [script, "status", "ws"])
        XCTAssertEqual(try command(.start, .remote).arguments, [script, "start", "iroh"])
        XCTAssertEqual(try command(.stop, .remote).arguments, [script, "stop", "iroh"])
        XCTAssertEqual(try command(.restart, .remote).arguments, [script, "restart", "iroh"])
    }
}

final class ServiceModeChoiceTests: XCTestCase {
    func testResolve() {
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, hasRuntimeManifest: false), .repository)
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, hasRuntimeManifest: true), .bundled)
        XCTAssertEqual(ServiceModeChoice.resolve(override: "repository", hasRuntimeManifest: true), .repository)
        XCTAssertEqual(ServiceModeChoice.resolve(override: "repository", hasRuntimeManifest: false), .repository)
        // 只认「仓库模式」这一个覆盖；别的值（包括 "bundled"）不能把没有运行时的包拧成打包模式。
        XCTAssertEqual(ServiceModeChoice.resolve(override: "bundled", hasRuntimeManifest: false), .repository)
        XCTAssertEqual(ServiceModeChoice.resolve(override: "auto", hasRuntimeManifest: true), .bundled)
        XCTAssertEqual(ServiceModeChoice.resolve(override: "", hasRuntimeManifest: true), .bundled)
    }

    func testManifestLocation() {
        let resources = URL(fileURLWithPath: "/Applications/Ahoy.app/Contents/Resources")
        XCTAssertEqual(ServiceModeChoice.manifestURL(resources: resources).path,
                       "/Applications/Ahoy.app/Contents/Resources/ahoy-runtime/ahoy-runtime.json")
        XCTAssertEqual(ServiceModeChoice.overrideKey, "serviceMode")
    }

    /// 测试 bundle（和任何 Debug 包一样）没有运行时清单。
    func testTestBundleHasNoManifest() {
        let resources = Bundle(for: Self.self).resourceURL!
        XCTAssertFalse(FileManager.default.fileExists(atPath: ServiceModeChoice.manifestURL(resources: resources).path))
    }
}

/// 假的命令执行器：只记下跑了什么。
private final class RecordingRunner: ServiceCommandRunner, @unchecked Sendable {
    private let lock = NSLock()
    private var commands: [ServiceCommand] = []
    let exitCode: Int32

    init(exitCode: Int32 = 0) { self.exitCode = exitCode }

    func run(_ command: ServiceCommand) -> ServiceOutcome {
        lock.lock(); defer { lock.unlock() }
        commands.append(command)
        return ServiceOutcome(exitCode: exitCode, output: "ok\n")
    }

    var recorded: [ServiceCommand] {
        lock.lock(); defer { lock.unlock() }
        return commands
    }
}

final class RepositoryServiceHomeTests: XCTestCase {
    private var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("svc-home-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    private func writeEnv(_ text: String) throws {
        try Data(text.utf8).write(to: dir.appendingPathComponent(".env"))
    }

    func testPerformRunsGatewayctlThroughRunner() async {
        let runner = RecordingRunner(exitCode: 3)
        let home = RepositoryServiceHome(repoRoot: dir.path, home: URL(fileURLWithPath: "/Users/someone"), runner: runner)
        XCTAssertEqual(home.mode, .repository)
        let outcome = await home.perform(.restart, .taskServer)
        XCTAssertEqual(outcome, ServiceOutcome(exitCode: 3, output: "ok\n"))
        XCTAssertNil(outcome.detail)
        XCTAssertEqual(runner.recorded.map(\.arguments), [[dir.appendingPathComponent("scripts/gatewayctl.sh").path, "restart", "task"]])
        XCTAssertEqual(runner.recorded.first?.workingDirectory, URL(fileURLWithPath: dir.path))
    }

    func testReadsOnlyRequestedKeys() throws {
        try writeEnv("WS_PORT=9000\nWS_AUTH_TOKEN=secret\nVOLC_ACCESS_TOKEN=other\n")
        let home = RepositoryServiceHome(repoRoot: dir.path, runner: RecordingRunner())
        XCTAssertEqual(home.read(["WS_PORT"]), ["WS_PORT": "9000"])
        XCTAssertEqual(home.gatewayToken(), "secret")
    }

    func testMissingEnvIsEmpty() {
        let home = RepositoryServiceHome(repoRoot: dir.path, runner: RecordingRunner())
        XCTAssertEqual(home.read(["WS_PORT"]), [:])
        XCTAssertNil(home.gatewayToken())
        XCTAssertEqual(home.taskServerURL(), "http://127.0.0.1:8091")
        XCTAssertEqual(home.consoleTokenFile(), ConsoleToken.fileURL(repoRoot: dir.path, taskDBPath: nil))
        XCTAssertThrowsError(try home.write(["IROH_RELAY_URL": ""])) { XCTAssertEqual($0 as? ConfigWriteError, .noFile) }
    }

    /// 原 `AppModel.taskServerURL`：空值当没配。
    func testTaskServerURLAndTokenPath() throws {
        try writeEnv("TASK_SERVER_URL=\nTASK_DB_PATH=./var/t.db\n")
        let home = RepositoryServiceHome(repoRoot: dir.path, runner: RecordingRunner())
        XCTAssertEqual(home.taskServerURL(), "http://127.0.0.1:8091")
        XCTAssertEqual(home.consoleTokenFile(), ConsoleToken.fileURL(repoRoot: dir.path, taskDBPath: "./var/t.db"))
        try writeEnv("TASK_SERVER_URL=http://127.0.0.1:9191\n")
        XCTAssertEqual(home.taskServerURL(), "http://127.0.0.1:9191")
        XCTAssertEqual(home.consoleTokenFile(), ConsoleToken.fileURL(repoRoot: dir.path, taskDBPath: nil))
    }

    /// 中转地址保存走的那条：只动 `IROH_RELAY_URL` 一行。
    func testWriteGoesThroughConfigFile() throws {
        try writeEnv("# mine\nWS_AUTH_TOKEN=s\nIROH_RELAY_URL=https://old\n")
        let home = RepositoryServiceHome(repoRoot: dir.path, runner: RecordingRunner())
        XCTAssertEqual(try home.write(["IROH_RELAY_URL": "https://new.example"]), .written)
        XCTAssertEqual(try String(contentsOf: dir.appendingPathComponent(".env"), encoding: .utf8),
                       "# mine\nWS_AUTH_TOKEN=s\nIROH_RELAY_URL=https://new.example\n")
        XCTAssertEqual(try home.write(["IROH_RELAY_URL": "https://new.example"]), .unchanged)
    }
}

/// `AppModel.serviceHome` 背后的缓存（2026-12-06 真机回归后补）：输入不变就一直是同一个实例、不重建，
/// 视图 body 每次读都不该有任何变化；仓库路径 / 模式覆盖变了才重建。
final class ServiceHomeCacheTests: XCTestCase {
    func testSameInputsReturnSameInstanceWithoutRebuilding() {
        let cache = ServiceHomeCache { root, _ in RepositoryServiceHome(repoRoot: root, runner: RecordingRunner()) }
        let first = cache.home(repoRoot: "/r/x", override: nil)
        for _ in 0..<100 {
            XCTAssertTrue(cache.home(repoRoot: "/r/x", override: nil) as AnyObject === first as AnyObject)
        }
        XCTAssertEqual(cache.builds, 1)
        let other = cache.home(repoRoot: "/r/y", override: nil)
        XCTAssertFalse(other as AnyObject === first as AnyObject)
        XCTAssertEqual(other.layout.rootPath, "/r/y")
        _ = cache.home(repoRoot: "/r/y", override: "repository")
        XCTAssertEqual(cache.builds, 3)
        _ = cache.home(repoRoot: "/r/y", override: "repository")
        XCTAssertEqual(cache.builds, 3)
    }

    func testTaskServerURLCachedPerRoot() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("svc-cache-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        try Data("TASK_SERVER_URL=http://127.0.0.1:9191\n".utf8).write(to: dir.appendingPathComponent(".env"))
        let cache = ServiceHomeCache { root, _ in RepositoryServiceHome(repoRoot: root, runner: RecordingRunner()) }
        let home = cache.home(repoRoot: dir.path, override: nil)
        XCTAssertEqual(cache.taskServerURL(of: home), "http://127.0.0.1:9191")
        // 和以前一样按根目录缓存：文件改了，同一个根不重读。
        try Data("TASK_SERVER_URL=http://127.0.0.1:1\n".utf8).write(to: dir.appendingPathComponent(".env"))
        XCTAssertEqual(cache.taskServerURL(of: home), "http://127.0.0.1:9191")
        let empty = cache.home(repoRoot: "/nonexistent-\(UUID().uuidString)", override: nil)
        XCTAssertEqual(cache.taskServerURL(of: empty), "http://127.0.0.1:8091")
    }
}

/// 本机管理接口（允许的文件夹、手机访问申请）用的地址和口令文件，和重构前逐字相同。
/// 下面的 `legacy*` 是重构前 `AppModel.taskServerURL` / `ConsoleAPI.tokenURL` / `PairingSource.readEnv` 的原样抄写。
final class ConsoleEndpointParityTests: XCTestCase {
    private func legacyReadEnv(repoRoot: String, keys: Set<String>) -> [String: String] {
        let url = URL(fileURLWithPath: repoRoot).appendingPathComponent(".env")
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return [:] }
        return DotEnv.values(in: text, keys: keys)
    }

    private func legacyTokenURL(repoRoot: String) -> URL {
        let env = legacyReadEnv(repoRoot: repoRoot, keys: ["TASK_DB_PATH"])
        return ConsoleToken.fileURL(repoRoot: repoRoot, taskDBPath: env["TASK_DB_PATH"])
    }

    private func legacyTaskServerURL(repoRoot: String) -> String {
        let env = legacyReadEnv(repoRoot: repoRoot, keys: ["TASK_SERVER_URL"])
        return env["TASK_SERVER_URL"].flatMap { $0.isEmpty ? nil : $0 } ?? "http://127.0.0.1:8091"
    }

    func testTokenAndBaseURLMatchPreRefactor() throws {
        let base = FileManager.default.temporaryDirectory.appendingPathComponent("svc-parity-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: base) }
        let envs = [
            nil,
            "",
            "TASK_DB_PATH=./data/tasks.db\n",
            "TASK_DB_PATH=data/tasks.db\nTASK_SERVER_URL=\n",
            "TASK_DB_PATH=./var/db/t.db\nTASK_SERVER_URL=http://127.0.0.1:8091/\n",
            "TASK_DB_PATH=../elsewhere/t.db\n",
            "TASK_DB_PATH=/abs/dir/t.db\nTASK_SERVER_URL=http://localhost:9000\n",
            "TASK_DB_PATH=~/x/t.db\n",
            "export TASK_DB_PATH=\"./quoted/t.db\"\n",
        ] as [String?]
        for (i, env) in envs.enumerated() {
            let dir = base.appendingPathComponent("r\(i)", isDirectory: true)
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            if let env { try Data(env.utf8).write(to: dir.appendingPathComponent(".env")) }
            for root in [dir.path, dir.path + "/"] {
                let home = RepositoryServiceHome(repoRoot: root, runner: RecordingRunner())
                XCTAssertEqual(home.consoleTokenFile(), legacyTokenURL(repoRoot: root), "env #\(i) root \(root)")
                XCTAssertEqual(home.consoleTokenFile().path, legacyTokenURL(repoRoot: root).path)
                XCTAssertEqual(home.taskServerURL(), legacyTaskServerURL(repoRoot: root), "env #\(i)")
            }
        }
    }
}

final class ConsoleRequestTraceTests: XCTestCase {
    func testEndpointHidesIDs() {
        XCTAssertEqual(ConsoleRequestTrace.endpoint("projects/access-requests"), "projects/access-requests")
        XCTAssertEqual(ConsoleRequestTrace.endpoint("projects/access-requests/ar_9f3A/resolve"), "projects/access-requests/*/resolve")
        XCTAssertEqual(ConsoleRequestTrace.endpoint("allowed-dirs/check"), "allowed-dirs/check")
    }

    func testPollingLogsOnlyOnChangeActionsAlways() {
        var trace = ConsoleRequestTrace()
        XCTAssertEqual(trace.note(method: "GET", path: "projects/access-requests", result: .status(200, code: nil)),
                       "本机管理接口 GET projects/access-requests → HTTP 200")
        XCTAssertNil(trace.note(method: "GET", path: "projects/access-requests", result: .status(200, code: nil)))
        XCTAssertEqual(trace.note(method: "GET", path: "projects/access-requests", result: .noToken(fileExists: false)),
                       "本机管理接口 GET projects/access-requests → 口令文件不在")
        XCTAssertNil(trace.note(method: "GET", path: "projects/access-requests", result: .noToken(fileExists: false)))
        XCTAssertNotNil(trace.note(method: "POST", path: "allowed-dirs", result: .status(200, code: nil)))
        XCTAssertEqual(trace.note(method: "POST", path: "allowed-dirs", result: .status(409, code: "needs_confirm")),
                       "本机管理接口 POST allowed-dirs → HTTP 409（needs_confirm）")
        XCTAssertEqual(trace.note(method: "GET", path: "allowed-dirs", result: .unreachable), "本机管理接口 GET allowed-dirs → 连不上")
    }
}
