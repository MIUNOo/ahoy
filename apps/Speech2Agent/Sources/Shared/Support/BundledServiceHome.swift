// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

// ── 打包模式的家（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1 / §2 / §3.1，WP7）────────────
//
// 配置在 `~/Library/Application Support/Ahoy/.env`，服务是 App 包里 `Contents/Library/LaunchAgents/` 下的三个
// plist，用 `SMAppService.agent(plistName:)` 注册。判断都在 `Protocol/BundledServiceControl.swift`（纯函数）；
// 这里按判断去调 SMAppService / launchctl——两样都经注入的接口（`AgentRegistry`、`LaunchctlRunner`），
// 单测换成假的。真的 SMAppService 在 `SMAppServiceRegistry.swift`（只进 App，不进单测）。
//
// 只 import Foundation，编进单测（`BundledServiceHomeTests`）。

/// SMAppService 那三个调用（单测换成假的）。`plistName` = `<label>.plist`。
protocol AgentRegistry: Sendable {
    func status(_ plistName: String) -> ServiceRegistration
    func register(_ plistName: String) -> RegisterResult
    func unregister(_ plistName: String) async -> UnregisterResult
}

/// 打包模式碰外界的全部口子。
struct BundledServiceEnvironment: Sendable {
    var registry: any AgentRegistry
    var launchctl: any LaunchctlRunner
    var uid: UInt32
    /// 等一会儿（单测里不真等）。
    var sleep: @Sendable (Double) async -> Void
    /// 某个路径上的 App 的 bundle id（另一份 App 还在不在，§2.5）。
    var bundleIdentifier: @Sendable (String) -> String?
    /// 候选端口里哪些被占了（首启挑端口，§3.1；之后只在自己的服务没在跑时用来看「端口是不是被别人占了」）。
    var busyPorts: @Sendable ([Int]) -> Set<Int>
    /// 新口令（`ServiceConfigSchema.randomToken`）。
    var randomToken: @Sendable () -> String?
}

final class BundledServiceHome: ServiceHome {
    let mode = ServiceMode.bundled
    let layout: ServiceLayout
    /// 这一份 App 的路径。
    let bundlePath: String
    let bundleIdentifier: String?
    /// 包里的运行时清单（版本号给 `ServiceVersionCheck`）。模式只看它在不在，解析不了也照样是打包模式。
    let manifest: RuntimeManifest?
    /// 用户的家目录（首启清单的搬家要用：`~/Library/LaunchAgents`、旧的 `iroh.key`）。
    let home: URL
    private let config: ServiceConfigFile
    private let env: BundledServiceEnvironment

    init(bundlePath: String, bundleIdentifier: String?, manifest: RuntimeManifest?, home: URL,
         environment: BundledServiceEnvironment) {
        self.bundlePath = bundlePath
        self.bundleIdentifier = bundleIdentifier
        self.manifest = manifest
        self.home = home
        layout = ServiceLayout.bundled(home: home)
        config = ServiceConfigFile(url: layout.configFile)
        env = environment
    }

    // ── 配置 ─────────────────────────────────────────────

    func read(_ keys: Set<String>) -> [String: String] {
        config.read(keys)
    }

    /// 文件不在时和仓库模式一样抛 `.noFile`（首启生成它的是 `prepare`，不是这里）。
    @discardableResult
    func write(_ changes: [String: String]) throws -> ConfigWriteResult {
        try config.write(changes)
    }

    var configExists: Bool {
        FileManager.default.fileExists(atPath: layout.configFile.path)
    }

    // ── service-state.json（§2.5）────────────────────────

    var stateFile: URL { layout.root.appendingPathComponent(ServiceState.fileName) }

    func readState() -> ServiceState? {
        (try? Data(contentsOf: stateFile)).flatMap(ServiceState.parse)
    }

