// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

// ── 从仓库模式搬到打包模式：真正动手的那一段（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §5）──────
//
// 「发现了之前装的 Ahoy」那张卡片上的「导入」「全新开始」按下去走这里。**所有系统动作都经注入的接口**
// （`MigrationEnvironment`）：launchctl、结束手工起的进程、注册 / 注销 Ahoy 自己的服务、问任务服务、端口、
// 随机数、时间。文件只在传进来的家目录下动（单测用临时目录）。
//
// 步骤（导入）：
// 1. 停旧服务：和 `gatewayctl stop` 一样 `launchctl disable` + `bootout`，等到 launchd 手上没这个进程（≤10 秒）；
//    再结束手工起的实例（`install-launchagents.sh` 的那几条正则）。plist 留着（切回去便宜）。
// 2. 拷配置：`<仓库>/.env` → `<根>/.env`（0600），按 `MigrationPlan.importedConfig` 改写；仓库里没有 `.env` 就新建一份。
// 3. 拷数据：`<仓库>/data/` 整个 → `<根>/data/`（0700）。任务服务已经停了，`tasks.db` 的 -wal/-shm 一起拷。
// 4. 拷 `iroh.key` → `<根>/iroh/iroh.key`（0600）：远程连接的身份不变，iPhone 不用重扫。
// 5. 注册并启动 Ahoy 的三个服务；`ALLOWED_DIRS` 拿给任务服务验一遍（§8 第 4 条），被拒的从配置里去掉、重启任务服务。
// 6. 写 `<根>/migration.json`。旧 plist 等用户点「一切正常」（`confirm`）才挪进备份。
//
// 任何一步失败：反着撤回——注销刚注册的、删掉这次新建的文件、把停掉的旧服务 `enable` + `bootstrap` 回去。
//
// 只 import Foundation，编进单测（`MigrationExecutorTests`）。**这段代码从没在任何人的 Mac 上真跑过**：
// 第一次真跑要在测试账户上（见 WP9/WP10 报告的人工清单）。

/// 搬的时候碰外界的全部口子（单测全换成假的）。
struct MigrationEnvironment: Sendable {
    var launchctl: any LaunchctlRunner
    var uid: UInt32
    /// `pkill -f <正则>`，每条一次。
    var killManual: @Sendable ([String]) -> Void
    var sleep: @Sendable (Double) async -> Void
    /// 注册并启动 Ahoy 自己的三个服务（task → ws → iroh）。
    var startServices: @Sendable () async -> [ServiceID: ServiceOutcome]
    /// 注销 Ahoy 自己的三个服务（撤回 / 切回去时）。
    var stopServices: @Sendable () async -> Void
    var restartTaskServer: @Sendable () async -> Void
    /// 把这些文件夹拿给任务服务的 `check_addable` 验：返回被拒绝的那些。验不了（任务服务没起来）返回空。
    var validateAllowedDirs: @Sendable ([String]) async -> [String]
    var busyPorts: @Sendable ([Int]) -> Set<Int>
    var randomToken: @Sendable () -> String?
    var now: @Sendable () -> Date
}

struct MigrationExecutor: Sendable {
    /// 用户的家目录（`~/Library/LaunchAgents` 和旧 `iroh.key` 都从它算）。
    let home: URL
    let env: MigrationEnvironment
    var progress: @Sendable (MigrationStep) -> Void = { _ in }

    /// `gatewayctl.sh` 的 `STOP_WAIT_TRIES`（50 × 0.2 秒 = 10 秒）。
    static let stopPollInterval = 0.2
    static let stopPollTries = 50

    enum Outcome: Equatable, Sendable {
        /// 成了。`needsApproval`：服务注册上了，但要用户去「登录项」里允许。
        case finished(MigrationRecord, needsApproval: Bool)
        case failed(reason: String, rolledBack: Bool)
    }

    var layout: ServiceLayout { ServiceLayout.bundled(home: home) }
    var agentsDirectory: URL { home.appendingPathComponent("Library/LaunchAgents", isDirectory: true) }
    var recordFile: URL { layout.root.appendingPathComponent(MigrationRecord.fileName) }

