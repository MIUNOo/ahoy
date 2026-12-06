// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import XCTest
@testable import IrohBridgeCore

final class BridgeLaunchTests: XCTestCase {
    let home = URL(fileURLWithPath: "/Users/someone", isDirectory: true)

    func resolve(_ args: [String], env: [String: String] = [:], cwd: String = "/repo") -> BridgeLaunch {
        BridgeLaunch.resolve(arguments: args, environment: env, home: home, currentDirectory: cwd)
    }

    /// 脚本装的 `com.speech2agent.irohbridge`（`serve`，工作目录 = 仓库根）：路径和以前一字不差。
    func testNoNewOptionsKeepsTheScriptInstalledPaths() {
        let launch = resolve(["serve"])
        XCTAssertEqual(launch.envFile.path, "/repo/.env")
        XCTAssertEqual(launch.keyFile.path, "/Users/someone/Library/Application Support/speech2agent/iroh.key")
        XCTAssertEqual(launch.statusFile.path, "/Users/someone/Library/Application Support/speech2agent/iroh-status.json")
        XCTAssertNil(launch.logFile, "不重定向：launchd 的 StandardOutPath 接着管")
        // 环境里有 SPEECH2AGENT_ROOT 也不改：只有 --bundled 才看它。
        XCTAssertEqual(resolve(["serve"], env: ["SPEECH2AGENT_ROOT": "/x"]), launch)
    }

    func testDefaultPathsMatchTheOldStaticOnes() {
        let real = FileManager.default.homeDirectoryForCurrentUser
        XCTAssertEqual(BridgePaths.keyFile(home: real), BridgePaths.keyFile)
        XCTAssertEqual(BridgePaths.statusFile(home: real), BridgePaths.statusFile)
    }

    func testExplicitFilesStillWin() {
        let launch = resolve(["serve", "--env", "/a/.env", "--key", "/a/k", "--status", "/a/s.json"])
        XCTAssertEqual(launch, BridgeLaunch(envFile: URL(fileURLWithPath: "/a/.env"), keyFile: URL(fileURLWithPath: "/a/k"),
                                            statusFile: URL(fileURLWithPath: "/a/s.json")))
    }

    func testRootPutsEverythingUnderIt() {
        let launch = resolve(["serve", "--root", "/data/ahoy"])
        XCTAssertEqual(launch.envFile.path, "/data/ahoy/.env")
        XCTAssertEqual(launch.keyFile.path, "/data/ahoy/iroh/iroh.key")
        XCTAssertEqual(launch.statusFile.path, "/data/ahoy/iroh/iroh-status.json")
        XCTAssertNil(launch.logFile)
    }

    func testBundledUsesTheAhoyRootAndItsOwnLog() {
        let launch = resolve(["serve", "--bundled"])
        XCTAssertEqual(launch.envFile.path, "/Users/someone/Library/Application Support/Ahoy/.env")
        XCTAssertEqual(launch.keyFile.path, "/Users/someone/Library/Application Support/Ahoy/iroh/iroh.key")
        XCTAssertEqual(launch.statusFile.path, "/Users/someone/Library/Application Support/Ahoy/iroh/iroh-status.json")
        XCTAssertEqual(launch.logFile?.path, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.app.irohbridge.log")
    }

    func testBundledHonoursSpeech2AgentRootThenExplicitRoot() {
        XCTAssertEqual(resolve(["serve", "--bundled"], env: ["SPEECH2AGENT_ROOT": "/tmp/r"]).envFile.path, "/tmp/r/.env")
        XCTAssertEqual(resolve(["serve", "--bundled"], env: ["SPEECH2AGENT_ROOT": ""]).envFile.path,
                       "/Users/someone/Library/Application Support/Ahoy/.env")
        let both = resolve(["serve", "--bundled", "--root", "/explicit"], env: ["SPEECH2AGENT_ROOT": "/tmp/r"])
        XCTAssertEqual(both.keyFile.path, "/explicit/iroh/iroh.key")
        XCTAssertNotNil(both.logFile)
    }

    func testTildeIsExpandedBecausePlistArgumentsSkipTheShell() {
        let launch = resolve(["serve", "--root", "~/R", "--log", "~/L/x.log"])
        XCTAssertEqual(launch.envFile.path, "/Users/someone/R/.env")
        XCTAssertEqual(launch.logFile?.path, "/Users/someone/L/x.log")
    }

    func testOptionWithoutValueIsIgnored() {
        XCTAssertEqual(resolve(["serve", "--root"]), resolve(["serve"]))
    }
}

final class BridgeVersionTests: XCTestCase {
    func testBuildComesFromEnvThenEnclosingAppThenDev() {
        let plist: (URL) -> [String: Any]? = { url in
            url.path == "/Applications/Ahoy.app/Contents/Info.plist" ? ["CFBundleVersion": "214"] : nil
        }
        let helper = "/Applications/Ahoy.app/Contents/Helpers/speech2agent-iroh"
        XCTAssertEqual(BridgeVersion.build(environment: ["AHOY_SERVICE_BUILD": "300"], executablePath: helper, readPlist: plist), "300")
        XCTAssertEqual(BridgeVersion.build(environment: [:], executablePath: helper, readPlist: plist), "214")
        XCTAssertEqual(BridgeVersion.build(environment: [:], executablePath: "/repo/apps/IrohBridge/.build/release/speech2agent-iroh",
                                           readPlist: plist), "dev")
        XCTAssertEqual(BridgeVersion.build(environment: ["AHOY_SERVICE_BUILD": "bad value; rm"], executablePath: "/x", readPlist: plist), "dev")
    }

