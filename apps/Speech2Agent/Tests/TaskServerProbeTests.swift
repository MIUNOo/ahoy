// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 任务服务是不是旧版、要不要重启（2026-09-28 晚）。
///
/// 真机上按住打断一路 404：常驻的 task-server 是三天前的进程。控制台照
/// `/health.capabilities` 判断旧版，任务服务那一行直接写「需要重启才能用打断」；
/// 「…」菜单里的「重启任务服务」在有任务在跑时先弹确认。
final class TaskServerProbeTests: XCTestCase {
    private func probe(_ json: String) -> TaskServerProbe {
        TaskServerProbe(body: Data(json.utf8))
    }

    func testNewServerIsFine() {
        let p = probe(#"{"ok":true,"capabilities":["cancel","claim_preempt"],"active":0,"running_sessions":[],"uptime_seconds":12}"#)
        XCTAssertTrue(p.reachable)
        XCTAssertFalse(p.needsRestart)
        XCTAssertFalse(p.busy)
        XCTAssertEqual(p.uptimeSeconds, 12)
        XCTAssertEqual(ServiceHealth.taskServer(p), ServiceHealth(tone: .ok, label: "正常"))
    }

    func testOldServerWithoutCapabilitiesNeedsARestart() {
        // 9 月 25 日那个进程的 /health 长这样：没有 capabilities。
        let p = probe(#"{"ok":true,"active":1,"current":["t1"],"sessions":3,"running_sessions":["s1"],"project":null}"#)
        XCTAssertTrue(p.needsRestart)
        let row = ServiceHealth.taskServer(p)
        XCTAssertEqual(row.tone, .bad)
        XCTAssertEqual(row.label, "需要重启才能用打断")
        XCTAssertTrue(row.detail?.contains("重启任务服务") == true)
    }

    func testCapabilitiesWithoutCancelNeedARestart() {
        XCTAssertTrue(probe(#"{"ok":true,"capabilities":["something_else"]}"#).needsRestart)
    }

    func testUnreachableIsNotAskedToRestart() {
        XCTAssertFalse(TaskServerProbe.unreachable.needsRestart)
        XCTAssertEqual(ServiceHealth.taskServer(TaskServerProbe.unreachable).label, "异常")
        XCTAssertEqual(ServiceHealth.taskServer(nil), ServiceHealth(tone: .unknown, label: "未知"))
    }

    func testGarbageBodyCountsAsOld() {
        let p = probe("not json")
        XCTAssertTrue(p.reachable)
        XCTAssertTrue(p.needsRestart, "宁可提示一句需要重启，也不装成新版")
    }

    // ── 重启前要不要先问 ─────────────────────────────

    func testBusyServerAsksBeforeRestarting() {
        let running = probe(#"{"ok":true,"capabilities":["cancel"],"active":0,"running_sessions":["s1"]}"#)
        XCTAssertTrue(running.busy)
        let question = TaskServerRestart.confirmation(for: running)
        XCTAssertNotNil(question)
        XCTAssertTrue(question!.contains("打断"))

        let queued = probe(#"{"ok":true,"capabilities":["cancel"],"active":2,"running_sessions":[]}"#)
        XCTAssertTrue(TaskServerRestart.confirmation(for: queued)!.contains("2 个任务"))
    }

    func testIdleOrDeadServerRestartsWithoutAsking() {
        XCTAssertNil(TaskServerRestart.confirmation(for: probe(#"{"ok":true,"active":0,"running_sessions":[]}"#)))
        XCTAssertNil(TaskServerRestart.confirmation(for: .unreachable))
        XCTAssertNil(TaskServerRestart.confirmation(for: nil))
    }

    func testOutcomeWording() {
        XCTAssertEqual(TaskServerRestart.outcome(exitCode: 0), "任务服务已重启")
        XCTAssertNil(TaskServerRestart.problem(exitCode: 0))
        XCTAssertNil(TaskServerRestart.outcome(exitCode: 1), "失败时看 problem")
        // 2026-11-30：默认一句人话 +「打开日志」；退出码和脚本输出只在诊断明细里。
        let problem = TaskServerRestart.problem(exitCode: 1, detail: "launchctl：Service is disabled")
        XCTAssertEqual(problem?.text, "任务服务没能重启。稍后再试一次，还不行就看看日志。")
        XCTAssertFalse((problem?.text ?? "").contains("退出码"))
        XCTAssertEqual(problem?.diagnostic, "退出码 1：launchctl：Service is disabled")
        XCTAssertEqual(problem?.log, .taskServer)
        XCTAssertEqual(TaskServerRestart.menuLabel, "重启任务服务")
    }
}