    func plistURL(_ label: String) -> URL { agentsDirectory.appendingPathComponent(label + ".plist") }

    /// 撤回时要用的（这次动过什么）。
    private final class Undo: @unchecked Sendable {
        var created: [URL] = []
        var stopped: [String] = []
        var registered = false
    }

    private struct Failure: Error {
        var reason: String
    }

    // ── 导入 / 全新开始 ─────────────────────────────────

    func importInstall(_ plan: MigrationPlan) async -> Outcome {
        await run(kind: .importIt, repoRoot: plan.repoRoot, items: plan.items)
    }

    /// `plan` = nil：端口被旧服务占着却找不到它的仓库（只能停掉它们、从头来）。
    func startFresh(_ plan: MigrationPlan?) async -> Outcome {
        await run(kind: .startFresh, repoRoot: plan?.repoRoot, items: [])
    }

    private func run(kind: MigrationRecord.Kind, repoRoot: String?, items: [MigrationPlan.Item]) async -> Outcome {
        let undo = Undo()
        let fm = FileManager.default
        do {
            if fm.fileExists(atPath: layout.configFile.path) {
                throw Failure(reason: String(localized: "Ahoy 已经有自己的设置了，不再导入。"))
            }
            let rootExisted = fm.fileExists(atPath: layout.root.path)

            // 1. 停旧服务。
            progress(.stoppingOld)
            try await stopOldAgents(undo)
            if !rootExisted { undo.created.append(layout.root) }

            // 2. 配置。
            progress(.copyingConfig)
            var rewrite: MigrationPlan.EnvRewrite?
            var done: [String] = [MigrationPlan.Item.stopOldAgents.rawValue]
            if kind == .importIt, let repoRoot, items.contains(.copyConfig) {
                let source = URL(fileURLWithPath: repoRoot).appendingPathComponent(".env")
                guard let text = try? String(contentsOf: source, encoding: .utf8) else {
                    throw Failure(reason: String(localized: "读不到之前那套的设置文件。"))
                }
                let imported = MigrationPlan.importedConfig(text, repoRoot: repoRoot)
                try createConfig(imported.text, undo)
                rewrite = imported
                done.append(MigrationPlan.Item.copyConfig.rawValue)
            } else {
                try createConfig(try freshConfig(), undo)
            }

            if kind == .importIt, let repoRoot {
                // 3. 数据。
                if items.contains(.copyData) {
                    progress(.copyingData)
                    try copyData(from: URL(fileURLWithPath: repoRoot).appendingPathComponent("data", isDirectory: true), undo)
                    done.append(MigrationPlan.Item.copyData.rawValue)
                }
                // 4. 远程连接的身份。
                if items.contains(.copyIrohKey) {
                    progress(.copyingIrohKey)
                    try copyIrohKey(from: ServiceLayout.repository(root: repoRoot, home: home).irohKeyFile, undo)
                    done.append(MigrationPlan.Item.copyIrohKey.rawValue)
                }
            }

            // 5. 注册并启动。
            progress(.startingServices)
            undo.registered = true
            let outcomes = await env.startServices()
            let needsApproval = outcomes.values.contains { $0.detail == .requiresApproval }
            let failed = ServiceID.allCases.filter { (outcomes[$0]?.exitCode ?? -1) != 0 }
            if !failed.isEmpty, !needsApproval {
                let names = failed.map(SetupChecklist.serviceName).joined(separator: String(localized: "、"))
                throw Failure(reason: String(localized: "Ahoy 的后台服务没能启动（\(names)）。"))
            }

            var rejected: [String] = []
            if let dirs = rewrite?.allowedDirsToValidate, !dirs.isEmpty, !needsApproval {
                progress(.checkingFolders)
                rejected = await env.validateAllowedDirs(dirs)
                if !rejected.isEmpty {
                    // 只动这一行（原子写）；任务服务启动时才读它，所以重启一下。写不进去不算整个失败：文件夹页会照实显示。
                    let remaining = MigrationPlan.allowedDirs(dirs, without: rejected)
                    if (try? ServiceConfigFile(url: layout.configFile).write(["ALLOWED_DIRS": remaining])) == .written {
                        await env.restartTaskServer()
                    }
                }
            }

            // 6. 记录。
            progress(.writingRecord)
            let record = MigrationRecord(
                kind: kind, sourceRepo: repoRoot, at: MigrationRecord.timestamp(env.now()), items: done,
                stoppedAgents: undo.stopped, rejectedDirs: rejected, changedKeys: rewrite?.changedKeys ?? [],
                forcedLoopback: rewrite?.forcedLoopback ?? false
            )
            try writeRecord(record)
            return .finished(record, needsApproval: needsApproval)
        } catch {
            let reason = (error as? Failure)?.reason ?? String(localized: "出错了：\(error.localizedDescription)")
            progress(.rollingBack)
            await rollBack(undo)
            return .failed(reason: reason, rolledBack: true)
        }
    }

