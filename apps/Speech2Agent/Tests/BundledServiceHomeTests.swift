// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 打包模式的控制器和首启（2026-12-06，WP7），以及仓库模式那一道「不抢」。SMAppService / launchctl 全是假的
/// （`FakeRegistry` / `FakeLaunchctl`，在 `BundledServiceTests.swift`），家目录是临时目录。
final class BundledServiceHomeTests: XCTestCase {
    private var home: URL!
    private var registry: FakeRegistry!
    private var launchctl: FakeLaunchctl!
    private var busy: Set<Int> = []
    private var bundleIDs: [String: String] = [:]
    private let bundleID = "io.github.miunoo.ahoy.mac"

    override func setUpWithError() throws {
        home = FileManager.default.temporaryDirectory.appendingPathComponent("bundled-home-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        registry = FakeRegistry()
        launchctl = FakeLaunchctl()
        busy = []
        bundleIDs = [:]
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: home)
    }

    private func make(bundlePath: String = "/Applications/Ahoy.app") -> BundledServiceHome {
        let busy = self.busy
        let ids = self.bundleIDs
        let env = BundledServiceEnvironment(
            registry: registry, launchctl: launchctl, uid: 501,
            sleep: { _ in },
            bundleIdentifier: { ids[$0] },
            busyPorts: { ports in busy.intersection(ports) },
            randomToken: { "TOKEN-123" }
        )
        return BundledServiceHome(bundlePath: bundlePath, bundleIdentifier: bundleID, manifest: nil, home: home, environment: env)
    }

    private var root: URL { home.appendingPathComponent("Library/Application Support/Ahoy", isDirectory: true) }

    private func writeConfig(_ text: String = "WS_AUTH_TOKEN=t\nWS_PORT=8092\n") throws {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try Data(text.utf8).write(to: root.appendingPathComponent(".env"))
    }

    private let ws = "com.speech2agent.app.wsgateway"
    private var wsPlist: String { ws + ".plist" }
    private let running = LaunchdJob(state: "running", pid: 4242)

    // ── 端口被别人占了（2026-12-07）────────────────────────

    private let task = "com.speech2agent.app.taskserver"
    private var taskPlist: String { task + ".plist" }
    private let fullConfig = "# mine\nWS_HOST=0.0.0.0\nWS_PORT=8092\nWS_AUTH_TOKEN=secret-token\nTASK_SERVER_HOST=127.0.0.1\n"
        + "TASK_SERVER_PORT=8091\nTASK_SERVER_URL=http://127.0.0.1:8091\nEXTRA=keep me\n"

    /// 自己这份注册着、launchd 说没在跑（反复被拉起）、端口被占：是别人。只读，一条改状态的命令都没有。
    func testTaskPortObservationSeesForeignResponder() async throws {
        try writeConfig(fullConfig)
        registry.set(taskPlist, .enabled)
        launchctl.set(task, [LaunchdJob(state: "spawn scheduled", lastExitCode: "1")])
        busy = [8091]
        let observation = await make().taskPortObservation(busy: false)
        XCTAssertEqual(observation, TaskPortRepair.Observation(mode: .bundled, registration: .enabled, ownRunning: false, portBusy: true))
        XCTAssertTrue(observation.foreignResponder)
        XCTAssertEqual(launchctl.mutating, [])
        XCTAssertEqual(registry.recorded, [])
    }

    func testTaskPortObservationLeavesHealthyAndStoppedServicesAlone() async throws {
        try writeConfig(fullConfig)
        busy = [8091]
        // 在跑：端口是它自己占的，不去试。
        registry.set(taskPlist, .enabled)
        launchctl.set(task, [running])
        var observation = await make().taskPortObservation(busy: false)
        XCTAssertEqual(observation.ownRunning, true)
        XCTAssertFalse(observation.foreignResponder)
        // 用户停掉的（注销了）。
        registry.set(taskPlist, .notRegistered)
        observation = await make().taskPortObservation(busy: false)
        XCTAssertFalse(observation.foreignResponder)
        // App 自己正在重启它。
        registry.set(taskPlist, .enabled)
        launchctl.set(task, [LaunchdJob(state: "not running")])
        observation = await make().taskPortObservation(busy: true)
        XCTAssertFalse(observation.foreignResponder)
        // 没在跑、端口空着：别的原因。
        busy = []
        observation = await make().taskPortObservation(busy: false)
        XCTAssertEqual(observation.ownRunning, false)
        XCTAssertFalse(observation.foreignResponder)
    }

