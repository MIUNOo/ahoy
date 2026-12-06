// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 从仓库模式搬到打包模式（2026-12-06，§5）。**全是假的**：launchctl（`FakeLaunchctl`）、pkill、注册 / 注销、
/// 任务服务、端口、随机数；家目录是临时目录。没有一个测试会碰这台 Mac 的 launchd、钥匙串或真的 Application Support。
final class MigrationExecutorTests: XCTestCase {
    private var home: URL!
    private var repo: URL!
    private var launchctl: FakeLaunchctl!
    private var seams: Seams!

    /// 记下每个口子被怎么调了。
    final class Seams: @unchecked Sendable {
        private let lock = NSLock()
        private var _killed: [[String]] = []
        private var _started = 0
        private var _stopped = 0
        private var _restartedTask = 0
        private var _validated: [[String]] = []
        var outcomes: [ServiceID: ServiceOutcome] = Dictionary(uniqueKeysWithValues: ServiceID.allCases.map {
            ($0, ServiceOutcome(exitCode: 0, output: ""))
        })
        var rejected: [String] = []
        var busy: Set<Int> = []
        var token: String? = "FRESH-TOKEN"

        func locked<T>(_ body: () -> T) -> T { lock.lock(); defer { lock.unlock() }; return body() }
        var killed: [[String]] { locked { _killed } }
        var started: Int { locked { _started } }
        var stopped: Int { locked { _stopped } }
        var restartedTask: Int { locked { _restartedTask } }
        var validated: [[String]] { locked { _validated } }

        func env(_ launchctl: FakeLaunchctl) -> MigrationEnvironment {
            MigrationEnvironment(
                launchctl: launchctl, uid: 501,
                killManual: { patterns in self.locked { self._killed.append(patterns) } },
                sleep: { _ in },
                startServices: { self.locked { self._started += 1; return self.outcomes } },
                stopServices: { self.locked { self._stopped += 1 } },
                restartTaskServer: { self.locked { self._restartedTask += 1 } },
                validateAllowedDirs: { dirs in self.locked { self._validated.append(dirs); return self.rejected } },
                busyPorts: { ports in self.locked { self.busy.intersection(ports) } },
                randomToken: { self.locked { self.token } },
                now: { Date(timeIntervalSince1970: 1_800_000_000) }
            )
        }
    }

    private final class Steps: @unchecked Sendable {
        let lock = NSLock()
        var all: [MigrationStep] = []
    }

    private let running = LaunchdJob(state: "running", pid: 99)
    private let ws = "com.speech2agent.wsgateway"
    private let task = "com.speech2agent.taskserver"

