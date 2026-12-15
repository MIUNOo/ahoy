// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

// 打包模式（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1.2 / §2 / §3.1 / §6.3，WP7）。
// **没有一个测试会真注册 / 注销 / kickstart 任何东西**：SMAppService 和 launchctl 全是下面的假货。

// ── 假货 ───────────────────────────────────────────────

/// 假的 launchctl：按 label 回答 `print`，记下每一条命令。
final class FakeLaunchctl: LaunchctlRunner, @unchecked Sendable {
    private let lock = NSLock()
    private var calls: [[String]] = []
    /// label → 每次 `print` 依次返回的状态（最后一个一直重复）。nil = 没加载。
    private var states: [String: [LaunchdJob?]] = [:]
    var printDisabledOutput = ""
    var kickstartExitCode: Int32 = 0

    func set(_ label: String, _ sequence: [LaunchdJob?]) {
        lock.lock(); defer { lock.unlock() }
        states[label] = sequence
    }

    var recorded: [[String]] {
        lock.lock(); defer { lock.unlock() }
        return calls
    }

    /// 除了 print / print-disabled 之外的命令。
    var mutating: [[String]] {
        recorded.filter { LaunchctlCommand.mutatingVerbs.contains($0.first ?? "") }
    }

    func run(_ arguments: [String]) -> LaunchctlResult {
        lock.lock(); defer { lock.unlock() }
        calls.append(arguments)
        switch arguments.first {
        case "print":
            let label = String(arguments[1].split(separator: "/").last ?? "")
            guard var sequence = states[label], !sequence.isEmpty else {
                return LaunchctlResult(exitCode: 113, output: "Could not find service \"\(label)\" in domain for user gui: 501\n")
            }
            let next = sequence.count > 1 ? sequence.removeFirst() : sequence[0]
            states[label] = sequence
            guard let job = next else {
                return LaunchctlResult(exitCode: 113, output: "Could not find service \"\(label)\"\n")
            }
            var text = "gui/501/\(label) = {\n\tstate = \(job.state ?? "")\n"
            if let pid = job.pid { text += "\tpid = \(pid)\n" }
            if let code = job.lastExitCode { text += "\tlast exit code = \(code)\n" }
            return LaunchctlResult(exitCode: 0, output: text + "}\n")
        case "print-disabled":
            return LaunchctlResult(exitCode: 0, output: printDisabledOutput)
        case "kickstart":
            return LaunchctlResult(exitCode: kickstartExitCode, output: "")
        default:
            return LaunchctlResult(exitCode: 0, output: "")
        }
    }
}

/// 假的 SMAppService。
final class FakeRegistry: AgentRegistry, @unchecked Sendable {
    private let lock = NSLock()
    private var statuses: [String: ServiceRegistration] = [:]
    private var calls: [String] = []
    var registerResult: RegisterResult = .registered
    /// 不是 nil 时学真的 `SMAppServiceRegistry`：`set` 进来的当成 SMAppService 报的原始状态，再按「plist 文件
    /// 在不在包里」过一遍 `BundledControl.resolveRegistration`。
    var plistInBundle: Bool?
    /// 注册之后 launchctl 里出现的状态（nil = 不动 launchctl）。
    var onRegister: ((String) -> Void)?
    var onUnregister: ((String) -> Void)?

    func set(_ plist: String, _ status: ServiceRegistration) {
        lock.lock(); defer { lock.unlock() }
        statuses[plist] = status
    }

    var recorded: [String] {
        lock.lock(); defer { lock.unlock() }
        return calls
    }

    func status(_ plistName: String) -> ServiceRegistration {
        lock.lock(); defer { lock.unlock() }
        let reported = statuses[plistName] ?? .notRegistered
        guard let plistInBundle else { return reported }
        return BundledControl.resolveRegistration(reported: reported, plistInBundle: plistInBundle)
    }

    func register(_ plistName: String) -> RegisterResult {
        lock.lock()
        calls.append("register \(plistName)")
        if registerResult == .registered { statuses[plistName] = .enabled }
        if registerResult == .requiresApproval { statuses[plistName] = .requiresApproval }
        let result = registerResult
        lock.unlock()
        onRegister?(plistName)
        return result
    }

    func unregister(_ plistName: String) async -> UnregisterResult {
        lock.lock()
        calls.append("unregister \(plistName)")
        let was = statuses[plistName] ?? .notRegistered
        statuses[plistName] = .notRegistered
        lock.unlock()
        onUnregister?(plistName)
        return was == .notRegistered ? .notRegistered : .unregistered
    }
}

private let running = LaunchdJob(state: "running", pid: 4242)
private let stopped = LaunchdJob(state: "not running", lastExitCode: "1")

// ── 纯判断 ─────────────────────────────────────────────