    /// 仓库模式的任务服务加载着：不换端口（两种模式不抢，§1.2）。
    func testTaskPortObservationDefersToScriptAgent() async throws {
        try writeConfig(fullConfig)
        registry.set(taskPlist, .enabled)
        launchctl.set(task, [LaunchdJob(state: "not running")])
        launchctl.set("com.speech2agent.taskserver", [running])
        busy = [8091]
        let observation = await make().taskPortObservation(busy: false)
        XCTAssertTrue(observation.scriptAgentLoaded)
        XCTAssertFalse(observation.foreignResponder)
    }

    /// 换端口只改那两行：口令、网关端口、别的行、注释原样；不重启、不注册任何东西（那是 `AppModel` 的事）。
    func testRepairTaskPortRewritesOnlyTheTaskKeys() async throws {
        try writeConfig(fullConfig)
        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [running])
        busy = [8091]
        let home = make()
        let result = await home.repairTaskPort()
        guard case .changed(let from, let to, let plan) = result else { return XCTFail("\(result)") }
        XCTAssertEqual(from, 8091)
        XCTAssertEqual(to, 18091)
        XCTAssertEqual(plan.restarts, [.gateway, .taskServer])
        XCTAssertFalse(plan.repairPhones)
        let text = try String(contentsOf: root.appendingPathComponent(".env"), encoding: .utf8)
        XCTAssertEqual(text, fullConfig
            .replacingOccurrences(of: "TASK_SERVER_PORT=8091", with: "TASK_SERVER_PORT=18091")
            .replacingOccurrences(of: "TASK_SERVER_URL=http://127.0.0.1:8091", with: "TASK_SERVER_URL=http://127.0.0.1:18091"))
        XCTAssertEqual(home.taskServerURL(), "http://127.0.0.1:18091")
        XCTAssertEqual(launchctl.mutating, [])
        XCTAssertEqual(registry.recorded, [])
    }

    func testRepairTaskPortGivesUpWhenEveryCandidateIsBusy() async throws {
        try writeConfig(fullConfig)
        busy = [8091, 18091, 28091]
        let result = await make().repairTaskPort()
        XCTAssertEqual(result, .noFreePort(current: 8091))
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent(".env"), encoding: .utf8), fullConfig)
    }

    /// 网关起不来、它的端口被别人占着：`start` 说得出原因（指向「高级设置…」），而且**不换端口**。
    func testStartReportsPortTakenForGateway() async throws {
        try writeConfig(fullConfig)
        launchctl.set(ws, [LaunchdJob(state: "spawn scheduled", lastExitCode: "1")])
        busy = [8092]
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertEqual(outcome.detail, .portTaken(8092))
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent(".env"), encoding: .utf8), fullConfig)
        XCTAssertTrue(ServiceDetail.portTaken(8092).userText.contains("8092"))
    }

    func testPortConflictOnlyWhenOwnServiceIsDown() async throws {
        try writeConfig(fullConfig)
        busy = [8092, 8091]
        launchctl.set(ws, [running])
        var port = await make().portConflict(.gateway)
        XCTAssertNil(port)
        launchctl.set(ws, [LaunchdJob(state: "not running")])
        port = await make().portConflict(.gateway)
        XCTAssertEqual(port, 8092)
        port = await make().portConflict(.taskServer)
        XCTAssertEqual(port, 8091)
        port = await make().portConflict(.remote)
        XCTAssertNil(port)
    }

    // ── start ─────────────────────────────────────────────

    func testStartRegistersAndWaitsUntilRunning() async throws {
        try writeConfig()
        launchctl.set(ws, [nil, nil, running])
        let home = make()
        let outcome = await home.perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 0, outcome.output)
        XCTAssertNil(outcome.detail)
        XCTAssertEqual(registry.recorded, ["register \(wsPlist)"])
        XCTAssertEqual(launchctl.mutating, [])
        // 看过另一种模式的同一个服务（不抢）。
        XCTAssertTrue(launchctl.recorded.contains(["print", "gui/501/com.speech2agent.wsgateway"]))
        XCTAssertEqual(home.readState()?.registeredBundlePath, "/Applications/Ahoy.app")
    }

    func testStartAlreadyRunningDoesNothing() async throws {
        try writeConfig()
        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [running])
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 0)
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(launchctl.mutating, [])
    }

    /// 注册着、加载着、没在跑：`kickstart`（不带 -k）。
    func testStartKickstartsLoadedButStopped() async throws {
        try writeConfig()
        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [LaunchdJob(state: "not running"), running])
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 0)
        XCTAssertEqual(launchctl.mutating, [["kickstart", "gui/501/\(ws)"]])
    }

    func testStartReportsFailureWhenItNeverRuns() async throws {
        try writeConfig()
        launchctl.set(ws, [LaunchdJob(state: "not running", lastExitCode: "78")])
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertTrue(outcome.output.contains("78"))
    }

    /// 仓库模式的同一个服务加载着：不注册、不抢（§1.2）。
    func testStartRefusesWhileScriptAgentIsLoaded() async throws {
        try writeConfig()
        launchctl.set("com.speech2agent.wsgateway", [running])
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertEqual(outcome.detail, .foreignOwner("com.speech2agent.wsgateway"))
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(launchctl.mutating, [])
    }

    func testStartRefusesWithoutConfig() async {
        let outcome = await make().perform(.start, .taskServer)
        XCTAssertEqual(outcome.detail, .notConfigured)
        XCTAssertEqual(registry.recorded, [])
    }

    func testStartNeedsApproval() async throws {
        try writeConfig()
        registry.set(wsPlist, .requiresApproval)
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertEqual(outcome.detail, .requiresApproval)
        XCTAssertEqual(registry.recorded, [])
    }

    func testRegisterDeniedByUser() async throws {
        try writeConfig()
        registry.registerResult = .requiresApproval
        let outcome = await make().perform(.start, .gateway)
        XCTAssertEqual(outcome.detail, .requiresApproval)
    }

    /// §2.5：被随机化路径 / 不在「应用程序」/ 另一份登记过 → 不注册，连 launchctl 都不碰。
    func testLocationEnforcement() async throws {
        try writeConfig()
        let translocated = await make(bundlePath: "/private/var/folders/xy/T/AppTranslocation/ABCD/d/Ahoy.app").perform(.start, .gateway)
        XCTAssertEqual(translocated.detail, .translocated)
        let downloads = await make(bundlePath: home.appendingPathComponent("Downloads/Ahoy.app").path).perform(.start, .gateway)
        XCTAssertEqual(downloads.detail, .notInApplications)
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(launchctl.recorded, [])

        // 另一份在 ~/Applications 注册过、那一份还在、bundle id 一样：这一份是第二份。
        let other = home.appendingPathComponent("Applications/Ahoy.app", isDirectory: true)
        try FileManager.default.createDirectory(at: other, withIntermediateDirectories: true)
        bundleIDs[other.path] = bundleID
        try make(bundlePath: other.path).writeState(ServiceState(registeredBundlePath: other.path, setupCompleted: true))
        let second = await make().perform(.start, .gateway)
        XCTAssertEqual(second.detail, .wrongCopy(other.path))
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(make().location(), .otherCopy(other.path))
        // 那一份删了：这一份是挪过来的。
        try FileManager.default.removeItem(at: other)
        XCTAssertEqual(make().location(), .moved(from: other.path))
    }

    // ── stop ──────────────────────────────────────────────

    /// 停止 = 注销（之后登录也不会再起），等进程没了才退 0。不用 `launchctl disable`。
    func testStopUnregistersAndWaits() async {
        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [LaunchdJob(state: "SIGTERMed"), LaunchdJob(state: "SIGTERMed"), nil])
        let outcome = await make().perform(.stop, .gateway)
        XCTAssertEqual(outcome.exitCode, 0, outcome.output)
        XCTAssertEqual(registry.recorded, ["unregister \(wsPlist)"])
        XCTAssertEqual(registry.status(wsPlist), .notRegistered)
        XCTAssertEqual(launchctl.mutating, [])
    }

    /// 注销之后进程赖着不走：一半时间过了 `bootout` 兜底，到 10 秒还在就退 1。
    func testStopFallsBackToBootoutThenFails() async {
        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [running])
        let outcome = await make().perform(.stop, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertEqual(launchctl.mutating, [["bootout", "gui/501/\(ws)"]])
    }

    func testStopWhenAlreadyOff() async {
        let outcome = await make().perform(.stop, .remote)
        XCTAssertEqual(outcome.exitCode, 0)
        XCTAssertEqual(registry.recorded, [])
    }

    // ── restart / status ─────────────────────────────────

    func testRestart() async {
        let off = await make().perform(.restart, .taskServer)
        XCTAssertEqual(off.exitCode, 1)
        XCTAssertEqual(off.detail, .notRegistered)
        XCTAssertEqual(launchctl.mutating, [])

        registry.set("com.speech2agent.app.taskserver.plist", .enabled)
        let on = await make().perform(.restart, .taskServer)
        XCTAssertEqual(on.exitCode, 0)
        XCTAssertEqual(launchctl.mutating, [["kickstart", "-k", "gui/501/com.speech2agent.app.taskserver"]])

        launchctl.kickstartExitCode = 113
        let gone = await make().perform(.restart, .taskServer)
        XCTAssertEqual(gone.exitCode, 113)
        XCTAssertEqual(gone.detail, .notRegistered)
    }

    func testStatus() async {
        let off = await make().perform(.status, .gateway)
        XCTAssertEqual(off.exitCode, 1)
        XCTAssertEqual(off.detail, .notRegistered)
        // 没注册时不 fork launchctl。
        XCTAssertEqual(launchctl.recorded, [])

        registry.set(wsPlist, .enabled)
        launchctl.set(ws, [running])
        let on = await make().perform(.status, .gateway)
        XCTAssertEqual(on.exitCode, 0)
        launchctl.set(ws, [LaunchdJob(state: "not running")])
        let down = await make().perform(.status, .gateway)
        XCTAssertEqual(down.exitCode, 1)
        XCTAssertEqual(launchctl.mutating, [])
    }

    // ── 配置 ─────────────────────────────────────────────

    func testConfigLivesInApplicationSupport() throws {
        let home = make()
        XCTAssertEqual(home.layout.configFile.path, root.appendingPathComponent(".env").path)
        XCTAssertThrowsError(try home.write(["IROH_RELAY_URL": ""])) { XCTAssertEqual($0 as? ConfigWriteError, .noFile) }
        try writeConfig("# mine\nWS_AUTH_TOKEN=abc\nWS_PORT=18092\n")
        XCTAssertEqual(home.gatewayToken(), "abc")
        XCTAssertEqual(OwnConnectionTarget.from(config: home.read(OwnConnectionTarget.keys)),
                       OwnConnectionTarget(url: "ws://127.0.0.1:18092", token: "abc"))
        XCTAssertEqual(try home.write(["IROH_RELAY_URL": "https://r.example"]), .written)
        XCTAssertEqual(try String(contentsOf: home.layout.configFile, encoding: .utf8),
                       "# mine\nWS_AUTH_TOKEN=abc\nWS_PORT=18092\nIROH_RELAY_URL=https://r.example\n")
    }

    // ── 首启 ─────────────────────────────────────────────

    /// 全新的 Mac：生成配置（0600，目录 0700，口令随机、端口避开被占的），注册三个服务，记下「走完了」。
    func testFirstRunCreatesConfigAndRegisters() async throws {
        busy = [8092]
        registry.onRegister = { [launchctl, running] plist in
            launchctl?.set(String(plist.dropLast(".plist".count)), [running])
        }
        let home = make()
        let report = await home.prepare(settingsRepoRoot: self.home.appendingPathComponent("no-repo").path)
        XCTAssertNil(report.plan.blocker)
        XCTAssertTrue(report.configCreated)
        let text = try String(contentsOf: home.layout.configFile, encoding: .utf8)
        XCTAssertTrue(text.hasPrefix(ServiceConfigSchema.header))
        XCTAssertTrue(text.contains("WS_AUTH_TOKEN=TOKEN-123\n"))
        XCTAssertTrue(text.contains("WS_PORT=18092\n"))
        XCTAssertTrue(text.contains("TASK_SERVER_PORT=8091\n"))
        XCTAssertTrue(text.contains("WS_HOST=0.0.0.0\n"))
        XCTAssertEqual(ServiceConfigFile.currentMode(of: home.layout.configFile), 0o600)
        XCTAssertEqual(ServiceConfigFile.currentMode(of: root), 0o700)
        XCTAssertEqual(registry.recorded, [
            "register com.speech2agent.app.taskserver.plist",
            "register com.speech2agent.app.wsgateway.plist",
            "register com.speech2agent.app.irohbridge.plist",
        ])
        XCTAssertEqual(ServiceID.allCases.map { report.outcomes[$0]?.exitCode }, [0, 0, 0])
        XCTAssertEqual(home.readState(), ServiceState(registeredBundlePath: "/Applications/Ahoy.app", setupCompleted: true))
        XCTAssertEqual(ServiceConfigFile.currentMode(of: home.stateFile), 0o600)
        XCTAssertEqual(report.facts.registration, .enabled)
        XCTAssertTrue(report.facts.configExists)
        XCTAssertEqual(report.progress.step, .servicesHealthy)
        XCTAssertEqual(launchctl.mutating, [])

        // 再来一次（下次启动）：什么都不注册。
        let again = await home.prepare(settingsRepoRoot: nil)
        XCTAssertEqual(again.plan, FirstRunPlan())
        XCTAssertEqual(registry.recorded.count, 3)
        XCTAssertFalse(again.configCreated)
    }

    private var allPlists: [String] {
        ["com.speech2agent.app.taskserver.plist", "com.speech2agent.app.wsgateway.plist", "com.speech2agent.app.irohbridge.plist"]
    }

    /// 真机日志（2026-12-07）：全新账号上 SMAppService 对三个从没注册过的服务都报 `.notFound`，plist 明明在包里。
    /// 以前当成「包里没有 plist」退 -1、一个都不注册；现在照常注册。
    func testFirstRunRegistersWhenSMAppServiceSaysNotFound() async throws {
        registry.plistInBundle = true
        for plist in allPlists { registry.set(plist, .notFound) }
        registry.onRegister = { [launchctl, running] plist in
            launchctl?.set(String(plist.dropLast(".plist".count)), [running])
        }
        let home = make()
        let report = await home.prepare(settingsRepoRoot: nil)
        XCTAssertTrue(report.configCreated)
        XCTAssertEqual(registry.recorded, allPlists.map { "register \($0)" })
        XCTAssertEqual(ServiceID.allCases.map { report.outcomes[$0]?.exitCode }, [0, 0, 0])
        XCTAssertEqual(report.facts.registration, .enabled)
        XCTAssertEqual(report.progress.step, .servicesHealthy)
        XCTAssertEqual(home.readState()?.setupCompleted, true)
    }

    /// plist 在包里、`register()` 抛了错：报那个真错（退出码 1），不说「包里没有 plist」，清单也不出「安装不完整」。
    func testRegisterErrorIsReportedAsItIs() async throws {
        try writeConfig()
        registry.plistInBundle = true
        for plist in allPlists { registry.set(plist, .notFound) }
        let text = "SMAppServiceErrorDomain 1: Operation not permitted"
        registry.registerResult = BundledControl.classifyRegister(
            errorCode: 1, errorText: text,
            statusAfter: BundledControl.resolveRegistration(reported: .notFound, plistInBundle: true))
        let home = make()
        let outcome = await home.perform(.start, .gateway)
        XCTAssertEqual(registry.recorded, ["register \(wsPlist)"])
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertTrue(outcome.output.contains(text), outcome.output)
        XCTAssertFalse(outcome.output.contains("包里没有"), outcome.output)

        let report = await home.prepare(settingsRepoRoot: nil)
        XCTAssertEqual(report.facts.registration, .notRegistered)
        XCTAssertEqual(report.progress.step, .createServices)
        XCTAssertNotEqual(home.readState()?.setupCompleted, true)
    }

    /// plist 文件真的不在包里：才是包坏了——不注册，退 -1，清单出「安装不完整」。
    func testMissingPlistFileIsABrokenInstall() async throws {
        registry.plistInBundle = false
        for plist in allPlists { registry.set(plist, .notFound) }
        let home = make()
        let report = await home.prepare(settingsRepoRoot: nil)
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(ServiceID.allCases.map { report.outcomes[$0]?.exitCode },
                       Array(repeating: ConsoleProblem.scriptNotRunExitCode, count: 3))
        XCTAssertEqual(report.facts.registration, .notFound)
        XCTAssertEqual(SetupChecklist.card(SetupChecklist.Input(base: report.facts)), .special(.brokenInstall))
        let status = await home.perform(.status, .gateway)
        XCTAssertEqual(status.exitCode, ConsoleProblem.scriptNotRunExitCode)
    }

    /// 这台 Mac 上有脚本装的老服务（8091/8092 被它们占着）：不生成配置、不换端口、不注册，报「发现老安装」。
    func testFirstRunWithScriptInstallStops() async throws {
        let repo = home.appendingPathComponent("Projects/speech2agent", isDirectory: true)
        try FileManager.default.createDirectory(at: repo.appendingPathComponent("data"), withIntermediateDirectories: true)
        try Data("X=1\n".utf8).write(to: repo.appendingPathComponent(".env"))
        let agents = home.appendingPathComponent("Library/LaunchAgents", isDirectory: true)
        try FileManager.default.createDirectory(at: agents, withIntermediateDirectories: true)
        let plist = try PropertyListSerialization.data(fromPropertyList: ["Label": "com.speech2agent.wsgateway",
                                                                          "WorkingDirectory": repo.path],
                                                       format: .xml, options: 0)
        try plist.write(to: agents.appendingPathComponent("com.speech2agent.wsgateway.plist"))
        launchctl.set("com.speech2agent.taskserver", [running])
        launchctl.printDisabledOutput = "\t\t\"com.speech2agent.wsgateway\" => disabled\n"
        busy = [8091, 8092]

        let home = make()
        let facts = home.migrationFacts(settingsRepoRoot: nil)
        XCTAssertEqual(facts.agents.map(\.label), ["com.speech2agent.wsgateway", "com.speech2agent.taskserver"])
        XCTAssertEqual(facts.agents.first?.workingDirectory, repo.path)
        XCTAssertEqual(facts.agents.first?.disabled, true)
        XCTAssertEqual(facts.agents.map(\.loaded), [false, true])
        XCTAssertTrue(facts.envExists)
        XCTAssertTrue(facts.dataExists)

        let report = await home.prepare(settingsRepoRoot: nil)
        guard case .existingInstall(let migration?) = report.plan.blocker else { return XCTFail("要报老安装：\(report.plan)") }
        XCTAssertEqual(migration.repoRoot, repo.path)
        XCTAssertEqual(migration.agentsToStop, ["com.speech2agent.taskserver"])
        XCTAssertFalse(FileManager.default.fileExists(atPath: home.layout.configFile.path))
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(launchctl.mutating, [])
        XCTAssertTrue(report.facts.existingInstallFound)
        XCTAssertEqual(report.progress.step, .existingInstall)
    }

    /// 配置在、口令空了：只补这一行（其余字节不动），不注册（首启已经走完）。
    func testFillsMissingToken() async throws {
        try writeConfig("# mine\nWS_AUTH_TOKEN=\nWS_PORT=8092\n")
        let home = make()
        try home.writeState(ServiceState(registeredBundlePath: "/Applications/Ahoy.app", setupCompleted: true))
        let report = await home.prepare(settingsRepoRoot: nil)
        XCTAssertTrue(report.configChanged)
        XCTAssertEqual(try String(contentsOf: home.layout.configFile, encoding: .utf8), "# mine\nWS_AUTH_TOKEN=TOKEN-123\nWS_PORT=8092\n")
        XCTAssertEqual(registry.recorded, [])
    }

    func testWrongLocationPrepareTouchesNothing() async {
        let report = await make(bundlePath: home.appendingPathComponent("Downloads/Ahoy.app").path).prepare(settingsRepoRoot: nil)
        XCTAssertEqual(report.plan.blocker, .location(.notInApplications))
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.path))
        XCTAssertEqual(registry.recorded, [])
        XCTAssertEqual(report.progress.step, .location)
    }

    func testPortProbeSeesAListeningSocket() throws {
        // 自己先占一个端口，探测要说它被占了；关掉之后说没占。
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        XCTAssertGreaterThanOrEqual(fd, 0)
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr = in_addr(s_addr: UInt32(0x7F00_0001).bigEndian)
        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        XCTAssertEqual(bound, 0)
        XCTAssertEqual(Darwin.listen(fd, 1), 0)
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.getsockname(fd, $0, &len) }
        }
        let port = Int(UInt16(bigEndian: addr.sin_port))
        XCTAssertTrue(PortProbe.isBusy(port))
        Darwin.close(fd)
        XCTAssertFalse(PortProbe.isBusy(port))
    }
}

