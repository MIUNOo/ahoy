// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 红点「显示过就算读过」（2026-10-05）：App 这一侧的判断。规则在 `ReadReceipts.swift`
/// 文件头；服务端那一半在 `task_server/tests/test_sessions.py::TestReportsSeen` 和
/// `voice_gateway/tests/test_reports_seen.py`。
final class ReadReceiptsTests: XCTestCase {

    // ── 什么时候算「正在看」────────────────────────────

    func testOnlyAForegroundSessionPageOutsideACallCounts() {
        XCTAssertEqual(ReadReceipts.viewingSession(appActive: true, boundSessionID: "s1", inCall: false), "s1")
        XCTAssertNil(ReadReceipts.viewingSession(appActive: false, boundSessionID: "s1", inCall: false), "后台 / 锁屏不算")
        XCTAssertNil(ReadReceipts.viewingSession(appActive: true, boundSessionID: nil, inCall: false), "停在列表页不算")
        XCTAssertNil(ReadReceipts.viewingSession(appActive: true, boundSessionID: "s1", inCall: true), "通话里的汇报照常念")
        XCTAssertNil(ReadReceipts.viewingSession(appActive: true, boundSessionID: "new", inCall: false), "还没拿到真 id")
    }

    func testViewingIsToldOnceAndAgainAfterReconnect() {
        var receipts = ReadReceipts()
        XCTAssertNil(receipts.viewing)
        XCTAssertEqual(receipts.viewingChanged(to: nil), .some(nil), "新连接上什么都要说一次")
        XCTAssertNil(receipts.viewingChanged(to: nil), "没变不再说")
        XCTAssertEqual(receipts.viewingChanged(to: "s1"), .some("s1"))
        XCTAssertEqual(receipts.viewing, "s1")
        XCTAssertNil(receipts.viewingChanged(to: "s1"))
        receipts.connectionReset()
        XCTAssertNil(receipts.viewing, "网关那头是新连接，不知道我在看")
        XCTAssertEqual(receipts.viewingChanged(to: "s1"), .some("s1"))
    }

    // ── 什么时候发 reports_seen ───────────────────────

    func testSeenGoesOutWhenTheServerSaysThereIsSomethingUnread() {
        var receipts = ReadReceipts()
        _ = receipts.viewingChanged(to: "s1")
        XCTAssertNil(receipts.seenToSend(unread: 0, upto: 40), "没有未读，没什么可记")
        let seen = receipts.seenToSend(unread: 2, upto: 40)
        XCTAssertEqual(seen?.sessionID, "s1")
        XCTAssertEqual(seen?.uptoSeq, 40)
        XCTAssertNil(receipts.seenToSend(unread: 2, upto: 40), "一模一样的不重发")
        // 显示得更多了（新的汇报来了），或者服务端说的未读数变了：再发。
        XCTAssertEqual(receipts.seenToSend(unread: 2, upto: 45)?.uptoSeq, 45)
        XCTAssertEqual(receipts.seenToSend(unread: 1, upto: 45)?.uptoSeq, 45)
    }

    func testNothingGoesOutWhenNotLooking() {
        var receipts = ReadReceipts()
        XCTAssertNil(receipts.seenToSend(unread: 3, upto: 40), "还没说过在看")
        _ = receipts.viewingChanged(to: nil)
        XCTAssertNil(receipts.seenToSend(unread: 3, upto: 40), "后台 / 列表页")
        _ = receipts.viewingChanged(to: "s1")
        XCTAssertNil(receipts.seenToSend(unread: 3, upto: 0), "transcript 还没显示出来")
    }

    func testLeavingAndComingBackSendsAgain() {
        var receipts = ReadReceipts()
        _ = receipts.viewingChanged(to: "s1")
        _ = receipts.seenToSend(unread: 1, upto: 40)
        _ = receipts.viewingChanged(to: nil)            // 切后台
        _ = receipts.viewingChanged(to: "s1")           // 回来
        XCTAssertNotNil(receipts.seenToSend(unread: 1, upto: 40), "回到前台，屏幕上的那些现在才算看到")
    }

    // ── 本地兜底：网关还是推来了 report ─────────────────

    func testAReportForTheSessionOnScreenDoesNotRingButAnApprovalDoes() {
        var receipts = ReadReceipts()
        _ = receipts.viewingChanged(to: "s1")
        let done = IncomingReport(sessionID: "s1", taskID: "t1", text: "干完了", kind: "done")
        let failed = IncomingReport(sessionID: "s1", taskID: "t2", text: "出错了", kind: "failed")
        let approval = IncomingReport(sessionID: "s1", taskID: "t3", text: "要你批准", kind: "needs_confirm")
        let elsewhere = IncomingReport(sessionID: "s2", taskID: "t4", text: "干完了", kind: "done")
        XCTAssertTrue(receipts.shouldSkipRing(for: done))
        XCTAssertTrue(receipts.shouldSkipRing(for: failed))
        XCTAssertFalse(receipts.shouldSkipRing(for: approval), "看过不算处理")
        XCTAssertFalse(receipts.shouldSkipRing(for: elsewhere))
        _ = receipts.viewingChanged(to: nil)
        XCTAssertFalse(receipts.shouldSkipRing(for: done), "后台照响")
    }

    // ── 帧 ────────────────────────────────────────────

    func testFrames() throws {
        XCTAssertEqual(try ClientFrame.viewing(sessionID: "s1").jsonString(), #"{"session_id":"s1","type":"viewing"}"#)
        XCTAssertEqual(try ClientFrame.viewing(sessionID: nil).jsonString(), #"{"session_id":null,"type":"viewing"}"#)
        XCTAssertEqual(
            try ClientFrame.reportsSeen(sessionID: "s1", uptoSeq: 7).jsonString(),
            #"{"session_id":"s1","type":"reports_seen","upto_seq":7}"#
        )
    }
}

/// 列表页的点：橙 = 等你批准，蓝 = 有新汇报没看（2026-10-05）。
final class AttentionDotTests: XCTestCase {
    private func session(_ fields: [String: JSONValue]) -> AgentSessionInfo {
        AgentSessionInfo(json: ["id": .string("a")].merging(fields) { $1 })
    }

    func testUnreadReportsAreBlue() {
        XCTAssertEqual(AttentionDot.of(session(["unread_reports": .number(1)]), localDecision: false), .unread(count: 1))
        XCTAssertEqual(AttentionDot.of(session(["unread_reports": .number(3)]), localDecision: false), .unread(count: 3))
    }

    func testWaitingIsOrangeAndCountsOnlyApprovals() {
        let both = session(["pending_permissions": .number(2), "unread_reports": .number(3)])
        XCTAssertEqual(AttentionDot.of(both, localDecision: false), .decision(count: 2), "数字只数要批的，不和汇报相加")
        XCTAssertEqual(AttentionDot.of(session(["status": .string("waiting")]), localDecision: false), .decision(count: 1))
        XCTAssertEqual(AttentionDot.of(session([:]), localDecision: true), .decision(count: 1), "本地先收到的请求")
    }

    func testReadAndDecidedIsNothing() {
        XCTAssertEqual(AttentionDot.of(session([:]), localDecision: false), .none)
    }

    func testApprovalsAndReportsAreSeparateFacts() {
        let s = session(["pending_permissions": .number(1), "unread_reports": .number(2)])
        XCTAssertTrue(s.needsDecision)
        XCTAssertEqual(s.waitingCount, 1)
        XCTAssertTrue(s.needsAttention)
        let readOnly = session(["unread_reports": .number(0), "status": .string("idle")])
        XCTAssertFalse(readOnly.needsAttention)
    }
}