    func writeState(_ state: ServiceState) throws {
        let dir = layout.root
        if !FileManager.default.fileExists(atPath: dir.path) {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: NSNumber(value: ServiceConfigFile.directoryMode)])
        }
        try ServiceConfigFile.replaceAtomically(stateFile, with: state.encoded(), mode: ServiceConfigFile.defaultMode)
    }

    /// 这一份 App 放得对不对（§2.5）。登记过的那一份还在、bundle id 也一样 = 这是第二份。
    func location() -> BundleLocation {
        let registered = readState()?.registeredBundlePath
        var stillExists = false
        if let registered, registered != bundlePath, FileManager.default.fileExists(atPath: registered) {
            stillExists = bundleIdentifier != nil && env.bundleIdentifier(registered) == bundleIdentifier
        }
        return BundleLocation.evaluate(bundlePath: bundlePath, home: home.path, registeredPath: registered,
                                       registeredStillExists: stillExists)
    }

    // ── 启停 ─────────────────────────────────────────────

    func registration(_ service: ServiceID) -> ServiceRegistration {
        env.registry.status(plistName(service))
    }

    private func plistName(_ service: ServiceID) -> String {
        layout.label(service) + ".plist"
    }

    private func lookup(_ label: String) -> LaunchdLookup {
        env.launchctl.lookup(label, uid: env.uid)
    }

    /// 映射见 `BundledServiceControl.swift` 文件头那张表。SMAppService 的调用和 launchctl 都可能阻塞，
    /// 整段挪到 detached 任务里（和仓库模式一样，不压主线程）。
    func perform(_ action: ServiceAction, _ service: ServiceID) async -> ServiceOutcome {
        await Task.detached(priority: .userInitiated) { [self] in
            switch action {
            case .start: return await start(service)
            case .stop: return await stop(service)
            case .restart: return restart(service)
            case .status: return status(service)
            }
        }.value
    }

    private func start(_ service: ServiceID) async -> ServiceOutcome {
        let label = layout.label(service)
        if let refusal = BundledControl.locationRefusal(location()) { return refusal }
        let foreign = ForeignOwner.label(for: service, mode: .bundled)
        if lookup(foreign).isLoaded, let refusal = BundledControl.foreignOwnerRefusal(foreign) { return refusal }
        if let refusal = BundledControl.notConfiguredRefusal(configExists: configExists) { return refusal }

        let plist = plistName(service)
        switch BundledControl.startStep(registration: env.registry.status(plist), lookup: lookup(label), label: label) {
        case .refuse(let outcome):
            return outcome
        case .alreadyRunning:
            return ServiceOutcome(exitCode: 0, output: String(localized: "\(label) 已在运行"))
        case .kickstart:
            _ = env.launchctl.run(LaunchctlCommand.kickstart(label, uid: env.uid, kill: false))
        case .register:
            if let failure = BundledControl.registerFailure(env.registry.register(plist), label: label) { return failure }
            recordRegistration()
        case .reRegister:
            _ = await env.registry.unregister(plist)
            if let failure = BundledControl.registerFailure(env.registry.register(plist), label: label) { return failure }
            recordRegistration()
        }
        // 等 launchd 说 running（RunAtLoad 拉起来要一会儿）。
        var waited = 0.0
        var current = lookup(label)
        while !current.isRunning, waited < BundledControl.startWaitSeconds {
            await env.sleep(BundledControl.startPollInterval)
            waited += BundledControl.startPollInterval
            current = lookup(label)
        }
        var result = BundledControl.startResult(current, label: label)
        // 没起来：看看是不是它的端口被别人占着（说得出原因就别只说「没能打开」）。
        if result.exitCode != 0, result.detail == nil, let port = portTakenByOther(service) {
            result.detail = .portTaken(port)
        }
        return result
    }

    // ── 端口被别人占了（2026-12-07，`TaskPortRepair`）──────────────

    /// 这个服务要听的端口（远程服务不听端口）。
    private func configuredPort(_ service: ServiceID) -> Int? {
        switch service {
        case .gateway:
            let raw = read(["WS_PORT"])["WS_PORT"]?.trimmingCharacters(in: .whitespaces) ?? ""
            return Int(raw).flatMap { (1...65535).contains($0) ? $0 : nil } ?? PairingReadiness.defaultPort
        case .taskServer:
            return TaskPortRepair.currentPort(config: read(TaskPortRepair.keys))
        case .remote:
            return nil
        }
    }

    /// 自己这份没在跑（launchd 说的）、它的端口却被占着 → 那个端口；否则 nil。只读：一次 `launchctl print`，
    /// 没在跑时再试着绑一下端口（不连任何人）。**在跑的时候不去绑**——那是它自己占着的。会阻塞，别在主线程调。
    func portTakenByOther(_ service: ServiceID) -> Int? {
        guard let port = configuredPort(service), !lookup(layout.label(service)).isRunning else { return nil }
        return env.busyPorts([port]).contains(port) ? port : nil
    }

    /// `portTakenByOther` 挪到后台线程的版本（`AppModel` 用）。
    func portConflict(_ service: ServiceID) async -> Int? {
        await Task.detached(priority: .utility) { [self] in portTakenByOther(service) }.value
    }

    /// 任务服务那个端口此刻的事实（给 `TaskPortRepair.Tracker`）。只读。`busy`：App 自己正在动任务服务。
    func taskPortObservation(busy: Bool) async -> TaskPortRepair.Observation {
        await Task.detached(priority: .utility) { [self] in
            let registration = env.registry.status(plistName(.taskServer))
            // 没注册（用户停掉的 / 还没装好）就不用往下看了。
            guard registration == .enabled, !busy else {
                return TaskPortRepair.Observation(mode: .bundled, registration: registration, ownRunning: nil,
                                                  portBusy: false, busy: busy)
            }
            let own = lookup(layout.label(.taskServer))
            let ownRunning: Bool?
            switch own {
            case .loaded(let job): ownRunning = job.isRunning
            case .notLoaded: ownRunning = false
            case .failed: ownRunning = nil
            }
            guard ownRunning == false else {
                return TaskPortRepair.Observation(mode: .bundled, registration: registration, ownRunning: ownRunning,
                                                  portBusy: false)
            }
            let port = TaskPortRepair.currentPort(config: read(TaskPortRepair.keys))
            return TaskPortRepair.Observation(
                mode: .bundled, registration: registration, ownRunning: false,
                portBusy: env.busyPorts([port]).contains(port),
                scriptAgentLoaded: lookup(ForeignOwner.label(for: .taskServer, mode: .bundled)).isLoaded
            )
        }.value
    }

    enum TaskPortRepairResult: Equatable, Sendable {
        /// 配置已改（只动了 `plan.writes` 那两行）；`plan.restarts` 是接下来要重启的。
        case changed(from: Int, to: Int, plan: ConfigChangePlan)
        /// 候选端口全被占了。
        case noFreePort(current: Int)
        case failed(String)
    }

    /// 给任务服务换一个空着的端口：只改 `TASK_SERVER_PORT` / `TASK_SERVER_URL` 两行（原子写，别的行原样）。
    /// **不重启任何东西**（那是 `AppModel` 的事，网关的重启要经过控制台的状态机），**不碰 `WS_*`**。
    func repairTaskPort() async -> TaskPortRepairResult {
        await Task.detached(priority: .utility) { [self] in
            let current = read(TaskPortRepair.keys)
            let from = TaskPortRepair.currentPort(config: current)
            let busy = env.busyPorts(PortPlan.taskCandidates)
            guard let to = TaskPortRepair.newPort(current: from, config: current, busy: busy) else {
                return .noFreePort(current: from)
            }
            let plan = TaskPortRepair.plan(port: to, current: current,
                                           gatewayRunning: lookup(layout.label(.gateway)).isRunning)
            do {
                try write(plan.writes)
            } catch {
                return .failed("\(error)")
            }
            return .changed(from: from, to: to, plan: plan)
        }.value
    }

    /// 记下「服务是这一份 App 注册的」（§2.5，另一份 App 据此知道自己是第二份）。写不进去不算失败。
    private func recordRegistration() {
        var state = readState() ?? ServiceState()
        guard state.registeredBundlePath != bundlePath else { return }
        state.registeredBundlePath = bundlePath
        try? writeState(state)
    }

    private func stop(_ service: ServiceID) async -> ServiceOutcome {
        let label = layout.label(service)
        let plist = plistName(service)
        switch BundledControl.stopStep(registration: env.registry.status(plist), label: label) {
        case .refuse(let outcome):
            return outcome
        case .unregister:
            if let failure = BundledControl.unregisterFailure(await env.registry.unregister(plist), label: label) {
                return failure
            }
        case .waitOnly:
            break
        }
        // `unregister()` 发了 SIGTERM 就返回，不等进程收尾（SMAppService.h）。等 launchd 手上的进程没了；
        // 一半时间过了还在，`bootout` 兜底（§2.4 [VERIFY]）。
        var waited = 0.0
        var bootedOut = false
        var current = lookup(label)
        while current.isAlive, waited < BundledControl.stopWaitSeconds {
            if !bootedOut, waited >= BundledControl.stopBootoutAfter {
                _ = env.launchctl.run(LaunchctlCommand.bootout(label, uid: env.uid))
                bootedOut = true
            }
            await env.sleep(BundledControl.stopPollInterval)
            waited += BundledControl.stopPollInterval
            current = lookup(label)
        }
        return BundledControl.stopResult(current, label: label, waited: waited)
    }

    private func restart(_ service: ServiceID) -> ServiceOutcome {
        let label = layout.label(service)
        if let refusal = BundledControl.restartRefusal(registration: env.registry.status(plistName(service)), label: label) {
            return refusal
        }
        let result = env.launchctl.run(LaunchctlCommand.kickstart(label, uid: env.uid, kill: true))
        return BundledControl.restartResult(exitCode: result.exitCode, output: result.output, label: label)
    }

    /// 只读：SMAppService 的状态（进程内调用）+ 一次 `launchctl print`。不连端口：网关「在不在听」由 Mac 自己那条 WS、
    /// 任务服务由 `/health`（控制台本来就在查）说话——拿 TCP 去碰网关的端口会在它日志里刷「握手失败」。
    private func status(_ service: ServiceID) -> ServiceOutcome {
        let label = layout.label(service)
        let registration = env.registry.status(plistName(service))
        // 没注册就不用 fork launchctl 了。
        let current: LaunchdLookup = registration == .enabled ? lookup(label) : .notLoaded
        return BundledControl.status(registration: registration, lookup: current, label: label)
    }

    // ── 首启 / 每次启动（§3.1、§3.2 第 0–3 步；没有界面）──────────

    /// 看一眼、该建配置就建、该注册就注册，把结论交回去（`AppModel.bundledSetup`）。幂等：走完一次之后再调只读状态。
    /// `settingsRepoRoot`：设置里的「仓库路径」（找老安装用，§5）。
    func prepare(settingsRepoRoot: String?) async -> BundledSetupReport {
        await Task.detached(priority: .utility) { [self] in
            await prepareNow(settingsRepoRoot: settingsRepoRoot)
        }.value
    }

    private func prepareNow(settingsRepoRoot: String?) async -> BundledSetupReport {
        let location = location()
        let configExisted = configExists
        let state = readState()
        // 老安装只在还没走完首启时才找（几次只读的 launchctl + 读几个 plist）。
        var migration: MigrationPlan?
        var scriptAgentsLoaded = false
        if !configExisted || state?.setupCompleted != true {
            let facts = migrationFacts(settingsRepoRoot: settingsRepoRoot)
            migration = MigrationPlan.make(facts)
            scriptAgentsLoaded = facts.agents.contains(where: \.loaded)
        }
        let busy = configExisted ? [] : env.busyPorts(PortPlan.wsCandidates + PortPlan.taskCandidates)
        let token = read(["WS_AUTH_TOKEN"])["WS_AUTH_TOKEN"]
        let needsToken = !configExisted || (token ?? "").isEmpty
        let plan = FirstRunPlan.decide(
            configExists: configExisted, configToken: token, location: location, state: state,
            migration: migration, scriptAgentsLoaded: scriptAgentsLoaded, busyPorts: busy,
            newToken: needsToken ? env.randomToken() : nil
        )

        var report = BundledSetupReport(plan: plan)
        if let text = plan.createConfig {
            do {
                report.configCreated = try config.createIfMissing(text)
            } catch {
                report.notes.append("配置文件没建成：\(error)")
            }
        }
        if let token = plan.fillToken {
            do {
                report.configChanged = try write(["WS_AUTH_TOKEN": token]) == .written
            } catch {
                report.notes.append("补口令没成：\(error)")
            }
        }
        switch plan.registration {
        case .none:
            break
        case .all:
            // task 先：网关起来就要找它。
            for service in [ServiceID.taskServer, .gateway, .remote] {
                report.outcomes[service] = await start(service)
            }
            if ServiceID.allCases.allSatisfy({ report.outcomes[$0]?.exitCode == 0 }) {
                var done = readState() ?? ServiceState()
                done.registeredBundlePath = bundlePath
                done.setupCompleted = true
                do { try writeState(done) } catch { report.notes.append("service-state.json 没写成：\(error)") }
            }
        case .reRegister:
            // App 被挪过：在旧路径上注册着的那些注销，再从这里注册（§2.5）。
            for service in [ServiceID.taskServer, .gateway, .remote] where registration(service) == .enabled {
                _ = await env.registry.unregister(plistName(service))
                report.outcomes[service] = await start(service)
            }
            var moved = readState() ?? ServiceState()
            moved.registeredBundlePath = bundlePath
            try? writeState(moved)
        }
        var registrations: [ServiceID: ServiceRegistration] = [:]
        for service in ServiceID.allCases { registrations[service] = registration(service) }
        report.facts = FirstRunPlan.facts(plan: plan, location: location, configExists: configExists,
                                          registrations: registrations)
        return report
    }

    /// 仓库模式的老安装（§5 的「看到了什么」）：`~/Library/LaunchAgents/` 里的 plist（取 `WorkingDirectory`）、
    /// 加载着没有、被 disable 没有；仓库里 `.env` / `data/` 在不在（只看在不在，不读）；老的 `iroh.key`。
    func migrationFacts(settingsRepoRoot: String?) -> MigrationFacts {
        let fm = FileManager.default
        let agentsDir = home.appendingPathComponent("Library/LaunchAgents", isDirectory: true)
        let disabledOutput = env.launchctl.run(LaunchctlCommand.printDisabled(uid: env.uid))
        let disabled = disabledOutput.exitCode == 0 ? LaunchdDisabled.parse(disabledOutput.output) : [:]
        var facts = MigrationFacts()
        for label in MigrationPlan.knownLabels {
            let plist = agentsDir.appendingPathComponent(label + ".plist")
            let loaded = lookup(label).isLoaded
            guard fm.fileExists(atPath: plist.path) || loaded else { continue }
            let workingDirectory = (try? Data(contentsOf: plist))
                .flatMap { try? PropertyListSerialization.propertyList(from: $0, format: nil) as? [String: Any] }?["WorkingDirectory"] as? String
            facts.agents.append(.init(label: label, workingDirectory: workingDirectory, loaded: loaded,
                                      disabled: disabled[label] ?? false))
        }
        facts.settingsRepoRoot = settingsRepoRoot
        let root = facts.agents.lazy.compactMap(\.workingDirectory).first { !$0.isEmpty }
            ?? settingsRepoRoot.flatMap { $0.isEmpty ? nil : $0 }
        if let root {
            let rootURL = URL(fileURLWithPath: root)
            facts.envExists = fm.fileExists(atPath: rootURL.appendingPathComponent(".env").path)
            facts.dataExists = fm.fileExists(atPath: rootURL.appendingPathComponent("data").path)
        }
        facts.irohKeyExists = fm.fileExists(atPath: ServiceLayout.repository(root: root ?? "/", home: home).irohKeyFile.path)
        // 端口被谁占着这里不用：`FirstRunPlan` 只在「老服务加载着」时才认端口被它们占了。
        return facts
    }
}

