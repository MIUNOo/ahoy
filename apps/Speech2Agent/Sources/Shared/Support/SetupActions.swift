// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import Foundation

// ── 首启清单、搬家、服务设置：`AppModel` 这一侧的动作（2026-12-06，WP9 / WP10）──────────────────
//
// 判断全在 `Protocol/`（`SetupChecklist`、`ServiceSettings`、`MigrationRecord`）和 `Support/MigrationExecutor.swift`，
// 这里只把它们接到真东西上：task-server、钥匙串、SMAppService、Finder、系统设置。**只进 App，不进单测。**
// 视图只调这里的方法、只读 `AppModel` 的状态；没有一个方法会在视图 body 里被调。

/// 保存设置的结果（两页 sheet 用）。
enum SettingsApplyResult: Equatable, Sendable {
    /// 要重启任务服务、而它手上有活：先在页面里问这一句（不弹 alert）。
    case needsConfirm(String)
    case saved(String)
    case failed(String)
}

/// 登录钥匙串（`/usr/bin/security`），和 AI 接口的 Key 同一套做法（`ProviderConsole.storeKey`）：值从标准输入进
/// `security -i`，不进 argv；输出一律丢掉；存完用「在不在」再查一次（`-i` 不管成败都退 0）。**从不读值。**
struct SecurityCLISecretStore: ServiceSecretStore {
    func exists(_ key: String) async -> Bool {
        guard let args = ServiceSecrets.existsArguments(key: key) else { return false }
        return await Task.detached(priority: .userInitiated) { Self.run(args, stdin: nil) == 0 }.value
    }

    func store(_ key: String, _ value: String) async -> Bool {
        guard let command = ServiceSecrets.addCommand(key: key, value: value),
              let check = ServiceSecrets.existsArguments(key: key) else { return false }
        return await Task.detached(priority: .userInitiated) {
            _ = Self.run(["-i"], stdin: Data(command.utf8))
            return Self.run(check, stdin: nil) == 0
        }.value
    }

    func delete(_ key: String) async {
        guard let args = ServiceSecrets.deleteArguments(key: key) else { return }
        _ = await Task.detached(priority: .userInitiated) { Self.run(args, stdin: nil) }.value
    }

    private static func run(_ arguments: [String], stdin: Data?) -> Int32 {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: ProviderKeychain.securityPath)
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        let input = Pipe()
        process.standardInput = stdin == nil ? FileHandle.nullDevice : input
        do {
            try process.run()
        } catch {
            return -1
        }
        if let stdin {
            input.fileHandleForWriting.write(stdin)
            try? input.fileHandleForWriting.close()
        }
        process.waitUntilExit()
        return process.terminationStatus
    }
}

extension MigrationEnvironment {
    /// App 里真用的那一套：launchctl、`pkill`、打包模式的服务控制、task-server 的「这个文件夹能不能允许」。
    static func live(home: BundledServiceHome) -> MigrationEnvironment {
        MigrationEnvironment(
            launchctl: ProcessLaunchctlRunner(),
            uid: getuid(),
            killManual: { patterns in
                for pattern in patterns {
                    let process = Process()
                    process.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
                    process.arguments = ["-f", pattern]
                    process.standardOutput = FileHandle.nullDevice
                    process.standardError = FileHandle.nullDevice
                    do {
                        try process.run()
                        process.waitUntilExit()
                    } catch {
                        continue
                    }
                }
            },
            sleep: { seconds in try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000)) },
            startServices: {
                var outcomes: [ServiceID: ServiceOutcome] = [:]
                for service in [ServiceID.taskServer, .gateway, .remote] {
                    outcomes[service] = await home.perform(.start, service)
                }
                return outcomes
            },
            stopServices: {
                for service in [ServiceID.remote, .gateway, .taskServer] {
                    _ = await home.perform(.stop, service)
                }
            },
            restartTaskServer: { _ = await home.perform(.restart, .taskServer) },
            validateAllowedDirs: { dirs in
                // 等任务服务起来（最多 20 秒），再一个个问 `check_addable`（只问，不加）。
                let base = home.taskServerURL()
                var up = false
                for _ in 0..<20 {
                    if await TaskServerHealth.check(baseURL: base).reachable { up = true; break }
                    try? await Task.sleep(for: .seconds(1))
                }
                guard up else { return [] }
                let api = ConsoleAPI(baseURL: base, tokenFile: { home.consoleTokenFile() }, mode: .bundled)
                var rejected: [String] = []
                for dir in dirs {
                    if case .failed(let failure) = await api.request("POST", "allowed-dirs/check", body: ["path": .string(dir)]),
                       !failure.needsConfirm {
                        rejected.append(dir)
                    }
                }
                return rejected
            },
            busyPorts: { PortProbe.busy($0) },
            randomToken: { ServiceConfigSchema.randomToken() },
            now: { Date() }
        )
    }
}

