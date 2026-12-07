// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// B1（2026-10-06）：主线程卡顿检测的判断，以及通话里的两处界面文案。
final class MainThreadWatchdogTests: XCTestCase {
    func testNoStallWhileBeatsKeepComing() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        for t in stride(from: 0.5, through: 10, by: 0.5) {
            XCTAssertEqual(meter.beat(at: t), .none)
            XCTAssertEqual(meter.check(at: t + 0.1), .none)
        }
    }

    func testStallIsReportedOnceThenRecovery() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.beat(at: 0.5), .none)
        XCTAssertEqual(meter.check(at: 1.0), .none)
        XCTAssertEqual(meter.check(at: 1.5), .none)
        XCTAssertEqual(meter.check(at: 2.0), .none)
        XCTAssertEqual(meter.check(at: 2.5), .stalled(seconds: 2.0), "最后一次心跳在 0.5，2.5 时满 2 秒")
        XCTAssertEqual(meter.check(at: 3.0), .none, "同一次卡顿只报一次")
        XCTAssertEqual(meter.check(at: 3.5), .none)
        XCTAssertEqual(meter.beat(at: 4.0), .recovered(seconds: 3.5), "从最后一次心跳算起卡了 3.5 秒")
        XCTAssertEqual(meter.check(at: 4.5), .none)
    }

    func testSuspendedProcessIsNotAStall() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.check(at: 0.5), .none)
        // 进程被挂起了 60 秒（切后台没保活）：计时器自己也没跑，醒来第一次巡查不算卡顿。
        XCTAssertEqual(meter.check(at: 60.5), .none)
        XCTAssertEqual(meter.check(at: 61.0), .none)
        XCTAssertEqual(meter.beat(at: 61.2), .none)
    }

    func testStallAfterResumeIsStillCaught() {
        var meter = MainThreadStallMeter(threshold: 2, suspendGap: 5, now: 0)
        XCTAssertEqual(meter.check(at: 60), .none, "醒来：重新计时")
        XCTAssertEqual(meter.check(at: 60.5), .none)
        XCTAssertEqual(meter.check(at: 61), .none)
        XCTAssertEqual(meter.check(at: 61.5), .none)
        XCTAssertEqual(meter.check(at: 62), .stalled(seconds: 2))
    }

    func testRouteBadge() {
        XCTAssertNil(CallBar.routeBadge(""))
        XCTAssertNil(CallBar.routeBadge("  "))
        XCTAssertEqual(CallBar.routeBadge("🎧 Bose QC Headphones"), "🎧 Bose QC Headphones")
        XCTAssertEqual(CallBar.routeBadge("扬声器"), "扬声器")
    }

    func testCaptureDeadTextInAndOutOfACall() {
        XCTAssertEqual(CallBar.captureDeadText(inCall: false), "麦克风没能启动，只能听不能说")
        XCTAssertEqual(CallBar.captureDeadText(inCall: true), "麦克风没接上，正在自动重试…也可以挂断改用按住说话")
    }

    func testWatchdogFrameNamesCarryNoPayload() {
        XCTAssertEqual(ServerFrame.sayStart(text: "很长很长的一段播报").kindForWatchdog, "say_start")
        XCTAssertEqual(ServerFrame.unknown(type: "x").kindForWatchdog, "unknown(x)")
    }
}

/// 启动时记的「这是哪一份 App」（2026-12-07）：版本、构建号、服务模式、包路径（家目录写成 `~`）。
final class LaunchRecordTests: XCTestCase {
    func testHomeBecomesATilde() {
        XCTAssertEqual(LaunchRecord.tildePath("/Users/me/Applications/Ahoy.app", home: "/Users/me"), "~/Applications/Ahoy.app")
        XCTAssertEqual(LaunchRecord.tildePath("/Users/me/Applications/Ahoy.app", home: "/Users/me/"), "~/Applications/Ahoy.app")
        XCTAssertEqual(LaunchRecord.tildePath("/Users/me", home: "/Users/me"), "~")
        // 不在家目录里的原样；名字只是前缀相同的别人家不算。
        XCTAssertEqual(LaunchRecord.tildePath("/Applications/Ahoy.app", home: "/Users/me"), "/Applications/Ahoy.app")
        XCTAssertEqual(LaunchRecord.tildePath("/Users/melon/Ahoy.app", home: "/Users/me"), "/Users/melon/Ahoy.app")
        XCTAssertEqual(LaunchRecord.tildePath("/Applications/Ahoy.app", home: ""), "/Applications/Ahoy.app")
        XCTAssertEqual(LaunchRecord.tildePath("/Applications/Ahoy.app", home: "/"), "/Applications/Ahoy.app")
    }

    func testTheLineSaysWhichCopyIsRunning() {
        let line = LaunchRecord.line(version: "1.2.0", build: "42", mode: "bundled",
                                     bundlePath: "/Users/me/Downloads/Ahoy.app", home: "/Users/me")
        XCTAssertEqual(line, "版本 1.2.0（42） · 服务模式 bundled · 位置 ~/Downloads/Ahoy.app")
        XCTAssertFalse(line.contains("/Users/me"))
        // iOS 没有服务模式；读不到版本写问号。
        XCTAssertEqual(LaunchRecord.line(version: "", build: "", mode: nil, bundlePath: "/x/Ahoy.app", home: "/Users/me"),
                       "版本 ?（?） · 位置 /x/Ahoy.app")
    }
}

