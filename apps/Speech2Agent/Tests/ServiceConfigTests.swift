// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 服务配置（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §3.1 / §4.2）：原子写、权限、只动要改的行；
/// 首启生成的文本、端口挑选、改了哪个键要重启谁。
final class ServiceConfigFileTests: XCTestCase {
    private var dir: URL!
    private var env: URL { dir.appendingPathComponent(".env") }

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("svc-config-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    private func put(_ text: String, mode: mode_t) throws {
        try Data(text.utf8).write(to: env)
        XCTAssertEqual(chmod(env.path, mode), 0)
    }

    private func text() throws -> String { try String(contentsOf: env, encoding: .utf8) }
    private func inode(_ url: URL) -> ino_t { var s = stat(); stat(url.path, &s); return s.st_ino }
    private func others() throws -> [String] {
        try FileManager.default.contentsOfDirectory(atPath: dir.path).filter { $0 != ".env" }
    }

    func testUnknownLinesUntouchedByteForByte() throws {
        let original = "# 注释 with spaces  \nexport VOLC_ACCESS_TOKEN='a b # c'\r\nSIP_PASSWORD=\"x\"\n\nWEIRD LINE\nIROH_RELAY_URL=https://old\nTAIL=1"
        try put(original, mode: 0o600)
        let file = ServiceConfigFile(url: env)
        XCTAssertEqual(try file.write(["IROH_RELAY_URL": "https://new", "LOG_LEVEL": "DEBUG"]), .written)
        let expected = "# 注释 with spaces  \nexport VOLC_ACCESS_TOKEN='a b # c'\r\nSIP_PASSWORD=\"x\"\n\nWEIRD LINE\nIROH_RELAY_URL=https://new\nTAIL=1\r\nLOG_LEVEL=DEBUG\r\n"
        XCTAssertEqual(try text(), expected)
        XCTAssertEqual(file.read(["IROH_RELAY_URL", "LOG_LEVEL", "VOLC_ACCESS_TOKEN"]),
                       ["IROH_RELAY_URL": "https://new", "LOG_LEVEL": "DEBUG", "VOLC_ACCESS_TOKEN": "a b # c"])
    }

    func testPermissionsPreserved0600() throws {
        try put("A=1\n", mode: 0o600)
        try ServiceConfigFile(url: env).write(["A": "2"])
        XCTAssertEqual(ServiceConfigFile.currentMode(of: env), 0o600)
    }

    /// 原来是什么就还是什么（以前的 `writeRelay` 也是这样）：不偷偷收紧，也不放宽。
    func testPermissionsPreservedWhateverTheyWere() throws {
        try put("A=1\n", mode: 0o640)
        try ServiceConfigFile(url: env).write(["A": "2"])
        XCTAssertEqual(ServiceConfigFile.currentMode(of: env), 0o640)
    }

    func testAtomicReplaceUsesTempInSameDirectoryThenRename() throws {
        try put("A=1\n", mode: 0o600)
        let before = inode(env)
        var seenTemp: URL?
        try ServiceConfigFile.replaceAtomically(env, with: Data("A=2\n".utf8), mode: 0o600) { temp in
            seenTemp = temp
            // rename 之前：临时文件和目标同一个目录，已经写完、已经是 0600；目标还是旧内容。
            XCTAssertEqual(temp.deletingLastPathComponent().standardizedFileURL, self.dir.standardizedFileURL)
            XCTAssertEqual(try String(contentsOf: temp, encoding: .utf8), "A=2\n")
            XCTAssertEqual(ServiceConfigFile.currentMode(of: temp), 0o600)
            XCTAssertEqual(try self.text(), "A=1\n")
        }
        XCTAssertNotNil(seenTemp)
        XCTAssertEqual(try text(), "A=2\n")
        XCTAssertNotEqual(inode(env), before, "换了 inode = rename，不是原地改")
        XCTAssertEqual(try others(), [], "临时文件不留")
    }

    func testFailureBeforeRenameLeavesOriginalAndNoTemp() throws {
        try put("A=1\n", mode: 0o600)
        struct Boom: Error {}
        XCTAssertThrowsError(try ServiceConfigFile.replaceAtomically(env, with: Data("A=2\n".utf8), mode: 0o600) { _ in throw Boom() })
        XCTAssertEqual(try text(), "A=1\n")
        XCTAssertEqual(try others(), [])
    }