/// 一次 `prepare` 的结论（没界面：放进 `AppModel.bundledSetup`，以后的引导界面读它）。
struct BundledSetupReport: Equatable, Sendable {
    var plan: FirstRunPlan
    /// 这次新建了配置文件。
    var configCreated = false
    /// 这次改了配置文件（补了口令）。
    var configChanged = false
    /// 这次注册 / 启动了哪些、结果如何。
    var outcomes: [ServiceID: ServiceOutcome] = [:]
    var facts = SetupFacts()
    /// 给日志的几句（不含值）。
    var notes: [String] = []

    init(plan: FirstRunPlan) {
        self.plan = plan
    }

    var progress: SetupProgress { SetupProgress.evaluate(facts) }
}

/// 端口被占没有（§3.1）：在 0.0.0.0 和 127.0.0.1 上各**试着绑一下**再关掉，不连任何人（连一下网关会在它的日志里
/// 刷「握手失败」）。只在首启挑端口时用——那时自带的服务还没有任何一个在跑。
enum PortProbe {
    static func busy(_ ports: [Int]) -> Set<Int> {
        Set(ports.filter { isBusy($0) })
    }

    static func isBusy(_ port: Int) -> Bool {
        for address in [UInt32(0), UInt32(0x7F00_0001)] where bindFails(port: port, address: address) {
            return true
        }
        return false
    }

    private static func bindFails(port: Int, address: UInt32) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr = in_addr(s_addr: address.bigEndian)
        let result = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return result != 0 && errno == EADDRINUSE
    }
}
#endif