/// 日志里的用户内容（2026-11-30，开源前）：Release 不记对话内容，文件夹、地址只记大概。
/// 测试跑的是 Debug 构建，所以 Release 的那一半显式传 `include: false`。
final class LogPrivacyTests: XCTestCase {
    func testContentIsOnlyALengthInRelease() {
        let said = "把 payroll 目录下的工资表发给我"
        XCTAssertEqual(LogPrivacy.content(said, include: false), "<hidden, \(said.count) chars>")
        XCTAssertEqual(LogPrivacy.content(said, limit: 3, include: false), "<hidden, \(said.count) chars>", "截断不改长度")
        XCTAssertFalse(LogPrivacy.content(said, include: false).contains("payroll"))
    }

    func testContentIsKeptInDebugAndFoldedWhenLimited() {
        XCTAssertEqual(LogPrivacy.content("第一行\n第二行", include: true), "第一行\n第二行")
        XCTAssertEqual(LogPrivacy.content("第一行\n第二行", limit: 10, include: true), "第一行 第二行")
        XCTAssertEqual(LogPrivacy.content("abcdefgh", limit: 3, include: true), "abc…")
    }

    func testTheDefaultFollowsTheBuild() {
        #if DEBUG
        XCTAssertTrue(LogPrivacy.includesContent)
        #else
        XCTAssertFalse(LogPrivacy.includesContent)
        #endif
    }

    func testPathKeepsOnlyTheLastComponentInRelease() {
        XCTAssertEqual(LogPrivacy.path("/Users/someone/Projects/secret-app", include: false), "…/secret-app")
        XCTAssertEqual(LogPrivacy.path("/Users/someone/Projects/secret-app/", include: false), "…/secret-app")
        XCTAssertEqual(LogPrivacy.path("", include: false), "")
        XCTAssertEqual(LogPrivacy.path("/Users/someone/x", include: true), "/Users/someone/x")
    }

    func testAddressBecomesAHostKindInRelease() {
        XCTAssertEqual(LogPrivacy.address("ws://your-mac.your-tailnet.ts.net:8092", include: false), "<Tailscale>")
        XCTAssertEqual(LogPrivacy.address("ws://192.168.1.20:8092", include: false), "<LAN>")
        XCTAssertEqual(LogPrivacy.address("studio.local", include: false), "<LAN>")
        XCTAssertEqual(LogPrivacy.address("ws://127.0.0.1:8092", include: false), "<loopback>")
        XCTAssertEqual(LogPrivacy.address("127.0.0.1:55123", include: false), "<loopback>")
        XCTAssertEqual(LogPrivacy.address("ws://example.com:8092", include: false), "<other host>")
        XCTAssertEqual(LogPrivacy.address("", include: false), "<no host>")
        XCTAssertEqual(LogPrivacy.address("ws://192.168.1.20:8092", include: true), "ws://192.168.1.20:8092")
    }
}

/// `app.log` 的轮转（2026-11-30）：超过上限挪成 `app.log.1`，只留一份旧的。
final class LogFileWriterTests: XCTestCase {
    private var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("logtest-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    private func read(_ url: URL) -> String {
        (try? String(contentsOf: url, encoding: .utf8)) ?? ""
    }

    func testRotationRule() {
        XCTAssertFalse(LogFileWriter.needsRotation(currentSize: 0, adding: 100, limit: 10), "空文件一行再大也照写")
        XCTAssertFalse(LogFileWriter.needsRotation(currentSize: 5, adding: 5, limit: 10))
        XCTAssertTrue(LogFileWriter.needsRotation(currentSize: 6, adding: 5, limit: 10))
        XCTAssertEqual(LogFileWriter.previousURL(for: URL(fileURLWithPath: "/x/app.log")).path, "/x/app.log.1")
        XCTAssertEqual(LogFileWriter.defaultLimit, 5 * 1024 * 1024)
    }

    func testRotatesKeepsOnePreviousFile() {
        let url = dir.appendingPathComponent("app.log")
        let old = LogFileWriter.previousURL(for: url)
        let writer = LogFileWriter(url: url, limit: 10)
        writer.append(Data("aaaa\n".utf8))
        writer.append(Data("bbbb\n".utf8))      // 正好 10 字节，不换
        XCTAssertEqual(read(url), "aaaa\nbbbb\n")
        XCTAssertFalse(FileManager.default.fileExists(atPath: old.path))
        writer.append(Data("cccc\n".utf8))      // 超了：先换再写
        XCTAssertEqual(read(old), "aaaa\nbbbb\n")
        XCTAssertEqual(read(url), "cccc\n")
        writer.append(Data("dddd\n".utf8))
        writer.append(Data("eeee\n".utf8))      // 又超了：更早那份被顶掉，只留一份旧的
        XCTAssertEqual(read(old), "cccc\ndddd\n")
        XCTAssertEqual(read(url), "eeee\n")
    }

    func testPicksUpTheSizeOfAnExistingFile() throws {
        let url = dir.appendingPathComponent("app.log")
        try Data("0123456789".utf8).write(to: url)  // 上次运行留下的，已经满了
        let writer = LogFileWriter(url: url, limit: 10)
        writer.append(Data("x\n".utf8))
        XCTAssertEqual(read(LogFileWriter.previousURL(for: url)), "0123456789")
        XCTAssertEqual(read(url), "x\n")
    }
}