@MainActor
extension AppModel {
    // ── 首启清单（WP9）──────────────────────────────────

    /// 此刻在跑的服务（`ConfigChangePlan` 只重启在跑的）。只读。
    var runningServices: Set<ServiceID> {
        var running: Set<ServiceID> = []
        if console.run == .running { running.insert(.gateway) }
        if taskServerProbe?.reachable == true { running.insert(.taskServer) }
        switch irohRemote {
        case .starting?, .online?: running.insert(.remote)
        default: break
        }
        return running
    }

    /// 清单卡片的输入（只读，视图 body 里调没有副作用）。仓库模式 / 还没查完 = nil。
    func setupChecklistInput(dismissed: Bool) -> SetupChecklist.Input? {
        guard serviceHome.mode == .bundled, let report = bundledSetup else { return nil }
        var remoteOnline = false
        if case .online? = irohRemote { remoteOnline = true }
        return SetupChecklist.Input(
            base: report.facts, blocker: report.plan.blocker,
            gatewayRunning: console.run == .running,
            taskReachable: taskServerProbe?.reachable == true,
            remoteOnline: remoteOnline,
            live: setupLive, phoneEverSeen: phoneEverSeen, dismissed: dismissed
        )
    }

    /// 问 task-server：AI 接口、允许的文件夹；读搬家记录。打包模式才问（仓库模式第一行就返回）。
    /// 控制台出现时、两页 sheet 关上时、打包模式每次启动检查完时调。
    func refreshSetupFacts() async {
        guard let home = serviceHome as? BundledServiceHome else {
            if setupLive != nil { setupLive = nil }
            if migrationRecord != nil { migrationRecord = nil }
            return
        }
        let recordFile = home.layout.root.appendingPathComponent(MigrationRecord.fileName)
        let record = (try? Data(contentsOf: recordFile)).flatMap(MigrationRecord.parse)
        if record != migrationRecord { migrationRecord = record }

        var live = SetupLiveFacts()
        if let url = URL(string: taskServerBaseURL())?.appendingPathComponent("providers") {
            var request = URLRequest(url: url)
            request.timeoutInterval = 3
            if let (data, response) = try? await URLSession.shared.data(for: request),
               (response as? HTTPURLResponse)?.statusCode == 200, let board = ProviderBoard(body: data) {
                let ai = SetupLiveFacts.ai(from: board)
                live.localAgentName = ai.localName
                live.otherProviderConfigured = ai.otherConfigured
            }
        }
        if case .ok(let data) = await consoleAPI().request("GET", "allowed-dirs"), let board = AllowedDirsBoard(body: data) {
            live.allowedFolderCount = board.dirs.count
        }
        if live != setupLive { setupLive = live }
    }

    /// 「允许并启动后台服务」那一行的「重试」：没在跑的再启动一次，然后整套再看一眼。
    func retryBundledStart() {
        guard serviceHome.mode == .bundled else { return }
        let running = runningServices
        Task { @MainActor [weak self] in
            guard let self else { return }
            for service in [ServiceID.taskServer, .remote] where !running.contains(service) {
                let outcome = await self.serviceHome.perform(.start, service)
                AppLog.info("首启清单：重试启动 \(service.rawValue) 退出码 \(outcome.exitCode)")
            }
            if !running.contains(.gateway) {
                self.controlGateway(.start)
            }
            self.refreshIrohRemote()
            self.refreshBundledServices(reason: "清单里点了重试")
        }
    }

    /// 「系统设置 › 通用 › 登录项与扩展」。
    func openLoginItems() {
        SMAppServiceRegistry.openLoginItemsSettings()
    }