    /// 和 `gatewayctl stop` 一样：disable → bootout → 等进程没了。再结束手工起的实例。
    private func stopOldAgents(_ undo: Undo) async throws {
        let loaded = MigrationPlan.knownLabels.filter { env.launchctl.lookup($0, uid: env.uid).isLoaded }
        for label in loaded {
            _ = env.launchctl.run(LaunchctlCommand.disable(label, uid: env.uid))
            undo.stopped.append(label)
            _ = env.launchctl.run(LaunchctlCommand.bootout(label, uid: env.uid))
            var tries = 0
            while env.launchctl.lookup(label, uid: env.uid).isAlive, tries < Self.stopPollTries {
                await env.sleep(Self.stopPollInterval)
                tries += 1
            }
            if env.launchctl.lookup(label, uid: env.uid).isAlive {
                throw Failure(reason: String(localized: "之前那套服务停不下来（\(label)）。"))
            }
        }
        env.killManual(MigrationPlan.manualProcessPatterns)
    }

    /// 全新的配置（和首启一样，§3.1）：旧服务停了，端口多半就空出来了。
    private func freshConfig() throws -> String {
        let candidates = PortPlan.wsCandidates + PortPlan.taskCandidates
        guard case .ports(let ports) = PortPlan.choose(busy: env.busyPorts(candidates)) else {
            throw Failure(reason: String(localized: "Ahoy 要用的端口都被占着。"))
        }
        guard let token = env.randomToken() else {
            throw Failure(reason: String(localized: "没法生成连接口令。"))
        }
        return ServiceConfigSchema.firstRun(token: token, ports: ports, exposure: FirstRunPlan.defaultExposure)
    }

    private func createConfig(_ text: String, _ undo: Undo) throws {
        do {
            guard try ServiceConfigFile(url: layout.configFile).createIfMissing(text) else {
                throw Failure(reason: String(localized: "Ahoy 已经有自己的设置了，不再导入。"))
            }
        } catch let failure as Failure {
            throw failure
        } catch {
            throw Failure(reason: String(localized: "设置文件写不进去：\(error.localizedDescription)"))
        }
        undo.created.append(layout.configFile)
    }

    private func copyData(from source: URL, _ undo: Undo) throws {
        let fm = FileManager.default
        let target = layout.root.appendingPathComponent("data", isDirectory: true)
        if fm.fileExists(atPath: target.path) {
            let contents = (try? fm.contentsOfDirectory(atPath: target.path)) ?? []
            guard contents.isEmpty else {
                throw Failure(reason: String(localized: "Ahoy 这边已经有会话记录了，不再导入。"))
            }
            try? fm.removeItem(at: target)
        }
        do {
            try fm.copyItem(at: source, to: target)
        } catch {
            throw Failure(reason: String(localized: "会话记录拷不过来：\(error.localizedDescription)"))
        }
        undo.created.append(target)
        _ = chmod(target.path, ServiceConfigFile.directoryMode)
    }