    override func setUpWithError() throws {
        home = FileManager.default.temporaryDirectory.appendingPathComponent("migrate-home-\(UUID().uuidString)", isDirectory: true)
        repo = home.appendingPathComponent("code/speech2agent", isDirectory: true)
        try FileManager.default.createDirectory(at: repo, withIntermediateDirectories: true)
        launchctl = FakeLaunchctl()
        seams = Seams()
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: home)
    }

    // ── 准备一个「仓库模式」的老安装（全在临时目录里）──

    private var agentsDir: URL { home.appendingPathComponent("Library/LaunchAgents", isDirectory: true) }
    private var root: URL { home.appendingPathComponent("Library/Application Support/Ahoy", isDirectory: true) }
    private var oldKey: URL { home.appendingPathComponent("Library/Application Support/speech2agent/iroh.key") }

    private func write(_ text: String, to url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data(text.utf8).write(to: url)
    }

    private func makeOldInstall() throws {
        try write("""
        # mine
        WS_HOST=0.0.0.0
        WS_PORT=8092
        WS_AUTH_TOKEN=keep-me
        TASK_DB_PATH=\(repo.path)/data/tasks.db
        ALLOWED_DIRS=/a;/b
        """ + "\n", to: repo.appendingPathComponent(".env"))
        try write("db", to: repo.appendingPathComponent("data/tasks.db"))
        try write("{}", to: repo.appendingPathComponent("data/push/devices.json"))
        try write("KEY", to: oldKey)
        for label in [ws, task] {
            try write("<plist/>", to: agentsDir.appendingPathComponent(label + ".plist"))
        }
        launchctl.set(ws, [running, nil])
        launchctl.set(task, [running, nil])
    }

    private var plan: MigrationPlan {
        MigrationPlan(repoRoot: repo.path, items: [.stopOldAgents, .copyConfig, .copyData, .copyIrohKey],
                      agentsToStop: [ws, task])
    }

    private func executor(_ steps: Steps? = nil) -> MigrationExecutor {
        var executor = MigrationExecutor(home: home, env: seams.env(launchctl))
        if let steps {
            executor.progress = { step in steps.lock.lock(); steps.all.append(step); steps.lock.unlock() }
        }
        return executor
    }

    private func mode(_ url: URL) -> Int {
        ((try? FileManager.default.attributesOfItem(atPath: url.path))?[.posixPermissions] as? NSNumber)?.intValue ?? -1
    }

    private func config() -> String {
        (try? String(contentsOf: root.appendingPathComponent(".env"), encoding: .utf8)) ?? ""
    }

    // ── 导入 ─────────────────────────────────────────────

    func testImportHappyPath() async throws {
        try makeOldInstall()
        seams.rejected = ["/b"]
        let steps = Steps()
        let outcome = await executor(steps).importInstall(plan)

        guard case .finished(let record, let needsApproval) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertFalse(needsApproval)

        // 1. 和 gatewayctl stop 一样：disable → bootout，每个旧服务一遍；再结束手工起的实例。
        XCTAssertEqual(launchctl.mutating, [
            ["disable", "gui/501/\(ws)"], ["bootout", "gui/501/\(ws)"],
            ["disable", "gui/501/\(task)"], ["bootout", "gui/501/\(task)"],
        ])
        XCTAssertEqual(seams.killed, [MigrationPlan.manualProcessPatterns])
        // 旧 plist 留着（确认之前随时能切回去）。
        XCTAssertTrue(FileManager.default.fileExists(atPath: agentsDir.appendingPathComponent(ws + ".plist").path))

        // 2. 配置：0600，路径改写，口令原样，task-server 只听本机，被拒的文件夹去掉。
        let text = config()
        XCTAssertTrue(text.hasPrefix("# mine\n"), "其余行一个字节不动")
        XCTAssertTrue(text.contains("WS_AUTH_TOKEN=keep-me"), "手机靠它保持配对")
        XCTAssertTrue(text.contains("TASK_DB_PATH=./data/tasks.db"))
        XCTAssertTrue(text.contains("TASK_SERVER_HOST=127.0.0.1"))
        XCTAssertTrue(text.contains("ALLOWED_DIRS=/a\n"), text)
        XCTAssertEqual(mode(root.appendingPathComponent(".env")), 0o600)
        XCTAssertEqual(seams.validated, [["/a", "/b"]])
        XCTAssertEqual(seams.restartedTask, 1, "改了 ALLOWED_DIRS 要重启任务服务")

        // 3. 数据整个拷过来，0700。
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("data/tasks.db"), encoding: .utf8), "db")
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("data/push/devices.json").path))
        XCTAssertEqual(mode(root.appendingPathComponent("data")), 0o700)
        // 4. iroh.key，0600。
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("iroh/iroh.key"), encoding: .utf8), "KEY")
        XCTAssertEqual(mode(root.appendingPathComponent("iroh/iroh.key")), 0o600)
        // 5. 注册了一次。
        XCTAssertEqual(seams.started, 1)
        XCTAssertEqual(seams.stopped, 0)
        // 6. 记录。
        XCTAssertEqual(record.kind, .importIt)
        XCTAssertEqual(record.sourceRepo, repo.path)
        XCTAssertEqual(record.stoppedAgents, [ws, task])
        XCTAssertEqual(record.rejectedDirs, ["/b"])
        XCTAssertEqual(record.items, ["stopOldAgents", "copyConfig", "copyData", "copyIrohKey"])
        XCTAssertTrue(record.changedKeys.contains("TASK_SERVER_HOST"))
        XCTAssertTrue(record.awaitingConfirmation)
        XCTAssertEqual(executor().readRecord(), record)
        XCTAssertEqual(mode(root.appendingPathComponent(MigrationRecord.fileName)), 0o600)
        XCTAssertFalse(String(decoding: record.encoded(), as: UTF8.self).contains("keep-me"), "记录里没有值")

        XCTAssertEqual(steps.all, [.stoppingOld, .copyingConfig, .copyingData, .copyingIrohKey,
                                   .startingServices, .checkingFolders, .writingRecord])
    }

    func testImportWithoutEnvCreatesAFreshConfig() async throws {
        try makeOldInstall()
        try FileManager.default.removeItem(at: repo.appendingPathComponent(".env"))
        let outcome = await executor().importInstall(MigrationPlan(repoRoot: repo.path, items: [.stopOldAgents, .copyData],
                                                                   agentsToStop: [ws, task]))
        guard case .finished = outcome else { return XCTFail("\(outcome)") }
        XCTAssertTrue(config().contains("WS_AUTH_TOKEN=FRESH-TOKEN"))
        XCTAssertTrue(config().contains("TASK_SERVER_HOST=127.0.0.1"))
        XCTAssertEqual(seams.validated, [], "没有 ALLOWED_DIRS 要验")
    }

    // ── 失败就撤回 ────────────────────────────────────────

    func testServicesFailToStartRollsEverythingBack() async throws {
        try makeOldInstall()
        seams.outcomes[.gateway] = ServiceOutcome(exitCode: 1, output: "boom")
        let steps = Steps()
        let outcome = await executor(steps).importInstall(plan)

        guard case .failed(let reason, let rolledBack) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertTrue(rolledBack)
        XCTAssertTrue(reason.contains("网关"), reason)
        XCTAssertEqual(seams.stopped, 1, "注销刚注册的")
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.path), "这次新建的全删掉（根目录原来不在）")
        // 旧服务装回去：enable → bootstrap。
        let restore = launchctl.mutating.filter { ["enable", "bootstrap"].contains($0.first ?? "") }
        XCTAssertEqual(restore, [
            ["enable", "gui/501/\(ws)"], ["bootstrap", "gui/501", agentsDir.appendingPathComponent(ws + ".plist").path],
            ["enable", "gui/501/\(task)"], ["bootstrap", "gui/501", agentsDir.appendingPathComponent(task + ".plist").path],
        ])
        // 源头一点没动。
        XCTAssertTrue(FileManager.default.fileExists(atPath: repo.appendingPathComponent("data/tasks.db").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: oldKey.path))
        XCTAssertEqual(steps.all.last, .rollingBack)
    }

    func testOldAgentThatWontStopRollsBack() async throws {
        try makeOldInstall()
        launchctl.set(ws, [running])  // 一直在跑
        let outcome = await executor().importInstall(plan)
        guard case .failed(let reason, true) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertTrue(reason.contains(ws), reason)
        XCTAssertEqual(seams.started, 0, "停不下来就不往下走")
        XCTAssertEqual(seams.stopped, 0)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent(".env").path))
        XCTAssertEqual(launchctl.mutating.suffix(2), [
            ["enable", "gui/501/\(ws)"], ["bootstrap", "gui/501", agentsDir.appendingPathComponent(ws + ".plist").path],
        ])
    }

    func testExistingAhoyConfigIsNeverOverwritten() async throws {
        try makeOldInstall()
        try write("WS_AUTH_TOKEN=ahoy\n", to: root.appendingPathComponent(".env"))
        let outcome = await executor().importInstall(plan)
        guard case .failed = outcome else { return XCTFail("\(outcome)") }
        XCTAssertEqual(launchctl.mutating, [], "一个旧服务都没停")
        XCTAssertEqual(config(), "WS_AUTH_TOKEN=ahoy\n")
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.path), "原来就在的根目录不删")
    }

    func testExistingDataBlocksImportAndRollsBack() async throws {
        try makeOldInstall()
        try write("x", to: root.appendingPathComponent("data/tasks.db"))
        let outcome = await executor().importInstall(plan)
        guard case .failed(_, true) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent(".env").path), "建了的配置撤掉")
        XCTAssertEqual(try String(contentsOf: root.appendingPathComponent("data/tasks.db"), encoding: .utf8), "x", "原有的不碰")
    }

    func testNeedsApprovalFinishesWithoutCheckingFolders() async throws {
        try makeOldInstall()
        for service in ServiceID.allCases {
            seams.outcomes[service] = ServiceOutcome(exitCode: 1, output: "", detail: .requiresApproval)
        }
        let outcome = await executor().importInstall(plan)
        guard case .finished(_, true) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertEqual(seams.validated, [])
        XCTAssertEqual(seams.stopped, 0, "要用户去允许，不算失败、不撤回")
    }

    // ── 全新开始 ─────────────────────────────────────────

    func testStartFreshStopsOldAndWritesAFreshConfig() async throws {
        try makeOldInstall()
        seams.busy = [8092]
        let outcome = await executor().startFresh(nil)
        guard case .finished(let record, false) = outcome else { return XCTFail("\(outcome)") }
        XCTAssertEqual(record.kind, .startFresh)
        XCTAssertNil(record.sourceRepo)
        XCTAssertEqual(record.stoppedAgents, [ws, task], "找不到仓库也照样把加载着的旧服务停掉")
        XCTAssertTrue(config().contains("WS_PORT=18092"), "8092 还被占着：挑下一个")
        XCTAssertTrue(config().contains("WS_AUTH_TOKEN=FRESH-TOKEN"))
        XCTAssertFalse(config().contains("keep-me"), "不搬旧配置")
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("data").path), "不搬数据")
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("iroh/iroh.key").path))
    }

    func testStartFreshWithoutRandomnessFailsCleanly() async throws {
        try makeOldInstall()
        seams.token = nil
        guard case .failed(_, true) = await executor().startFresh(plan) else { return XCTFail() }
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.path))
        XCTAssertTrue(launchctl.mutating.contains(["enable", "gui/501/\(ws)"]))
    }

    // ── 之后：确认 / 切回去 ───────────────────────────────

    func testConfirmMovesOldPlistsIntoTheBackup() async throws {
        try makeOldInstall()
        guard case .finished = await executor().importInstall(plan) else { return XCTFail() }
        let moved = try executor().confirm()
        XCTAssertEqual(moved, [ws, task])
        let backup = MigrationPlan.backupDirectory(root: root)
        XCTAssertTrue(FileManager.default.fileExists(atPath: backup.appendingPathComponent(ws + ".plist").path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: agentsDir.appendingPathComponent(ws + ".plist").path))
        XCTAssertEqual(mode(backup), 0o700)
        XCTAssertEqual(executor().readRecord()?.confirmed, true)
        XCTAssertEqual(executor().readRecord()?.awaitingConfirmation, false)
    }

    func testSwitchBackRestoresTheOldInstall() async throws {
        try makeOldInstall()
        guard case .finished = await executor().importInstall(plan) else { return XCTFail() }
        try executor().confirm()
        let before = launchctl.mutating.count
        await executor().switchBack()

        XCTAssertEqual(seams.stopped, 1, "注销 Ahoy 的服务")
        XCTAssertTrue(FileManager.default.fileExists(atPath: agentsDir.appendingPathComponent(ws + ".plist").path), "plist 放回去")
        XCTAssertEqual(Array(launchctl.mutating.dropFirst(before)), [
            ["enable", "gui/501/\(ws)"], ["bootstrap", "gui/501", agentsDir.appendingPathComponent(ws + ".plist").path],
            ["enable", "gui/501/\(task)"], ["bootstrap", "gui/501", agentsDir.appendingPathComponent(task + ".plist").path],
        ])
        XCTAssertEqual(executor().readRecord()?.rolledBack, true)
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("data/tasks.db").path),
                      "切换之后的会话留在 Ahoy 这边")
    }

    // ── 纯的那几样 ────────────────────────────────────────

    func testImportedConfigAddsLoopbackHostOnlyWhenMissing() {
        let added = MigrationPlan.importedConfig("A=1\n", repoRoot: "/r")
        XCTAssertEqual(added.text, "A=1\nTASK_SERVER_HOST=127.0.0.1\n")
        XCTAssertEqual(added.changedKeys, ["TASK_SERVER_HOST"])
        let kept = MigrationPlan.importedConfig("TASK_SERVER_HOST=127.0.0.1\n", repoRoot: "/r")
        XCTAssertEqual(kept.text, "TASK_SERVER_HOST=127.0.0.1\n")
        let forced = MigrationPlan.importedConfig("TASK_SERVER_HOST=0.0.0.0\n", repoRoot: "/r")
        XCTAssertEqual(forced.text, "TASK_SERVER_HOST=127.0.0.1\n")
        XCTAssertTrue(forced.forcedLoopback)
    }

    func testManualPatternsMatchInstallScript() {
        XCTAssertEqual(MigrationPlan.manualProcessPatterns, [
            "[[:space:]]-m[[:space:]]+voice_gateway([[:space:]]|$)",
            "[[:space:]]-m[[:space:]]+voice_gateway\\.ws_server([[:space:]]|$)",
            "[[:space:]]-m[[:space:]]+task_server([[:space:]]|$)",
            "speech2agent-iroh[[:space:]]+serve",
        ])
        // 打包模式的进程跑 `-m ahoy_entry`：不会被误伤。
        for pattern in MigrationPlan.manualProcessPatterns {
            let re = try! NSRegularExpression(pattern: pattern.replacingOccurrences(of: "[[:space:]]", with: "\\s"))
            let bundled = "/Applications/Ahoy.app/Contents/Resources/ahoy-runtime/bin/python3 -I -B -m ahoy_entry ws"
            XCTAssertNil(re.firstMatch(in: bundled, range: NSRange(bundled.startIndex..., in: bundled)), pattern)
        }
    }

    func testLaunchctlCommands() {
        XCTAssertEqual(LaunchctlCommand.disable("x", uid: 5), ["disable", "gui/5/x"])
        XCTAssertEqual(LaunchctlCommand.enable("x", uid: 5), ["enable", "gui/5/x"])
        XCTAssertEqual(LaunchctlCommand.bootstrap(plist: "/p.plist", uid: 5), ["bootstrap", "gui/5", "/p.plist"])
    }

    func testRecordTexts() {
        var record = MigrationRecord(kind: .importIt, sourceRepo: "/r", at: "t", rejectedDirs: ["/x", "/y"])
        XCTAssertTrue(record.confirmText.contains("一切正常"))
        XCTAssertEqual(record.rejectedText, "这几个文件夹不能再允许，没有带过来：/x、/y")
        record.rejectedDirs = []
        XCTAssertNil(record.rejectedText)
        XCTAssertEqual(MigrationPlan.allowedDirs(["/a", "/b", "/c"], without: ["/b"]), "/a;/c")
    }
}
