// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 下载即用的纯逻辑（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §2.5 / §3.2 / §5）：
/// App 放的位置、首启引导走到哪一步、从仓库模式搬过来的计划和 `.env` 改写。界面和真正的 I/O 都还没做。
final class BundleLocationTests: XCTestCase {
    private let home = "/Users/someone"

    private func eval(_ path: String, registered: String? = nil, exists: Bool = false) -> BundleLocation {
        BundleLocation.evaluate(bundlePath: path, home: home, registeredPath: registered, registeredStillExists: exists)
    }

    func testApplicationsFolders() {
        XCTAssertEqual(eval("/Applications/Ahoy.app"), .ok)
        XCTAssertEqual(eval("/Applications/Utilities/Ahoy.app/"), .ok)
        XCTAssertEqual(eval("/Users/someone/Applications/Ahoy.app"), .ok)
        XCTAssertEqual(eval("/Users/someone/Downloads/Ahoy.app"), .notInApplications)
        XCTAssertEqual(eval("/ApplicationsX/Ahoy.app"), .notInApplications)
        XCTAssertEqual(eval("/Users/other/Applications/Ahoy.app"), .notInApplications)
    }

    func testTranslocated() {
        let path = "/private/var/folders/ab/xyz/T/AppTranslocation/1234-ABCD/d/Ahoy.app"
        XCTAssertEqual(eval(path), .translocated)
        XCTAssertFalse(eval(path).mayRegister)
    }

    func testSecondCopyAndMoved() {
        XCTAssertEqual(eval("/Users/someone/Applications/Ahoy.app", registered: "/Applications/Ahoy.app", exists: true),
                       .otherCopy("/Applications/Ahoy.app"))
        XCTAssertEqual(eval("/Users/someone/Applications/Ahoy.app", registered: "/Applications/Ahoy.app", exists: false),
                       .moved(from: "/Applications/Ahoy.app"))
        XCTAssertEqual(eval("/Applications/Ahoy.app", registered: "/Applications/Ahoy.app/", exists: true), .ok)
        XCTAssertEqual(eval("/Users/someone/Downloads/Ahoy.app", registered: "/Applications/Ahoy.app", exists: false),
                       .notInApplications)
        XCTAssertTrue(BundleLocation.moved(from: "/x").mayRegister)
        XCTAssertFalse(BundleLocation.otherCopy("/x").mayRegister)
        XCTAssertFalse(BundleLocation.notInApplications.mayRegister)
    }
}

final class SetupProgressTests: XCTestCase {
    private var ready: SetupFacts {
        var f = SetupFacts()
        f.configExists = true
        f.exposureChosen = true
        f.registration = .enabled
        f.healthy = [.gateway: true, .taskServer: true, .remote: true]
        f.localAgentReady = true
        f.allowedFolderCount = 1
        f.phoneEverSeen = true
        return f
    }

    func testFreshMacWalksThroughEveryStep() {
        var f = SetupFacts()
        f.location = .notInApplications
        XCTAssertEqual(SetupProgress.evaluate(f).step, .location)
        f.location = .ok
        XCTAssertEqual(SetupProgress.evaluate(f).step, .networkChoice)
        f.exposureChosen = true
        XCTAssertEqual(SetupProgress.evaluate(f).step, .createServices)
        f.configExists = true
        f.registration = .requiresApproval
        XCTAssertEqual(SetupProgress.evaluate(f), SetupProgress(step: .createServices, needsApproval: true))
        f.registration = .enabled
        XCTAssertEqual(SetupProgress.evaluate(f), SetupProgress(step: .servicesHealthy, unhealthy: [.gateway, .taskServer, .remote]))
        f.healthy = [.gateway: true, .taskServer: true, .remote: false]
        XCTAssertEqual(SetupProgress.evaluate(f).unhealthy, [.remote])
        f.healthy[.remote] = true
        XCTAssertEqual(SetupProgress.evaluate(f).step, .aiProvider)
        f.localAgentReady = true
        XCTAssertEqual(SetupProgress.evaluate(f).step, .allowedFolders)
        f.allowedFolderCount = 2
        XCTAssertEqual(SetupProgress.evaluate(f).step, .pairPhone)
        f.phoneEverSeen = true
        XCTAssertEqual(SetupProgress.evaluate(f), SetupProgress(step: .done))
    }