final class BundledControlTests: XCTestCase {
    func testClassifyRegister() {
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: nil, errorText: nil, statusAfter: .enabled), .registered)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: nil, errorText: nil, statusAfter: .requiresApproval), .requiresApproval)
        // 已经注册过：对「打开」来说是成了。
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 12, errorText: "already", statusAfter: .enabled), .registered)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 12, errorText: "already", statusAfter: .notRegistered), .registered)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 11, errorText: "denied", statusAfter: .notRegistered), .requiresApproval)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 1, errorText: "x", statusAfter: .requiresApproval), .requiresApproval)
        // 这里的 `.notFound` 已经是「文件真的不在包里」（过了 `resolveRegistration`）：包坏了。
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 8, errorText: "x", statusAfter: .notFound), .notFound)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: nil, errorText: nil, statusAfter: .notFound), .notFound)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 3, errorText: "bad sig", statusAfter: .notRegistered), .failed("bad sig"))
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: nil, errorText: nil, statusAfter: .notRegistered), .registered)
    }

    /// 真机日志（2026-12-07）：从没注册过的服务，SMAppService 报 `.notFound`。包里有没有 plist 看文件，不看它。
    func testNotFoundFromSMAppServiceIsNotABrokenInstall() {
        // 文件在：`.notFound` = 没注册（去注册）。
        XCTAssertEqual(BundledControl.resolveRegistration(reported: .notFound, plistInBundle: true), .notRegistered)
        XCTAssertEqual(BundledControl.resolveRegistration(reported: .notRegistered, plistInBundle: true), .notRegistered)
        // 文件不在：才是包坏了，SMAppService 说没注册也一样。
        XCTAssertEqual(BundledControl.resolveRegistration(reported: .notFound, plistInBundle: false), .notFound)
        XCTAssertEqual(BundledControl.resolveRegistration(reported: .notRegistered, plistInBundle: false), .notFound)
        // launchd 手上已经有它：照原样。
        for inBundle in [true, false] {
            XCTAssertEqual(BundledControl.resolveRegistration(reported: .enabled, plistInBundle: inBundle), .enabled)
            XCTAssertEqual(BundledControl.resolveRegistration(reported: .requiresApproval, plistInBundle: inBundle), .requiresApproval)
        }

        let label = "com.speech2agent.app.wsgateway"
        let fresh = BundledControl.resolveRegistration(reported: .notFound, plistInBundle: true)
        XCTAssertEqual(BundledControl.startStep(registration: fresh, lookup: .notLoaded, label: label), .register)
        XCTAssertEqual(BundledControl.status(registration: fresh, lookup: .notLoaded, label: label).exitCode, 1)
        XCTAssertEqual(BundledControl.status(registration: fresh, lookup: .notLoaded, label: label).detail, .notRegistered)
        XCTAssertEqual(BundledControl.stopStep(registration: fresh, label: label), .waitOnly)

        // 文件在、`register()` 抛了错、之后还是报 `.notFound`：报那个真错，不说「包里没有 plist」。
        let text = "SMAppServiceErrorDomain 1: Operation not permitted"
        let failed = BundledControl.classifyRegister(errorCode: 1, errorText: text, statusAfter: fresh)
        XCTAssertEqual(failed, .failed(text))
        let outcome = BundledControl.registerFailure(failed, label: label)
        XCTAssertEqual(outcome?.exitCode, 1)
        XCTAssertEqual(outcome?.output.contains(text), true)
        XCTAssertEqual(outcome?.output.contains("包里没有"), false)
        // 错误码该怎么认还怎么认。
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 12, errorText: "already", statusAfter: fresh), .registered)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 11, errorText: "denied", statusAfter: fresh), .requiresApproval)

        // 文件不在：拒绝，-1。
        let broken = BundledControl.resolveRegistration(reported: .notFound, plistInBundle: false)
        XCTAssertEqual(BundledControl.classifyRegister(errorCode: 1, errorText: text, statusAfter: broken), .notFound)
        XCTAssertEqual(BundledControl.restartRefusal(registration: broken, label: label)?.exitCode, ConsoleProblem.scriptNotRunExitCode)
    }

    func testBundledPlistPath() {
        XCTAssertEqual(BundledControl.bundledPlistPath(bundlePath: "/Applications/Ahoy.app", plistName: "com.speech2agent.app.wsgateway.plist"),
                       "/Applications/Ahoy.app/Contents/Library/LaunchAgents/com.speech2agent.app.wsgateway.plist")
        XCTAssertEqual(BundledControl.bundledPlistPath(bundlePath: "/Applications/Ahoy.app/", plistName: "a.plist"),
                       "/Applications/Ahoy.app/Contents/Library/LaunchAgents/a.plist")
    }

    func testClassifyUnregister() {
        XCTAssertEqual(BundledControl.classifyUnregister(errorCode: nil, errorText: nil, statusAfter: .notRegistered), .unregistered)
        XCTAssertEqual(BundledControl.classifyUnregister(errorCode: 6, errorText: "nf", statusAfter: .enabled), .notRegistered)
        XCTAssertEqual(BundledControl.classifyUnregister(errorCode: 2, errorText: "x", statusAfter: .notRegistered), .notRegistered)
        XCTAssertEqual(BundledControl.classifyUnregister(errorCode: 2, errorText: "x", statusAfter: .enabled), .failed("x"))
    }

    func testStartSteps() {
        let label = "com.speech2agent.app.wsgateway"
        XCTAssertEqual(BundledControl.startStep(registration: .notRegistered, lookup: .notLoaded, label: label), .register)
        XCTAssertEqual(BundledControl.startStep(registration: .enabled, lookup: .loaded(running), label: label), .alreadyRunning)
        XCTAssertEqual(BundledControl.startStep(registration: .enabled, lookup: .loaded(stopped), label: label), .kickstart)
        XCTAssertEqual(BundledControl.startStep(registration: .enabled, lookup: .notLoaded, label: label), .reRegister)
        guard case .refuse(let approval) = BundledControl.startStep(registration: .requiresApproval, lookup: .notLoaded, label: label) else {
            return XCTFail("要批准时不注册")
        }
        XCTAssertEqual(approval.exitCode, 1)
        XCTAssertEqual(approval.detail, .requiresApproval)
        guard case .refuse(let missing) = BundledControl.startStep(registration: .notFound, lookup: .notLoaded, label: label) else {
            return XCTFail("包里没 plist")
        }
        XCTAssertEqual(missing.exitCode, ConsoleProblem.scriptNotRunExitCode)
        // 说的是文件不在，不再拿 SMAppService 的状态当理由。
        XCTAssertTrue(missing.output.contains("Contents/Library/LaunchAgents"))
        XCTAssertFalse(missing.output.contains("SMAppService"))
    }

    /// 和 `gatewayctl.sh status` 同一个退出码约定：0 = 在跑，其余 1。
    func testStatusMapping() {
        let label = "l"
        XCTAssertEqual(BundledControl.status(registration: .enabled, lookup: .loaded(running), label: label).exitCode, 0)
        XCTAssertEqual(BundledControl.status(registration: .enabled, lookup: .loaded(stopped), label: label).exitCode, 1)
        XCTAssertEqual(BundledControl.status(registration: .enabled, lookup: .notLoaded, label: label).exitCode, 1)
        XCTAssertEqual(BundledControl.status(registration: .enabled, lookup: .failed(-1), label: label).exitCode, 1)
        let off = BundledControl.status(registration: .notRegistered, lookup: .notLoaded, label: label)
        XCTAssertEqual(off.exitCode, 1)
        XCTAssertEqual(off.detail, .notRegistered)
        let approval = BundledControl.status(registration: .requiresApproval, lookup: .loaded(running), label: label)
        XCTAssertEqual(approval.exitCode, 1)
        XCTAssertEqual(approval.detail, .requiresApproval)
        XCTAssertEqual(BundledControl.status(registration: .notFound, lookup: .notLoaded, label: label).exitCode, -1)
        // 控制台的状态机只看退出码：0 → 开，1 → 关。
        XCTAssertEqual(GatewayConsole.run(forExitCode: 0), .running)
        XCTAssertEqual(GatewayConsole.run(forExitCode: 1), .stopped)
    }

    /// 关着的不给「重启」偷偷打开（同 `gatewayctl restart` 在 disabled 时退 1）。
    func testRestartRefusesWhenOff() {
        XCTAssertNil(BundledControl.restartRefusal(registration: .enabled, label: "l"))
        XCTAssertEqual(BundledControl.restartRefusal(registration: .notRegistered, label: "l")?.exitCode, 1)
        XCTAssertEqual(BundledControl.restartRefusal(registration: .notRegistered, label: "l")?.detail, .notRegistered)
        XCTAssertEqual(BundledControl.restartRefusal(registration: .requiresApproval, label: "l")?.detail, .requiresApproval)
        XCTAssertEqual(BundledControl.restartResult(exitCode: 0, output: "", label: "l").exitCode, 0)
        XCTAssertEqual(BundledControl.restartResult(exitCode: 113, output: "nf", label: "l").detail, .notRegistered)
    }

    func testStopSteps() {
        XCTAssertEqual(BundledControl.stopStep(registration: .enabled, label: "l"), .unregister)
        XCTAssertEqual(BundledControl.stopStep(registration: .requiresApproval, label: "l"), .unregister)
        XCTAssertEqual(BundledControl.stopStep(registration: .notRegistered, label: "l"), .waitOnly)
        XCTAssertEqual(BundledControl.stopResult(.notLoaded, label: "l", waited: 0).exitCode, 0)
        XCTAssertEqual(BundledControl.stopResult(.loaded(stopped), label: "l", waited: 0).exitCode, 0)
        XCTAssertEqual(BundledControl.stopResult(.loaded(LaunchdJob(state: "SIGTERMed")), label: "l", waited: 10).exitCode, 1)
    }

    func testRefusals() {
        XCTAssertNil(BundledControl.locationRefusal(.ok))
        XCTAssertNil(BundledControl.locationRefusal(.moved(from: "/Applications/Old.app")))
        XCTAssertEqual(BundledControl.locationRefusal(.translocated)?.detail, .translocated)
        XCTAssertEqual(BundledControl.locationRefusal(.notInApplications)?.detail, .notInApplications)
        XCTAssertEqual(BundledControl.locationRefusal(.otherCopy("/Applications/Ahoy.app"))?.detail, .wrongCopy("/Applications/Ahoy.app"))
        XCTAssertEqual(BundledControl.foreignOwnerRefusal("com.speech2agent.wsgateway")?.detail, .foreignOwner("com.speech2agent.wsgateway"))
        XCTAssertNil(BundledControl.foreignOwnerRefusal(nil))
        XCTAssertEqual(BundledControl.notConfiguredRefusal(configExists: false)?.detail, .notConfigured)
        XCTAssertNil(BundledControl.notConfiguredRefusal(configExists: true))
    }

    func testForeignOwnerLabels() {
        XCTAssertEqual(ForeignOwner.label(for: .gateway, mode: .repository), "com.speech2agent.app.wsgateway")
        XCTAssertEqual(ForeignOwner.label(for: .taskServer, mode: .repository), "com.speech2agent.app.taskserver")
        XCTAssertEqual(ForeignOwner.label(for: .remote, mode: .repository), "com.speech2agent.app.irohbridge")
        XCTAssertEqual(ForeignOwner.label(for: .gateway, mode: .bundled), "com.speech2agent.wsgateway")
        XCTAssertEqual(ForeignOwner.label(for: .taskServer, mode: .bundled), "com.speech2agent.taskserver")
        XCTAssertEqual(ForeignOwner.label(for: .remote, mode: .bundled), "com.speech2agent.irohbridge")
        XCTAssertTrue(ForeignOwner.isBundledLabel("com.speech2agent.app.wsgateway"))
        XCTAssertFalse(ForeignOwner.isBundledLabel("com.speech2agent.wsgateway"))
    }
}