    func testUnchangedDoesNotRewrite() throws {
        try put("A=1\n", mode: 0o600)
        let before = inode(env)
        XCTAssertEqual(try ServiceConfigFile(url: env).write(["A": "1"]), .unchanged)
        XCTAssertEqual(inode(env), before)
    }

    func testRejectsNewlinesAndBadKeys() throws {
        try put("A=1\n", mode: 0o600)
        let file = ServiceConfigFile(url: env)
        XCTAssertThrowsError(try file.write(["A": "x\nB=2"])) { XCTAssertEqual($0 as? ConfigWriteError, .invalidValue("A")) }
        XCTAssertThrowsError(try file.write(["A=B": "x"])) { XCTAssertEqual($0 as? ConfigWriteError, .invalidValue("A=B")) }
        XCTAssertThrowsError(try file.write(["1A": "x"]))
        XCTAssertEqual(try text(), "A=1\n")
    }

    func testMissingFileIsNoFile() {
        XCTAssertThrowsError(try ServiceConfigFile(url: env).write(["A": "1"])) { XCTAssertEqual($0 as? ConfigWriteError, .noFile) }
        XCTAssertEqual(ServiceConfigFile(url: env).read(["A"]), [:])
    }

    func testCreateIfMissing() throws {
        let nested = dir.appendingPathComponent("Ahoy", isDirectory: true).appendingPathComponent(".env")
        let file = ServiceConfigFile(url: nested)
        XCTAssertTrue(try file.createIfMissing("A=1\n"))
        XCTAssertEqual(ServiceConfigFile.currentMode(of: nested), 0o600)
        XCTAssertEqual(ServiceConfigFile.currentMode(of: nested.deletingLastPathComponent()), 0o700)
        // 已经在就不碰。
        XCTAssertFalse(try file.createIfMissing("A=2\n"))
        XCTAssertEqual(try String(contentsOf: nested, encoding: .utf8), "A=1\n")
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: nested.deletingLastPathComponent().path), [".env"])
    }

    func testExclusiveReplaceDoesNotClobber() throws {
        try put("mine\n", mode: 0o600)
        XCTAssertThrowsError(try ServiceConfigFile.replaceAtomically(env, with: Data("x".utf8), mode: 0o600, exclusive: true))
        XCTAssertEqual(try text(), "mine\n")
        XCTAssertEqual(try others(), [])
    }

    func testDotEnvEditMultipleKeysIsOrderIndependent() {
        let text = "B=0\nA=0\n"
        XCTAssertEqual(DotEnvEdit.setting(["A": "1", "C": "3", "B": "2"], in: text), "B=2\nA=1\nC=3\n")
    }
}

final class ServiceConfigSchemaTests: XCTestCase {
    func testFirstRunText() {
        let text = ServiceConfigSchema.firstRun(token: "TOKEN", ports: .standard, exposure: .lan)
        XCTAssertEqual(text, """
        # Managed by Ahoy; edits to other lines are kept.
        WS_HOST=0.0.0.0
        WS_PORT=8092
        WS_AUTH_TOKEN=TOKEN
        TASK_SERVER_HOST=127.0.0.1
        TASK_SERVER_PORT=8091
        TASK_SERVER_URL=http://127.0.0.1:8091
        TASK_DB_PATH=./data/tasks.db
        IROH_RELAY_URL=
        PUSH_ENABLED=true
        ASR_DAILY_SECONDS_CAP=3600
        TTS_DAILY_CHARS_CAP=20000
        TASK_MODEL=opus
        LOG_LEVEL=INFO
        LOG_CONVERSATION=false
        AUDIOSOCKET_HOST=127.0.0.1

        """)
        // 读回来就是表里那些值；没写火山 / Bark / SIP / ALLOWED_DIRS。
        let keys = Set(ServiceConfigSchema.firstRunKeys + ["VOLC_ACCESS_TOKEN", "BARK_KEY", "ALLOWED_DIRS"])
        XCTAssertEqual(DotEnv.values(in: text, keys: keys),
                       ServiceConfigSchema.firstRunValues(token: "TOKEN", ports: .standard, exposure: .lan))
    }

    func testFirstRunLoopbackAndOtherPorts() {
        let text = ServiceConfigSchema.firstRun(token: "t", ports: PortPlan(ws: 18092, task: 18091), exposure: .loopbackOnly)
        let values = DotEnv.values(in: text, keys: ["WS_HOST", "WS_PORT", "TASK_SERVER_PORT", "TASK_SERVER_URL", "TASK_SERVER_HOST"])
        XCTAssertEqual(values, ["WS_HOST": "127.0.0.1", "WS_PORT": "18092", "TASK_SERVER_PORT": "18091",
                                "TASK_SERVER_URL": "http://127.0.0.1:18091", "TASK_SERVER_HOST": "127.0.0.1"])
    }

