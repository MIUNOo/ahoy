// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 会话列表的置顶 / 归档 / 恢复（2026-10-05，`SessionListing.swift`）。
final class SessionListingTests: XCTestCase {
    private func session(
        _ id: String, active: String = "2026-10-05T01:00:00", pinned: Bool = false,
        archived: Bool = false, status: String = "idle", pending: Int = 0, unread: Int = 0
    ) -> AgentSessionInfo {
        AgentSessionInfo(json: [
            "id": .string(id), "title": .string("会话\(id)"), "workdir": .string("/p"),
            "status": .string(status), "last_active_at": .string(active),
            "archived": .bool(archived), "pinned": .bool(pinned),
            "pending_permissions": .number(Double(pending)), "unread_reports": .number(Double(unread)),
        ])
    }

    // ── 排序 ──────────────────────────────────────────

    func testPinnedComeFirstEachByLastActive() {
        let list = [
            session("a", active: "2026-10-05T05:00:00"),
            session("b", active: "2026-10-05T01:00:00", pinned: true),
            session("c", active: "2026-10-05T09:00:00"),
            session("d", active: "2026-10-05T03:00:00", pinned: true),
            session("e", active: "2026-10-05T10:00:00", archived: true),
        ]
        XCTAssertEqual(SessionOrdering.active(list).map(\.id), ["d", "b", "c", "a"])
        XCTAssertEqual(SessionOrdering.archived(list).map(\.id), ["e"])
    }