    func testMovedAppIsNotStuckOnLocation() {
        var f = ready
        f.location = .moved(from: "/Applications/Old.app")
        XCTAssertEqual(SetupProgress.evaluate(f).step, .done)
        f.location = .otherCopy("/Applications/Ahoy.app")
        XCTAssertEqual(SetupProgress.evaluate(f).step, .location)
        f.location = .translocated
        XCTAssertEqual(SetupProgress.evaluate(f).step, .location)
    }

    func testExistingInstall() {
        var f = SetupFacts()
        f.existingInstallFound = true
        XCTAssertEqual(SetupProgress.evaluate(f).step, .existingInstall)
        f.existingInstallChoice = .useRepositoryMode
        XCTAssertEqual(SetupProgress.evaluate(f), SetupProgress(step: .done, repositoryMode: true))
        // 导入：不再问网络（老配置里就有 WS_HOST），直接去建服务。
        f.existingInstallChoice = .importIt
        XCTAssertEqual(SetupProgress.evaluate(f).step, .createServices)
        // 重新开始：和全新安装一样要问。
        f.existingInstallChoice = .startFresh
        XCTAssertEqual(SetupProgress.evaluate(f).step, .networkChoice)
    }

    func testAISkippableOnlyWithAnotherProvider() {
        var f = ready
        f.localAgentReady = false
        f.aiSkipped = true
        XCTAssertEqual(SetupProgress.evaluate(f).step, .aiProvider, "没有别的接口时跳过不算数")
        XCTAssertFalse(SetupProgress.canSkipAI(f))
        f.otherProviderConfigured = true
        XCTAssertTrue(SetupProgress.canSkipAI(f))
        XCTAssertEqual(SetupProgress.evaluate(f).step, .done)
    }

    func testRegressionsGoBack() {
        var f = ready
        f.registration = .requiresApproval   // 用户后来在登录项里把它关了
        XCTAssertEqual(SetupProgress.evaluate(f), SetupProgress(step: .createServices, needsApproval: true))
        f = ready
        f.allowedFolderCount = 0
        XCTAssertEqual(SetupProgress.evaluate(f).step, .allowedFolders)
    }
}

final class MigrationPlanTests: XCTestCase {
    private func agent(_ label: String, wd: String? = "/Users/someone/Projects/speech2agent", loaded: Bool = true) -> MigrationFacts.Agent {
        MigrationFacts.Agent(label: label, workingDirectory: wd, loaded: loaded, disabled: !loaded)
    }

    func testNothingToMigrate() {
        XCTAssertNil(MigrationPlan.make(MigrationFacts()))
        XCTAssertNil(MigrationPlan.make(MigrationFacts(settingsRepoRoot: "/r")), "没有 plist、没有 .env、没有 data")
        XCTAssertNil(MigrationPlan.make(MigrationFacts(agents: [agent("com.other.thing")])))
    }

    func testFullInstall() throws {
        var facts = MigrationFacts()
        facts.agents = [agent("com.speech2agent.wsgateway"), agent("com.speech2agent.taskserver"),
                        agent("com.speech2agent.irohbridge", loaded: false)]
        facts.settingsRepoRoot = "/elsewhere"
        facts.envExists = true
        facts.dataExists = true
        facts.irohKeyExists = true
        let plan = try XCTUnwrap(MigrationPlan.make(facts))
        XCTAssertEqual(plan.repoRoot, "/Users/someone/Projects/speech2agent", "plist 的 WorkingDirectory 优先于设置")
        XCTAssertEqual(plan.items, [.stopOldAgents, .copyConfig, .copyData, .copyIrohKey])
        XCTAssertEqual(plan.agentsToStop, ["com.speech2agent.wsgateway", "com.speech2agent.taskserver"])
    }