    func testToken() throws {
        XCTAssertEqual(ServiceConfigSchema.token(from: [0xfb, 0xff, 0xfe]), "-__-")
        XCTAssertEqual(ServiceConfigSchema.token(from: [UInt8](repeating: 0, count: 32)).count, 43)
        let a = try XCTUnwrap(ServiceConfigSchema.randomToken())
        let b = try XCTUnwrap(ServiceConfigSchema.randomToken())
        XCTAssertEqual(a.count, 43)
        XCTAssertNotEqual(a, b)
        XCTAssertTrue(a.allSatisfy { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" })
    }
}

final class PortPlanTests: XCTestCase {
    func testChoose() {
        XCTAssertEqual(PortPlan.choose(busy: []), .ports(PortPlan(ws: 8092, task: 8091)))
        XCTAssertEqual(PortPlan.choose(busy: [8092]), .ports(PortPlan(ws: 18092, task: 8091)))
        XCTAssertEqual(PortPlan.choose(busy: [8091, 8092, 18092]), .ports(PortPlan(ws: 28092, task: 18091)))
        XCTAssertEqual(PortPlan.choose(busy: [8092, 18092, 28092]), .exhausted)
        XCTAssertEqual(PortPlan.choose(busy: [8091, 18091, 28091]), .exhausted)
    }

    /// 被老的脚本服务占着：去迁移，不换端口。
    func testHeldByScriptAgentsMeansMigrate() {
        XCTAssertEqual(PortPlan.choose(busy: [8092], heldByScriptAgents: true), .migrate)
        XCTAssertEqual(PortPlan.choose(busy: [8091], heldByScriptAgents: true), .migrate)
        XCTAssertEqual(PortPlan.choose(busy: [], heldByScriptAgents: true), .ports(.standard))
    }
}

/// 任务服务的端口被别人占了：什么时候算、换到哪、写什么、重启谁、怎么不来回折腾（2026-12-07）。
final class TaskPortRepairTests: XCTestCase {
    private func observation(mode: ServiceMode = .bundled, registration: ServiceRegistration = .enabled,
                             ownRunning: Bool? = false, portBusy: Bool = true, scriptAgentLoaded: Bool = false,
                             busy: Bool = false) -> TaskPortRepair.Observation {
        TaskPortRepair.Observation(mode: mode, registration: registration, ownRunning: ownRunning, portBusy: portBusy,
                                   scriptAgentLoaded: scriptAgentLoaded, busy: busy)
    }

    func testForeignResponderNeedsEveryCondition() {
        XCTAssertTrue(observation().foreignResponder)
        // 仓库模式从不管。
        XCTAssertFalse(observation(mode: .repository).foreignResponder)
        // 用户停掉的（注销了）/ 登录项里关了的：不是「被占」。
        XCTAssertFalse(observation(registration: .notRegistered).foreignResponder)
        XCTAssertFalse(observation(registration: .requiresApproval).foreignResponder)
        // 自己这份在跑 / 查不出：不动。
        XCTAssertFalse(observation(ownRunning: true).foreignResponder)
        XCTAssertFalse(observation(ownRunning: nil).foreignResponder)
        // 没在跑但端口空着（别的原因起不来）：换端口没用。
        XCTAssertFalse(observation(portBusy: false).foreignResponder)
        // 仓库模式的任务服务加载着：那是「两种模式不抢」的事。
        XCTAssertFalse(observation(scriptAgentLoaded: true).foreignResponder)
        // App 自己正在重启它。
        XCTAssertFalse(observation(busy: true).foreignResponder)
    }

    func testTrackerRepairsOnlyAfterTwoObservationsApart() {
        var tracker = TaskPortRepair.Tracker()
        let t0 = Date(timeIntervalSince1970: 1000)
        XCTAssertEqual(tracker.observe(observation(), now: t0), .watch)
        XCTAssertTrue(tracker.foreign)
        // 3 秒后（面板的轮询）：还不够久。
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(3)), .watch)
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(TaskPortRepair.Tracker.confirmAfter)), .repair)
    }

    /// 中间有一次说「没事」（launchd 刚把它拉起来 / 重启的那一瞬间过去了）：从头算。
    func testTrackerResetsWhenItRecovers() {
        var tracker = TaskPortRepair.Tracker()
        let t0 = Date(timeIntervalSince1970: 1000)
        XCTAssertEqual(tracker.observe(observation(), now: t0), .watch)
        XCTAssertEqual(tracker.observe(observation(ownRunning: true), now: t0.addingTimeInterval(4)), .none)
        XCTAssertFalse(tracker.foreign)
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(8)), .watch)
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(15)), .repair)
    }

    /// 每次启动 App 最多自动换一次：换过还被占，就不再换（界面照实说）。
    func testTrackerGivesUpAfterOneAttempt() {
        var tracker = TaskPortRepair.Tracker()
        let t0 = Date(timeIntervalSince1970: 1000)
        _ = tracker.observe(observation(), now: t0)
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(10)), .repair)
        tracker.attempted()
        XCTAssertEqual(tracker.attempts, 1)
        // 换完好了：没事。
        XCTAssertEqual(tracker.observe(observation(ownRunning: true), now: t0.addingTimeInterval(20)), .none)
        // 又被占：不再换，多久都不换。
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(30)), .gaveUp)
        XCTAssertEqual(tracker.observe(observation(), now: t0.addingTimeInterval(300)), .gaveUp)
        XCTAssertTrue(tracker.foreign)
    }

    func testCurrentPort() {
        XCTAssertEqual(TaskPortRepair.currentPort(config: ["TASK_SERVER_PORT": "18091"]), 18091)
        XCTAssertEqual(TaskPortRepair.currentPort(config: ["TASK_SERVER_PORT": " 8091 "]), 8091)
        XCTAssertEqual(TaskPortRepair.currentPort(config: ["TASK_SERVER_URL": "http://127.0.0.1:28091"]), 28091)
        XCTAssertEqual(TaskPortRepair.currentPort(config: ["TASK_SERVER_PORT": "x", "TASK_SERVER_URL": "http://127.0.0.1:9000"]), 9000)
        XCTAssertEqual(TaskPortRepair.currentPort(config: [:]), 8091)
        XCTAssertEqual(TaskPortRepair.currentPort(config: ["TASK_SERVER_PORT": "0"]), 8091)
    }

    func testNewPortSkipsCurrentBusyAndGatewayPort() {
        XCTAssertEqual(TaskPortRepair.newPort(current: 8091, config: [:], busy: [8091]), 18091)
        XCTAssertEqual(TaskPortRepair.newPort(current: 8091, config: [:], busy: [8091, 18091]), 28091)
        XCTAssertEqual(TaskPortRepair.newPort(current: 18091, config: [:], busy: [18091]), 8091)
        // 现在这个就算试的时候刚好空了也不选（它刚被占过）。
        XCTAssertEqual(TaskPortRepair.newPort(current: 8091, config: [:], busy: []), 18091)
        // 网关（手动）用着的端口不选。
        XCTAssertEqual(TaskPortRepair.newPort(current: 8091, config: ["WS_PORT": "18091"], busy: []), 28091)
        XCTAssertNil(TaskPortRepair.newPort(current: 8091, config: [:], busy: [18091, 28091]))
    }

    /// 只写任务服务那两行，从不碰网关的端口（它在配对码里）；重启任务服务，网关在跑才重启；不用重新配对、不用确认。
    func testPlanWritesOnlyTaskKeysAndNeverRepairsPhones() {
        let current = ["TASK_SERVER_PORT": "8091", "TASK_SERVER_URL": "http://127.0.0.1:8091", "WS_PORT": "8092"]
        let plan = TaskPortRepair.plan(port: 18091, current: current, gatewayRunning: true)
        XCTAssertEqual(plan.writes, ["TASK_SERVER_PORT": "18091", "TASK_SERVER_URL": "http://127.0.0.1:18091"])
        XCTAssertEqual(plan.restarts, [.gateway, .taskServer])
        XCTAssertFalse(plan.repairPhones)
        XCTAssertNil(plan.needsConfirm)
        XCTAssertTrue(ConfigChangePlan.pairingKeys.isDisjoint(with: plan.writes.keys))
        XCTAssertFalse(plan.writes.keys.contains { $0.hasPrefix("WS_") })

        let stopped = TaskPortRepair.plan(port: 18091, current: current, gatewayRunning: false)
        XCTAssertEqual(stopped.restarts, [.taskServer])
        XCTAssertFalse(stopped.restarts.contains(.remote))
    }

    func testLogLineHasPortsAndNoSecrets() {
        let line = TaskPortRepair.logLine(from: 8091, to: 18091, restarts: [.gateway, .taskServer])
        XCTAssertTrue(line.contains("8091") && line.contains("18091") && line.contains("ws,task"))
    }
}