    func testDecodesPinned() throws {
        let text = #"{"type":"session_event","session":{"id":"s1","pinned":true,"archived":false}}"#
        guard case .sessionEvent(let s, _) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 session_event")
        }
        XCTAssertTrue(s.pinned)
        // 老网关不带 pinned：当没置顶
        XCTAssertFalse(AgentSessionInfo(json: ["id": .string("x")]).pinned)
    }

    // ── 帧 ────────────────────────────────────────────

    func testClientFrames() {
        XCTAssertEqual(ClientFrame.sessionOp(.pin, sessionID: "s1").payload,
                       ["type": .string("session_pin"), "session_id": .string("s1")])
        XCTAssertEqual(ClientFrame.sessionOp(.unpin, sessionID: "s1").payload["type"], .string("session_unpin"))
        XCTAssertEqual(ClientFrame.sessionOp(.archive(stop: true), sessionID: "s1").payload,
                       ["type": .string("session_archive"), "session_id": .string("s1"), "stop": .bool(true)])
        XCTAssertEqual(ClientFrame.sessionOp(.archive(stop: false), sessionID: "s1").payload["stop"], .bool(false))
        XCTAssertEqual(ClientFrame.sessionOp(.unarchive, sessionID: "s1").payload["type"], .string("session_unarchive"))
    }

    func testSessionOpFrameDecodes() throws {
        let ok = #"{"type":"session_op","op":"pin","session_id":"s1","ok":true,"session":{"id":"s1","pinned":true}}"#
        guard case .sessionOp(let op, let id, let success, let s, let message) = try XCTUnwrap(ServerFrame.decode(ok)) else {
            return XCTFail("不是 session_op")
        }
        XCTAssertEqual(op, "pin"); XCTAssertEqual(id, "s1"); XCTAssertTrue(success)
        XCTAssertEqual(s?.pinned, true); XCTAssertNil(message)

        let bad = #"{"type":"session_op","op":"archive","session_id":"s1","ok":false,"message":"这个会话已经不在了"}"#
        guard case .sessionOp(_, _, let success2, let s2, let message2) = try XCTUnwrap(ServerFrame.decode(bad)) else {
            return XCTFail("不是 session_op")
        }
        XCTAssertFalse(success2); XCTAssertNil(s2); XCTAssertEqual(message2, "这个会话已经不在了")
    }

    // ── 乐观更新与回滚 ────────────────────────────────

    func testArchiveIsOptimisticAndSticksOnSuccess() {
        var book = SessionBook()
        book.replaceAll([session("a"), session("b")])
        XCTAssertTrue(book.begin(.archive(stop: false), sessionID: "a"))
        XCTAssertEqual(book.active.map(\.id), ["b"], "点下去行立刻消失")
        XCTAssertEqual(book.archived.map(\.id), ["a"])
        XCTAssertNil(book.finish(op: "archive", sessionID: "a", ok: true, session: session("a", archived: true)))
        XCTAssertEqual(book.archived.map(\.id), ["a"])
        XCTAssertTrue(book.pending.isEmpty)
    }

    func testFailureRollsBackAndExplains() {
        var book = SessionBook()
        book.replaceAll([session("a")])
        book.begin(.pin, sessionID: "a")
        XCTAssertTrue(book.session("a")!.pinned)
        let notice = book.finish(op: "pin", sessionID: "a", ok: false, message: "Mac 上的任务服务没响应，稍后再试")
        XCTAssertEqual(notice, "置顶没成功：Mac 上的任务服务没响应，稍后再试")
        XCTAssertFalse(book.session("a")!.pinned)
        XCTAssertTrue(book.pending.isEmpty)
    }

    func testRollbackOnlyTouchesTheFlagNotNewerStatus() {
        var book = SessionBook()
        book.replaceAll([session("a")])
        book.begin(.archive(stop: false), sessionID: "a")
        // 等答复期间会话有了新状态（带着服务端还没归档的旧标记）
        book.upsert(session("a", status: "running", unread: 2))
        XCTAssertTrue(book.session("a")!.archived, "乐观状态不被旧事件翻回去")
        book.finish(op: "archive", sessionID: "a", ok: false, message: nil)
        let row = book.session("a")!
        XCTAssertFalse(row.archived)
        XCTAssertEqual(row.status, "running")
        XCTAssertEqual(row.unreadReports, 2)
    }

    func testSnapshotDuringPendingKeepsTheOptimisticState() {
        var book = SessionBook()
        book.replaceAll([session("a")])
        book.begin(.pin, sessionID: "a")
        book.replaceAll([session("a"), session("b")])
        XCTAssertTrue(book.session("a")!.pinned)
    }

    func testUnknownSessionIsIgnored() {
        var book = SessionBook()
        XCTAssertFalse(book.begin(.pin, sessionID: "nope"))
    }

    func testStaleReplyDoesNotRollBackANewerOp() {
        var book = SessionBook()
        book.replaceAll([session("a")])
        book.begin(.archive(stop: false), sessionID: "a")
        book.begin(.unarchive, sessionID: "a")   // 立刻点了撤销
        XCTAssertNil(book.finish(op: "archive", sessionID: "a", ok: false, message: "x"))
        XCTAssertFalse(book.session("a")!.archived)
        // 撤销也失败：回到最早那一份（没归档）
        book.finish(op: "unarchive", sessionID: "a", ok: false, message: "x")
        XCTAssertFalse(book.session("a")!.archived)
    }

    func testUndoBringsItBack() {
        var book = SessionBook()
        book.replaceAll([session("a", pinned: true)])
        book.begin(.archive(stop: false), sessionID: "a")
        book.finish(op: "archive", sessionID: "a", ok: true, session: session("a", pinned: true, archived: true))
        book.begin(.unarchive, sessionID: "a")
        XCTAssertEqual(book.active.map(\.id), ["a"])
        XCTAssertTrue(book.active[0].pinned, "置顶跟着回来")
    }

    func testAnotherDeviceArchivingShowsUpAsAnEvent() {
        var book = SessionBook()
        book.replaceAll([session("a"), session("b")])
        book.upsert(session("b", archived: true))
        book.upsert(session("c", pinned: true))
        XCTAssertEqual(book.active.map(\.id), ["c", "a"])
        XCTAssertEqual(book.archived.map(\.id), ["b"])
    }

    func testUndoBarExpiresAfterFiveSeconds() {
        let start = Date()
        let undo = ArchiveUndo(sessionID: "a", title: "甲", stoppedTasks: false, shownAt: start)
        XCTAssertFalse(undo.expired(at: start.addingTimeInterval(4.9)))
        XCTAssertTrue(undo.expired(at: start.addingTimeInterval(5)))
        XCTAssertEqual(undo.text, "已归档「甲」")
        XCTAssertEqual(ArchiveUndo(sessionID: "a", title: "甲", stoppedTasks: true, shownAt: start).text, "已归档，任务已停")
    }

    // ── 归档前的确认 ──────────────────────────────────

    func testIdleSessionArchivesRightAway() {
        XCTAssertEqual(ArchiveGuard.decide(session("a")), .archiveNow)
    }

    func testRunningSessionAsksAndStops() {
        guard case .confirm(let c) = ArchiveGuard.decide(session("a", status: "running")) else {
            return XCTFail("在跑的要问")
        }
        XCTAssertTrue(c.stopsTasks)
        XCTAssertFalse(c.hangsUp)
        XCTAssertEqual(c.confirmLabel, "停止并归档")
        XCTAssertTrue(c.message.contains("不会在后台接着跑"))
    }

    func testWaitingSessionAsksAndDenies() {
        guard case .confirm(let c) = ArchiveGuard.decide(session("a", status: "waiting", pending: 2)) else {
            return XCTFail("等批准的要问")
        }
        XCTAssertTrue(c.stopsTasks)
        XCTAssertTrue(c.message.contains("2 件事在等你批准"))
        XCTAssertTrue(c.message.contains("按拒绝处理"))
    }

    func testLocalOrangeDotAlsoCountsAsWaiting() {
        guard case .confirm(let c) = ArchiveGuard.decide(session("a"), localDecision: true) else {
            return XCTFail("本地兜底的等批准也要问")
        }
        XCTAssertTrue(c.stopsTasks)
    }

    func testSessionInCallHangsUpFirst() {
        guard case .confirm(let c) = ArchiveGuard.decide(session("a"), callSessionID: "a") else {
            return XCTFail("正在通话的要问")
        }
        XCTAssertTrue(c.hangsUp)
        XCTAssertFalse(c.stopsTasks)
        XCTAssertEqual(c.confirmLabel, "挂断并归档")
        // 通话在别的会话里：不相干
        XCTAssertEqual(ArchiveGuard.decide(session("a"), callSessionID: "b"), .archiveNow)
    }

    // ── 红点 / 角标 ──────────────────────────────────

    func testArchivedSessionsDoNotCountInTheBadge() {
        let list = [
            session("a", status: "waiting", pending: 1),
            session("b", unread: 3),
            session("c", archived: true, status: "waiting", pending: 1),
            session("d", archived: true, unread: 2),
        ]
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou(list), 2)
        XCTAssertEqual(AttentionSummary.lines(for: list), ["1 个会话等你批准", "3 条汇报还没看"])
    }

    func testArchivingViaTheBookDropsTheBadgeAndRestoringBringsItBack() {
        var book = SessionBook()
        book.replaceAll([session("a", unread: 1), session("b")])
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou(book.sessions), 1)
        book.begin(.archive(stop: false), sessionID: "a")
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou(book.sessions), 0)
        book.begin(.unarchive, sessionID: "a")
        XCTAssertEqual(AttentionSummary.sessionsNeedingYou(book.sessions), 1)
    }
}