    func testEnclosingAppBundle() {
        XCTAssertEqual(BridgeVersion.enclosingAppBundle(of: "/Applications/Ahoy.app/Contents/Helpers/x")?.path, "/Applications/Ahoy.app")
        XCTAssertNil(BridgeVersion.enclosingAppBundle(of: "/usr/local/bin/x"))
    }

    /// 和仓库根 `VERSION` 一致（`scripts/check-version.sh` 也查；这里让 `swift test` 自己就能发现）。
    func testVersionMatchesTheRepositoryVersionFile() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let text = try String(contentsOf: root.appendingPathComponent("VERSION"), encoding: .utf8)
        XCTAssertEqual(BridgeVersion.version, text.trimmingCharacters(in: .whitespacesAndNewlines))
    }
}

final class BridgeStatusVersionTests: XCTestCase {
    func testServiceVersionKeysOnlyWhenSet() throws {
        let plain = try XCTUnwrap(JSONSerialization.jsonObject(with: BridgeStatus(endpointID: "x").jsonData()) as? [String: Any])
        XCTAssertNil(plain["service_version"])
        XCTAssertNil(plain["service_build"])
        let versioned = BridgeStatus(endpointID: "x", serviceVersion: "0.1.0", serviceBuild: "214")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: versioned.jsonData()) as? [String: Any])
        XCTAssertEqual(object["service_version"] as? String, "0.1.0")
        XCTAssertEqual(object["service_build"] as? String, "214")
        XCTAssertEqual(object["version"] as? Int, 1, "version 还是文件格式的版本")
    }
}

final class BridgeLogFileTests: XCTestCase {
    func testRotatesOnlyWhenOverTheCapAndKeepsThree() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let log = dir.appendingPathComponent("b.log")
        XCTAssertFalse(BridgeLogFile.rotateIfNeeded(log, maxBytes: 4), "没有文件不算")
        for round in 1...5 {
            try Data("round\(round)".utf8).write(to: log)
            XCTAssertTrue(BridgeLogFile.rotateIfNeeded(log, maxBytes: 4))
        }
        try Data("ok".utf8).write(to: log)
        XCTAssertFalse(BridgeLogFile.rotateIfNeeded(log, maxBytes: 4))
        func read(_ name: String) -> String? { try? String(contentsOf: dir.appendingPathComponent(name), encoding: .utf8) }
        XCTAssertEqual(read("b.log.1"), "round5")
        XCTAssertEqual(read("b.log.2"), "round4")
        XCTAssertEqual(read("b.log.3"), "round3")
        XCTAssertNil(read("b.log.4"))
        XCTAssertEqual(read("b.log"), "ok")
    }
}