final class ConfigChangePlanTests: XCTestCase {
    private let all: Set<ServiceID> = [.gateway, .taskServer, .remote]

    func testKeyToServicesTable() {
        XCTAssertEqual(ConfigChangePlan.services(for: "WS_PORT"), [.gateway, .remote])
        XCTAssertEqual(ConfigChangePlan.services(for: "WS_AUTH_TOKEN"), [.gateway, .remote])
        XCTAssertEqual(ConfigChangePlan.services(for: "VOLC_APP_ID"), [.gateway])
        XCTAssertEqual(ConfigChangePlan.services(for: "ASR_DAILY_SECONDS_CAP"), [.gateway])
        XCTAssertEqual(ConfigChangePlan.services(for: "TTS_DAILY_CHARS_CAP"), [.gateway])
        XCTAssertEqual(ConfigChangePlan.services(for: "BARK_KEY"), [.gateway])
        XCTAssertEqual(ConfigChangePlan.services(for: "PUSH_ENABLED"), [.gateway])
        XCTAssertEqual(ConfigChangePlan.services(for: "TASK_MODEL"), [.taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "TASK_SERVER_PORT"), [.taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "TASK_SERVER_URL"), [.gateway, .taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "CLAUDE_BIN"), [.taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "CODEX_BIN"), [.taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "DIFF_SENSITIVE_GLOBS"), [.taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "LOG_LEVEL"), [.gateway, .taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "LOG_CONVERSATION"), [.gateway, .taskServer])
        XCTAssertEqual(ConfigChangePlan.services(for: "IROH_RELAY_URL"), [.remote])
        XCTAssertEqual(ConfigChangePlan.services(for: "SOMETHING_NEW"), [.gateway, .taskServer])
    }

