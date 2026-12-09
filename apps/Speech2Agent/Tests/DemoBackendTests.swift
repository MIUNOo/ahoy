// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 演示模式的「假 Mac」（2026-12-09，`DemoBackend`）：喂 App 会发的帧，看它吐的帧和要的闹钟。
/// 闹钟在这里手动触发，所以不依赖真实时间。
final class DemoBackendTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 1_796_000_000)

    private func make(_ language: AppLanguage = .en, timing: DemoTiming = DemoTiming()) -> DemoBackend {
        DemoBackend(language: language, now: now, timing: timing)
    }

    /// 效果里的帧，按 App 的解法解出来。**每一帧都得是 App 认得的类型**。
    private func frames(_ effects: [DemoEffect], file: StaticString = #filePath, line: UInt = #line) -> [ServerFrame] {
        effects.compactMap { effect -> ServerFrame? in
            guard case .frame(let json) = effect else { return nil }
            let type = json["type"]?.stringValue ?? ""
            let frame = ServerFrame.decode(type: type, root: json)
            if case .unknown(let what) = frame { XCTFail("App 不认这一帧：\(what)", file: file, line: line) }
            // 还得真能编成 JSON 再解回来（和真网关发来的一样走文本）。
            if let data = try? JSONEncoder().encode(json), let text = String(data: data, encoding: .utf8) {
                XCTAssertEqual(ServerFrame.decode(text), frame, file: file, line: line)
            } else {
                XCTFail("编不成 JSON", file: file, line: line)
            }
            return frame
        }
    }

    private func timers(_ effects: [DemoEffect]) -> [DemoTimer: TimeInterval] {
        var out: [DemoTimer: TimeInterval] = [:]
        for case .timer(let timer, let after) in effects { out[timer] = after }
        return out
    }

    private func said(_ effects: [DemoEffect]) -> [SayRequest] {
        frames(effects).compactMap { if case .say(let request) = $0 { return request } else { return nil } }
    }

    private func transcript(_ effects: [DemoEffect]) -> [TranscriptEvent] {
        frames(effects).compactMap { if case .transcript(let event) = $0 { return event } else { return nil } }
    }

    private func sessionEvents(_ effects: [DemoEffect]) -> [(AgentSessionInfo, Bool)] {
        frames(effects).compactMap { if case .sessionEvent(let s, let bound) = $0 { return (s, bound) } else { return nil } }
    }

    private func reports(_ effects: [DemoEffect]) -> [IncomingReport] {
        frames(effects).compactMap { if case .report(let report) = $0 { return report } else { return nil } }
    }

    private func requests(_ effects: [DemoEffect]) -> [PermissionRequest] {
        frames(effects).compactMap { if case .permissionRequest(let r) = $0 { return r } else { return nil } }
    }

    private func hello(asr: String? = nil, lang: String? = nil) -> ClientFrame {
        .hello(token: nil, deviceToken: nil, platform: "ios", asr: asr, tts: "client", lang: lang)
    }

    private func open(_ id: String, afterSeq: Int = 0) -> ClientFrame {
        .sessionOpen(sessionID: id, afterSeq: afterSeq, workdir: nil)
    }

    private func utterance(_ text: String) -> ClientFrame {
        .transcript(id: "u1", text: text, final: true)
    }

    /// 把正在念的那句念完（手机回 `say_ack done`）。
    private func finishSpeech(_ backend: inout DemoBackend, after effects: [DemoEffect]) -> [DemoEffect] {
        guard let request = said(effects).last else { return [] }
        return backend.handle(.sayAck(SayAckFrame(speechID: request.speechID, event: .done)), now: now)
    }

    private func hasCJK(_ text: String) -> Bool {
        text.unicodeScalars.contains { (0x4E00...0x9FFF).contains($0.value) || (0x3000...0x303F).contains($0.value) }
    }

    // ── 握手、会话列表 ──────────────────────────────────

    func testHelloAnnouncesCapabilitiesAndThreeSessions() throws {
        var backend = make()
        let out = frames(backend.handle(hello(), now: now))
        guard case .capabilities(let list, let server)? = out.first else { return XCTFail("第一帧该是 capabilities") }
        XCTAssertEqual(Set(list), ["client_asr", "client_tts", "projects", "lang_en", "mute"])
        XCTAssertFalse(list.contains("push_v1"), "演示里不碰推送：App 就不会发 presence / push_register")
        XCTAssertFalse(list.contains("images"), "演示里不收图片：加图按钮不出现")
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server), .compatible, "别挂版本不匹配的横幅")
        XCTAssertTrue(out.contains(.ttsMode(client: true)), "播报由手机自己合成")
        XCTAssertFalse(out.contains(.asrMode(client: true)), "没要本机识别就不确认")
        XCTAssertTrue(out.contains(.autoState(enabled: false)))
        XCTAssertTrue(out.contains(.language(lang: .en, clientSpeechRequired: false)))
        guard case .sessionList(let sessions)? = out.last else { return XCTFail("最后该是 session_list") }
        XCTAssertEqual(sessions.count, 3)
        let waiting = try XCTUnwrap(sessions.first { $0.id == "demo-web" })
        XCTAssertEqual(waiting.status, "waiting")
        XCTAssertEqual(waiting.pendingPermissions, 1)
        XCTAssertTrue(waiting.needsDecision)
        let unread = try XCTUnwrap(sessions.first { $0.id == "demo-api" })
        XCTAssertEqual(unread.status, "idle")
        XCTAssertEqual(unread.unreadReports, 1)
        let idle = try XCTUnwrap(sessions.first { $0.id == "demo-docs" })
        XCTAssertEqual(idle.status, "idle")
        XCTAssertFalse(idle.needsAttention)
        for session in sessions {
            XCTAssertTrue(session.workdir.hasPrefix("~/Projects/acme-"), "只用虚构的项目路径：\(session.workdir)")
            XCTAssertNotNil(session.modelChipText, "会话页的模型胶囊有字")
            XCTAssertFalse(session.lastActiveAt.isEmpty)
        }
    }

    func testHelloWithClientASRConfirmsIt() {
        var backend = make()
        let out = frames(backend.handle(hello(asr: "client"), now: now))
        XCTAssertTrue(out.contains(.asrMode(client: true)))
        XCTAssertTrue(backend.clientASR)
    }

    func testEnglishScriptHasNoChineseAndChineseScriptDoes() {
        for (language, expectCJK) in [(AppLanguage.en, false), (AppLanguage.zh, true)] {
            var backend = make(language)
            var texts: [String] = []
            var effects = backend.handle(hello(lang: language.wire), now: now)
            for id in ["demo-web", "demo-api", "demo-docs"] { effects += backend.handle(open(id), now: now) }
            effects += backend.handle(utterance("hello"), now: now)
            effects += backend.fire(.callback(sessionID: "demo-docs"), now: now)
            effects += backend.handle(.hotkey(key: "3"), now: now)
            effects += backend.handle(.callStart(greet: true), now: now)
            for frame in frames(effects) {
                switch frame {
                case .sessionList(let list): texts += list.map(\.title)
                case .sessionEvent(let s, _): texts.append(s.title)
                case .transcript(let event) where event.kind == "assistant_text" || event.kind == "user_instruction":
                    texts.append(event.text("text"))
                case .permissionRequest(let request): texts.append(request.prompt)
                case .report(let report): texts.append(report.text)
                case .say(let request): texts.append(request.text)
                case .sayStart(let text): texts.append(text)
                default: break
                }
            }
            XCTAssertGreaterThan(texts.count, 20)
            let scripted = texts.filter { $0 != "hello" }
            if expectCJK {
                XCTAssertTrue(scripted.allSatisfy(hasCJK), "中文脚本里混进了没翻的句子：\(scripted.filter { !hasCJK($0) })")
            } else {
                XCTAssertTrue(scripted.allSatisfy { !hasCJK($0) }, "英文脚本里有中文：\(scripted.filter(hasCJK))")
            }
        }
    }

    func testHelloLanguageWinsOverInitialLanguage() {
        var backend = make(.zh)
        let out = frames(backend.handle(hello(lang: "en"), now: now))
        XCTAssertTrue(out.contains(.language(lang: .en, clientSpeechRequired: false)))
        XCTAssertEqual(backend.language, .en)
        let later = frames(backend.handle(.setLanguage(lang: "zh"), now: now))
        XCTAssertEqual(later, [.language(lang: .zh, clientSpeechRequired: false)])
    }

    // ── 进会话：transcript、diff、等批准 ──────────────────────

    func testOpeningTheWaitingSessionReplaysTranscriptDiffAndRequest() throws {
        var backend = make()
        _ = backend.handle(hello(), now: now)
        let effects = backend.handle(open("demo-web"), now: now)
        let bound = try XCTUnwrap(sessionEvents(effects).first)
        XCTAssertEqual(bound.0.id, "demo-web")
        XCTAssertTrue(bound.1)
        XCTAssertEqual(backend.boundID, "demo-web")

        let events = transcript(effects)
        XCTAssertEqual(events.map(\.seq), Array(1...events.count), "seq 从 1 连着数")
        XCTAssertTrue(events.allSatisfy { $0.sessionID == "demo-web" })
        // 用 App 的渲染器过一遍：得有用户那一句、agent 的话、一条能点开全屏的文件改动。
        let renderer = TerminalRenderer()
        let lines = events.compactMap(renderer.line(for:))
        XCTAssertEqual(lines.first?.style, .userInstruction)
        XCTAssertTrue(lines.contains { $0.style == .assistantText })
        let diff = try XCTUnwrap(lines.compactMap(\.diff).first)
        XCTAssertEqual(diff.diffID, DemoBackend.diffID)
        XCTAssertTrue(diff.hasFull)
        XCTAssertEqual(diff.name, "login.spec.ts")
        XCTAssertFalse(diff.preview.isEmpty)
        XCTAssertEqual(diff.preview.filter { $0.kind == .added }.count, diff.added)
        XCTAssertEqual(diff.preview.filter { $0.kind == .removed }.count, diff.removed)

        let request = try XCTUnwrap(requests(effects).first)
        XCTAssertEqual(request.sessionID, "demo-web")
        XCTAssertEqual(request.tool, "Bash")
        XCTAssertFalse(request.isChoice)
        XCTAssertTrue(request.prompt.contains("git push origin fix/login-flaky"))
        XCTAssertEqual(request.input["command"]?.stringValue, "git push origin fix/login-flaky")
    }

    func testReopenWithAfterSeqOnlySendsTheRest() {
        var backend = make()
        let all = transcript(backend.handle(open("demo-web"), now: now)).count
        let rest = transcript(backend.handle(open("demo-web", afterSeq: all - 2), now: now))
        XCTAssertEqual(rest.map(\.seq), [all - 1, all])
        XCTAssertTrue(transcript(backend.handle(open("demo-web", afterSeq: all), now: now)).isEmpty)
    }

    func testUnknownSessionIsAnErrorNotACrash() {
        var backend = make()
        let out = frames(backend.handle(open("nope"), now: now))
        guard case .error? = out.first else { return XCTFail("该回一条 error") }
        XCTAssertNil(backend.boundID)
    }

    func testDiffFetchReturnsFullRows() throws {
        var backend = make()
        let out = frames(backend.handle(.diffFetch(diffID: DemoBackend.diffID, sessionID: "demo-web"), now: now))
        guard case .diff(let id, .loaded(let detail))? = out.first else { return XCTFail("该是取到了的 diff") }
        XCTAssertEqual(id, DemoBackend.diffID)
        XCTAssertEqual(detail.name, "login.spec.ts")
        XCTAssertEqual(detail.rows.filter { $0.kind == .added }.count, detail.added)
        XCTAssertEqual(detail.rows.filter { $0.kind == .removed }.count, detail.removed)
        XCTAssertTrue(detail.rows.contains { $0.kind == .hunk })
        XCTAssertTrue(detail.rows.contains { $0.kind == .context })

        let api = frames(backend.handle(.diffFetch(diffID: DemoBackend.apiDiffID, sessionID: nil), now: now))
        guard case .diff(_, .loaded(let created))? = api.first else { return XCTFail("第二份 diff 也取得到") }
        XCTAssertEqual(created.change, "created")
        XCTAssertEqual(created.rows.filter { $0.kind == .added }.count, created.added)

        let missing = frames(backend.handle(.diffFetch(diffID: "nope", sessionID: nil), now: now))
        guard case .diff("nope", .failed)? = missing.first else { return XCTFail("没有的 diff 回失败，不转圈") }
    }

    func testReportsSeenClearsTheUnreadDot() throws {
        var backend = make()
        _ = backend.handle(open("demo-api"), now: now)
        let out = sessionEvents(backend.handle(.reportsSeen(sessionID: "demo-api", uptoSeq: 8), now: now))
        XCTAssertEqual(out.first?.0.unreadReports, 0)
        XCTAssertEqual(out.first?.1, false)
        XCTAssertTrue(backend.handle(.reportsSeen(sessionID: "demo-api", uptoSeq: 8), now: now).isEmpty, "已经清了就不再发")
    }

    // ── 批准 / 拒绝 ─────────────────────────────────────

    func testApprovingPushesAfterAShortWait() throws {
        var backend = make()
        let request = try XCTUnwrap(requests(backend.handle(open("demo-web"), now: now)).first)
        let effects = backend.handle(.permission(requestID: request.requestID, decision: .allow), now: now)
        let decision = try XCTUnwrap(transcript(effects).first)
        XCTAssertEqual(decision.kind, "permission_decision")
        XCTAssertEqual(decision.payload["allow"], .bool(true))
        XCTAssertEqual(sessionEvents(effects).last?.0.status, "running")
        XCTAssertEqual(sessionEvents(effects).last?.0.pendingPermissions, 0)
        XCTAssertEqual(said(effects).count, 1, "批准了说一声")
        XCTAssertEqual(timers(effects)[.followUp(sessionID: "demo-web")], backend.timing.followUp)
        XCTAssertTrue(frames(effects).contains { if case .taskEvent = $0 { return true } else { return false } })
        XCTAssertFalse(frames(effects).contains { if case .reportTaken = $0 { return true } else { return false } },
                       "没有在响的铃，不收铃")

        let after = backend.fire(.followUp(sessionID: "demo-web"), now: now)
        let kinds = transcript(after).map(\.kind)
        XCTAssertEqual(kinds, ["tool_result", "assistant_text", "change_summary", "result"])
        XCTAssertEqual(sessionEvents(after).last?.0.status, "idle")
        XCTAssertNil(backend.session("demo-web")?.pending)
        // 同一条请求再按一次：没有东西可批了。
        XCTAssertTrue(backend.handle(.permission(requestID: request.requestID, decision: .allow), now: now).isEmpty)
    }

    func testDenyingEndsTheTaskWithoutPushing() throws {
        var backend = make()
        let request = try XCTUnwrap(requests(backend.handle(open("demo-web"), now: now)).first)
        let effects = backend.handle(.permission(requestID: request.requestID, decision: .deny), now: now)
        XCTAssertEqual(transcript(effects).first?.payload["allow"], .bool(false))
        XCTAssertEqual(sessionEvents(effects).last?.0.status, "idle")
        XCTAssertNil(timers(effects)[.followUp(sessionID: "demo-web")])
        XCTAssertEqual(said(effects).count, 1)
        XCTAssertTrue(transcript(effects).contains { $0.kind == "result" })
    }

    func testAllowAlwaysCountsAsAllow() throws {
        var backend = make()
        let request = try XCTUnwrap(requests(backend.handle(open("demo-web"), now: now)).first)
        let effects = backend.handle(.permission(requestID: request.requestID, decision: .allowAlways), now: now)
        XCTAssertEqual(transcript(effects).first?.payload["allow"], .bool(true))
    }

    /// 屏幕上的「批准」按钮和电话拨号键的 1 是同一帧 `hotkey 1`。
    func testKeypadOneApprovesAndTwoDenies() {
        var backend = make()
        _ = backend.handle(open("demo-web"), now: now)
        let approved = backend.handle(.hotkey(key: "1"), now: now)
        XCTAssertEqual(transcript(approved).first?.payload["allow"], .bool(true))

        var other = make()
        _ = other.handle(open("demo-web"), now: now)
        let denied = other.handle(.hotkey(key: "2"), now: now)
        XCTAssertEqual(transcript(denied).first?.payload["allow"], .bool(false))
    }

    func testKeypadOneWithNothingPendingSaysSo() {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        // 正绑着的会话没有请求时，批的是别的会话里挂着的那条。
        let first = backend.handle(.hotkey(key: "1"), now: now)
        XCTAssertNil(backend.session("demo-web")?.pending)
        XCTAssertTrue(transcript(first).isEmpty, "那个会话没绑着，不推 transcript")
        _ = finishSpeech(&backend, after: first)
        // 再按一次：没有可批的了，说一句。
        let effects = backend.handle(.hotkey(key: "1"), now: now)
        XCTAssertTrue(transcript(effects).isEmpty)
        XCTAssertTrue(timers(effects)[.followUp(sessionID: "demo-web")] == nil)
        XCTAssertEqual(said(effects).count, 1, "说一句「没有等你批准的事」")
    }

    func testStatusAndRepeatKeys() {
        var backend = make()
        _ = backend.handle(open("demo-web"), now: now)
        let status = backend.handle(.hotkey(key: "3"), now: now)
        let first = said(status)
        XCTAssertEqual(first.count, 1)
        XCTAssertTrue(first[0].text.contains("git push"), "等批准的会话，进度里说在等什么")
        _ = finishSpeech(&backend, after: status)
        let again = said(backend.handle(.hotkey(key: "0"), now: now))
        XCTAssertEqual(again.first?.text, first[0].text, "0 = 重听")
        XCTAssertNotEqual(again.first?.speechID, first[0].speechID)
    }

    // ── 派活 → 干活 → 回拨 ──────────────────────────────

    func testInstructionIsAcknowledgedThenWorksThenCallsBack() throws {
        var backend = make()
        _ = backend.handle(hello(asr: "client"), now: now)
        _ = backend.handle(open("demo-docs"), now: now)
        let before = backend.session("demo-docs")?.events.count ?? 0

        // 1. 说了一句：transcript 里多一行、会话在跑、agent 应一声、两个闹钟。
        let effects = backend.handle(utterance("  Add a dark mode toggle  "), now: now)
        let line = try XCTUnwrap(transcript(effects).first)
        XCTAssertEqual(line.kind, "user_instruction")
        XCTAssertEqual(line.text("text"), "Add a dark mode toggle")
        XCTAssertEqual(line.seq, before + 1)
        XCTAssertEqual(sessionEvents(effects).last?.0.status, "running")
        let ack = try XCTUnwrap(said(effects).first)
        XCTAssertTrue(ack.text.contains("call you back"))
        XCTAssertTrue(frames(effects).contains(.sayStart(text: ack.text)), "say_start 在 say 前面，文字一样")
        let scheduled = timers(effects)
        XCTAssertEqual(scheduled[.work(sessionID: "demo-docs", step: 0)], backend.timing.workStep)
        XCTAssertEqual(scheduled[.callback(sessionID: "demo-docs")], backend.timing.callback)
        XCTAssertEqual(scheduled[.sayTimeout(speechID: ack.speechID)], backend.timing.sayTimeout)

        // 2. 手机念完了：say_end。
        let ended = frames(finishSpeech(&backend, after: effects))
        XCTAssertEqual(ended, [.sayEnd])
        XCTAssertFalse(backend.isSpeaking)

        // 3. 干活的三步，一步排下一步。
        var workKinds: [String] = []
        for step in 0..<DemoBackend.workSteps {
            let out = backend.fire(.work(sessionID: "demo-docs", step: step), now: now)
            workKinds += transcript(out).map(\.kind)
            let next = timers(out)[.work(sessionID: "demo-docs", step: step + 1)]
            if step + 1 < DemoBackend.workSteps {
                XCTAssertEqual(next, backend.timing.workStep)
            } else {
                XCTAssertNil(next)
            }
        }
        XCTAssertEqual(workKinds, ["assistant_text", "tool_use", "tool_result", "assistant_text", "tool_use", "file_diff"])

        // 4. 回拨：等批准的请求 + `report`（App 那头响铃 / 来电）。
        let callback = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        let request = try XCTUnwrap(requests(callback).first)
        XCTAssertEqual(request.sessionID, "demo-docs")
        let report = try XCTUnwrap(reports(callback).first)
        XCTAssertEqual(report.sessionID, "demo-docs")
        XCTAssertEqual(report.taskID, request.taskID)
        XCTAssertTrue(report.needsDecision, "要批准的汇报：正看着这个会话也照样响铃（`ReadReceipts.shouldSkipRing`）")
        XCTAssertNil(report.ringID, "不是推送那条路")
        XCTAssertTrue(report.text.contains("Press 1"))
        XCTAssertEqual(sessionEvents(callback).last?.0.status, "waiting")
        XCTAssertEqual(backend.ringing[report.taskID], "demo-docs")
        XCTAssertTrue(said(callback).isEmpty, "没接之前不念")

        // 5. 接听：绑到那个会话，把汇报念出来。
        let accepted = backend.handle(.reportAccept(taskID: report.taskID), now: now)
        XCTAssertEqual(sessionEvents(accepted).first?.0.id, "demo-docs")
        XCTAssertEqual(sessionEvents(accepted).first?.1, true)
        let spoken = try XCTUnwrap(said(accepted).first)
        XCTAssertEqual(spoken.text, report.text)
        XCTAssertEqual(spoken.kind, "report")
        XCTAssertTrue(backend.ringing.isEmpty)
        XCTAssertEqual(frames(finishSpeech(&backend, after: accepted)), [.sayEnd], "念完 say_end：App 据此收线 / 转持续通话")

        // 6. 电话里按 1。
        let approved = backend.handle(.hotkey(key: "1"), now: now)
        XCTAssertEqual(transcript(approved).first?.payload["allow"], .bool(true))
        XCTAssertFalse(frames(approved).contains { if case .reportTaken = $0 { return true } else { return false } },
                       "已经接了的电话不收铃（收铃会把这通电话挂掉）")
    }

    func testAcceptFromAnotherPageRebindsAndReplaysTheTranscript() throws {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        _ = backend.handle(utterance("go"), now: now)
        _ = backend.handle(.sessionClose, now: now)
        XCTAssertNil(backend.boundID)
        let callback = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        XCTAssertTrue(transcript(callback).isEmpty, "没绑着会话，不推 transcript")
        XCTAssertTrue(requests(callback).isEmpty)
        let report = try XCTUnwrap(reports(callback).first)

        let accepted = backend.handle(.reportAccept(taskID: report.taskID), now: now)
        XCTAssertEqual(backend.boundID, "demo-docs")
        let events = transcript(accepted)
        XCTAssertEqual(events.map(\.seq), Array(1...events.count), "从头补齐")
        XCTAssertEqual(requests(accepted).count, 1)
    }

    func testDecliningLeavesTheRequestPending() throws {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        _ = backend.handle(utterance("go"), now: now)
        let report = try XCTUnwrap(reports(backend.fire(.callback(sessionID: "demo-docs"), now: now)).first)
        XCTAssertTrue(backend.handle(.reportDecline(taskID: report.taskID), now: now).isEmpty)
        XCTAssertTrue(backend.ringing.isEmpty)
        XCTAssertNotNil(backend.session("demo-docs")?.pending, "稍后：请求还挂着，回 App 里再批")
    }

    func testDecidingInAppWhileRingingStopsTheRing() throws {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        _ = backend.handle(utterance("go"), now: now)
        let callback = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        let report = try XCTUnwrap(reports(callback).first)
        let request = try XCTUnwrap(requests(callback).first)
        let out = frames(backend.handle(.permission(requestID: request.requestID, decision: .allow), now: now))
        XCTAssertTrue(out.contains(.reportTaken(taskID: report.taskID, reason: "decided")))
    }

    func testNewInstructionCancelsTheOldRunAndDeniesAPendingRequest() throws {
        var backend = make()
        _ = backend.handle(open("demo-web"), now: now)
        let effects = backend.handle(utterance("do something else"), now: now)
        let kinds = transcript(effects).map(\.kind)
        XCTAssertEqual(kinds, ["permission_decision", "user_instruction"])
        XCTAssertEqual(transcript(effects).first?.payload["allow"], .bool(false))
        XCTAssertTrue(effects.contains(.cancel(.callback(sessionID: "demo-web"))))
        XCTAssertNil(backend.session("demo-web")?.pending)
        XCTAssertEqual(backend.session("demo-web")?.status, "running")
    }

    func testTalkInterruptStopsARunningTask() {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        _ = backend.handle(utterance("go"), now: now)
        let out = backend.handle(.talkInterrupt, now: now)
        XCTAssertTrue(out.contains(.cancel(.work(sessionID: "demo-docs", step: 0))))
        XCTAssertTrue(out.contains(.cancel(.callback(sessionID: "demo-docs"))))
        XCTAssertEqual(backend.session("demo-docs")?.status, "idle")
        XCTAssertTrue(backend.fire(.work(sessionID: "demo-docs", step: 0), now: now).isEmpty, "晚到的闹钟不再干活")
    }

    func testEmptyOrPartialTranscriptsAreNotInstructions() {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        XCTAssertTrue(backend.handle(.transcript(id: "u", text: "fix", final: false), now: now).isEmpty)
        XCTAssertTrue(backend.handle(.transcript(id: "u", text: "   ", final: true), now: now).isEmpty)
        XCTAssertTrue(backend.handle(.utteranceStart(id: "u", ptt: true), now: now).isEmpty)
    }

    /// 手机用不了本机识别：松手那一下按一句示例指令算（音频本该送去 Mac 识别，演示里没有 Mac）。
    func testWithoutClientASRTalkEndUsesTheSampleInstruction() {
        var backend = make()
        _ = backend.handle(hello(), now: now)
        _ = backend.handle(open("demo-docs"), now: now)
        XCTAssertTrue(backend.handle(.talkStart, now: now).isEmpty)
        let out = backend.handle(.talkEnd, now: now)
        guard case .asrFinal(let text)? = frames(out).first else { return XCTFail("先回识别结果") }
        XCTAssertFalse(text.isEmpty)
        XCTAssertEqual(transcript(out).first?.text("text"), text)
        XCTAssertTrue(backend.handle(.talkEndForced, now: now).isEmpty, "强制松开的那句不派")

        var withASR = make()
        _ = withASR.handle(hello(asr: "client"), now: now)
        _ = withASR.handle(open("demo-docs"), now: now)
        XCTAssertTrue(withASR.handle(.talkEnd, now: now).isEmpty, "本机识别时等手机送字")
    }

    func testAsrAndTtsModeRequestsAreAnswered() {
        var backend = make()
        XCTAssertEqual(frames(backend.handle(.asrMode(client: true), now: now)), [.asrMode(client: true)])
        XCTAssertEqual(frames(backend.handle(.asrMode(client: false), now: now)), [.asrMode(client: false)])
        XCTAssertEqual(frames(backend.handle(.ttsMode(client: false), now: now)), [.ttsMode(client: true)],
                       "演示里没有 Mac 替它合成，一律手机自己念")
    }

    // ── 「让 agent 现在回拨」 ─────────────────────────────

    func testCallNowOnAWaitingSessionJustRings() throws {
        var backend = make()
        _ = backend.handle(open("demo-web"), now: now)
        let effects = backend.callNow(sessionID: "demo-web", now: now)
        XCTAssertTrue(transcript(effects).isEmpty)
        XCTAssertEqual(timers(effects)[.callback(sessionID: "demo-web")], backend.timing.callNow)
        let fired = backend.fire(.callback(sessionID: "demo-web"), now: now)
        let report = try XCTUnwrap(reports(fired).first)
        XCTAssertEqual(report.sessionID, "demo-web")
        XCTAssertTrue(report.needsDecision)
        XCTAssertEqual(backend.session("demo-web")?.pending?.requestID, "demo-req-web", "还是原来那条请求")
    }

    func testCallNowOnAnIdleSessionCreatesSomethingToApprove() throws {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        let effects = backend.callNow(sessionID: nil, now: now)   // nil = 正绑着的那个
        XCTAssertEqual(transcript(effects).map(\.kind), ["assistant_text"])
        XCTAssertEqual(timers(effects)[.callback(sessionID: "demo-docs")], backend.timing.callNow)
        let fired = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        XCTAssertEqual(requests(fired).count, 1)
        XCTAssertEqual(reports(fired).count, 1)
        XCTAssertNotNil(backend.session("demo-docs")?.pending)
    }

    // ── 持续通话 ───────────────────────────────────────

    func testInCallTheAgentSpeaksInsteadOfRinging() throws {
        var backend = make()
        _ = backend.handle(hello(asr: "client"), now: now)
        _ = backend.handle(open("demo-docs"), now: now)
        let started = backend.handle(.callStart(greet: true), now: now)
        XCTAssertTrue(backend.inCall)
        guard case .callState(true, .listening, let auto, let caps)? = frames(started).first else {
            return XCTFail("先回 call_state")
        }
        XCTAssertEqual(auto, false)
        XCTAssertEqual(caps, ["mute"])
        XCTAssertEqual(said(started).count, 1, "外呼先应一声")
        XCTAssertTrue(frames(started).contains(.callState(active: true, phase: .speaking, autoApprove: false, capabilities: ["mute"])))
        let greeted = frames(finishSpeech(&backend, after: started))
        XCTAssertEqual(greeted, [.sayEnd, .callState(active: true, phase: .listening, autoApprove: false, capabilities: ["mute"])])

        let told = backend.handle(utterance("go"), now: now)
        XCTAssertFalse(try XCTUnwrap(said(told).first).text.contains("call you back"), "通话里不说「给你回电话」")
        _ = finishSpeech(&backend, after: told)
        let callback = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        XCTAssertTrue(reports(callback).isEmpty, "已经在通话里：不再来一通电话")
        XCTAssertEqual(said(callback).count, 1, "直接说")
        XCTAssertEqual(requests(callback).count, 1)

        let ended = frames(backend.handle(.callEnd, now: now))
        XCTAssertFalse(backend.inCall)
        XCTAssertEqual(ended.last, .callState(active: false, phase: .listening, autoApprove: false, capabilities: ["mute"]))
        XCTAssertTrue(ended.contains(.sayEnd), "挂断时正在念的那句收尾")
        XCTAssertFalse(backend.isSpeaking)
    }

    func testCallGreetingIsHonestWhenThePhoneCannotRecognizeSpeech() {
        var withASR = make()
        _ = withASR.handle(hello(asr: "client"), now: now)
        var without = make()
        _ = without.handle(hello(), now: now)
        let a = said(withASR.handle(.callStart(greet: true), now: now)).first?.text ?? ""
        let b = said(without.handle(.callStart(greet: true), now: now)).first?.text ?? ""
        XCTAssertNotEqual(a, b)
        XCTAssertTrue(b.contains("can't hear you"))
        var quiet = make()
        XCTAssertTrue(said(quiet.handle(.callStart(greet: false), now: now)).isEmpty, "接听回拨转过来的不再应一声")
    }

    // ── 说话的排队和超时 ─────────────────────────────────

    func testSecondSentenceWaitsForTheFirst() {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        let first = backend.handle(.hotkey(key: "3"), now: now)
        let second = backend.handle(.hotkey(key: "5"), now: now)
        XCTAssertEqual(said(first).count, 1)
        XCTAssertTrue(said(second).isEmpty, "上一句没念完，先排着")
        XCTAssertTrue(frames(second).contains(.autoState(enabled: true)), "开关的回执不排队")
        let next = finishSpeech(&backend, after: first)
        XCTAssertEqual(frames(next).first, .sayEnd)
        XCTAssertEqual(said(next).count, 1, "第一句念完接着念第二句")
    }

    func testStartedAckDoesNotEndTheSentenceAndStaleAcksAreIgnored() {
        var backend = make()
        let effects = backend.handle(.hotkey(key: "3"), now: now)
        let id = said(effects)[0].speechID
        XCTAssertTrue(backend.handle(.sayAck(SayAckFrame(speechID: id, event: .started)), now: now).isEmpty)
        XCTAssertTrue(backend.handle(.sayAck(SayAckFrame(speechID: "other", event: .done)), now: now).isEmpty)
        XCTAssertTrue(backend.isSpeaking)
        XCTAssertEqual(frames(backend.handle(.sayAck(SayAckFrame(speechID: id, event: .aborted)), now: now)), [.sayEnd])
    }

    /// 手机一直没回执（合成器出了岔子）：到点自己收尾，不让 App 卡在「agent 在说」。
    func testSayTimeoutEndsTheSentence() {
        var backend = make()
        let effects = backend.handle(.hotkey(key: "3"), now: now)
        let id = said(effects)[0].speechID
        XCTAssertEqual(frames(backend.fire(.sayTimeout(speechID: id), now: now)), [.sayEnd])
        XCTAssertTrue(backend.fire(.sayTimeout(speechID: id), now: now).isEmpty)
    }

    func testTalkStartDropsQueuedSentences() {
        var backend = make()
        let first = backend.handle(.hotkey(key: "3"), now: now)
        _ = backend.handle(.hotkey(key: "5"), now: now)
        _ = backend.handle(.talkStart, now: now)
        let next = finishSpeech(&backend, after: first)
        XCTAssertEqual(frames(next), [.sayEnd], "排着的那句不念了")
    }

    // ── 自动批准 ───────────────────────────────────────

    func testAutoApproveSkipsTheQuestionAndReportsDone() throws {
        var backend = make()
        _ = backend.handle(open("demo-docs"), now: now)
        let toggled = backend.handle(.hotkey(key: "5"), now: now)
        XCTAssertTrue(frames(toggled).contains(.autoState(enabled: true)))
        _ = finishSpeech(&backend, after: toggled)
        let told = backend.handle(utterance("go"), now: now)
        _ = finishSpeech(&backend, after: told)
        let callback = backend.fire(.callback(sessionID: "demo-docs"), now: now)
        XCTAssertTrue(requests(callback).isEmpty)
        let report = try XCTUnwrap(reports(callback).first)
        XCTAssertEqual(report.kind, "done")
        XCTAssertEqual(backend.session("demo-docs")?.status, "idle")
        XCTAssertTrue(transcript(callback).contains { $0.kind == "permission_decision" })
        let off = backend.handle(.hotkey(key: "5"), now: now)
        XCTAssertTrue(frames(off).contains(.autoState(enabled: false)))
    }

    // ── 新会话页 ───────────────────────────────────────

    func testProjectPickerListsOnlyFictionalAllowedProjects() throws {
        var backend = make()
        guard case .projects(let list)? = frames(backend.handle(.projectsFetch(), now: now)).first else {
            return XCTFail("该回 projects")
        }
        XCTAssertEqual(list.items.map(\.name), ["acme-web", "acme-api", "acme-docs"])
        XCTAssertEqual(list.items.map(\.path), ["~/Projects/acme-web", "~/Projects/acme-api", "~/Projects/acme-docs"])
        XCTAssertTrue(list.items.allSatisfy(\.allowed))
        XCTAssertEqual(list.initialSelection, list.items[0].id)
        XCTAssertEqual(list.sections().map(\.kind), [.recent, .onMac])

        guard case .projects(let starred)? = frames(backend.handle(.projectFavorite(id: list.items[2].id, on: true), now: now)).first else {
            return XCTFail("收藏之后重发列表")
        }
        XCTAssertTrue(try XCTUnwrap(starred.item(list.items[2].id)).favorite)
    }

    /// 演示里的项目列表是假的：申请访问一律回「用不到」，不产生任何「已批准」。
    func testAccessRequestsAreRefusedNotGranted() {
        var backend = make()
        let out = frames(backend.handle(.projectAccessRequest(id: "demo-proj-web", path: nil), now: now))
        XCTAssertEqual(out.count, 1)
        guard case .error(_, let code?)? = out.first else { return XCTFail("该回 error") }
        XCTAssertTrue(code.hasPrefix("access_"), "App 把它写在申请那一行，不挂红横幅")
        XCTAssertFalse(out.contains { if case .projectAccess = $0 { return true } else { return false } })
    }

    func testProviderAndModelMenus() throws {
        var backend = make()
        guard case .providers(let menu)? = frames(backend.handle(.providersFetch, now: now)).first else {
            return XCTFail("该回 providers")
        }
        XCTAssertTrue(menu.showsPicker)
        XCTAssertEqual(menu.choices.map(\.id), ["claude", "codex"])
        XCTAssertEqual(menu.initialSelection, "claude")
        for choice in menu.choices {
            guard case .models(let models)? = frames(backend.handle(.modelsFetch(provider: choice.id), now: now)).first else {
                return XCTFail("该回 models")
            }
            XCTAssertEqual(models.provider, choice.id)
            XCTAssertGreaterThanOrEqual(models.models.count, 2)
            XCTAssertNotNil(models.model(models.defaultModel))
            XCTAssertEqual(models.efforts(for: models.defaultModel).map(\.id), ["low", "medium", "high"])
        }
    }

    func testStartingANewSessionBindsIt() throws {
        var backend = make()
        let effects = backend.handle(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil, provider: "codex",
                                                  model: "gpt-5-mini", effort: "high", projectID: "demo-proj-api"), now: now)
        let (session, bound) = try XCTUnwrap(sessionEvents(effects).first)
        XCTAssertTrue(bound)
        XCTAssertEqual(session.workdir, "~/Projects/acme-api")
        XCTAssertEqual(session.provider, "codex")
        XCTAssertEqual(session.model, "gpt-5-mini")
        XCTAssertEqual(session.effort, "high")
        XCTAssertEqual(session.status, "idle")
        XCTAssertEqual(backend.boundID, session.id)
        XCTAssertEqual(backend.sessions.count, 4)
        XCTAssertTrue(transcript(effects).isEmpty)

        // 第一句话成了标题，然后照常干活。
        let told = backend.handle(utterance("Add a health check endpoint"), now: now)
        XCTAssertEqual(sessionEvents(told).last?.0.title, "Add a health check endpoint")
        XCTAssertNotNil(timers(told)[.callback(sessionID: session.id)])

        // 不指定项目：默认那个。
        let plain = backend.handle(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil), now: now)
        XCTAssertEqual(sessionEvents(plain).first?.0.workdir, "~/Projects/acme-web")
        XCTAssertNotEqual(sessionEvents(plain).first?.0.id, session.id)
    }

    func testTypedPathOutsideTheSampleProjectsIsRefused() {
        var backend = make()
        let out = frames(backend.handle(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: "~/code/foo"), now: now))
        guard case .projectError(let error)? = out.first else { return XCTFail("该回目录没过的 error") }
        XCTAssertEqual(error.code, ProjectError.notAllowed)
        XCTAssertFalse(error.offersRequest, "不给「申请在 Mac 上允许」")
        XCTAssertEqual(backend.sessions.count, 3)
        XCTAssertNil(backend.boundID)
        // 手输的正好是示例项目的路径：可以。
        let ok = backend.handle(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: "~/Projects/acme-docs"), now: now)
        XCTAssertEqual(sessionEvents(ok).first?.0.workdir, "~/Projects/acme-docs")
    }

    // ── 置顶 / 归档 / 换模型 ─────────────────────────────

    func testPinArchiveAndModelChangesAreConfirmed() throws {
        var backend = make()
        for (op, check) in [
            (SessionOp.pin, { (s: AgentSessionInfo) in s.pinned }),
            (SessionOp.unpin, { (s: AgentSessionInfo) in !s.pinned }),
            (SessionOp.archive(stop: false), { (s: AgentSessionInfo) in s.archived }),
            (SessionOp.unarchive, { (s: AgentSessionInfo) in !s.archived }),
        ] {
            let out = frames(backend.handle(.sessionOp(op, sessionID: "demo-docs"), now: now))
            guard case .sessionOp(let name, "demo-docs", true, let session?, _)? = out.first else {
                return XCTFail("\(op.wire) 该回 ok")
            }
            XCTAssertEqual(name, op.wire)
            XCTAssertTrue(check(session), op.wire)
        }
        let out = frames(backend.handle(.sessionModel(sessionID: "demo-web", model: "opus", effort: "high"), now: now))
        guard case .sessionOp("model", "demo-web", true, let session?, _)? = out.first else { return XCTFail("换模型该回 ok") }
        XCTAssertEqual(session.modelChipText, "Opus · \(EffortNames.label("high"))")
        XCTAssertTrue(backend.handle(.sessionOp(.pin, sessionID: "nope"), now: now).isEmpty)
    }

    // ── 不该有反应的帧 ───────────────────────────────────

    func testFramesTheDemoIgnores() {
        var backend = make()
        let ignored: [ClientFrame] = [
            .bye, .status, .mute(muted: true), .viewing(sessionID: "demo-web"), .pushUnregister,
            .ringing(taskID: "t", ringID: "r"), .pushTest(what: .notice),
            .imageDiscard(sessionID: "demo-web", imageID: "i"),
            .answer(requestID: "demo-req-web", choice: .number(1)),
            .reportAccept(taskID: "no-such-task"), .reportDecline(taskID: "no-such-task"),
            .hotkey(key: "9"),
        ]
        for frame in ignored {
            XCTAssertTrue(backend.handle(frame, now: now).isEmpty, frame.kindForLog)
        }
        XCTAssertNotNil(backend.session("demo-web")?.pending, "岔路口的回答批不掉确认类的请求")
    }

    // ── 闹钟时长可以换 ───────────────────────────────────

    func testTimingsAreInjectable() {
        let timing = DemoTiming(workStep: 0.01, callback: 0.05, callNow: 0.02, followUp: 0.03, sayTimeout: 1)
        var backend = make(timing: timing)
        _ = backend.handle(open("demo-docs"), now: now)
        let told = timers(backend.handle(utterance("go"), now: now))
        XCTAssertEqual(told[.work(sessionID: "demo-docs", step: 0)], 0.01)
        XCTAssertEqual(told[.callback(sessionID: "demo-docs")], 0.05)
        XCTAssertTrue(told.values.contains(1), "say 的超时")
        XCTAssertEqual(timers(backend.callNow(sessionID: "demo-web", now: now))[.callback(sessionID: "demo-web")], 0.02)
        _ = backend.handle(open("demo-web"), now: now)
        XCTAssertEqual(timers(backend.handle(.hotkey(key: "1"), now: now))[.followUp(sessionID: "demo-web")], 0.03)
    }

    /// 默认的时长：说完到回拨 8–10 秒（够把手机锁上、也不让人等烦）。
    func testDefaultCallbackDelayIsAFewSeconds() {
        let timing = DemoTiming()
        XCTAssertTrue((8...10).contains(timing.callback))
        XCTAssertLessThan(timing.workStep * Double(DemoBackend.workSteps), timing.callback, "活干完了才回拨")
        XCTAssertTrue((2...6).contains(timing.callNow))
    }

    func testTimestampsUseLocalWallClock() {
        let utc = TimeZone(identifier: "UTC")!
        XCTAssertEqual(DemoBackend.iso(Date(timeIntervalSince1970: 0), timeZone: utc), "1970-01-01T00:00:00")
        XCTAssertEqual(DemoBackend.iso(Date(timeIntervalSince1970: 86_400 + 3_661), timeZone: utc), "1970-01-02T01:01:01")
    }
}