    func testFallsBackToSettingsRepoRoot() throws {
        var facts = MigrationFacts(settingsRepoRoot: "/r/x")
        facts.envExists = true
        let plan = try XCTUnwrap(MigrationPlan.make(facts))
        XCTAssertEqual(plan.repoRoot, "/r/x")
        XCTAssertEqual(plan.items, [.copyConfig])
        XCTAssertEqual(plan.agentsToStop, [])
    }

    func testRebase() {
        let root = "/Users/someone/Projects/speech2agent"
        XCTAssertEqual(MigrationPlan.rebase("./data/tasks.db", repoRoot: root), "./data/tasks.db")
        XCTAssertEqual(MigrationPlan.rebase("\(root)/data/tasks.db", repoRoot: root), "./data/tasks.db")
        XCTAssertEqual(MigrationPlan.rebase("\(root)/data/usage", repoRoot: root + "/"), "./data/usage")
        XCTAssertEqual(MigrationPlan.rebase("\(root)/recordings", repoRoot: root), "", "仓库里 data 以外的清空")
        XCTAssertEqual(MigrationPlan.rebase("/Volumes/big/tts-cache", repoRoot: root), "/Volumes/big/tts-cache")
        XCTAssertEqual(MigrationPlan.rebase("\(root)-other/data/x", repoRoot: root), "\(root)-other/data/x")
    }

    func testRewriteEnvKeepsPairingAndOtherLines() {
        let root = "/Users/someone/Projects/speech2agent"
        let text = """
        # my notes
        WS_AUTH_TOKEN=keep-me
        WS_HOST=0.0.0.0
        WS_PORT=8092
        IROH_RELAY_URL=https://relay.example
        TASK_DB_PATH=\(root)/data/tasks.db
        USAGE_DIR=./data/usage
        TTS_CACHE_DIR=\(root)/cache/tts
        TASK_SERVER_HOST=0.0.0.0
        TASK_SERVER_URL=http://my-mac.local:8091
        ALLOWED_DIRS=/Users/someone/code; /Users/someone/Library
        VOLC_ACCESS_TOKEN=secret

        """
        let out = MigrationPlan.rewriteEnv(text, repoRoot: root)
        XCTAssertEqual(out.text, """
        # my notes
        WS_AUTH_TOKEN=keep-me
        WS_HOST=0.0.0.0
        WS_PORT=8092
        IROH_RELAY_URL=https://relay.example
        TASK_DB_PATH=./data/tasks.db
        USAGE_DIR=./data/usage
        TTS_CACHE_DIR=
        TASK_SERVER_HOST=127.0.0.1
        TASK_SERVER_URL=http://127.0.0.1:8091
        ALLOWED_DIRS=/Users/someone/code; /Users/someone/Library
        VOLC_ACCESS_TOKEN=secret

        """)
        XCTAssertEqual(out.changedKeys, ["TASK_DB_PATH", "TASK_SERVER_HOST", "TASK_SERVER_URL", "TTS_CACHE_DIR"])
        XCTAssertTrue(out.forcedLoopback)
        XCTAssertEqual(out.allowedDirsToValidate, ["/Users/someone/code", "/Users/someone/Library"])
    }

    func testRewriteEnvNoChanges() {
        let text = "TASK_DB_PATH=./data/tasks.db\nTASK_SERVER_URL=http://127.0.0.1:8091\n"
        let out = MigrationPlan.rewriteEnv(text, repoRoot: "/r")
        XCTAssertEqual(out.text, text)
        XCTAssertEqual(out.changedKeys, [])
        XCTAssertFalse(out.forcedLoopback)
        XCTAssertEqual(out.allowedDirsToValidate, [])
    }
}