    func testOnlyRunningServicesRestartInFixedOrder() {
        let plan = ConfigChangePlan.plan(changes: ["LOG_LEVEL": "DEBUG", "IROH_RELAY_URL": "https://r"],
                                         running: all, taskProbe: nil)
        XCTAssertEqual(plan.restarts, [.gateway, .taskServer, .remote])
        XCTAssertTrue(plan.repairPhones)
        let partial = ConfigChangePlan.plan(changes: ["WS_PORT": "9000"], running: [.gateway], taskProbe: nil)
        XCTAssertEqual(partial.restarts, [.gateway])
        XCTAssertTrue(partial.repairPhones)
    }

    func testUnchangedValuesAreDropped() {
        let plan = ConfigChangePlan.plan(changes: ["LOG_LEVEL": "INFO", "TASK_MODEL": "sonnet"],
                                         current: ["LOG_LEVEL": "INFO", "TASK_MODEL": "opus"],
                                         running: all, taskProbe: nil)
        XCTAssertEqual(plan.writes, ["TASK_MODEL": "sonnet"])
        XCTAssertEqual(plan.restarts, [.taskServer])
        XCTAssertFalse(plan.repairPhones)
    }

    /// 重启 task-server 会打断在跑的任务：复用 `TaskServerRestart.confirmation`。
    func testConfirmationWhenTasksActive() {
        let busy = TaskServerProbe(reachable: true, active: 2)
        let plan = ConfigChangePlan.plan(changes: ["TASK_MODEL": "sonnet"], running: all, taskProbe: busy)
        XCTAssertEqual(plan.needsConfirm, TaskServerRestart.confirmation(for: busy))
        XCTAssertNotNil(plan.needsConfirm)
        // 不重启 task-server 就不用问。
        XCTAssertNil(ConfigChangePlan.plan(changes: ["VOLC_APP_ID": "x"], running: all, taskProbe: busy).needsConfirm)
        // task-server 没在跑也不用问。
        XCTAssertNil(ConfigChangePlan.plan(changes: ["TASK_MODEL": "x"], running: [.gateway], taskProbe: busy).needsConfirm)
        XCTAssertNil(ConfigChangePlan.plan(changes: ["TASK_MODEL": "x"], running: all,
                                           taskProbe: TaskServerProbe(reachable: true)).needsConfirm)
    }
}