// ── 模式选择、清单、包里的 plist ───────────────────────────

final class BundledModeChoiceTests: XCTestCase {
    private var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("mode-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    /// 和 `scripts/release-mac.sh` 第 5 步写的清单同一个形状。
    static let manifestJSON = """
    {
      "format": 1,
      "version": "0.1.0",
      "build": "321",
      "git_commit": "0000000000000000000000000000000000000000",
      "bundle_identifier": "io.github.miunoo.ahoy.mac",
      "arch": "arm64",
      "python": {"implementation": "cpython", "version": "3.12.8", "distribution": "python-build-standalone"},
      "layout": {
        "launcher": "Helpers/Ahoy Services",
        "libpython": "Frameworks/libpython3.12.dylib",
        "python_home": "Resources/ahoy-runtime/python",
        "site_packages": "Resources/ahoy-runtime/python/lib/python3.12/site-packages",
        "iroh_helper": "Helpers/speech2agent-iroh",
        "launch_agents": "Library/LaunchAgents"
      },
      "entry_points": {
        "ws": {"label": "com.speech2agent.app.wsgateway", "program": "Helpers/Ahoy Services", "arguments": ["ws"], "module": "voice_gateway.ws_server"},
        "task": {"label": "com.speech2agent.app.taskserver", "program": "Helpers/Ahoy Services", "arguments": ["task"], "module": "task_server"},
        "iroh": {"label": "com.speech2agent.app.irohbridge", "program": "Helpers/speech2agent-iroh", "arguments": ["serve", "--bundled"]}
      }
    }
    """

    /// 一个拼好的假包（`Contents/Resources/ahoy-runtime/ahoy-runtime.json`）→ 打包模式。
    func testAssembledBundleResolvesToBundled() throws {
        let resources = dir.appendingPathComponent("Ahoy.app/Contents/Resources", isDirectory: true)
        let manifest = ServiceModeChoice.manifestURL(resources: resources)
        try FileManager.default.createDirectory(at: manifest.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data(Self.manifestJSON.utf8).write(to: manifest)
        let exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, resources: resources, fileExists: exists), .bundled)
        // 开发者覆盖：照样仓库模式。
        XCTAssertEqual(ServiceModeChoice.resolve(override: "repository", resources: resources, fileExists: exists), .repository)
        // 别的值不认（从不存「打包」）。
        XCTAssertEqual(ServiceModeChoice.resolve(override: "bundled", resources: resources, fileExists: exists), .bundled)
    }