    private func copyIrohKey(from source: URL, _ undo: Undo) throws {
        let fm = FileManager.default
        let target = layout.irohKeyFile
        let dir = target.deletingLastPathComponent()
        guard !fm.fileExists(atPath: target.path) else { return }
        if !fm.fileExists(atPath: dir.path) {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true,
                                   attributes: [.posixPermissions: NSNumber(value: ServiceConfigFile.directoryMode)])
            undo.created.append(dir)
        }
        do {
            let data = try Data(contentsOf: source)
            try ServiceConfigFile.replaceAtomically(target, with: data, mode: ServiceConfigFile.defaultMode, exclusive: true)
        } catch {
            throw Failure(reason: String(localized: "远程连接的身份拷不过来：\(error.localizedDescription)"))
        }
        undo.created.append(target)
    }

    private func writeRecord(_ record: MigrationRecord) throws {
        try ServiceConfigFile.replaceAtomically(recordFile, with: record.encoded(), mode: ServiceConfigFile.defaultMode)
    }

    /// 反着撤：注销 → 删这次新建的 → 旧服务 enable + bootstrap 回去。
    private func rollBack(_ undo: Undo) async {
        if undo.registered { await env.stopServices() }
        let fm = FileManager.default
        for url in undo.created.reversed() where fm.fileExists(atPath: url.path) {
            try? fm.removeItem(at: url)
        }
        restartOld(undo.stopped)
    }

    /// `install-launchagents.sh` 的 `install_one`（只是不重写 plist）：enable → bootstrap。plist 不在就跳过。
    private func restartOld(_ labels: [String]) {
        for label in labels where FileManager.default.fileExists(atPath: plistURL(label).path) {
            _ = env.launchctl.run(LaunchctlCommand.enable(label, uid: env.uid))
            _ = env.launchctl.run(LaunchctlCommand.bootstrap(plist: plistURL(label).path, uid: env.uid))
        }
    }

    // ── 之后：确认 / 切回去 ──────────────────────────────

    func readRecord() -> MigrationRecord? {
        (try? Data(contentsOf: recordFile)).flatMap(MigrationRecord.parse)
    }

    /// 「一切正常」：旧服务的 plist 挪进 `<根>/migration/LaunchAgents-backup/`（§5 第 6 步）。返回挪了哪些。
    @discardableResult
    func confirm() throws -> [String] {
        guard var record = readRecord() else { return [] }
        let fm = FileManager.default
        let backup = MigrationPlan.backupDirectory(root: layout.root)
        var moved: [String] = []
        for label in MigrationPlan.knownLabels where fm.fileExists(atPath: plistURL(label).path) {
            if !fm.fileExists(atPath: backup.path) {
                try fm.createDirectory(at: backup, withIntermediateDirectories: true,
                                       attributes: [.posixPermissions: NSNumber(value: ServiceConfigFile.directoryMode)])
            }
            let target = backup.appendingPathComponent(label + ".plist")
            if fm.fileExists(atPath: target.path) { try fm.removeItem(at: target) }
            try fm.moveItem(at: plistURL(label), to: target)
            moved.append(label)
        }
        record.confirmed = true
        try writeRecord(record)
        return moved
    }

    /// 「切回之前的安装」（§5 Rollback）：注销 Ahoy 的服务 → 备份里的 plist 放回去 → enable + bootstrap 旧服务。
    /// 之后的会话留在 Ahoy 这边的数据里（界面上说明）。模式覆盖由调用方设。
    func switchBack() async {
        await env.stopServices()
        let fm = FileManager.default
        let backup = MigrationPlan.backupDirectory(root: layout.root)
        var record = readRecord()
        for label in MigrationPlan.knownLabels {
            let saved = backup.appendingPathComponent(label + ".plist")
            if fm.fileExists(atPath: saved.path), !fm.fileExists(atPath: plistURL(label).path) {
                try? fm.createDirectory(at: agentsDirectory, withIntermediateDirectories: true)
                try? fm.moveItem(at: saved, to: plistURL(label))
            }
        }
        let labels = record.map(\.stoppedAgents).flatMap { $0.isEmpty ? nil : $0 }
            ?? MigrationPlan.knownLabels.filter { fm.fileExists(atPath: plistURL($0).path) }
        restartOld(labels)
        if record != nil {
            record?.rolledBack = true
            if let record { try? writeRecord(record) }
        }
    }
}
#endif