/// 仓库模式的那一道「不抢」（§1.2）：Ahoy.app 自带的同一个服务加载着就不启动；没加载时和以前一模一样。
final class RepositoryForeignOwnerTests: XCTestCase {
    private final class Runner: ServiceCommandRunner, @unchecked Sendable {
        private let lock = NSLock()
        private var commands: [ServiceCommand] = []
        var recorded: [ServiceCommand] { lock.lock(); defer { lock.unlock() }; return commands }
        func run(_ command: ServiceCommand) -> ServiceOutcome {
            lock.lock(); defer { lock.unlock() }
            commands.append(command)
            return ServiceOutcome(exitCode: 0, output: "ok\n")
        }
    }

    func testStartRefusedWhileBundledAgentLoaded() async {
        let runner = Runner()
        let launchctl = FakeLaunchctl()
        launchctl.set("com.speech2agent.app.wsgateway", [LaunchdJob(state: "running", pid: 1)])
        let home = RepositoryServiceHome(repoRoot: "/r", runner: runner, launchctl: launchctl, uid: 501)
        let outcome = await home.perform(.start, .gateway)
        XCTAssertEqual(outcome.exitCode, 1)
        XCTAssertEqual(outcome.detail, .foreignOwner("com.speech2agent.app.wsgateway"))
        XCTAssertTrue(runner.recorded.isEmpty)
        XCTAssertEqual(launchctl.mutating, [])
        XCTAssertFalse(ServiceDetail.foreignOwner("com.speech2agent.app.wsgateway").userText.isEmpty)
    }

    /// 这台 Mac 平时的样子（没有 Ahoy.app 的服务）：照旧跑 `gatewayctl.sh start ws`，只多了一次只读的 print。
    func testStartUnchangedWhenNoBundledAgent() async {
        let runner = Runner()
        let launchctl = FakeLaunchctl()
        let home = RepositoryServiceHome(repoRoot: "/r", runner: runner, launchctl: launchctl, uid: 501)
        let outcome = await home.perform(.start, .gateway)
        XCTAssertEqual(outcome, ServiceOutcome(exitCode: 0, output: "ok\n"))
        XCTAssertEqual(runner.recorded.map(\.arguments), [["/r/scripts/gatewayctl.sh", "start", "ws"]])
        XCTAssertEqual(launchctl.recorded, [["print", "gui/501/com.speech2agent.app.wsgateway"]])
        // 其它动作不看 launchctl。
        for action in [ServiceAction.stop, .restart, .status] {
            _ = await home.perform(action, .remote)
        }
        XCTAssertEqual(launchctl.recorded.count, 1)
        XCTAssertEqual(runner.recorded.count, 4)
    }
}