    /// Xcode 编的 Debug 包（以及这个测试 bundle）没有清单 → 仓库模式（主人每天用的就是它）。
    func testDebugBundleWithoutManifestIsRepository() {
        let resources = dir.appendingPathComponent("Ahoy.app/Contents/Resources", isDirectory: true)
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, resources: resources, fileExists: { FileManager.default.fileExists(atPath: $0) }), .repository)
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, resources: nil, fileExists: { _ in true }), .repository)
        let here = Bundle(for: Self.self)
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, resources: here.resourceURL,
                                                 fileExists: { FileManager.default.fileExists(atPath: $0) }), .repository)
        XCTAssertEqual(ServiceModeChoice.resolve(override: nil, resources: Bundle.main.resourceURL,
                                                 fileExists: { FileManager.default.fileExists(atPath: $0) }), .repository)
    }

    func testStoredOverride() {
        XCTAssertEqual(ServiceModeChoice.storedOverride(repositoryMode: true), "repository")
        XCTAssertNil(ServiceModeChoice.storedOverride(repositoryMode: false))
    }

    func testManifestParse() throws {
        let manifest = try XCTUnwrap(RuntimeManifest.parse(Data(Self.manifestJSON.utf8)))
        XCTAssertEqual(manifest.format, 1)
        XCTAssertEqual(manifest.version, "0.1.0")
        XCTAssertEqual(manifest.build, "321")
        // 清单里的 label 和 `ServiceLayout.bundled` 的一致。
        let layout = ServiceLayout.bundled(home: URL(fileURLWithPath: "/Users/someone"))
        XCTAssertEqual(manifest.labels["ws"], layout.label(.gateway))
        XCTAssertEqual(manifest.labels["task"], layout.label(.taskServer))
        XCTAssertEqual(manifest.labels["iroh"], layout.label(.remote))
        XCTAssertNil(RuntimeManifest.parse(Data("{}".utf8)))
        XCTAssertNil(RuntimeManifest.parse(Data("not json".utf8)))
    }

    /// 仓库里那三个 plist（`release-mac.sh` 拷进 `Contents/Library/LaunchAgents/`）：文件名、Label 和
    /// `ServiceLayout.bundled` 的 label 一致（`SMAppService.agent(plistName:)` 用的就是 `<label>.plist`）。
    func testBundledLaunchAgentPlistsMatchLayout() throws {
        let configs = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Configs/LaunchAgents", isDirectory: true)
        let layout = ServiceLayout.bundled(home: URL(fileURLWithPath: "/Users/someone"))
        for service in ServiceID.allCases {
            let url = configs.appendingPathComponent(layout.label(service) + ".plist")
            let plist = try XCTUnwrap(PropertyListSerialization.propertyList(from: Data(contentsOf: url), format: nil) as? [String: Any])
            XCTAssertEqual(plist["Label"] as? String, layout.label(service))
            XCTAssertEqual(plist["AssociatedBundleIdentifiers"] as? [String], ["io.github.miunoo.ahoy.mac"])
            XCTAssertNotNil(plist["BundleProgram"] as? String)
        }
    }
}