    /// 在访达里指出这一份 App（用户自己拖进「应用程序」）。
    func revealThisApp() {
        NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])
    }

    /// 打开管着后台服务的那一份 App。
    func openOtherCopy(_ path: String) {
        NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: path), configuration: NSWorkspace.OpenConfiguration())
    }

    // ── 发现了之前装的（§5）──────────────────────────────

    private func migrationExecutor() -> MigrationExecutor? {
        guard let home = serviceHome as? BundledServiceHome else { return nil }
        var executor = MigrationExecutor(home: home.home, env: .live(home: home))
        executor.progress = { step in
            Task { @MainActor [weak self] in
                guard let self, case .running? = self.migrationRun else { return }
                self.migrationRun = .running(step)
            }
        }
        return executor
    }

    func chooseExistingInstall(_ choice: ExistingInstallChoice) {
        let plan: MigrationPlan? = {
            if case .existingInstall(let plan)? = bundledSetup?.plan.blocker { return plan }
            return nil
        }()
        switch choice {
        case .useRepositoryMode:
            useRepositoryMode(repoRoot: plan?.repoRoot, reason: "首启清单里选了仓库模式")
        case .importIt, .startFresh:
            if case .running? = migrationRun { return }
            guard let executor = migrationExecutor() else { return }
            let importPlan = choice == .importIt ? plan : nil
            if choice == .importIt, importPlan == nil { return }
            migrationRun = .running(.stoppingOld)
            AppLog.info("首启清单：\(choice == .importIt ? "导入之前的安装" : "全新开始")（来源 \(plan?.repoRoot ?? "?")）")
            Task { @MainActor [weak self] in
                let outcome: MigrationExecutor.Outcome
                if let importPlan {
                    outcome = await executor.importInstall(importPlan)
                } else {
                    outcome = await executor.startFresh(plan)
                }
                guard let self else { return }
                switch outcome {
                case .finished(let record, let needsApproval):
                    AppLog.info("搬家完成：\(record.items.joined(separator: ","))，停了 \(record.stoppedAgents.count) 个旧服务，"
                        + "被拒的文件夹 \(record.rejectedDirs.count) 个\(needsApproval ? "，要在登录项里允许" : "")")
                    self.migrationRun = nil
                    self.migrationRecord = record
                    self.invalidateTaskServerURLCache()
                    if self.syncOwnConnectionFromConfig() { self.connect() }
                case .failed(let reason, let rolledBack):
                    AppLog.warn("搬家没成：\(reason)（已恢复原样：\(rolledBack)）")
                    self.migrationRun = .failed(reason: reason, rolledBack: rolledBack)
                }
                self.refreshBundledServices(reason: "搬家之后")
            }
        }
    }

    /// 「一切正常」：旧服务的 plist 挪进备份。
    func confirmMigration() {
        guard let executor = migrationExecutor() else { return }
        do {
            let moved = try executor.confirm()
            AppLog.info("搬家确认：旧服务的 plist 挪进了备份（\(moved.joined(separator: ","))）")
            migrationRecord = executor.readRecord()
        } catch {
            AppLog.warn("搬家确认没成：\(error.localizedDescription)")
            migrationRun = .failed(reason: String(localized: "旧服务的文件挪不动：\(error.localizedDescription)"), rolledBack: false)
        }
    }

    /// 「切回之前的安装」：注销 Ahoy 的服务、把旧的装回去、App 切到仓库模式。
    func switchBackToRepository() {
        guard let executor = migrationExecutor() else { return }
        let source = migrationRecord?.sourceRepo
        migrationRun = .running(.rollingBack)
        Task { @MainActor [weak self] in
            await executor.switchBack()
            guard let self else { return }
            AppLog.info("切回之前的安装（\(source ?? "?")）")
            self.migrationRun = .switchedBack
            self.useRepositoryMode(repoRoot: source, reason: "切回之前的安装")
        }
    }

    /// 开发者覆盖：这个带运行时的包也按仓库模式管（只存「仓库」，`ServiceModeChoice`）。
    private func useRepositoryMode(repoRoot: String?, reason: String) {
        ServiceHomes.setRepositoryOverride(true)
        if let repoRoot, !repoRoot.isEmpty, settings.repoRoot != repoRoot { settings.repoRoot = repoRoot }
        clearBundledSetup()
        migrationRecord = nil
        AppLog.info("改成仓库模式（\(reason)）")
        Task { @MainActor [weak self] in await self?.refreshGateway() }
    }

    // ── 服务设置（WP10）──────────────────────────────────

    /// 读设置文件里这几个键（只这几个；不进日志）。
    func serviceSettings(_ keys: Set<String>) -> [String: String] {
        serviceHome.read(keys)
    }

    /// 这个密钥填了没有：钥匙串模式问钥匙串（不读值），设置文件里有值也算；仓库模式看 `.env`。
    func secretIsSet(_ key: String, fileValue: String?) async -> Bool {
        if let fileValue, !fileValue.isEmpty { return true }
        guard SecretPlacement.for(serviceHome.mode) == .keychain else { return false }
        return await SecurityCLISecretStore().exists(key)
    }

    /// 存设置：钥匙串（打包模式的密钥）→ 设置文件（原子写，只动改到的行）→ Mac 自己那条连接跟上 → 只重启在跑、
    /// 又用到这些键的服务。任务服务手上有活、又没确认过：先回一句让页面问（`.needsConfirm`）。
    func applySettings(_ edit: SettingsEdit, confirmed: Bool, tokenRegenerated: Bool = false) async -> SettingsApplyResult {
        let home = serviceHome
        let placement = SecretPlacement.for(home.mode)
        let keys = Set(edit.config.keys).union(edit.secrets.keys).union(OwnConnectionTarget.keys)
        let before = home.read(keys)
        let plan = SettingsSave.plan(edit: edit, placement: placement, current: before,
                                     running: runningServices, taskProbe: taskServerProbe)
        if plan.isEmpty { return .saved(SettingsSave.resultText(plan, restarted: [])) }
        if let question = plan.change.needsConfirm, !confirmed { return .needsConfirm(question) }

        let store = SecurityCLISecretStore()
        for (key, value) in plan.keychainWrites.sorted(by: { $0.key < $1.key }) {
            if let value {
                guard await store.store(key, value) else {
                    AppLog.warn("服务设置：\(key) 没存进钥匙串")
                    return .failed(String(localized: "存不进钥匙串。再试一次；还不行就打开「钥匙串访问」看看登录钥匙串是不是锁着。"))
                }
            } else {
                await store.delete(key)
            }
        }
        if !plan.fileWrites.isEmpty {
            do {
                try home.write(plan.fileWrites)
            } catch ConfigWriteError.noFile {
                return .failed(ServiceTexts.relayNoConfig(home.mode))
            } catch ConfigWriteError.invalidValue(let key) {
                return .failed(String(localized: "「\(key)」的值里有不该有的字符。"))
            } catch ConfigWriteError.failed(let why) {
                return .failed(ServiceTexts.relayWriteFailed(home.mode, why))
            } catch {
                return .failed(ServiceTexts.relayWriteFailed(home.mode, error.localizedDescription))
            }
        }
        AppLog.info("服务设置已保存：文件 \(plan.fileWrites.keys.sorted().joined(separator: ","))，"
            + "钥匙串 \(plan.keychainWrites.keys.sorted().joined(separator: ","))（值不记），"
            + "重启 \(plan.change.restarts.map(\.rawValue).joined(separator: ","))")
        if plan.fileWrites["TASK_SERVER_URL"] != nil || plan.fileWrites["TASK_SERVER_PORT"] != nil {
            invalidateTaskServerURLCache()
        }

        // Mac 自己那条连接跟上（打包模式以设置文件为准，§1.3 H；仓库模式只在原来对得上时跟着改）。
        var reconnect = false
        if home.mode == .bundled {
            reconnect = syncOwnConnectionFromConfig()
        } else {
            let after = before.merging(plan.fileWrites) { $1 }
            let follow = OwnConnectionTarget.repositoryFollow(settingsURL: settings.gatewayURL, settingsToken: settings.token,
                                                              before: before, after: after)
            if let url = follow.url { settings.gatewayURL = url; reconnect = true }
            if let token = follow.token { settings.token = token; reconnect = true }
            if reconnect { AppLog.info("仓库模式：Mac 自己的网关地址 / 口令跟着 .env 改了（口令不记）") }
        }

        var restarted: [ServiceID] = []
        for service in plan.change.restarts {
            switch service {
            case .gateway:
                guard console.isIdle else { continue }
                if reconnect { pendingOwnReconnect = true }
                controlGateway(.restart)
            case .taskServer:
                guard !taskServerRestarting else { continue }
                restartTaskServer()
            case .remote:
                guard !irohBusy else { continue }
                controlIroh(.restart)
            }
            restarted.append(service)
        }
        if reconnect, !restarted.contains(.gateway) { connect() }
        refreshIrohRemote()
        return .saved(SettingsSave.resultText(plan, restarted: restarted, tokenRegenerated: tokenRegenerated))
    }

    /// 「在访达中显示设置文件」。
    func revealConfigFile() {
        let file = serviceHome.layout.configFile
        if FileManager.default.fileExists(atPath: file.path) {
            NSWorkspace.shared.activateFileViewerSelecting([file])
        } else {
            NSWorkspace.shared.open(file.deletingLastPathComponent())
        }
    }
}
#endif