// ── 首启、自己那条连接、版本检查 ─────────────────────────

final class FirstRunPlanTests: XCTestCase {
    func testFreshInstallCreatesConfigAndRegistersAll() throws {
        let plan = FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: nil,
                                       scriptAgentsLoaded: false, busyPorts: [], newToken: "TOKEN")
        XCTAssertNil(plan.blocker)
        XCTAssertEqual(plan.registration, .all)
        XCTAssertEqual(plan.ports, .standard)
        let text = try XCTUnwrap(plan.createConfig)
        XCTAssertEqual(text, ServiceConfigSchema.firstRun(token: "TOKEN", ports: .standard, exposure: .lan))
        XCTAssertTrue(text.contains("WS_HOST=0.0.0.0\n"))
        XCTAssertTrue(text.contains("TASK_SERVER_HOST=127.0.0.1\n"))
        XCTAssertTrue(text.contains("WS_AUTH_TOKEN=TOKEN\n"))
    }

    /// 端口被别的（不是老服务）占着：挑下一个候选。
    func testBusyPortsPickNextCandidate() {
        let plan = FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: nil,
                                       scriptAgentsLoaded: false, busyPorts: [8092, 8091], newToken: "T")
        XCTAssertEqual(plan.ports, PortPlan(ws: 18092, task: 18091))
        XCTAssertTrue(plan.createConfig?.contains("TASK_SERVER_URL=http://127.0.0.1:18091\n") ?? false)
    }

    /// 8091/8092 被脚本装的老服务占着：**不**悄悄换端口，报「发现老安装」，不建配置、不注册。
    func testScriptAgentsHoldingPortsMeansExistingInstall() {
        let plan = FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: nil,
                                       scriptAgentsLoaded: true, busyPorts: [8091, 8092], newToken: "T")
        XCTAssertEqual(plan.blocker, .existingInstall(nil))
        XCTAssertNil(plan.createConfig)
        XCTAssertEqual(plan.registration, .none)
    }

    func testMigrationPlanMeansExistingInstall() {
        let migration = MigrationPlan(repoRoot: "/r", items: [.copyConfig], agentsToStop: [])
        let plan = FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: migration,
                                       scriptAgentsLoaded: false, busyPorts: [], newToken: "T")
        XCTAssertEqual(plan.blocker, .existingInstall(migration))
        XCTAssertNil(plan.createConfig)
        XCTAssertEqual(plan.registration, .none)
    }

    func testWrongLocationDoesNothing() {
        for location in [BundleLocation.translocated, .notInApplications, .otherCopy("/Applications/Ahoy.app")] {
            let plan = FirstRunPlan.decide(configExists: false, configToken: nil, location: location, state: nil, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: [], newToken: "T")
            XCTAssertEqual(plan, FirstRunPlan(blocker: .location(location)))
        }
    }

    func testPortsExhaustedAndNoRandomness() {
        let all = Set(PortPlan.wsCandidates + PortPlan.taskCandidates)
        XCTAssertEqual(FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: all, newToken: "T").blocker, .portsExhausted)
        XCTAssertEqual(FirstRunPlan.decide(configExists: false, configToken: nil, location: .ok, state: nil, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: [], newToken: nil).blocker, .noRandomness)
    }

    func testExistingConfig() {
        let done = ServiceState(registeredBundlePath: "/Applications/Ahoy.app", setupCompleted: true)
        // 走完了：什么都不做（用户「停止」过的服务不会被偷偷注册回来）。
        XCTAssertEqual(FirstRunPlan.decide(configExists: true, configToken: "t", location: .ok, state: done, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: [], newToken: nil), FirstRunPlan())
        // 没走完：再注册一遍。
        XCTAssertEqual(FirstRunPlan.decide(configExists: true, configToken: "t", location: .ok, state: nil, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: [], newToken: nil).registration, .all)
        // 没走完但老服务加载着：不注册。
        let blocked = FirstRunPlan.decide(configExists: true, configToken: "t", location: .ok, state: nil, migration: nil,
                                          scriptAgentsLoaded: true, busyPorts: [], newToken: nil)
        XCTAssertEqual(blocked.registration, .none)
        XCTAssertEqual(blocked.blocker, .existingInstall(nil))
        // 口令空了：补一个。
        XCTAssertEqual(FirstRunPlan.decide(configExists: true, configToken: "", location: .ok, state: done, migration: nil,
                                           scriptAgentsLoaded: false, busyPorts: [], newToken: "NEW").fillToken, "NEW")
        // 挪过：重新注册。
        XCTAssertEqual(FirstRunPlan.decide(configExists: true, configToken: "t", location: .moved(from: "/Applications/Old.app"),
                                           state: done, migration: nil, scriptAgentsLoaded: false, busyPorts: [],
                                           newToken: nil).registration, .reRegister)
    }

    func testFactsAndAggregate() {
        XCTAssertEqual(FirstRunPlan.aggregate([.gateway: .enabled, .taskServer: .enabled, .remote: .enabled]), .enabled)
        XCTAssertEqual(FirstRunPlan.aggregate([.gateway: .enabled, .taskServer: .requiresApproval, .remote: .enabled]), .requiresApproval)
        XCTAssertEqual(FirstRunPlan.aggregate([.gateway: .enabled]), .notRegistered)
        XCTAssertEqual(FirstRunPlan.aggregate([.gateway: .notFound, .taskServer: .enabled, .remote: .enabled]), .notFound)
        // 全新安装：SMAppService 三个都报 `.notFound`，文件都在 → 汇总是「没注册」，不是包坏了。
        let fresh = BundledControl.resolveRegistration(reported: .notFound, plistInBundle: true)
        XCTAssertEqual(FirstRunPlan.aggregate([.gateway: fresh, .taskServer: fresh, .remote: fresh]), .notRegistered)

        let blocked = FirstRunPlan(blocker: .existingInstall(nil))
        let facts = FirstRunPlan.facts(plan: blocked, location: .ok, configExists: false, registrations: [:])
        XCTAssertTrue(facts.existingInstallFound)
        XCTAssertEqual(SetupProgress.evaluate(facts).step, .existingInstall)

        let ok = FirstRunPlan.facts(plan: FirstRunPlan(), location: .ok, configExists: true,
                                    registrations: [.gateway: .enabled, .taskServer: .enabled, .remote: .requiresApproval])
        XCTAssertEqual(SetupProgress.evaluate(ok), SetupProgress(step: .createServices, needsApproval: true))
        let wrong = FirstRunPlan.facts(plan: FirstRunPlan(blocker: .location(.translocated)), location: .translocated,
                                       configExists: false, registrations: [:])
        XCTAssertEqual(SetupProgress.evaluate(wrong).step, .location)
    }

    func testServiceStateRoundTrip() throws {
        let state = ServiceState(registeredBundlePath: "/Applications/Ahoy.app", setupCompleted: true)
        XCTAssertEqual(ServiceState.parse(state.encoded()), state)
        XCTAssertNil(ServiceState.parse(Data("nope".utf8)))
    }

    /// §1.3 H：打包模式里 Mac 自己连本机回环，口令和端口来自配置文件。
    func testOwnConnectionTarget() {
        XCTAssertEqual(OwnConnectionTarget.from(config: ["WS_AUTH_TOKEN": "abc", "WS_PORT": "18092"]),
                       OwnConnectionTarget(url: "ws://127.0.0.1:18092", token: "abc"))
        XCTAssertEqual(OwnConnectionTarget.from(config: ["WS_AUTH_TOKEN": "abc"]), OwnConnectionTarget(url: "ws://127.0.0.1:8092", token: "abc"))
        XCTAssertEqual(OwnConnectionTarget.from(config: ["WS_AUTH_TOKEN": "abc", "WS_PORT": "nope"])?.url, "ws://127.0.0.1:8092")
        XCTAssertNil(OwnConnectionTarget.from(config: ["WS_PORT": "8092"]))
        XCTAssertNil(OwnConnectionTarget.from(config: ["WS_AUTH_TOKEN": "  "]))
    }
}

final class ServiceVersionCheckTests: XCTestCase {
    private let bundle = ServiceVersionCheck.Build(version: "0.2.0", build: "300")
    private let current = ServiceVersionCheck.Reported.reports(.init(version: "0.2.0", build: "300"))
    private let old = ServiceVersionCheck.Reported.reports(.init(version: "0.1.0", build: "250"))
    private let unversioned = ServiceVersionCheck.Reported.reports(.init(version: nil, build: nil))

    func testAllCurrentDoesNothing() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: current, .taskServer: current, .remote: current],
                                                taskProbe: TaskServerProbe(reachable: true), callActive: false), [])
    }

    func testOldServicesRestart() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: old, .taskServer: old, .remote: old],
                                                taskProbe: TaskServerProbe(reachable: true), callActive: false),
                       [.restart(.gateway), .restart(.taskServer), .restart(.remote)])
    }

    /// 没报版本（这个改动之前的服务）算不一致；只差构建号也算。
    func testMissingVersionOrBuildCountsAsMismatch() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.remote: unversioned],
                                                taskProbe: nil, callActive: false), [.restart(.remote)])
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: .reports(.init(version: "0.2.0", build: "dev"))],
                                                taskProbe: nil, callActive: false), [.restart(.gateway)])
    }

    func testNotRunningOrUnknownIsLeftAlone() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: .unknown, .taskServer: .notRunning],
                                                taskProbe: .unreachable, callActive: false), [])
    }

    func testGatewayWaitsForCall() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: old], taskProbe: nil, callActive: true),
                       [.waitForCall(.gateway)])
    }

    /// 有任务没做完：不重启，交出现成的确认那句。
    func testTaskServerWithActiveTasksAsksFirst() throws {
        let busy = TaskServerProbe(reachable: true, active: 2)
        let question = try XCTUnwrap(TaskServerRestart.confirmation(for: busy))
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.taskServer: old], taskProbe: busy, callActive: false),
                       [.askFirst(.taskServer, question)])
    }

    func testAlreadyRestartedIsNotRepeated() {
        XCTAssertEqual(ServiceVersionCheck.plan(bundle: bundle, reported: [.gateway: old, .remote: old], taskProbe: nil,
                                                callActive: false, alreadyRestarted: [.gateway]), [.restart(.remote)])
    }

    /// 服务报版本的那几处：`/health` 的 version/build、iroh 状态文件的 service_version/service_build。
    func testReportedVersionsAreDecoded() throws {
        let probe = TaskServerProbe(body: Data(#"{"active":0,"capabilities":["cancel"],"version":"0.2.0","build":"300"}"#.utf8))
        XCTAssertEqual(probe.version, "0.2.0")
        XCTAssertEqual(probe.build, "300")
        XCTAssertNil(TaskServerProbe(body: Data(#"{"active":0}"#.utf8)).build)
        let status = try XCTUnwrap(IrohServiceStatus.parse(Data(#"{"endpoint_id":"","online":true,"pid":1,"service_version":"0.2.0","service_build":"300"}"#.utf8)))
        XCTAssertEqual(status.serviceVersion, "0.2.0")
        XCTAssertEqual(status.serviceBuild, "300")
        XCTAssertNil(try XCTUnwrap(IrohServiceStatus.parse(Data(#"{"online":true}"#.utf8))).serviceBuild)
    }
}

// ── 跟着模式变的话 ─────────────────────────────────────

final class ServiceTextsTests: XCTestCase {
    /// 仓库模式：和以前**同一个本地化键**（字面量照抄重构前的写法）。
    func testRepositoryWordingIsUnchanged() {
        XCTAssertEqual(ServiceTexts.consoleTokenMissingLong(.repository),
                       String(localized: "读不到本机口令（data/console_token）。任务服务启动过一次才会生成；数据目录改过的话检查「仓库路径」。"))
        XCTAssertEqual(ServiceTexts.consoleTokenMissing(.repository), String(localized: "读不到本机口令（data/console_token）"))
        XCTAssertEqual(ServiceTexts.fromConfigFile(.repository), String(localized: "来自 .env"))
        XCTAssertEqual(ServiceTexts.remoteFirstUse(.repository),
                       String(localized: "第一次用：在仓库根目录跑 ./scripts/install-launchagents.sh iroh（要装 Xcode），之后在「…」菜单里启停。"))
        XCTAssertEqual(ServiceTexts.controlNotRun(.repository),
                       String(localized: "控制脚本没能运行。到设置里确认「仓库路径」填的是 Ahoy 的仓库文件夹。"))
        XCTAssertEqual(ServiceTexts.relayNoConfig(.repository), String(localized: "仓库根目录下没有 .env，先照 README 建好再来改。"))
        XCTAssertEqual(ServiceTexts.relayWriteFailed(.repository, "x"), String(localized: "写不进 .env：\("x")"))
        // 退出码 -1、不带具体原因：和以前一样。
        let problem = ConsoleProblem.scriptFailed(plain: "p", exitText: "e", exitCode: -1, detail: nil, log: .gateway)
        XCTAssertEqual(problem.text, String(localized: "控制脚本没能运行。到设置里确认「仓库路径」填的是 Ahoy 的仓库文件夹。"))
        XCTAssertEqual(problem.log, .folder)
        XCTAssertEqual(ConsoleProblem.scriptFailed(plain: "p", exitText: "e", exitCode: 1, detail: nil, log: .gateway).text, "p")
    }

    /// 打包模式：不提仓库、脚本、README、python、data/ 路径。
    func testBundledWordingNeverMentionsTheRepository() {
        let texts = [
            ServiceTexts.consoleTokenMissingLong(.bundled), ServiceTexts.consoleTokenMissing(.bundled),
            ServiceTexts.fromConfigFile(.bundled), ServiceTexts.remoteFirstUse(.bundled), ServiceTexts.controlNotRun(.bundled),
            ServiceTexts.relayNoConfig(.bundled), ServiceTexts.relayWriteFailed(.bundled, "x"),
        ]
        for text in texts {
            for word in ["仓库", "scripts", "README", "python", "data/console_token", ".env", "repo"] {
                XCTAssertFalse(text.contains(word), "\(text) 里有 \(word)")
            }
        }
    }

    /// 明细那一行什么时候是 `gatewayctl.sh` 的原话（英文界面上要标出来）：只有仓库模式、脚本真跑了、App 没给具体原因。
    func testOnlyRepositoryScriptOutputIsLabelledAsRaw() {
        XCTAssertTrue(ConsoleProblem.detailIsScriptOutput(exitCode: 1, mode: .repository, serviceDetail: nil))
        XCTAssertFalse(ConsoleProblem.detailIsScriptOutput(exitCode: 1, mode: .bundled, serviceDetail: nil), "打包模式那句是 App 自己写的")
        XCTAssertFalse(ConsoleProblem.detailIsScriptOutput(exitCode: 1, mode: .repository, serviceDetail: .foreignOwner("l")),
                       "「另一种模式占着」也是 App 自己写的")
        XCTAssertFalse(ConsoleProblem.detailIsScriptOutput(exitCode: ConsoleProblem.scriptNotRunExitCode, mode: .repository, serviceDetail: nil),
                       "脚本没起来：那句是 App 说的")
        // 中文界面（单测 bundle）一字不差。
        let problem = ConsoleProblem.scriptFailed(plain: "p", exitText: "e", exitCode: 1, detail: " 网关没起来\n", log: .gateway)
        XCTAssertEqual(problem.diagnostic, "e：网关没起来")
    }

    func testServiceDetailWinsOverActionText() {
        let problem = ConsoleProblem.scriptFailed(plain: "p", exitText: "e", exitCode: 1, detail: "d", log: .gateway,
                                                  mode: .bundled, serviceDetail: .requiresApproval)
        XCTAssertEqual(problem.text, ServiceDetail.requiresApproval.userText)
        XCTAssertEqual(problem.log, .folder)
        XCTAssertTrue(problem.diagnostic?.contains("d") ?? false)
        let bundledNotRun = ConsoleProblem.scriptFailed(plain: "p", exitText: "e", exitCode: -1, detail: nil, log: .gateway, mode: .bundled)
        XCTAssertEqual(bundledNotRun.text, ServiceTexts.controlNotRun(.bundled))
        // 关着的服务按「重启」：说「先打开」，日志照旧指那个服务。
        XCTAssertEqual(TaskServerRestart.problem(exitCode: 1, serviceDetail: .notRegistered)?.log, .taskServer)
    }

    func testForeignOwnerTextNamesTheOtherSide() {
        let fromRepo = ServiceDetail.foreignOwner("com.speech2agent.app.wsgateway").userText
        let fromBundle = ServiceDetail.foreignOwner("com.speech2agent.wsgateway").userText
        XCTAssertTrue(fromRepo.contains("com.speech2agent.app.wsgateway"))
        XCTAssertTrue(fromBundle.contains("com.speech2agent.wsgateway"))
        XCTAssertNotEqual(fromRepo, fromBundle.replacingOccurrences(of: "com.speech2agent.wsgateway", with: "com.speech2agent.app.wsgateway"))
    }

    /// 配对检查：仓库模式和以前一样（`ConsolePairingTests` 钉着其余部分）；打包模式不提仓库 / python，也不出
    /// 「设置页里的 token 和 .env 不一样」（打包模式里它就是从配置文件同步的）。
    func testPairingHintsFollowMode() {
        let noToken = PairingReadiness.evaluate(tailscale: .notInstalled, env: [:], appToken: "", mode: .bundled)
        guard case .blocked(_, let detail) = noToken else { return XCTFail("没口令要挡住") }
        XCTAssertFalse(detail.contains("python"))
        XCTAssertFalse(detail.contains("仓库"))
        let repoNoToken = PairingReadiness.evaluate(tailscale: .notInstalled, env: [:], appToken: "")
        guard case .blocked(_, let repoDetail) = repoNoToken else { return XCTFail() }
        XCTAssertTrue(repoDetail.contains(PairingReadiness.tokenCommand))

        let loopback = PairingReadiness.evaluate(tailscale: .notInstalled, env: ["WS_AUTH_TOKEN": "t", "WS_HOST": "127.0.0.1"],
                                                 appToken: "t", mode: .bundled)
        guard case .blocked(_, let loopDetail) = loopback else { return XCTFail() }
        // 2026-12-07：不再叫人去手改设置文件，指到「高级设置…」里的「网络范围」。
        XCTAssertTrue(loopDetail.contains("高级设置"))
        XCTAssertFalse(loopDetail.contains("Application Support/Ahoy"))
        XCTAssertFalse(loopDetail.contains("仓库"))

        XCTAssertEqual(PairingReadiness.badPortTitle(.repository), String(localized: ".env 里的 WS_PORT 不对"))
        XCTAssertFalse(PairingReadiness.badPortTitle(.bundled).contains(".env"))
        // 2026-12-07：打包模式不叫人去改设置文件，指到「高级设置…」。仓库模式的话一字不差。
        XCTAssertFalse(PairingReadiness.badPortTitle(.bundled).contains("设置文件"))
        XCTAssertEqual(PairingReadiness.badPortDetail("abc", .repository), "现在是 abc，应该是一个端口号，比如 8092。")
        XCTAssertTrue(PairingReadiness.badPortDetail("abc", .bundled).contains("高级设置"))
        XCTAssertTrue(PairingReadiness.networkRangeFix.contains("高级设置") && PairingReadiness.networkRangeFix.contains(NetworkRange.lan.label))
        for bind in ["127.0.0.1", "192.168.9.9"] {
            let env = ["WS_AUTH_TOKEN": "t", "WS_HOST": bind]
            let lan = LANProbe(localHostName: "mac", primaryInterface: "en0", interfaces: [NetworkInterfaceAddress(name: "en0", ipv4: "192.168.1.5", isUp: true)])
            guard case .blocked(_, let detail) = PairingReadiness.evaluate(tailscale: .notInstalled, lan: lan, env: env, appToken: "t", mode: .bundled) else {
                return XCTFail("WS_HOST=\(bind) 应该出不了码")
            }
            XCTAssertTrue(detail.contains("高级设置") && detail.contains("网络范围"), detail)
            XCTAssertFalse(detail.contains(".env") || detail.contains("Application Support") || detail.contains("WS_HOST"), detail)
            guard case .blocked(_, let repo) = PairingReadiness.evaluate(tailscale: .notInstalled, lan: lan, env: env, appToken: "t", mode: .repository) else {
                return XCTFail("仓库模式 WS_HOST=\(bind) 应该出不了码")
            }
            XCTAssertTrue(repo.contains(".env") && repo.contains("WS_HOST"), repo)
        }
        XCTAssertEqual(PairingReadiness.address(tailscale: .notInstalled, env: ["WS_PORT": "x"], mode: .bundled),
                       .unavailable(PairingReadiness.badPortTitle(.bundled)))

        let lan = LANProbe(localHostName: "mac", primaryInterface: "en0",
                           interfaces: [NetworkInterfaceAddress(name: "en0", ipv4: "192.168.1.5", isUp: true)])
        let env = ["WS_AUTH_TOKEN": "t"]
        guard case .ready(_, let repoNotes) = PairingReadiness.evaluate(tailscale: .notInstalled, lan: lan, env: env, appToken: "stale")
        else { return XCTFail() }
        XCTAssertTrue(repoNotes.contains(String(localized: "Mac app 自己设置页里的 token 和 .env 不一样，Mac 这边会连不上网关。")))
        guard case .ready(_, let bundledNotes) = PairingReadiness.evaluate(tailscale: .notInstalled, lan: lan, env: env,
                                                                         appToken: "stale", mode: .bundled)
        else { return XCTFail() }
        XCTAssertFalse(bundledNotes.contains(String(localized: "Mac app 自己设置页里的 token 和 .env 不一样，Mac 这边会连不上网关。")))
    }
}
