// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
import XCTest

/// 协议编解码的测试。
///
/// 只测这一层，是因为它是「App 和服务端之间说好的话」——写错一个字段名，
/// 表现是按钮按了没反应、屏幕不更新，而没有任何报错。UI 和音频那两层
/// 在 CLI 上验不了（要鼠标、要麦克风），留给真机。
///
/// 每条断言的参照物是 `voice_gateway/src/voice_gateway/ws_server.py` 里
/// 服务端实际读的字段，不是文档表格。
final class ClientFrameTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let text = try frame.jsonString()
        let data = try XCTUnwrap(text.data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    func testHelloWithoutTokenOmitsField() throws {
        // 服务端是 `if expected_token and msg.get("token") != expected_token`：
        // 不校验时带不带都行，但**配了 token 的服务端**上带一个空串必然失败。
        let fields = try json(.hello(token: nil, deviceToken: nil))
        XCTAssertEqual(fields["type"] as? String, "hello")
        XCTAssertNil(fields["token"])
        XCTAssertNil(fields["device_token"])
    }

    func testHelloCarriesTokenAndDeviceToken() throws {
        let fields = try json(.hello(token: "s3cret", deviceToken: "apns-abc"))
        XCTAssertEqual(fields["token"] as? String, "s3cret")
        // 字段名是 device_token（代码），不是文档表格里的 device。
        XCTAssertEqual(fields["device_token"] as? String, "apns-abc")
    }

    func testTalkFrames() throws {
        XCTAssertEqual(try ClientFrame.talkStart.jsonString(), #"{"type":"talk_start"}"#)
        XCTAssertEqual(try ClientFrame.talkEnd.jsonString(), #"{"type":"talk_end"}"#)
        XCTAssertEqual(
            try ClientFrame.talkEndForced.jsonString(), #"{"reason":"forced","type":"talk_end"}"#
        )
        XCTAssertEqual(try ClientFrame.bye.jsonString(), #"{"type":"bye"}"#)
    }

    func testHotkeyFrame() throws {
        let fields = try json(.hotkey(key: "5"))
        XCTAssertEqual(fields["type"] as? String, "hotkey")
        // 服务端 `str(msg.get("key", "")).strip()`，空的会被丢掉并记警告。
        XCTAssertEqual(fields["key"] as? String, "5")
    }

    func testSessionOpenCarriesAfterSeqAsNumber() throws {
        let fields = try json(.sessionOpen(sessionID: "4c3b6d65cec8", afterSeq: 42, workdir: nil))
        XCTAssertEqual(fields["type"] as? String, "session_open")
        XCTAssertEqual(fields["session_id"] as? String, "4c3b6d65cec8")
        XCTAssertEqual(fields["after_seq"] as? Int, 42)
        XCTAssertNil(fields["workdir"])
    }

    func testSessionOpenNewWithWorkdir() throws {
        let fields = try json(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: "/tmp/demo"))
        XCTAssertEqual(fields["session_id"] as? String, "new")
        XCTAssertEqual(fields["workdir"] as? String, "/tmp/demo")
    }

    /// 权限按钮的三个决定。服务端白名单是
    /// `("allow", "deny", "allow_always")`，不在里面就回一帧 error。
    func testPermissionDecisionsMatchServerWhitelist() throws {
        XCTAssertEqual(
            PermissionDecision.allCases.map(\.rawValue),
            ["allow", "deny", "allow_always"]
        )
        for decision in PermissionDecision.allCases {
            let fields = try json(.permission(requestID: "abc123", decision: decision))
            XCTAssertEqual(fields["type"] as? String, "permission")
            XCTAssertEqual(fields["request_id"] as? String, "abc123")
            XCTAssertEqual(fields["decision"] as? String, decision.rawValue)
        }
    }

    func testPermissionFrameIsExactlyWhatServerReads() throws {
        // 逐字比一遍。字段名写错的话上面那些断言也会挂，但这条一眼看得出
        // 帧长什么样，出问题时不用回来读断言。
        XCTAssertEqual(
            try ClientFrame.permission(requestID: "9f2", decision: .allowAlways).jsonString(),
            #"{"decision":"allow_always","request_id":"9f2","type":"permission"}"#
        )
    }

    /// 岔路口的答复走 answer 而不是 permission，且 choice 要是整数
    /// —— 编成 1.0 的话服务端 `int(digit)` 那条路对不上。
    func testAnswerFrameKeepsIntegerChoice() throws {
        let text = try ClientFrame.answer(requestID: "9f2", choice: .number(2)).jsonString()
        XCTAssertEqual(text, #"{"choice":2,"request_id":"9f2","type":"answer"}"#)
    }

    func testAnswerFrameAllowsStringChoice() throws {
        let fields = try json(.answer(requestID: "9f2", choice: .string("再想想")))
        XCTAssertEqual(fields["choice"] as? String, "再想想")
    }

    func testReportAcceptAndDecline() throws {
        XCTAssertEqual(
            try ClientFrame.reportAccept(taskID: "t-7").jsonString(),
            #"{"task_id":"t-7","type":"report_accept"}"#
        )
        XCTAssertEqual(
            try ClientFrame.reportDecline(taskID: "t-7").jsonString(),
            #"{"task_id":"t-7","type":"report_decline"}"#
        )
        // 2026-12-29：只在要的时候才带，别的时候和以前一字不差（老网关）。
        XCTAssertEqual(
            try ClientFrame.reportAccept(taskID: "t-7", hold: true).jsonString(),
            #"{"hold":true,"task_id":"t-7","type":"report_accept"}"#
        )
        XCTAssertEqual(
            try ClientFrame.reportDecline(taskID: "t-7", ringing: true).jsonString(),
            #"{"ringing":true,"task_id":"t-7","type":"report_decline"}"#
        )
    }

    func testReportCallFrame() {
        guard case .reportCall("a", "b") = ServerFrame.decode(#"{"type":"report_call","task_id":"a","now":"b"}"#) else {
            return XCTFail("没解出 report_call")
        }
        guard case .reportCall("a", nil) = ServerFrame.decode(#"{"type":"report_call","task_id":"a"}"#) else {
            return XCTFail("不带 now = 念完了")
        }
    }

    /// 冷启动直达：Bark 通知点开 / URL scheme 唤起时 hello 要带上它，
    /// 服务端 `_open_report_task` 读的是 `open_report.task_id`。
    func testHelloCarriesOpenReport() throws {
        let fields = try json(.hello(token: nil, deviceToken: nil, openReport: "t-9"))
        let open = try XCTUnwrap(fields["open_report"] as? [String: Any])
        XCTAssertEqual(open["task_id"] as? String, "t-9")
        XCTAssertNil(open["hold"])
        let held = try json(.hello(token: nil, deviceToken: nil, openReport: "t-9", openReportHold: true))
        XCTAssertEqual((held["open_report"] as? [String: Any])?["hold"] as? Bool, true)

        // 平时不带这个字段：带一个空的会让服务端每次连上都去队列里空捞一次
        XCTAssertNil(try json(.hello(token: nil, deviceToken: nil))["open_report"])
    }

    func testSessionCloseFrame() throws {
        // 服务端 CONTROL_TYPES 里的字面量，拼错就是"退出会话页之后
        // transcript 还在推"，而屏幕上完全看不出来。
        XCTAssertEqual(try ClientFrame.sessionClose.jsonString(), #"{"type":"session_close"}"#)
    }

    func testHotkeyLabelsMatchPhoneMapping() {
        // dialog.hotkeys_for 的映射，语义一个不改。
        XCTAssertEqual(Hotkey.allCases.map(\.rawValue), ["1", "2", "3", "5", "0"])
    }
}

final class ServerFrameTests: XCTestCase {
    func testDecodeAsrAndSay() {
        XCTAssertEqual(ServerFrame.decode(#"{"type":"asr_partial","text":"读一下"}"#),
                       .asrPartial(text: "读一下"))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"asr_final","text":"读一下 README"}"#),
                       .asrFinal(text: "读一下 README"))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say_start","text":"好的"}"#),
                       .sayStart(text: "好的"))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say_end"}"#), .sayEnd)
    }

    func testDecodeSessionList() throws {
        let text = """
        {"type":"session_list","sessions":[
          {"id":"a1","title":"改 README","workdir":"/p/demo","status":"waiting",
           "last_active_at":"2026-09-07T11:02:03","archived":false}]}
        """
        guard case .sessionList(let sessions) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 session_list")
        }
        XCTAssertEqual(sessions.count, 1)
        XCTAssertEqual(sessions[0].id, "a1")
        XCTAssertEqual(sessions[0].workdir, "/p/demo")
        XCTAssertEqual(sessions[0].statusLabel, "等你批准")
        XCTAssertTrue(sessions[0].needsAttention)
    }

    /// 列表页红点的两个计数（M5）。缺字段要退化成 0，不能让整帧解不出来 ——
    /// 旧网关不带这两个字段，那时列表页该照常显示，只是不亮红点。
    func testSessionCountersAndTheirAbsence() throws {
        let withCounts = """
        {"type":"session_list","sessions":[
          {"id":"a1","status":"idle","pending_permissions":2,"unread_reports":1}]}
        """
        guard case .sessionList(let sessions) = try XCTUnwrap(ServerFrame.decode(withCounts)) else {
            return XCTFail("不是 session_list")
        }
        XCTAssertEqual(sessions[0].pendingPermissions, 2)
        XCTAssertEqual(sessions[0].unreadReports, 1)
        XCTAssertEqual(sessions[0].attentionCount, 3)
        // 状态是 idle，但有三件事等着 —— 红点照样得亮
        XCTAssertTrue(sessions[0].needsAttention)

        let old = #"{"type":"session_list","sessions":[{"id":"a2","status":"idle"}]}"#
        guard case .sessionList(let plain) = try XCTUnwrap(ServerFrame.decode(old)) else {
            return XCTFail("不是 session_list")
        }
        XCTAssertEqual(plain[0].attentionCount, 0)
        XCTAssertFalse(plain[0].needsAttention)
    }

    /// `bound: true` 是「你现在绑在这个会话上」，和「某个会话状态变了」
    /// 是两件事 —— 分不清就会绑错页面。
    func testDecodeSessionEventBoundFlag() throws {
        let bound = try XCTUnwrap(ServerFrame.decode(
            #"{"type":"session_event","bound":true,"session":{"id":"a1","status":"idle"}}"#))
        guard case .sessionEvent(let session, let isBound) = bound else {
            return XCTFail("不是 session_event")
        }
        XCTAssertEqual(session.id, "a1")
        XCTAssertTrue(isBound)

        let plain = try XCTUnwrap(ServerFrame.decode(
            #"{"type":"session_event","session":{"id":"a2","status":"running"}}"#))
        guard case .sessionEvent(_, let notBound) = plain else { return XCTFail("不是 session_event") }
        XCTAssertFalse(notBound)
    }

    func testDecodeTranscript() throws {
        let text = """
        {"type":"transcript","session_id":"a1","seq":7,
         "event":{"kind":"tool_use","ts":"2026-09-07T11:02:03","task_id":"t1",
                  "payload":{"tool_use_id":"tu1","name":"Bash","input":{"command":"pytest -q"}}}}
        """
        guard case .transcript(let event) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 transcript")
        }
        XCTAssertEqual(event.seq, 7)
        XCTAssertEqual(event.kind, "tool_use")
        XCTAssertEqual(event.taskID, "t1")
        XCTAssertEqual(event.payload["name"]?.stringValue, "Bash")
    }

    /// permission_request 是平铺的（`send_text("permission_request", **request)`），
    /// 没有嵌一层 payload。
    func testDecodePermissionRequestIsFlat() throws {
        let text = """
        {"type":"permission_request","request_id":"9f2","task_id":"t1","session_id":"a1",
         "kind":"confirm","tool":"Bash","tool_use_id":"tu1","description":"curl 一个接口",
         "input":{"command":"curl https://example.com"},"options":[],"dropped":false}
        """
        guard case .permissionRequest(let request) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 permission_request")
        }
        XCTAssertEqual(request.requestID, "9f2")
        XCTAssertEqual(request.sessionID, "a1")
        XCTAssertEqual(request.tool, "Bash")
        XCTAssertFalse(request.isChoice)
        XCTAssertEqual(request.prompt, "curl 一个接口")
    }

    func testDecodeChoiceRequest() throws {
        let text = """
        {"type":"permission_request","request_id":"9f3","session_id":"a1","kind":"choice",
         "question":"用哪个方案？","options":["改配置","改代码"]}
        """
        guard case .permissionRequest(let request) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 permission_request")
        }
        XCTAssertTrue(request.isChoice)
        XCTAssertEqual(request.options, ["改配置", "改代码"])
        XCTAssertEqual(request.prompt, "用哪个方案？")
    }

    func testDecodeReportIsFlatLikePermissionRequest() throws {
        let text = """
        {"type":"report","session_id":"a1","task_id":"t-3",
         "text":"改完了三个文件，都过了测试。","kind":"done"}
        """
        guard case .report(let report) = try XCTUnwrap(ServerFrame.decode(text)) else {
            return XCTFail("不是 report")
        }
        XCTAssertEqual(report.taskID, "t-3")
        XCTAssertEqual(report.sessionID, "a1")
        XCTAssertEqual(report.title, "任务完成")
        XCTAssertFalse(report.needsDecision)
    }

    /// 权限请求和回合结束走同一套通知，只是标题换个说法。
    func testWaitingReportsAskForApproval() throws {
        for kind in ["needs_confirm", "needs_plan", "needs_choice"] {
            let text = #"{"type":"report","task_id":"t","kind":"\#(kind)","text":"要我继续吗"}"#
            guard case .report(let report) = try XCTUnwrap(ServerFrame.decode(text)) else {
                return XCTFail("不是 report")
            }
            XCTAssertTrue(report.needsDecision, kind)
            XCTAssertEqual(report.title, "需要你批准")
        }
    }

    func testReportPreviewIsTrimmedTo60() throws {
        let long = String(repeating: "改", count: 200)
        let report = IncomingReport(sessionID: "a", taskID: "t", text: long, kind: "done")
        XCTAssertEqual(report.preview.count, 61)  // 60 字 + 省略号
        XCTAssertTrue(report.preview.hasSuffix("…"))
    }

    func testDecodeReportTaken() throws {
        let frame = try XCTUnwrap(ServerFrame.decode(
            #"{"type":"report_taken","task_id":"t-3","reason":"taken"}"#))
        guard case .reportTaken(let taskID, let reason, _) = frame else {
            return XCTFail("不是 report_taken")
        }
        XCTAssertEqual(taskID, "t-3")
        XCTAssertEqual(reason, "taken")
    }

    func testDecodeError() {
        XCTAssertEqual(ServerFrame.decode(#"{"type":"error","message":"token 不匹配"}"#),
                       .error(message: "token 不匹配"))
    }

    /// 认不出的帧不该让解码整个失败：服务端随时可能加新帧（M6 的 report
    /// 就是这么加进来的，这条断言原本用的就是它），旧版 App 该忽略它、
    /// 别断线。
    func testUnknownFrameDegradesGracefully() {
        XCTAssertEqual(ServerFrame.decode(#"{"type":"某种新帧","text":"跑完了"}"#),
                       .unknown(type: "某种新帧"))
        XCTAssertNil(ServerFrame.decode("不是 JSON"))
        XCTAssertNil(ServerFrame.decode(#"{"没有":"type"}"#))
    }

    /// 服务端将来给某帧加字段，不该把这帧整条丢掉。
    func testExtraFieldsAreTolerated() throws {
        let text = #"{"type":"asr_final","text":"好","confidence":0.98,"新字段":{"a":1}}"#
        XCTAssertEqual(ServerFrame.decode(text), .asrFinal(text: "好"))
    }
}

final class TerminalRendererTests: XCTestCase {
    private func event(_ seq: Int, _ kind: String, _ payload: [String: JSONValue]) -> TranscriptEvent {
        TranscriptEvent(sessionID: "a1", seq: seq, event: [
            "kind": .string(kind),
            "ts": .string("2026-09-07T11:02:03"),
            "payload": .object(payload),
        ])
    }

    func testToolResultClaimsToolNameFromEarlierUse() throws {
        let renderer = TerminalRenderer()
        let use = try XCTUnwrap(renderer.line(for: event(1, "tool_use", [
            "tool_use_id": .string("tu1"), "name": .string("Read"),
            "input": .object(["file_path": .string("/p/README.md")]),
        ])))
        XCTAssertEqual(use.toolName, "Read")
        XCTAssertEqual(use.text, "/p/README.md")

        let result = try XCTUnwrap(renderer.line(for: event(2, "tool_result", [
            "tool_use_id": .string("tu1"), "is_error": .bool(false),
            "content": .string("# speech2agent\n\n语音派活"),
        ])))
        // 结果那行要认领得出自己是谁的结果，否则屏上只有一堆无名的 →
        XCTAssertEqual(result.toolName, "Read")
        XCTAssertEqual(result.text, "# speech2agent 语音派活")
        XCTAssertEqual(result.detail, "# speech2agent\n\n语音派活")
    }

    func testLongToolResultIsFoldedButKeepsFullText() throws {
        let renderer = TerminalRenderer()
        let long = String(repeating: "x", count: 500)
        let line = try XCTUnwrap(renderer.line(for: event(1, "tool_result", [
            "content": .string(long),
        ])))
        XCTAssertEqual(line.text.count, TerminalRenderer.summaryLimit)
        XCTAssertTrue(line.text.hasSuffix("…"))
        XCTAssertEqual(line.detail, long)  // 折叠的是显示，全文一直在
        XCTAssertTrue(line.isExpandable)
    }

    func testToolSummaryPicksMostInformativeArgument() {
        // 整个 input 打出来的话，一次 Edit 就能刷满半屏。
        XCTAssertEqual(
            TerminalRenderer.toolSummary([
                "command": .string("pytest -q"), "description": .string("跑测试"),
            ]),
            "pytest -q"
        )
        XCTAssertEqual(
            TerminalRenderer.toolSummary([
                "file_path": .string("/p/a.py"), "old_string": .string("很长很长"),
            ]),
            "/p/a.py"
        )
        XCTAssertEqual(TerminalRenderer.toolSummary([:]), "")
    }

    func testResultLineCarriesDurationAndCost() throws {
        let renderer = TerminalRenderer()
        let line = try XCTUnwrap(renderer.line(for: event(9, "result", [
            "duration_ms": .number(47_000), "cost_usd": .number(0.31),
        ])))
        XCTAssertEqual(line.style, .turnResult)
        XCTAssertEqual(line.text, "回合结束  47s · $0.31")
    }

    func testResultWithoutCostOmitsMoney() throws {
        let renderer = TerminalRenderer()
        let line = try XCTUnwrap(renderer.line(for: event(9, "result", [
            "duration_ms": .number(3_200),
        ])))
        XCTAssertEqual(line.text, "回合结束  3s")
    }

    func testPermissionRequestKindIsNotRenderedAsALine() {
        // 带 request_id、按钮打得回去的那条是单独的 permission_request 帧；
        // transcript 里这条只是存根。两边都画就会出现两行一样的、只有一行能按。
        let renderer = TerminalRenderer()
        XCTAssertNil(renderer.line(for: event(4, "permission_request", [:])))
    }

    func testEmptyAssistantTextIsSkipped() {
        let renderer = TerminalRenderer()
        XCTAssertNil(renderer.line(for: event(3, "assistant_text", ["text": .string("  \n ")])))
    }

    func testDecisionAndErrorLines() throws {
        let renderer = TerminalRenderer()
        let allow = try XCTUnwrap(renderer.line(for: event(5, "permission_decision", [
            "allow": .bool(true),
        ])))
        XCTAssertEqual(allow.style, .decision(allow: true))
        let error = try XCTUnwrap(renderer.line(for: event(6, "error", [
            "message": .string("凭据不对"),
        ])))
        XCTAssertEqual(error.style, .error)
        XCTAssertEqual(error.text, "凭据不对")
    }
}

// ── 音频层的三条判断（M7）──────────────────────────────

/// 钉住 `AudioPolicy.swift` 里那三条。
///
/// **为什么这三条值得单测**：iPhone 15 首次验收「音频整个不工作」就是它们
/// 同时错的结果，而三个现象在 CLI 上一个都复现不了 —— 引擎被系统停掉、
/// 输入格式给 0Hz、scenePhase 抖一下。真机上只能事后看日志猜，摆成纯函数
/// 就能在这里钉死，以后谁再动这几行会当场红。
final class AudioPolicyTests: XCTestCase {
    // ── scenePhase ──────────────────────────────────

    func testInactiveNeverTouchesDuty() {
        // 权限弹窗、来电横幅、下拉通知中心、多任务切换器都会抖到 .inactive。
        // 当成前后台切换的话，App 启动那几秒会反复开关保活 —— 真机日志里
        // 那串「值班保活已开启/已关闭」就是它。
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .inactive, onDutyEnabled: true), .ignore)
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .inactive, onDutyEnabled: false), .ignore)
    }

    func testBackgroundHoldsOnlyWhenOnDuty() {
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .background, onDutyEnabled: true), .hold)
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .background, onDutyEnabled: false), .release)
    }

    func testActiveAlwaysReleases() {
        // 前台不保活：真正在用的时候系统本来也不会杀它。
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .active, onDutyEnabled: true), .release)
    }

    // ── 引擎自愈 ────────────────────────────────────

    /// 假引擎：可以被「外部」停掉，就像 iOS 上被打断/换路由时那样。
    private final class FakeEngine: RestartableAudioEngine {
        var isRunning = false
        var startCount = 0
        var prepareCount = 0
        /// 起不来时抛的错。会话没激活时 `AVAudioEngine.start()` 就是这样。
        var failure: Error?
        /// start() 不抛错但也没跑起来的那种（真机上出现过）。
        var startsSilentlyFails = false

        func prepareToStart() { prepareCount += 1 }
        func startEngine() throws {
            startCount += 1
            if let failure { throw failure }
            if !startsSilentlyFails { isRunning = true }
        }
    }

    func testEngineRestartsAfterBeingStoppedFromOutside() {
        let engine = FakeEngine()
        engine.isRunning = true
        // 在跑就别多事：来电接听时 CallKit 的 didActivate 会再进来一次，
        // 重复 start 会把已经排队的音频丢掉。
        XCTAssertEqual(EngineGuard.ensureRunning(engine), .alreadyRunning)
        XCTAssertEqual(engine.startCount, 0)

        // 系统把它停了（打断、换路由、媒体服务复位），没人通知我们。
        engine.isRunning = false
        XCTAssertEqual(EngineGuard.ensureRunning(engine), .restarted)
        XCTAssertTrue(engine.isRunning)
        XCTAssertEqual(engine.startCount, 1)
        XCTAssertEqual(engine.prepareCount, 1)
    }

    func testEngineStartFailureIsReportedNotSwallowed() {
        let engine = FakeEngine()
        engine.failure = NSError(
            domain: NSOSStatusErrorDomain, code: -10_875,
            userInfo: [NSLocalizedDescriptionKey: "会话没激活"]
        )
        guard case .failed(let message) = EngineGuard.ensureRunning(engine) else {
            return XCTFail("起不来就该报出来，不能当成成功")
        }
        XCTAssertTrue(message.contains("会话没激活"))
    }

    func testEngineThatStartsWithoutRunningCountsAsFailure() {
        // start() 不抛不等于跑起来了。以前我们据此把自己的 ready 标记设成
        // true，于是日志说「就绪=true」而控制台在刷 Engine is not running。
        let engine = FakeEngine()
        engine.startsSilentlyFails = true
        guard case .failed = EngineGuard.ensureRunning(engine) else {
            return XCTFail("引擎没跑起来就不算就绪")
        }
    }

    // ── 输入格式 ────────────────────────────────────

    func testZeroHertzInputIsRetriedNotGivenUpOn() {
        // `2 ch, 0 Hz, Float32` 不是「这台机器没麦克风」，是音频会话此刻
        // 没激活。一次就放弃 = 麦克风 tap 永远装不上（真机首次验收）。
        var check = InputFormatPolicy.check(sampleRate: 0, channelCount: 2, attempt: 0)
        XCTAssertEqual(check, .retry(attempt: 1))
        check = InputFormatPolicy.check(sampleRate: 0, channelCount: 2, attempt: 4)
        XCTAssertEqual(check, .retry(attempt: 5))
    }

    func testZeroHertzGivesUpEventually() {
        // 真的没有输入设备（Mac 上拔了麦克风）时得停下来，不能永远刷日志。
        let check = InputFormatPolicy.check(
            sampleRate: 0, channelCount: 0, attempt: InputFormatPolicy.maxAttempts - 1
        )
        XCTAssertEqual(check, .giveUp)
    }

    func testUsableInputFormatPassesImmediately() {
        XCTAssertEqual(
            InputFormatPolicy.check(sampleRate: 48_000, channelCount: 1, attempt: 3), .usable
        )
    }

    func testRetryWindowIsWideEnoughToOutlastAPermissionPrompt() {
        // 6 次 × 0.5 秒 = 3 秒，真机上不够：停引擎重建 I/O 单元本身要占掉
        // 一两次机会，蓝牙切换、TCC 弹窗又各占几次。窗口不到 5 秒就会在
        // 「还有救」的时候放弃。这条钉住的是那个下限，不是具体数字。
        XCTAssertGreaterThanOrEqual(Double(InputFormatPolicy.maxAttempts) * 0.5, 5.0)
        // 第 9 次（attempt=8，还没到 maxAttempts-1）还得继续试。
        XCTAssertEqual(
            InputFormatPolicy.check(sampleRate: 0, channelCount: 2, attempt: 8), .retry(attempt: 9)
        )
    }

    func testEngineInstanceIsReplacedMidRoundNotOnEveryAttempt() {
        // 0Hz 是钉在 AVAudioEngine 实例上的缓存：原地重读一百次也还是 0Hz，
        // stop() + reset() 也不行（第三轮真机日志：十次读回来的都是同一个
        // 对象地址 0x10db78370）。唯一的解药是换一个新实例。但换实例会丢掉
        // 排队的下行音频，所以不能每次都换——前两次先便宜地重读（「会话刚
        // 激活还没落定」那种等一下就好），第 3 次和第 7 次才动刀。
        XCTAssertFalse(InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: 0))
        XCTAssertFalse(InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: 1))
        XCTAssertTrue(InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: 2))
        XCTAssertFalse(InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: 3))
        XCTAssertTrue(InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: 6))
        // 一轮里最多动两次刀：再多就是拿播放换一个已经没戏的采集。
        let rebuilds = (0..<InputFormatPolicy.maxAttempts)
            .filter { InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: $0) }
        XCTAssertEqual(rebuilds.count, 2)
        // 换实例的次数必须正好够触发兜底：少一次兜底永远走不到，多一次就是
        // 让用户白等。两个常数是绑在一起的，改一个必须改另一个。
        XCTAssertEqual(rebuilds.count, CaptureRoutePolicy.rebuildsBeforeFallback)
    }

    // ── 兜底采集：什么时候放弃 AVAudioEngine ────────────

    func testFallbackOnlyAfterBothInstanceRebuildsFailed() {
        // 换实例是便宜话，兜底是真花钱（多一个采集会话、多一次格式转换）。
        // 一次都没换过、或只换过一次时不许提前认输——那两次真的能救回来
        // 一部分机器（「会话刚激活还没落定」「重建正好撞上路由切换」）。
        XCTAssertFalse(CaptureRoutePolicy.shouldFallBack(rebuildsDone: 0, formatUsable: false))
        XCTAssertFalse(CaptureRoutePolicy.shouldFallBack(rebuildsDone: 1, formatUsable: false))
        // 两次都换过了还是 0Hz：这台机器的 inputNode 就是拿不到格式，
        // iPhone 15 上的形状。再重试只是让用户多等 1.5 秒听同一个坏消息。
        XCTAssertTrue(CaptureRoutePolicy.shouldFallBack(rebuildsDone: 2, formatUsable: false))
        XCTAssertTrue(CaptureRoutePolicy.shouldFallBack(rebuildsDone: 5, formatUsable: false))
    }

    func testUsableFormatNeverFallsBackNoMatterHowManyRebuilds() {
        // 格式拿到了就走正路，哪怕前面换过八次实例。兜底比正路贵，
        // 「已经换了这么多次不如干脆用兜底」是错的省事。
        XCTAssertEqual(
            CaptureRoutePolicy.route(rebuildsDone: 0, formatUsable: true), .audioEngine
        )
        XCTAssertEqual(
            CaptureRoutePolicy.route(rebuildsDone: 8, formatUsable: true), .audioEngine
        )
        XCTAssertEqual(
            CaptureRoutePolicy.route(rebuildsDone: 2, formatUsable: false), .captureSession
        )
    }

    // ── 引擎实例的出生时机 ──────────────────────────

    func testEngineIsNotBornBeforeSessionIsReady() {
        // 会话都没就绪就建引擎 = 把 I/O 单元建在一个不允许录音的会话上，
        // 输入格式当场被钉成 0Hz。这是首装那次翻车的第一半。
        XCTAssertEqual(
            EngineLifecyclePolicy.birth(
                sessionActive: false, recordGranted: true, playbackWanted: true
            ),
            .wait
        )
    }

    func testEngineIsNotBornBeforeRecordPermissionUnlessAudioIsWaiting() {
        // 首装那次翻车的第二半：旧 start() 的顺序是「激活会话 → 起引擎 →
        // 申请麦克风权限」，引擎必然早于权限存在。现在没人等着播就老实等。
        XCTAssertEqual(
            EngineLifecyclePolicy.birth(
                sessionActive: true, recordGranted: false, playbackWanted: false
            ),
            .wait
        )
        // 但下行音频已经在等（问候语、M6 的播报）时不能干等——那几秒的声音
        // 丢了，用户看到的是「它明明说了，我一个字没听见」。先建个只播放的。
        XCTAssertEqual(
            EngineLifecyclePolicy.birth(
                sessionActive: true, recordGranted: false, playbackWanted: true
            ),
            .createPlaybackOnly
        )
        // 权限到手了就建完整的，这才是那条能拿到真实输入格式的路。
        XCTAssertEqual(
            EngineLifecyclePolicy.birth(
                sessionActive: true, recordGranted: true, playbackWanted: false
            ),
            .createFull
        )
    }

    func testPlaybackOnlyEngineIsReplacedTheMomentPermissionArrives() {
        // 只播放那个引擎的输入侧已经被钉死了，权限到手后原地重读一百次
        // 也还是 0Hz——必须整个换掉。这条是「播放不因惰性变慢」这个妥协
        // 的代价，漏了它就等于把首装翻车原样搬了个家。
        XCTAssertEqual(
            EngineLifecyclePolicy.onRecordPermissionGranted(
                engineExists: true, bornWithoutRecordPermission: true
            ),
            .rebuild
        )
        // 还没建过就现在建：I/O 单元第一次就长在允许录音的会话上。
        XCTAssertEqual(
            EngineLifecyclePolicy.onRecordPermissionGranted(
                engineExists: false, bornWithoutRecordPermission: false
            ),
            .create
        )
        // 本来就带权限建的，别多事——换实例会丢掉排队的下行音频。
        XCTAssertEqual(
            EngineLifecyclePolicy.onRecordPermissionGranted(
                engineExists: true, bornWithoutRecordPermission: false
            ),
            .keep
        )
    }

    // ── 观察者别泄漏、别重复注册 ────────────────────

    func testSessionObserversAreInstalledExactlyOnce() {
        // 会话级那三条（打断、路由、媒体服务复位）是 object: nil 注册的，
        // 跟哪个引擎实例无关。重复注册的表现是一条通知触发好几次 repair，
        // 日志刷屏、引擎被反复停起。
        var ledger = AudioObserverLedger()
        XCTAssertTrue(ledger.claimSessionObservers())
        XCTAssertFalse(ledger.claimSessionObservers())
        XCTAssertFalse(ledger.claimSessionObservers())
        XCTAssertTrue(ledger.sessionObserversInstalled)
    }

    func testEngineObserverFollowsTheInstanceInsteadOfABoolean() {
        // AVAudioEngineConfigurationChange 是按 object 注册的。以前一个
        // `observing` 布尔管两类通知：换实例之后布尔还是 true，于是新实例的
        // 重配通知一条都收不到——而那是重装 tap 的唯一时机。
        var ledger = AudioObserverLedger()
        XCTAssertEqual(ledger.claimEngineObservers(generation: 1), .install)
        // 同一代重复调是幂等的（repair 会从好几条路进来）。
        XCTAssertEqual(ledger.claimEngineObservers(generation: 1), .alreadyInstalled)
        // 换代必须先摘旧的：不摘就是观察者泄漏，还会让一条通知处理两次。
        XCTAssertEqual(ledger.claimEngineObservers(generation: 2), .replace(previous: 1))
        XCTAssertEqual(ledger.engineGeneration, 2)
        XCTAssertEqual(ledger.claimEngineObservers(generation: 2), .alreadyInstalled)
    }

    func testForgettingEngineObserversMakesTheNextInstallFresh() {
        // 丢掉实例（rebuildEngine 里那一下）之后账要清空，否则下一次
        // claim 会返回 .replace，去摘一个已经摘过的 token。
        var ledger = AudioObserverLedger()
        _ = ledger.claimEngineObservers(generation: 1)
        ledger.forgetEngineObservers()
        XCTAssertNil(ledger.engineGeneration)
        XCTAssertEqual(ledger.claimEngineObservers(generation: 2), .install)
        // 引擎换代不该把会话级那笔账也带走——那三条通知本来就跟实例无关。
        XCTAssertFalse(ledger.sessionObserversInstalled)
    }

    // ── 能不能说话 ──────────────────────────────────

    func testAuthorizedButDeadCaptureCannotTalk() {
        // 这条就是 iPhone 15 上「派活收不到输入」的形状：授权好好的、
        // tap 没装上。旧代码只看左边那半，于是 talk_start 照发、音频一帧
        // 没有。`AppModel.startTalking()` 走的就是这个判断。
        XCTAssertFalse(TalkGate.canTalk(authorized: true, captureAlive: false))
        XCTAssertTrue(TalkGate.canTalk(authorized: true, captureAlive: true))
        XCTAssertFalse(TalkGate.canTalk(authorized: false, captureAlive: true))
    }

    func testCaptureDeadBannerOnlyShowsWhenPermissionIsNotTheProblem() {
        // 采集没活 + 授权给了 → 挂「麦克风没能启动」那条（带重试按钮）。
        XCTAssertTrue(TalkGate.showsCaptureDeadBanner(authorized: true, captureAlive: false))
        // 没授权的时候归 MicPermissionBanner 管。两条一起挂着是在同一个
        // 问题上说两遍，还互相矛盾（一条让去系统设置、一条让点重试）。
        XCTAssertFalse(TalkGate.showsCaptureDeadBanner(authorized: false, captureAlive: false))
        XCTAssertFalse(TalkGate.showsCaptureDeadBanner(authorized: true, captureAlive: true))
    }

    // ── 服务端说「这条路彻底不通了」──────────────────

    func testServerErrorBannerStaysDownForNothingAndBlanks() {
        // 服务端偶尔会送一帧 message 为空的 error。挂一条空白的红杠只会让人
        // 莫名其妙——比不挂还糟。
        XCTAssertFalse(TalkGate.showsServerErrorBanner(nil))
        XCTAssertFalse(TalkGate.showsServerErrorBanner(""))
        XCTAssertFalse(TalkGate.showsServerErrorBanner("   \n\t "))
    }

    func testServerErrorBannerShowsARealMessage() {
        // 2026-09-17 的形状：火山 ASR 的终身配额被烧光之后，App 这头「按住
        // 说话」一切正常——按钮亮着、talk_start 照发、音频照送——就是**永远
        // 不出字**，而真相只在网关日志里（那一晚 37 万行）。这条横幅就是把
        // 那个真值摆到用户脸上。
        //
        // 文案是服务端给的中文人话（见 `asr.user_message_for`），不是 API 的
        // 英文原文——「英文报错被 TTS 念出来」那笔技术债不许再多一条。
        XCTAssertTrue(
            TalkGate.showsServerErrorBanner("语音识别的额度用完了，去火山引擎控制台看一下余额。")
        )
    }

    // ── 按住说话的账 ────────────────────────────────

    func testTallyStartsAtZeroAndCountsFrames() {
        var tally = TalkTally()
        XCTAssertEqual(tally.frames, 0)
        tally.add(3)
        tally.add(2)
        XCTAssertEqual(tally.frames, 5)
    }

    func testTallyIsClearedOnEveryPress() {
        // 按下不清零的话，「本次发出 N 帧」会把上一次的也算进来——而这行
        // 日志存在的全部意义就是 N=0 时那个铁证，混进旧数据就作废了。
        var tally = TalkTally()
        tally.add(120)
        tally.reset()
        XCTAssertEqual(tally.frames, 0)
    }

    func testTallySummaryCallsOutTheZeroFrameCase() {
        var tally = TalkTally()
        tally.add(50)
        let ok = tally.summary(milliseconds: 1_000)
        XCTAssertTrue(ok.contains("50 帧"))
        // 一帧 20ms，按住一秒该有 50 帧——把预期值也打出来，读日志的人
        // 不用心算就能看出「发了但少得多」这种丢帧。
        XCTAssertTrue(ok.contains("该有约 50 帧"))
        XCTAssertFalse(ok.contains("一帧都没发出去"))

        let dead = TalkTally().summary(milliseconds: 1_400)
        XCTAssertTrue(dead.contains("0 帧"))
        XCTAssertTrue(dead.contains("一帧都没发出去"))
    }

    // ── 按住说话怎么收尾 ────────────────────────────

    func testLeavingTheForegroundAlwaysReleasesTheMicrophone() {
        // 这条钉的是本轮那个 bug：用户从底部上滑退出 App，蹭到了说话按钮，
        // 手势被系统抢走 → SwiftUI 不给取消回调 → `onEnded` 不来 → 麦克风
        // 再也关不上。离开前台的每一相都必须给出一个「松开」的理由。
        XCTAssertNil(PttSafety.releaseReason(on: .active))
        XCTAssertNotNil(PttSafety.releaseReason(on: .inactive))
        XCTAssertNotNil(PttSafety.releaseReason(on: .background))
    }

    func testInactiveIsJudgedOppositelyFromDuty() {
        // 同一个 `.inactive`，两条规则的结论**故意相反**：值班保活忽略它
        // （抖一下就开关保活是噪音），麦克风必须认它（上滑退出的第一站就是
        // inactive，晚一步就是一段用户不知情的录音）。代价不对称——误放
        // 只是让用户再按一次，漏放就是这次的 bug。
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .inactive, onDutyEnabled: true), .ignore)
        XCTAssertNotNil(PttSafety.releaseReason(on: .inactive))
    }

    func testForcedReleaseTellsTheGatewayToDiscardTheSentence() {
        // 怎么松开的决定这句派不派（2026-10-01）：切后台被强制松开 = 没说完，发
        // reason=forced 让网关丢掉；用户松手、看门狗（手势多半被吞、其实早松了）照常。
        XCTAssertEqual(TalkRelease.leftForeground.frame, .talkEndForced)
        XCTAssertTrue(TalkRelease.leftForeground.discards)
        XCTAssertEqual(TalkRelease.user.frame, .talkEnd)
        XCTAssertEqual(TalkRelease.watchdog.frame, .talkEnd)
        XCTAssertFalse(TalkRelease.watchdog.discards)
        XCTAssertTrue(TalkRelease.muted.discards)
        XCTAssertEqual(TalkRelease.muted.frame, .talkEndForced)
    }

    func testTheHoldWatchdogOnlyFiresWellBeyondRealSpeech() {
        XCTAssertTrue(PttSafety.heldTooLong(PttSafety.maxHoldSeconds))
        XCTAssertTrue(PttSafety.heldTooLong(PttSafety.maxHoldSeconds + 30))
        // 一句真人说的指令撑死三四十秒，不能被拦腰截断。
        XCTAssertFalse(PttSafety.heldTooLong(40))
        XCTAssertFalse(PttSafety.heldTooLong(0))
    }

    func testTheClientGivesUpBeforeTheServerDoes() {
        // 服务端那道闸是 `session.py` 的 MAX_PTT_SECONDS = 120 秒。客户端这道
        // 必须更短：正常情况下由 App 自己收拾干净，日志里因果才清楚；服务端
        // 那道留给「客户端已经彻底失联」。两个数写反的话，服务端那行
        // warning 会在每次看门狗生效时都跟着响一遍，狼来了。
        XCTAssertLessThan(PttSafety.maxHoldSeconds, 120)
    }

    func testTheTalkButtonIsLiftedClearOfTheHomeIndicatorStrip() {
        // 按钮原本离屏幕物理底边只有 46pt（安全区 34 + 内边距 12），正落在
        // 底部 Home 条那条手势带里。这个余量就是把它挪出去的那一下。
        XCTAssertGreaterThanOrEqual(PttSafety.bottomGuard, 20)
    }
}

/// 主线程约定（M7）。
///
/// **为什么这几条值得钉住**：iPhone 15 上「锁屏点开播报通知 → 接听」整个 App
/// 崩掉，死在 `-[UIApplication _performBlockAfterCATransactionCommits:]` 的
/// `pthread_main_np()` 断言上。当时的代码**看起来是对的**——
/// `UNUserNotificationCenterDelegate` 写成 `nonisolated func … async`，体内
/// `await MainActor.run` 老老实实跳了主线程——错在跳的只是我们自己那几行，
/// await 回来之后函数落在并发池上，Swift 的 @objc 桥接就在那条后台线程上回调了
/// UIKit 的 completion，UIKit 接着在同一条线程上把 SwiftUI 的导航 push 走完。
///
/// 那种错误没有任何编译期信号（strict concurrency 全开也一条警告都不给），所以
/// 只能靠一个**能在 CI 上跑**的约定钉住：凡是系统回调进来的活儿，一律经
/// `MainThread.run`，而它必须（a）真的落在主线程上，（b）已经在主线程时当场
/// 同步跑完——CallKit 的 `CXAction` 要求在系统给的那一轮里 `fulfill()`。
final class MainThreadTests: XCTestCase {
    func testRunHopsToMainFromABackgroundThread() {
        let done = expectation(description: "跑到主线程上了")
        DispatchQueue.global(qos: .userInitiated).async {
            XCTAssertFalse(Thread.isMainThread, "前提：这一步本来就不在主线程")
            MainThread.run {
                XCTAssertTrue(Thread.isMainThread, "MainThread.run 必须落在主线程上")
                done.fulfill()
            }
        }
        wait(for: [done], timeout: 2)
    }

    @MainActor
    func testRunIsSynchronousWhenAlreadyOnMain() {
        // 已经在主线程还往主队列上排一发的话，CallKit 的 action 就跨了一轮
        // runloop 才 fulfill（超时=系统当你没处理），通知的 completion 也白等
        // 一轮。这条断言就是「别退回 DispatchQueue.main.async」。
        var ran = false
        MainThread.run { ran = true }
        XCTAssertTrue(ran, "已经在主线程时 MainThread.run 必须当场同步跑完")
    }

    func testRunKeepsOrderOfTwoHopsFromTheSameBackgroundThread() {
        // 「通知点开 → 接听」那条路上会连着跳两次（route 一次、completion 一次
        // 在同一个 block 里；CallKit 那边是 fulfill 再回调）。顺序乱了的话，
        // 「接听」会排在「收铃」后面——铃收了又响一次。
        let done = expectation(description: "顺序没乱")
        var order: [Int] = []
        DispatchQueue.global().async {
            MainThread.run { order.append(1) }
            MainThread.run { order.append(2) }
            MainThread.run {
                XCTAssertEqual(order, [1, 2])
                done.fulfill()
            }
        }
        wait(for: [done], timeout: 2)
    }
}

// ── 接听 → 出声 → 收线 ──────────────────────────────────

/// M7 真机验收报的第一条：**锁屏来电响了、也接了，但电话里什么也没说就挂了**。
///
/// 三个坑同时存在，这一组把每一个都钉住：接听不许顺手挂断、连接断了要重连
/// 重发、迟迟没出声要认输收线并留一行说得清的日志。
final class ReportHandoffTests: XCTestCase {
    /// 一通念好几条（2026-12-29）：网关说先别挂，念完第一条不收线，等它说念完了才收。
    func testHeldCallEndsAfterTheLastReport() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "a", connectionOpen: true)
        handoff.hold(taskID: "a", now: "a")
        XCTAssertTrue(handoff.sayStarted())
        XCTAssertNil(handoff.sayEnded())
        handoff.hold(taskID: "a", now: "b")
        XCTAssertFalse(handoff.sayStarted())
        XCTAssertNil(handoff.sayEnded())
        XCTAssertEqual(handoff.released(taskID: "a"), .spokenThrough(taskID: "a"))
        XCTAssertNil(handoff.taskID)
        XCTAssertNil(handoff.released(taskID: "a"), "只收一次")
    }

    /// 老网关从不发 `report_call`：念完第一条就收线，和以前一样。
    func testOldGatewayStillEndsAfterTheFirstReport() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "a", connectionOpen: true)
        _ = handoff.sayStarted()
        XCTAssertEqual(handoff.sayEnded(), .spokenThrough(taskID: "a"))
    }

    func testLosingTheConnectionBlamesTheReportBeingRead() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "a", connectionOpen: true)
        handoff.hold(taskID: "a", now: "a")
        _ = handoff.sayStarted()
        _ = handoff.sayEnded()
        handoff.hold(taskID: "a", now: "b")
        XCTAssertEqual(handoff.connectionLost(), .gatewayLost(taskID: "a"), "收的是接起来的那通")
        XCTAssertEqual(handoff.endedOn, "b", "没听完的是后面那条")
    }

    func testReleaseBeforeAnyVoiceLeavesItToTheTimeout() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "a", connectionOpen: true)
        handoff.hold(taskID: "other", now: "x")
        XCTAssertNil(handoff.heldNow, "不是这一通的不理")
        handoff.hold(taskID: "a", now: "a")
        XCTAssertNil(handoff.released(taskID: "a"))
        XCTAssertEqual(handoff.taskID, "a")
        _ = handoff.accept(taskID: "b", connectionOpen: true)
        XCTAssertNil(handoff.heldNow, "新的一通从头来")
    }

    func testAcceptingSendsRightAwayWhenTheSocketIsUp() {
        var handoff = ReportHandoff()
        XCTAssertEqual(handoff.accept(taskID: "t-1", connectionOpen: true), .sendNow(taskID: "t-1"))
        XCTAssertEqual(handoff.taskID, "t-1")
        XCTAssertFalse(handoff.isSpeaking)
    }

    /// 后台待久了连接常常已经断了。以前 `GatewayClient.send` 在这种情况下
    /// 静默丢弃 —— 用户按了接听，服务端零日志，表现就是「接了电话没人说话」。
    func testAcceptingWithADeadSocketAsksForAReconnectInsteadOfDroppingTheFrame() {
        var handoff = ReportHandoff()
        XCTAssertEqual(
            handoff.accept(taskID: "t-2", connectionOpen: false),
            .reconnectAndCarry(taskID: "t-2")
        )
        // 状态照样往前走：重连之后 hello 会把它带上去，等的还是同一个 say_start。
        XCTAssertEqual(handoff.taskID, "t-2")
    }

    func testFirstSayStartStopsTheAlarmAndOnlyTheFirst() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-3", connectionOpen: true)
        XCTAssertTrue(handoff.sayStarted(), "第一声要撤掉超时闹钟")
        XCTAssertTrue(handoff.isSpeaking)
        XCTAssertFalse(handoff.sayStarted(), "同一次播报里的第二声不该再算一次")
    }

    func testSpeakingThroughIsTheOnlyCloseThatEndsWithAGracePeriod() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-4", connectionOpen: true)
        _ = handoff.sayStarted()
        let close = handoff.sayEnded()
        XCTAssertEqual(close, .spokenThrough(taskID: "t-4"))
        XCTAssertTrue(close!.isSpokenThrough)
        XCTAssertNil(handoff.taskID, "念完了这条路就该清空")
    }

    /// 没接过播报时的 `say_end`（问候语、普通回复）不许把通话收掉。
    func testSayEndWithoutAnAcceptedReportIsIgnored() {
        var handoff = ReportHandoff()
        XCTAssertNil(handoff.sayEnded())
        _ = handoff.accept(taskID: "t-5", connectionOpen: true)
        XCTAssertNil(handoff.sayEnded(), "还没开口过就收到 say_end，不算这条播报念完了")
    }

    /// **正在念的不能被闹钟掐掉**：一段长播报念上二三十秒是正常的。
    func testTimeoutOnlyFiresWhileStillWaitingForTheFirstWord() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-6", connectionOpen: true)
        _ = handoff.sayStarted()
        XCTAssertNil(handoff.timedOut(taskID: "t-6", seconds: 20))

        var other = ReportHandoff()
        _ = other.accept(taskID: "t-7", connectionOpen: true)
        XCTAssertEqual(other.timedOut(taskID: "t-7", seconds: 20), .neverSpoke(taskID: "t-7", seconds: 20))
    }

    /// 上一条的闹钟不能去收下一条的线。
    func testAStaleTimeoutDoesNotEndTheNewCall() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "旧的", connectionOpen: true)
        _ = handoff.accept(taskID: "新的", connectionOpen: true)
        XCTAssertNil(handoff.timedOut(taskID: "旧的", seconds: 20))
        XCTAssertEqual(handoff.taskID, "新的")
    }

    func testLosingTheGatewayClosesTheCallMidSentence() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-8", connectionOpen: true)
        _ = handoff.sayStarted()
        XCTAssertEqual(handoff.connectionLost(), .gatewayLost(taskID: "t-8"))
        XCTAssertNil(handoff.connectionLost(), "没有在跑的播报就没有线可收")
    }

    /// **模拟器上实测到的回归**：接听时 socket 是死的 → 我们立刻重连并把 task
    /// 交给下一发 hello，而重连过程中连接状态必然经过一次 `.waiting`。
    /// 把那一下当成"网关断了，收线"的话，重连还没成功这条播报就被自己判了
    /// 死刑（日志里是「立刻重连」紧跟着「网关连接断了，收线」）。
    /// 等不等得到由那个 20 秒的闹钟说了算。
    func testADroppedConnectionWhileStillWaitingIsNormalNotAFailure() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-8b", connectionOpen: false)
        XCTAssertNil(handoff.connectionLost(), "重连路上的断开是这条路的正常状态")
        XCTAssertEqual(handoff.taskID, "t-8b", "状态要留着——hello 还要把它带上去")
        // 真等不到的时候，认输的是闹钟。
        XCTAssertEqual(
            handoff.timedOut(taskID: "t-8b", seconds: 20), .neverSpoke(taskID: "t-8b", seconds: 20)
        )
    }

    func testForgettingOnlyAppliesToTheTaskThatIsActuallyRunning() {
        var handoff = ReportHandoff()
        _ = handoff.accept(taskID: "t-9", connectionOpen: true)
        handoff.forget(taskID: "别的")
        XCTAssertEqual(handoff.taskID, "t-9")
        handoff.forget(taskID: "t-9")
        XCTAssertNil(handoff.taskID)
    }

    /// 收线的每一种都要能自己说清是为什么 —— 用户问的就是「是谁挂的」。
    func testEveryCloseExplainsItself() {
        XCTAssertTrue(ReportHandoff.Close.spokenThrough(taskID: "t").reason.contains("念完"))
        let never = ReportHandoff.Close.neverSpoke(taskID: "t", seconds: 20)
        XCTAssertTrue(never.reason.contains("20 秒"))
        XCTAssertTrue(never.reason.contains("收到 report_accept"), "要指着日志里那一行说，别让人再猜一次")
        XCTAssertTrue(ReportHandoff.Close.gatewayLost(taskID: "t").reason.contains("断"))
    }
}

// ── 一句话到底播出去多少 ────────────────────────────────

/// M7 真机验收报的第二条：**经常只有文字显示、没有声音**。
///
/// 病因有三种，而在这本账之前三种在日志上长得一模一样。这一组钉的就是
/// 「那一行日志能不能把三种分开」。
final class PlaybackTallyTests: XCTestCase {
    func testBeginClearsTheLastUtterance() {
        var tally = PlaybackTally()
        tally.begin(text: "第一句")
        tally.addReceived(3200)
        tally.addScheduled(3200)
        tally.begin(text: "第二句")
        XCTAssertEqual(tally.received, 0, "不清零的话第二句永远看不出自己有没有出声")
        XCTAssertEqual(tally.scheduled, 0)
        XCTAssertEqual(tally.text, "第二句")
    }

    func testASilentUtteranceNamesTheServerSide() {
        var tally = PlaybackTally()
        tally.begin(text: "本该念出来的一句")
        let line = tally.summary()
        XCTAssertTrue(line.contains("一个下行音频帧都没收到"))
        // 要指着网关日志里的对账行说，别让人自己去想下一步查哪。
        XCTAssertTrue(line.contains("这句念完"))
    }

    /// 收到了却一帧都没排进队列 —— 播放引擎那半边是断的，和服务端没关系。
    func testReceivedButNeverScheduledNamesThePlaybackSide() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addReceived(16000)
        tally.addStashed(16000)
        let line = tally.summary()
        XCTAssertTrue(line.contains("收到了却一帧都没排进播放队列"))
        XCTAssertFalse(line.contains("一个下行音频帧都没收到"))
    }

    /// 被 stash 上限挤掉的是**永久丢失的声音**，必须和"还压着"分开记。
    func testDroppedBytesAreCalledOutSeparatelyFromStashed() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addReceived(6400)
        tally.addStashed(6400)
        tally.addDropped(3200)
        XCTAssertEqual(tally.stashed, 3200)
        XCTAssertEqual(tally.dropped, 3200)
        XCTAssertTrue(tally.summary().contains("永久丢失"))
    }

    /// 补播是把压着的挪进播放队列，不是凭空多出来一份。
    func testFlushingMovesStashedBytesIntoTheQueue() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addReceived(9600)
        tally.addStashed(9600)
        tally.flushed(9600)
        XCTAssertEqual(tally.stashed, 0)
        XCTAssertEqual(tally.scheduled, 9600)
        let line = tally.summary()
        XCTAssertFalse(line.contains("一个下行音频帧都没收到"))
        XCTAssertFalse(line.contains("没排进播放队列"))
    }

    /// 8k/16bit：一毫秒 16 字节。日志里要直接给毫秒，读的人不用心算。
    func testSummaryTranslatesBytesIntoMilliseconds() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addReceived(16000)
        tally.addScheduled(16000)
        XCTAssertTrue(tally.summary().contains("≈1000 毫秒"))
    }

    func testSummaryQuotesTheTextSoOneCanTellWhichSentenceItWas() {
        var tally = PlaybackTally()
        tally.begin(text: "改完了三个文件。汇报完毕。")
        tally.addReceived(320)
        tally.addScheduled(320)
        XCTAssertTrue(tally.summary().contains("改完了三个文件"))
    }

    // ── 硬件到底播出去了没 ──────────────────────────

    /// 第四轮的账：「收到 136960，排进播放队列 136960，还压着 0，丢弃 0」
    /// 四项全中，用户却一点声音都没听到。这一项是唯一能把
    /// 「排进队列了」和「真的出声了」分开的。
    func testSummaryCarriesTheHardwarePlayedFrameCount() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addReceived(16000)
        tally.addScheduled(16000)
        XCTAssertEqual(tally.scheduledFrames, 8000, "8k/16bit：两字节一帧")
        XCTAssertTrue(tally.summary().contains("硬件实际播出 0 帧 / 应播 8000 帧"))
    }

    /// **模拟器上当场撞见的坑**：下行音频是 20ms 一帧流式推过来的，
    /// `scheduled` 边收边涨。第一帧排 160 帧、播完 160 帧，
    /// 「播出 ≥ 排队」当场成立——收尾那行于是在整句才念了 20 毫秒时就打了
    /// 出来，而真正的 16000 帧还在后头。`say_end`（`seal()`）之前这个比较
    /// 没有意义。
    func testStreamingUtteranceIsNotDeclaredDoneAfterTheFirstFrame() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addScheduled(320)
        XCTAssertFalse(tally.playedBack(frames: 160), "才第一帧，整句还没念完呢")
        tally.addScheduled(320)
        XCTAssertFalse(tally.playedBack(frames: 160))
        XCTAssertFalse(tally.drainReported)
    }

    /// 收尾那行只打一次 —— 一句话有几百块 buffer，每块都打就是刷屏。
    func testDrainIsReportedExactlyOnceAfterSayEnd() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        tally.addScheduled(3200)
        XCTAssertFalse(tally.seal(), "say_end 到了但还没播完")
        XCTAssertFalse(tally.playedBack(frames: 800), "才播一半")
        XCTAssertTrue(tally.playedBack(frames: 800), "播满 1600 帧，收尾打一次")
        XCTAssertFalse(tally.playedBack(frames: 800), "只打一次")
        XCTAssertEqual(tally.playedFrames, 2400)
    }

    /// 短句会在 say_end 之前就把队列播空 —— 那时收尾这行得由 `seal()` 打，
    /// 不然永远等不到下一个 `.dataPlayedBack` 回调，那行就彻底没了。
    func testAnUtteranceAlreadyDrainedAtSayEndIsReportedBySeal() {
        var tally = PlaybackTally()
        tally.begin(text: "短句")
        tally.addScheduled(3200)
        XCTAssertFalse(tally.playedBack(frames: 1600), "还没 say_end，先不报")
        XCTAssertTrue(tally.seal(), "say_end 一到，发现早就播完了，这行由 seal 打")
        XCTAssertFalse(tally.seal(), "只打一次")
    }

    /// 一帧都没排过队就别说自己"播完了"，否则每句 say_end 都会打一行假的。
    func testNothingScheduledNeverClaimsToHaveDrained() {
        var tally = PlaybackTally()
        tally.begin(text: "一句")
        XCTAssertFalse(tally.seal())
        XCTAssertFalse(tally.playedBack(frames: 0))
        XCTAssertFalse(tally.drainReported)
    }

    /// 收尾那行要把两边的数并排放着，N≈M 还是 N=0 一眼看得出来。
    func testDrainSummaryPutsBothNumbersSideBySide() {
        var tally = PlaybackTally()
        tally.begin(text: "改完了三个文件")
        tally.addScheduled(16000)
        _ = tally.seal()
        XCTAssertTrue(tally.playedBack(frames: 8000))
        let line = tally.drainSummary()
        XCTAssertTrue(line.contains("实际播出 8000 帧 / 应播 8000 帧"))
        XCTAssertTrue(line.contains("改完了三个文件"))
    }

    /// 新的一句必须把播出帧、收尾闸、封口标记一起清掉，否则第二句永远
    /// 看不出自己有没有出声。
    func testBeginClearsThePlaybackProbeToo() {
        var tally = PlaybackTally()
        tally.begin(text: "第一句")
        tally.addScheduled(3200)
        _ = tally.seal()
        XCTAssertTrue(tally.playedBack(frames: 1600))
        tally.begin(text: "第二句")
        XCTAssertEqual(tally.playedFrames, 0)
        XCTAssertFalse(tally.drainReported)
        XCTAssertFalse(tally.sealed)
    }
}

// ── CallKit 通话期间的引擎闸 ────────────────────────────

/// 「接听后音频全排进了播放队列，但一点声音都听不到」那一轮定下的三条规矩。
///
/// 病根：引擎在 `didActivate` **之前**就被「路由变化 → repair」那条路启动了，
/// 绑的是 CallKit 激活之前的 I/O 配置；等系统真把会话交过来，
/// `EngineGuard.ensureRunning` 看见「已经在跑」就直接返回，引擎再没重绑过。
final class CallKitAudioPolicyTests: XCTestCase {
    /// 响铃期间一律不启动引擎。音频进 stash，接听后补播。
    func testRingingNeverStartsTheEngine() {
        XCTAssertFalse(CallKitAudioPolicy.mayStartEngine(callKitPending: true))
        XCTAssertTrue(CallKitAudioPolicy.mayStartEngine(callKitPending: false))
    }

    /// 会话归 CallKit 时起不来是系统在说「现在不是你的音频」，属预期，
    /// 别记成 ERROR 吓人（上一轮日志里三行血红的全是这个）。
    func testStartFailuresWhileCallKitOwnsTheSessionAreExpected() {
        XCTAssertTrue(CallKitAudioPolicy.startFailureIsExpected(callKitOwnsSession: true))
        XCTAssertFalse(CallKitAudioPolicy.startFailureIsExpected(callKitOwnsSession: false))
    }

    /// **第五轮的第一条**：响铃和通话期间，会话一行都不许碰。
    ///
    /// 在一通活着的 CallKit 通话里 `setCategory` 会把音频路由拆掉重建，正在播
    /// 的东西当场没了。配置的时机只有一个——报来电**之前**。
    func testTheSessionIsUntouchableWhileCallKitOwnsIt() {
        XCTAssertFalse(CallKitAudioPolicy.mayTouchSession(callKitOwnsSession: true))
        XCTAssertTrue(CallKitAudioPolicy.mayTouchSession(callKitOwnsSession: false))
    }

    /// **第五轮的第二条**：通话期间只有 `didActivate` 那次重绑能动音频图。
    ///
    /// 别的路（装 tap 要 stop+start、0Hz 上还会整个换实例）动一下，播放节点上
    /// 排着的整句播报就跟着旧实例一起没了——而 `PlaybackTally.scheduled` 早就
    /// 记满了。「字节全排进队列却一声不响」正是这个形状。
    func testOnlyDidActivateMayReshapeTheGraphDuringACall() {
        XCTAssertFalse(
            CallKitAudioPolicy.mayReshapeGraph(callKitActive: true, isDidActivate: false),
            "通话中除了 didActivate 那一次，谁都不许动音频图"
        )
        XCTAssertTrue(CallKitAudioPolicy.mayReshapeGraph(callKitActive: true, isDidActivate: true))
        // 不在通话里就随便动——普通使用那条路本来就靠 repair 自愈。
        XCTAssertTrue(CallKitAudioPolicy.mayReshapeGraph(callKitActive: false, isDidActivate: false))
    }
}

// ── 纯播放引擎（第六轮）──────────────────────────────────

/// 采集一旦真的落到 `AVCaptureSession` 兜底，播放这台引擎该不该换成一台
/// 终身不碰 `inputNode` 的纯播放引擎。`AudioIO.Rig` 本身用不了真硬件测，
/// 但这个判断是纯逻辑，抽出来就能钉住。
final class PurePlaybackEnginePolicyTests: XCTestCase {
    /// 兜底刚起来那一刻：`engineInputHopeless` 和 `captureRoute` 通常一起变，
    /// 当前那台还是普通引擎——该换。
    func testSwitchesWhenFallbackJustKickedIn() {
        XCTAssertTrue(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: true, captureRoute: .captureSession
        ))
    }

    /// 只看 `engineInputHopeless` 也该换——媒体服务复位会先把它清成 false
    /// 再给正路一次机会，`captureRoute` 那一刻可能还没跟上，两个条件用「或」
    /// 才不会漏判。
    func testEitherSignalAloneIsEnough() {
        XCTAssertTrue(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: true, captureRoute: .audioEngine
        ))
        XCTAssertTrue(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: false, captureRoute: .captureSession
        ))
    }

    /// 正常机器上（采集正常走 `AVAudioEngine`、从没判过死刑）不许换——普通
    /// 引擎能录能播，换成纯播放会把麦克风也带没了。
    func testDoesNotSwitchWhenTheEngineInputIsFine() {
        XCTAssertFalse(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: false, captureRoute: .audioEngine
        ))
    }

    /// 已经是纯播放引擎就别再换一遍——`rebuildEngine` 不是免费的，排队的下行
    /// 音频会跟着旧实例一起丢。
    func testAlreadyPureIsIdempotent() {
        XCTAssertFalse(PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: true, engineInputHopeless: true, captureRoute: .captureSession
        ))
    }
}

// ── 通话内播放的看门狗与降级 ────────────────────────────

/// 「保证用户一定听得到」那条兜底。判据是 `.dataPlayedBack` 累出来的
/// `playedFrames`——硬件那一侧唯一的真话。
final class CallPlaybackWatchdogTests: XCTestCase {
    /// 1.5 秒里硬件一帧都没播出 = 通话内播放失败，降级。
    func testSilenceForTheWholeWindowDegrades() {
        var dog = CallPlaybackWatchdog()
        XCTAssertTrue(dog.arm(callActive: true))
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .degrade
        )
        XCTAssertTrue(dog.degraded)
    }

    /// 出过声就别动它——通话内播放是通的。
    func testAnyPlayedFrameKeepsTheCallAlive() {
        var dog = CallPlaybackWatchdog()
        XCTAssertTrue(dog.arm(callActive: true))
        XCTAssertEqual(
            dog.verdict(playedFrames: 160, scheduledFrames: 8000, callActive: true), .keepWaiting
        )
        XCTAssertFalse(dog.degraded)
    }

    /// **一句只降一次**。重放本身也会 `scheduleBuffer`，不挡住的话会降了又降、
    /// 一句话重放好几遍，还会重复去结束通话。
    func testDegradingHappensAtMostOncePerUtterance() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .degrade
        )
        // 降过之后连弦都上不了，更排不出第二个检查。
        XCTAssertFalse(dog.arm(callActive: true), "降过一次就不该再上弦")
        _ = dog.arm(callActive: true)
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .alreadyDegraded
        )
    }

    /// 通话已经不在了（用户自己挂了 / 服务端收线了）就撤岗：那时候会话本来
    /// 就已经回到我们手上，降级毫无意义，还会白白再挂一次电话。
    func testACallThatAlreadyEndedIsNotDegraded() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: false), .keepWaiting
        )
        XCTAssertFalse(dog.degraded)
    }

    /// 一帧都没排进去说明这一句根本没有音频（服务端没合成），不是播放通道的
    /// 错。这时候挂电话重放是在拿一段空音频糊弄用户。
    func testAnUtteranceWithNoAudioIsNotAPlaybackFailure() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 0, callActive: true), .keepWaiting
        )
        XCTAssertFalse(dog.degraded)
    }

    /// 不在通话里就不上弦：普通播放那条路没有可降的级。
    func testNothingIsArmedOutsideACall() {
        var dog = CallPlaybackWatchdog()
        XCTAssertFalse(dog.arm(callActive: false))
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .keepWaiting
        )
    }

    /// **判不出结果的那一次不许把弦占掉**。
    ///
    /// 响铃期间音频全压在 stash 里、一帧都没排进播放队列，这时候判不了。要是
    /// 那一次就把弦用掉且不许再上，接听之后音频真的开始排队了却再也没人来看
    /// 一眼——这一句就永远没人兜底了。
    func testAnInconclusiveCheckLetsTheWatchdogArmAgain() {
        var dog = CallPlaybackWatchdog()
        XCTAssertTrue(dog.arm(callActive: true))
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 0, callActive: true), .keepWaiting
        )
        XCTAssertTrue(dog.arm(callActive: true), "判不出结果之后必须能重新上弦")
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .degrade
        )
    }

    /// 一句只排一个延迟检查——下行音频 20ms 一帧，不去重的话一秒排 50 个。
    func testTheWatchdogIsArmedOnlyOncePerUtterance() {
        var dog = CallPlaybackWatchdog()
        XCTAssertTrue(dog.arm(callActive: true))
        XCTAssertFalse(dog.arm(callActive: true))
        XCTAssertFalse(dog.arm(callActive: true))
    }

    // ── 两级兜底（第九轮）──────────────────────────────

    /// 第一级救完要能再上弦：通话内那条 WAV 兜底也哑了的话，还得有人把它送到
    /// 第二级去。原来那个「降过就永远不许再降」会把它死死卡在第一级。
    func testTheSecondRescueLevelIsReachableAfterRearming() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .degrade
        )
        XCTAssertEqual(dog.rescueLevel, 1)
        XCTAssertTrue(dog.rearm(), "第一级兜底上马之后要能再给它一个死线")
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .degrade
        )
        XCTAssertEqual(dog.rescueLevel, 2)
        XCTAssertTrue(dog.exhausted)
    }

    /// 两级用完就到头了：再上弦、再判都不许有第三次。
    func testThereIsNoThirdRescueAfterBothLevelsAreUsed() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        _ = dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true)
        _ = dog.rearm()
        _ = dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true)
        XCTAssertFalse(dog.rearm())
        XCTAssertFalse(dog.arm(callActive: true))
        XCTAssertEqual(
            dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true), .alreadyDegraded
        )
        XCTAssertEqual(dog.rescueLevel, CallPlaybackWatchdog.maxRescueLevel)
    }

    /// 兜底出声了就停在那一级——用户已经在通话里听到了，再挂电话重播纯属添乱。
    func testASoundingFallbackStopsTheLadder() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        _ = dog.verdict(playedFrames: 0, scheduledFrames: 8000, callActive: true)
        XCTAssertTrue(dog.rearm())
        XCTAssertEqual(
            dog.verdict(playedFrames: 4000, scheduledFrames: 8000, callActive: true), .keepWaiting
        )
        XCTAssertEqual(dog.rescueLevel, 1, "出声了就停在第一级，不该再挂电话")
    }

    /// 通话专用引擎连 `start()` 都失败时不等那 1.5 秒——一帧都没排进去的话，
    /// 看门狗会判「这一句根本没有音频」然后撤岗，那条路上没人来救。
    func testClaimingARescueSkipsTheDeadline() {
        var dog = CallPlaybackWatchdog()
        _ = dog.arm(callActive: true)
        XCTAssertEqual(dog.claimRescue(), 1)
        XCTAssertTrue(dog.degraded)
        XCTAssertEqual(dog.claimRescue(), 2)
        XCTAssertEqual(dog.claimRescue(), 0, "两级用完就没得认了")
    }
}

// ── 通话专用播放引擎的排帧与兜底顺序（第九轮）────────────

/// 「先攒一小段再开播」的策略。
///
/// **开播那一下的形状是这一轮唯一有真机证据的东西**（探针 B：一次排完一整段
/// buffer，紧接着 `play()`），所以它得被钉死——改成逐帧流式排，验的就不是
/// 真机上出过声的那条路了。
final class CallPlaybackPrimerTests: XCTestCase {
    private func chunk(_ bytes: Int, fill: UInt8 = 1) -> Data {
        Data(repeating: fill, count: bytes)
    }

    /// 攒不够就一帧都别排：提前 `play()` 的话，第一下就不是 B 那个形状了。
    func testNothingIsScheduledBeforeThePrimeIsFull() {
        var primer = CallPlaybackPrimer()
        XCTAssertEqual(primer.accept(chunk(320)), .hold)
        XCTAssertEqual(primer.accept(chunk(320)), .hold)
        XCTAssertFalse(primer.started)
        XCTAssertEqual(primer.pendingBytes, 640)
    }

    /// 攒够了就**合成一整段**一次排进去——B 排的是一段，不是几十段。
    func testThePrimeIsHandedOverAsOneJoinedChunk() {
        var primer = CallPlaybackPrimer()
        let half = CallPlaybackPrimer.primeBytes / 2
        XCTAssertEqual(primer.accept(chunk(half, fill: 7)), .hold)
        guard case .start(let joined) = primer.accept(chunk(half, fill: 9)) else {
            return XCTFail("攒够了就该开播")
        }
        XCTAssertEqual(joined.count, CallPlaybackPrimer.primeBytes)
        XCTAssertEqual(joined.first, 7)
        XCTAssertEqual(joined.last, 9, "两段的先后和内容都得原样留着")
        XCTAssertTrue(primer.started)
        XCTAssertEqual(primer.pendingBytes, 0)
    }

    /// 开播之后就是普通流式：后面的一段一段照常追加，不再攒。
    func testEverythingAfterThePrimeStreamsStraightThrough() {
        var primer = CallPlaybackPrimer()
        _ = primer.accept(chunk(CallPlaybackPrimer.primeBytes))
        XCTAssertEqual(primer.accept(chunk(320)), .stream(chunk(320)))
    }

    /// **一通电话里的第二句不用再攒一次**：那台引擎早就在渲染了，
    /// 再攒 400 毫秒就是白让用户多等。所以 `started` 是引擎级的，不是一句一清的。
    func testTheStartedFlagIsEngineScopedNotUtteranceScoped() {
        var primer = CallPlaybackPrimer()
        _ = primer.accept(chunk(CallPlaybackPrimer.primeBytes))
        XCTAssertTrue(primer.started)
        XCTAssertEqual(primer.accept(chunk(16)), .stream(chunk(16)))
    }

    /// 整句还不到 400 毫秒的短句：死线 / `say_end` 一到就得把攒着的放出来，
    /// 不然它永远等不到人。
    func testAShortUtteranceStillGetsPlayedWhenFlushed() {
        var primer = CallPlaybackPrimer()
        _ = primer.accept(chunk(160))
        guard case .start(let joined) = primer.flush() else {
            return XCTFail("攒不够也得开播")
        }
        XCTAssertEqual(joined.count, 160)
        XCTAssertTrue(primer.started)
    }

    /// 没东西可放 / 早开播过了，`flush()` 就什么都不做——调用方靠这个不重复排队。
    func testFlushingIsANoOpWhenThereIsNothingHeld() {
        var primer = CallPlaybackPrimer()
        XCTAssertEqual(primer.flush(), .hold)
        _ = primer.accept(chunk(CallPlaybackPrimer.primeBytes))
        XCTAssertEqual(primer.flush(), .hold, "开播过之后再 flush 不许再排一遍")
    }

    /// 死线只排一次：20ms 一帧，不去重的话攒着的那 400 毫秒里就排了 20 个。
    func testThePrimeDeadlineIsArmedOnlyOnce() {
        var primer = CallPlaybackPrimer()
        XCTAssertTrue(primer.armDeadline())
        XCTAssertFalse(primer.armDeadline())
        var started = CallPlaybackPrimer()
        _ = started.accept(chunk(CallPlaybackPrimer.primeBytes))
        XCTAssertFalse(started.armDeadline(), "已经开播了就不需要死线了")
    }

    /// 攒帧那 400 毫秒必须留得住看门狗那 1.5 秒的余量，
    /// 否则「还在攒」自己就会把兜底顶起来，白挂一通电话。
    func testThePrimeWindowLeavesRoomBeforeTheWatchdogFires() {
        XCTAssertLessThan(CallPlaybackPrimer.primeSeconds, CallPlaybackWatchdog.silenceSeconds)
        XCTAssertEqual(CallPlaybackPrimer.primeBytes, 6400, "8k / 16bit / mono 的 400 毫秒")
    }
}

/// 开播之后的抖动缓冲（2026-10-19）：离开局域网走 DERP 中继时播报字中间卡一下。
/// 网关按实时节奏推、手机来一段排一段，队列零余量，网络晚到一下播放节点就饿空。
/// 两条播放路（主 rig、通话专用引擎）共用这一套判断。
final class PlaybackJitterBufferTests: XCTestCase {
    private let frame = 320  // 20ms
    private func chunk(_ bytes: Int, fill: UInt8 = 1) -> Data { Data(repeating: fill, count: bytes) }

    /// 主 rig 一上来就是「开播过」：不走探针 B 那 400 毫秒。
    func testTheMainRigPrimerStartsStreaming() {
        var primer = CallPlaybackPrimer.streaming()
        XCTAssertTrue(primer.started)
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 0), .stream(chunk(frame)))
    }

    /// 每句开头先攒够 200 毫秒，攒够了合成一段放。
    func testAnUtteranceStartHoldsUntilTheCushionIsFull() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        let frames = CallPlaybackPrimer.cushionBytes / frame
        for i in 0..<(frames - 1) {
            XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: Double(i) * 0.02), .hold)
        }
        guard case .release(let joined) = primer.accept(chunk(frame), queuedBytes: 0, now: 0.2) else {
            return XCTFail("攒够 200 毫秒就该放")
        }
        XCTAssertEqual(joined.count, CallPlaybackPrimer.cushionBytes)
        XCTAssertEqual(primer.underruns, 0, "句头那次攒是计划内的，不算断供")
        // 放出去之后照常一段一段排。
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 3000, now: 0.22), .stream(chunk(frame)))
    }

    /// 上一句的尾巴还排着够多：句头不用干等。
    func testAnUtteranceStartDoesNotWaitWhenThePlayerAlreadyHasACushion() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        XCTAssertEqual(
            primer.accept(chunk(frame), queuedBytes: CallPlaybackPrimer.cushionBytes, now: 0),
            .release(chunk(frame))
        )
    }

    /// 一句念到一半队列空了：记一次断供，重新攒。
    func testAnUnderrunMidUtteranceRebuffers() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        _ = primer.accept(chunk(CallPlaybackPrimer.cushionBytes), queuedBytes: 0, now: 0)
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 1600, now: 0.1), .stream(chunk(frame)))
        // 网络晚了，硬件把队列播空了。
        XCTAssertEqual(primer.accept(chunk(frame, fill: 5), queuedBytes: 0, now: 1.0), .hold)
        XCTAssertEqual(primer.underruns, 1)
        XCTAssertTrue(primer.rebuffering)
        // 攒着的时候不重复记断供。
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 1.02), .hold)
        XCTAssertEqual(primer.underruns, 1)
    }

    /// 队列还有东西就不算断供：照常流式。
    func testNoUnderrunWhileThePlayerStillHasAudio() {
        var primer = CallPlaybackPrimer.streaming()
        _ = primer.accept(chunk(frame), queuedBytes: 0, now: 0)
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 160, now: 0.02), .stream(chunk(frame)))
        XCTAssertEqual(primer.underruns, 0)
    }

    /// 网络慢于实时、怎么也攒不够：离第一段被压住 300 毫秒就放，慢慢来的照样念。
    func testASlowTrickleIsReleasedAtTheDeadline() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 10.0), .hold)
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 10.15), .hold)
        guard case .release(let joined) = primer.accept(chunk(frame), queuedBytes: 0, now: 10.31) else {
            return XCTFail("到点就得放")
        }
        XCTAssertEqual(joined.count, frame * 3)
    }

    /// 后面一段都不来了：靠死线闹钟把攒着的放出去。上一轮的闹钟不许放这一轮。
    func testTheDeadlineAlarmOnlyReleasesItsOwnRound() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 0), .hold)
        guard let first = primer.armRebufferDeadline() else { return XCTFail("该排闹钟") }
        XCTAssertNil(primer.armRebufferDeadline(), "一轮只排一个")
        XCTAssertEqual(primer.deadlinePassed(cycle: first), .release(chunk(frame)))
        XCTAssertEqual(primer.deadlinePassed(cycle: first), .hold, "放过了就没东西了")

        // 断供，新一轮；上一轮的闹钟晚到，不许把这一轮提前放掉。
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 1), .hold)
        XCTAssertEqual(primer.deadlinePassed(cycle: first), .hold)
        guard let second = primer.armRebufferDeadline() else { return XCTFail("新一轮该排闹钟") }
        XCTAssertNotEqual(first, second)
        XCTAssertEqual(primer.deadlinePassed(cycle: second), .release(chunk(frame)))
    }

    /// `say_end` 封口：短句、句尾不许卡在手里；封口之后也不再判断供。
    func testSealingFlushesWhatIsHeldAndStopsHolding() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        XCTAssertEqual(primer.accept(chunk(frame, fill: 3), queuedBytes: 0, now: 0), .hold)
        XCTAssertEqual(primer.seal(), .release(chunk(frame, fill: 3)))
        XCTAssertEqual(primer.seal(), .hold, "没东西可放")
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 5), .stream(chunk(frame)))
        XCTAssertEqual(primer.underruns, 0)
    }

    /// 打断 / `say_abort`：攒着的扔掉，紧跟着的 `say_end` 不许把它放出去。
    func testDiscardingDropsTheHeldAudio() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        _ = primer.accept(chunk(frame), queuedBytes: 0, now: 0)
        XCTAssertEqual(primer.discardPending(), frame)
        XCTAssertEqual(primer.seal(), .hold)
    }

    /// 通话专用引擎：第一段照旧攒 400 毫秒（探针 B 的开播形状），之后的句子走 200 毫秒的抖动缓冲。
    func testTheCallEngineKeepsItsFirstPrimeThenRebuffersPerUtterance() {
        var primer = CallPlaybackPrimer()
        primer.beginUtterance()
        XCTAssertFalse(primer.rebuffering, "还没开播：那 400 毫秒归开播形状管")
        guard case .start = primer.accept(chunk(CallPlaybackPrimer.primeBytes), queuedBytes: 0, now: 0) else {
            return XCTFail("攒够 400 毫秒开播")
        }
        _ = primer.seal()
        primer.beginUtterance()
        XCTAssertEqual(primer.accept(chunk(frame), queuedBytes: 0, now: 3), .hold)
        XCTAssertTrue(primer.rebuffering)
    }

    /// 引擎停了：攒着的交出去挪进 stash，顺序不乱。
    func testTakingPendingHandsOverTheHeldChunksInOrder() {
        var primer = CallPlaybackPrimer.streaming()
        primer.beginUtterance()
        _ = primer.accept(chunk(frame, fill: 1), queuedBytes: 0, now: 0)
        _ = primer.accept(chunk(frame, fill: 2), queuedBytes: 0, now: 0.02)
        XCTAssertEqual(primer.takePending(), [chunk(frame, fill: 1), chunk(frame, fill: 2)])
        XCTAssertEqual(primer.pendingBytes, 0)
    }

    /// 断供日志节流：5 秒内只打一条。
    func testUnderrunLogsAreThrottled() {
        var primer = CallPlaybackPrimer.streaming()
        XCTAssertTrue(primer.underrunLogDue(now: 100))
        XCTAssertFalse(primer.underrunLogDue(now: 103))
        XCTAssertTrue(primer.underrunLogDue(now: 105.1))
    }

    /// 余量和死线：死线得比余量长（不然永远攒不满就放），而且都远在看门狗 1.5 秒之内。
    func testTheCushionAndDeadlineConstants() {
        XCTAssertEqual(CallPlaybackPrimer.cushionBytes, 3200, "8k / 16bit / mono 的 200 毫秒")
        XCTAssertGreaterThan(CallPlaybackPrimer.holdDeadlineMilliseconds, CallPlaybackPrimer.cushionMilliseconds)
        XCTAssertLessThan(CallPlaybackPrimer.holdDeadlineSeconds, CallPlaybackWatchdog.silenceSeconds)
    }
}

/// 播放节点里还排着多少（2026-10-19）。`player.stop()` 会把没播的回调立刻打回来，
/// 那些带着上一代编号，不许把新一代的账减掉。
final class PlaybackQueueDepthTests: XCTestCase {
    func testScheduledMinusPlayedBack() {
        var depth = PlaybackQueueDepth()
        let gen = depth.scheduled(640)
        _ = depth.scheduled(320)
        depth.playedBack(320, generation: gen)
        XCTAssertEqual(depth.bytes, 640)
    }

    func testCallbacksFromBeforeAResetAreIgnored() {
        var depth = PlaybackQueueDepth()
        let old = depth.scheduled(3200)
        depth.reset()
        let new = depth.scheduled(320)
        depth.playedBack(3200, generation: old)
        XCTAssertEqual(depth.bytes, 320)
        depth.playedBack(320, generation: new)
        XCTAssertEqual(depth.bytes, 0)
        depth.playedBack(320, generation: new)
        XCTAssertEqual(depth.bytes, 0, "不减成负数")
    }
}

/// 断供次数进 say_end 那行账（2026-10-19）。
final class PlaybackTallyUnderrunTests: XCTestCase {
    func testUnderrunsShowUpInTheSummaryOnlyWhenTheyHappened() {
        var tally = PlaybackTally()
        tally.begin(text: "你好")
        tally.addReceived(3200)
        tally.addScheduled(3200)
        XCTAssertFalse(tally.summary().contains("断供"))
        tally.noteUnderrun()
        tally.noteUnderrun()
        XCTAssertTrue(tally.summary().contains("断供 2 次"))
        tally.begin(text: "下一句")
        XCTAssertEqual(tally.underruns, 0, "一句一清")
    }
}

/// 兜底的顺序。**顺序是真机结论定的**：探针 C（WAV + `AVAudioPlayer`）出过声，
/// 所以能在通话里救就别挂电话——挂了用户得先听着电话断掉、再等整句重来。
final class CallPlaybackRescuePolicyTests: XCTestCase {
    func testTheFirstRescueStaysInsideTheCall() {
        XCTAssertEqual(
            CallPlaybackRescuePolicy.next(level: 1, haveAudio: true), .filePlayerInCall
        )
    }

    func testHangingUpIsOnlyTheLastResort() {
        XCTAssertEqual(
            CallPlaybackRescuePolicy.next(level: 2, haveAudio: true), .endCallAndReplay
        )
    }

    /// 一个字节都没收到过的时候挂电话重放，是拿一段空音频糊弄用户。
    func testAnUtteranceWithNoAudioIsNeverRescued() {
        XCTAssertEqual(CallPlaybackRescuePolicy.next(level: 1, haveAudio: false), .nothing)
        XCTAssertEqual(CallPlaybackRescuePolicy.next(level: 2, haveAudio: false), .nothing)
    }

    /// 级数出了界（还没救过 / 两级都用完了）就什么都别做。
    func testOutOfRangeLevelsDoNothing() {
        XCTAssertEqual(CallPlaybackRescuePolicy.next(level: 0, haveAudio: true), .nothing)
        XCTAssertEqual(CallPlaybackRescuePolicy.next(level: 3, haveAudio: true), .nothing)
    }

    /// 阶梯的级数和看门狗那本账要一样长，不然要么救不到底，要么救过头。
    func testTheLadderMatchesTheWatchdogsRescueBudget() {
        XCTAssertEqual(CallPlaybackWatchdog.maxRescueLevel, 2)
    }
}

/// 通话内兜底那条路写 WAV 用的是自检那份代码。**这正是它的底气**：真机上
/// 探针 C 走的就是这一份，出过声；换一份实现就不算同一条路了。
final class ReportWavTests: XCTestCase {
    /// 报告音频本来就是小端 Int16 的字节流，头后面照原样接上，一个字节都不许动。
    func testTheHeaderIsFollowedByTheRawPcmUntouched() {
        let pcm = Data([0x01, 0x02, 0x03, 0x04, 0x05, 0x06])
        let file = CallSelfTestWav.data(pcm: pcm, sampleRate: 8000)
        XCTAssertEqual(file.count, CallSelfTestWav.headerBytes + pcm.count)
        XCTAssertEqual(file.suffix(pcm.count), pcm)
    }

    /// 头里的块大小要按**帧**算而不是按字节——写错的话 `AVAudioPlayer` 要么
    /// 少放一截，要么干脆说格式不认识，而那时我们会以为是通话把它掐了。
    func testTheHeaderCountsFramesNotBytes() {
        let pcm = Data(repeating: 0, count: 200)
        XCTAssertEqual(
            CallSelfTestWav.data(pcm: pcm, sampleRate: 8000),
            CallSelfTestWav.data(samples: [Int16](repeating: 0, count: 100), sampleRate: 8000),
            "两个入口写出来的必须是同一个文件"
        )
    }
}

/// 降级要从头重放，所以整段得留着。**一个字节都不许丢**：重放丢字节的表现
/// 是「降级之后听到的是半句话」，比不降级还难查。
final class UtteranceRecordingTests: XCTestCase {
    func testEveryByteComesBackInOrder() {
        var tape = UtteranceRecording()
        let chunks = [Data([1, 2]), Data([3, 4]), Data([5, 6])]
        for chunk in chunks { tape.append(chunk) }
        XCTAssertEqual(tape.chunks, chunks, "重放的顺序和内容必须和收到时一模一样")
        XCTAssertEqual(tape.bytes, 6)
        XCTAssertFalse(tape.truncated)
    }

    /// 上限不是可选的：无上限地攒就是一条内存泄漏。超了只留前面那段，
    /// 并记一笔 `truncated` 让日志说明尾部被截了。
    func testItStopsGrowingAtTheByteLimit() {
        var tape = UtteranceRecording()
        let chunk = Data(repeating: 7, count: 1000)
        // 灌到刚好装不下下一段为止。
        while !tape.truncated { tape.append(chunk) }
        XCTAssertLessThanOrEqual(tape.bytes, UtteranceRecording.byteLimit)
        XCTAssertTrue(tape.truncated)
        let bytesAtLimit = tape.bytes
        tape.append(chunk)
        XCTAssertEqual(tape.bytes, bytesAtLimit, "到顶之后不该再涨")
    }

    /// 新的一句 / 用户打断 / 整句播完，都要把这几兆放掉。
    func testResetGivesTheMemoryBack() {
        var tape = UtteranceRecording()
        tape.append(Data([1, 2, 3, 4]))
        tape.reset()
        XCTAssertTrue(tape.chunks.isEmpty)
        XCTAssertEqual(tape.bytes, 0)
        XCTAssertFalse(tape.truncated)
    }
}

// ── 每条文字旁的「出声」按钮 ────────────────────────────

/// 用户明确要的那个小喇叭。规则只有两条，但两条都容易写错：
/// 一次只能有一条在念；异步回来的 `didFinish` 不许清掉别人的高亮。
final class LocalSpeechStateTests: XCTestCase {
    func testTappingTheSameRowTwiceStops() {
        var state = LocalSpeechState()
        XCTAssertEqual(state.toggle(id: "line-1"), .speak(id: "line-1"))
        XCTAssertTrue(state.isSpeaking("line-1"))
        XCTAssertEqual(state.toggle(id: "line-1"), .stop)
        XCTAssertNil(state.speakingID)
    }

    /// 两条一起念出来是灾难，两句都听不清。
    func testTappingAnotherRowHandsTheFloorOver() {
        var state = LocalSpeechState()
        _ = state.toggle(id: "line-1")
        XCTAssertEqual(state.toggle(id: "line-2"), .speak(id: "line-2"))
        XCTAssertFalse(state.isSpeaking("line-1"))
        XCTAssertTrue(state.isSpeaking("line-2"))
    }

    /// 服务端要出声 / 用户要说话时调。没在念就什么都别做——否则每一帧
    /// `say_start` 都会白白 `stopSpeaking` 一次。
    func testStopIsANoOpWhenNothingIsSpeaking() {
        var state = LocalSpeechState()
        XCTAssertEqual(state.stop(), .nothing)
        _ = state.toggle(id: "line-1")
        XCTAssertEqual(state.stop(), .stop)
        XCTAssertNil(state.speakingID)
    }

    /// 合成器的回调是异步的：点 A、立刻点 B，A 的 `didFinish` 会在 B 已经
    /// 开念之后才回来。不认 id 的话它会把 B 的高亮顺手清掉。
    func testAStaleDidFinishDoesNotClearTheCurrentRow() {
        var state = LocalSpeechState()
        _ = state.toggle(id: "line-1")
        _ = state.toggle(id: "line-2")
        state.didFinish(id: "line-1")
        XCTAssertTrue(state.isSpeaking("line-2"), "上一条念完不该把正在念的这条清掉")
        state.didFinish(id: "line-2")
        XCTAssertNil(state.speakingID)
    }
}

/// 本地朗读的会话要跟 `AudioIO` 完全独立（第六轮，见 `LocalSpeechSessionPolicy`
/// 上的注释）——iPhone 15 真机上默认的「跟着 App 会话走」会撞见
/// `IPCAUClient: can't connect to server (-66748)`，一个字都读不出来。
///
/// **`LocalSpeech` 本身没接进这个测试目标**（它 import 了 `AVFoundation`，
/// 这个目标只编不碰硬件的 `AudioPolicy.swift`），所以这里只能钉住策略常量
/// 本身；真正接线的地方（`LocalSpeech.init()` 里那句
/// `synthesizer.usesApplicationAudioSession = ...`）靠代码审查加真机验收核对，
/// 不属于本轮能补的自动化覆盖。
final class LocalSpeechSessionPolicyTests: XCTestCase {
    /// 这条决定本身钉死为真，别哪天又被当成「多此一举」改回默认值。
    func testThePolicyRequiresAnIndependentSession() {
        XCTAssertTrue(LocalSpeechSessionPolicy.usesIndependentAudioSession)
    }
}

/// 通话内发声自检的纯逻辑（第七轮）。
///
/// **为什么这些非钉不可**：这一轮加的是**诊断**，而诊断本身读错了比没有更糟
/// ——前六轮至少有两次是拿一堆散落的数字重新推、推错了才又烧掉一次真机往返。
/// 真正碰 AVFoundation 的那半边（`CallSelfTestRunner`）在 CI 上跑不了，所以
/// 波形、WAV 头、状态机、帧数换算、判读这五样全抽成了纯函数摆在
/// `AudioPolicy.swift` 里，在这儿一条条钉死。
final class CallSelfTestTests: XCTestCase {

    // ── 探针的顺序和间隔 ────────────────────────────

    /// D 不在这个状态机里：它跑在接听那一刻（`CXAnswerCallAction` 的 handler
    /// 里），比 `didActivate` 早，改的是 A/B/C 的前置条件。
    func testTheSoundingProbesRunAThenBThenCAndDIsNotOneOfThem() {
        XCTAssertEqual(CallSelfTestPlan.order, [.a, .b, .c])
        XCTAssertFalse(CallSelfTestPlan.order.contains(.d))
    }

    /// 第一条不等（`didActivate` 刚到，就是该立刻开播），后面两条之间留一段
    /// 静默——不留的话三段音会连成一段，用户根本分不出走到哪条路了。
    func testFirstProbeStartsAtOnceAndTheRestAreSpacedApart() {
        var plan = CallSelfTestPlan()
        let first = plan.advance()
        XCTAssertEqual(first?.probe, .a)
        XCTAssertEqual(first?.delay, 0)

        let second = plan.advance()
        XCTAssertEqual(second?.probe, .b)
        XCTAssertEqual(second?.delay, CallSelfTestPlan.gapSeconds)

        let third = plan.advance()
        XCTAssertEqual(third?.probe, .c)
        XCTAssertEqual(third?.delay, CallSelfTestPlan.gapSeconds)
    }

    /// 跑完就得停住。不停的话 `step()` 会无限递归地排下一条，通话里
    /// 一直在响正弦波——比没声音还糟。
    func testThePlanRunsOutAndStaysOut() {
        var plan = CallSelfTestPlan()
        for _ in CallSelfTestPlan.order { _ = plan.advance() }
        XCTAssertTrue(plan.isFinished)
        XCTAssertNil(plan.advance())
        XCTAssertNil(plan.advance())
    }

    /// 三条发声探针各一个频率，用户听到第几声就知道走通的是哪条路；
    /// D 不发声。
    func testEachSoundingProbeHasItsOwnAudiblyDifferentTone() {
        XCTAssertNil(CallSelfTestProbe.d.frequency)
        XCTAssertEqual(CallSelfTestProbe.a.frequency, 440)
        XCTAssertEqual(CallSelfTestProbe.b.frequency, 660)
        XCTAssertEqual(CallSelfTestProbe.c.frequency, 880)
        let tones = CallSelfTestPlan.order.compactMap(\.frequency)
        XCTAssertEqual(Set(tones).count, tones.count, "两条探针撞同一个频率就听不出分别了")
    }

    // ── 正弦波 ──────────────────────────────────────

    func testToneIsTheRightLengthAndStaysInsideTheRails() {
        let samples = CallSelfTestTone.float32(
            frequency: 440, sampleRate: CallSelfTestPlan.sampleRate,
            seconds: CallSelfTestPlan.probeSeconds
        )
        XCTAssertEqual(samples.count, 12_000, "8000Hz × 1.5 秒")
        XCTAssertEqual(samples.first ?? 1, 0, accuracy: 1e-6, "sin(0) = 0")
        // 留余量是故意的：满幅在 8k → 48k 升采样之后容易削顶，而削顶的失真
        // 会给「到底有没有出声」这个判断多加一层噪音。
        let peak = samples.map { abs($0) }.max() ?? 0
        XCTAssertLessThanOrEqual(Double(peak), CallSelfTestTone.amplitude + 1e-6)
        XCTAssertGreaterThan(Double(peak), CallSelfTestTone.amplitude * 0.99)
    }

    /// 参数不像话时给空数组，别造出一个 0 帧或者负数长度的 buffer——
    /// `AVAudioPCMBuffer` 在那种输入下的行为是「安静地什么都不做」。
    func testToneRefusesNonsenseInput() {
        XCTAssertTrue(CallSelfTestTone.float32(frequency: 440, sampleRate: 0, seconds: 1).isEmpty)
        XCTAssertTrue(CallSelfTestTone.float32(frequency: 440, sampleRate: 8000, seconds: 0).isEmpty)
        XCTAssertTrue(CallSelfTestTone.float32(frequency: 0, sampleRate: 8000, seconds: 1).isEmpty)
        XCTAssertEqual(CallSelfTestTone.frameCount(sampleRate: 8000, seconds: -1), 0)
    }

    /// 探针 C 的 WAV 和 A/B 的 buffer 必须是**同一段波形**，不然三条探针
    /// 听起来不一样，用户会以为是路径的差别。
    func testTheInt16ToneIsTheSameWaveAsTheFloatOne() {
        let floats = CallSelfTestTone.float32(frequency: 880, sampleRate: 8000, seconds: 0.01)
        let ints = CallSelfTestTone.int16(frequency: 880, sampleRate: 8000, seconds: 0.01)
        XCTAssertEqual(floats.count, ints.count)
        for (float, int) in zip(floats, ints) {
            XCTAssertEqual(Double(int), (Double(float) * 32_767).rounded(), accuracy: 1)
        }
    }

    // ── WAV ─────────────────────────────────────────

    private func u16(_ data: Data, _ offset: Int) -> Int {
        Int(data[offset]) | Int(data[offset + 1]) << 8
    }

    private func u32(_ data: Data, _ offset: Int) -> Int {
        Int(data[offset]) | Int(data[offset + 1]) << 8
            | Int(data[offset + 2]) << 16 | Int(data[offset + 3]) << 24
    }

    private func ascii(_ data: Data, _ offset: Int) -> String {
        String(decoding: data[offset..<(offset + 4)], as: UTF8.self)
    }

    /// 四个块标识写错任何一个，`AVAudioPlayer` 只会返回一个「格式不认识」的
    /// 错误——而那时我们会以为是通话把它掐了，白烧一次真机往返。
    func testTheWavHeaderIsExactlyFortyFourBytesAndSaysWhatItIs() {
        let header = CallSelfTestWav.header(sampleCount: 100, sampleRate: 8000)
        XCTAssertEqual(header.count, CallSelfTestWav.headerBytes)
        XCTAssertEqual(ascii(header, 0), "RIFF")
        XCTAssertEqual(ascii(header, 8), "WAVE")
        XCTAssertEqual(ascii(header, 12), "fmt ")
        XCTAssertEqual(ascii(header, 36), "data")
    }

    func testTheWavHeaderNumbersMatchTheSamples() {
        let header = CallSelfTestWav.header(sampleCount: 100, sampleRate: 8000)
        XCTAssertEqual(u32(header, 4), 36 + 200, "RIFF 块大小 = 36 + 数据字节数")
        XCTAssertEqual(u32(header, 16), 16, "PCM 的 fmt 块固定 16 字节")
        XCTAssertEqual(u16(header, 20), 1, "1 = 无压缩 PCM")
        XCTAssertEqual(u16(header, 22), 1, "单声道")
        XCTAssertEqual(u32(header, 24), 8000)
        XCTAssertEqual(u32(header, 28), 16_000, "byteRate = 采样率 × 块对齐")
        XCTAssertEqual(u16(header, 32), 2, "blockAlign = 声道数 × 2 字节")
        XCTAssertEqual(u16(header, 34), 16)
        XCTAssertEqual(u32(header, 40), 200, "data 块大小 = 100 个采样 × 2 字节")
    }

    /// 采样必须是**小端**：Apple 平台是小端，WAV 规范也是小端，字节序反了
    /// 出来的是一段刺耳的噪音——那在真机上会被当成「有声音」误判。
    func testWavDataIsHeaderPlusLittleEndianSamples() {
        let file = CallSelfTestWav.data(samples: [0, 1, -2], sampleRate: 8000)
        XCTAssertEqual(file.count, CallSelfTestWav.headerBytes + 6)
        let body = CallSelfTestWav.headerBytes
        XCTAssertEqual([file[body], file[body + 1]], [0x00, 0x00])
        XCTAssertEqual([file[body + 2], file[body + 3]], [0x01, 0x00])
        XCTAssertEqual([file[body + 4], file[body + 5]], [0xFE, 0xFF], "-2 的小端补码")
    }

    // ── 帧数换算 ────────────────────────────────────

    /// **这条最容易读错，也最要紧**：`play()` 之后播放节点的时间线就是从 0
    /// 开始数的，而在渲染出第一块之前 `playerTime(forNodeTime:)` 会给 `nil`。
    /// 把「起点拿不到」当成「没出声」，会把一条其实通了的路误判成哑的。
    func testAMissingStartSampleTimeCountsFromZeroInsteadOfReadingAsSilence() {
        XCTAssertEqual(
            CallSelfTestMath.playedFrames(startSampleTime: nil, endSampleTime: 12_000), 12_000
        )
        XCTAssertEqual(
            CallSelfTestMath.playedFrames(startSampleTime: 400, endSampleTime: 12_400), 12_000
        )
    }

    /// 终点拿不到（节点从头到尾没渲染过）才是真的一帧都没走。
    func testAMissingOrBackwardsEndSampleTimeIsSilence() {
        XCTAssertEqual(CallSelfTestMath.playedFrames(startSampleTime: 0, endSampleTime: nil), 0)
        XCTAssertEqual(CallSelfTestMath.playedFrames(startSampleTime: nil, endSampleTime: nil), 0)
        XCTAssertEqual(CallSelfTestMath.playedFrames(startSampleTime: 500, endSampleTime: 500), 0)
        XCTAssertEqual(CallSelfTestMath.playedFrames(startSampleTime: 500, endSampleTime: 100), 0)
    }

    /// 探针 C 那条：`AVAudioPlayer.currentTime`（秒）→ 帧。
    func testCurrentTimeBecomesFrames() {
        XCTAssertEqual(CallSelfTestMath.playedFrames(currentTime: 1.5, sampleRate: 8000), 12_000)
        XCTAssertEqual(CallSelfTestMath.playedFrames(currentTime: 0, sampleRate: 8000), 0)
        XCTAssertEqual(CallSelfTestMath.playedFrames(currentTime: -1, sampleRate: 8000), 0)
        XCTAssertEqual(CallSelfTestMath.playedFrames(currentTime: 1, sampleRate: 0), 0)
    }

    // ── 日志读法 ────────────────────────────────────

    /// 只打 `localizedDescription` 的话，CoreAudio 那类错误全是一句
    /// 「The operation couldn't be completed.」，等于什么都没说。
    func testTheFailureLineCarriesDomainAndCodeNotJustTheDescription() {
        let error = NSError(domain: NSOSStatusErrorDomain, code: 561_017_449)
        let line = CallSelfTestFailure.describe(error)
        XCTAssertTrue(line.contains(NSOSStatusErrorDomain))
        XCTAssertTrue(line.contains("561017449"), "'!pri'（优先级不够）就靠这个码认出来")
    }

    /// 四样缺一不可：开始时间、抛没抛错、排进多少帧、硬件实际播出多少帧。
    func testTheResultLineCallsOutTheSilentCaseInWords() {
        let silent = CallSelfTestResult(
            probe: .a, startedAt: "12:34:56.789",
            playback: CallSelfTestPlayback(scheduledFrames: 12_000)
        )
        XCTAssertFalse(silent.soundedOut)
        let line = silent.logLine()
        XCTAssertTrue(line.contains("探针 A"))
        XCTAssertTrue(line.contains("12:34:56.789"))
        XCTAssertTrue(line.contains("排进 12000 帧"))
        XCTAssertTrue(line.contains("硬件实际播出 0 帧"))
        XCTAssertTrue(line.contains("一帧都没出去"))
    }

    /// 两套读数只要有一套非零就算出声了——`.dataPlayedBack` 只在整块播完时
    /// 回调一次，1.5 秒的窗口正好卡在边界上时会读成 0。
    func testEitherFrameCounterIsEnoughToProveSoundCameOut() {
        let byCallback = CallSelfTestPlayback(playedFrames: 12_000)
        let byRenderTime = CallSelfTestPlayback(renderTimeFrames: 11_800)
        XCTAssertTrue(byCallback.soundedOut)
        XCTAssertTrue(byRenderTime.soundedOut)
        XCTAssertFalse(CallSelfTestPlayback(scheduledFrames: 12_000).soundedOut)
    }

    /// C 没有 `playerTime` 那个读数，但多一个 `isPlaying` 的中途采样——
    /// `play()` 返回 true 之后当场就停掉是真会发生的。
    func testProbeCReportsIsPlayingAndSkipsThePlayerTimeReading() {
        let result = CallSelfTestResult(
            probe: .c, startedAt: "00:00:01.000",
            playback: CallSelfTestPlayback(
                scheduledFrames: 12_000, playedFrames: 6_000, isPlayingMidway: true
            )
        )
        let line = result.logLine()
        XCTAssertTrue(line.contains("中途 isPlaying=true"))
        XCTAssertFalse(line.contains("playerTime"), "C 走的不是 AVAudioPlayerNode，没有这个读数")
    }

    /// 抛了错也要照样把帧数打出来——「抛错了」和「没抛错但一帧没出去」
    /// 是两种完全不同的病。
    func testAThrownErrorIsAppendedInsteadOfReplacingTheNumbers() {
        let result = CallSelfTestResult(
            probe: .b, startedAt: "00:00:02.000",
            playback: CallSelfTestPlayback(scheduledFrames: 12_000, error: "domain=X code=1「炸了」")
        )
        let line = result.logLine()
        XCTAssertTrue(line.contains("排进 12000 帧"))
        XCTAssertTrue(line.contains("抛错 domain=X code=1"))
    }

    // ── 判读表 ──────────────────────────────────────

    /// 三条路的出声组合各对应一个**可执行的**下一步。这一行会被直接打进
    /// 日志，读日志的人不用自己推。
    func testTheFourConclusionsAreDistinctAndEachNamesANextStep() {
        let onlyC = CallSelfTestConclusion.read(a: false, b: false, c: true)
        XCTAssertTrue(onlyC.contains("AVAudioPlayer"))

        let bWorks = CallSelfTestConclusion.read(a: false, b: true, c: true)
        XCTAssertTrue(bWorks.contains("didActivate"))

        let aWorks = CallSelfTestConclusion.read(a: true, b: true, c: true)
        XCTAssertTrue(aWorks.contains("本来就能播"))

        let allDead = CallSelfTestConclusion.read(a: false, b: false, c: false)
        XCTAssertTrue(allDead.contains("探针 D"))

        XCTAssertEqual(Set([onlyC, bWorks, aWorks, allDead]).count, 4)
    }

    /// A 通了就轮不到 B/C 说话：那说明播放路径本来是好的，病在别处。
    func testAWorkingProbeADominatesWhateverBAndCSay() {
        let expected = CallSelfTestConclusion.read(a: true, b: true, c: true)
        XCTAssertEqual(CallSelfTestConclusion.read(a: true, b: false, c: false), expected)
        XCTAssertEqual(CallSelfTestConclusion.read(a: true, b: false, c: true), expected)
    }

    // ── 开关和自检来电 ──────────────────────────────

    /// 自检来电的 `task_id` 必须一眼认得出来：认不出的话
    /// `report_accept` / `report_decline` 会带着一个服务端不认识的 id 发上去，
    /// 而那条超时闹钟会在自检跑到一半时把电话收掉。
    func testSelfTestTaskIDsAreRecognisableSoTheyNeverReachTheGateway() {
        XCTAssertTrue(CallSelfTest.isSelfTestTask(CallSelfTest.taskPrefix + "AB12CD34"))
        XCTAssertFalse(CallSelfTest.isSelfTestTask("158cb1eb42ee"))
        XCTAssertFalse(CallSelfTest.isSelfTestTask(""))
    }

    /// 四个锚点（answer 收到 / 配置完成 / fulfill 完成 / didActivate 到达）
    /// 的先后差常常只有几毫秒，秒级精度看不出来。
    func testTheTimestampHasMillisecondResolution() {
        let stamp = CallSelfTest.stamp()
        XCTAssertNotNil(
            stamp.range(of: #"^\d{2}:\d{2}:\d{2}\.\d{3}$"#, options: .regularExpression),
            "锚点时间戳必须是 HH:mm:ss.SSS，拿到的是 \(stamp)"
        )
    }
}

/// 「只测探针 A」模式（第八轮）。
///
/// **为什么又加一轮诊断而不是直接修**：上一轮三段音（A 440 / B 660 / C 880）
/// 连着响，用户听完的原话是「只响了两声，我感觉 A 并没有响啊」——"感觉"两个
/// 字说明那次真机往返没换回一个确定的答案，他没法排除自己错过了第一声。这一
/// 轮把被测对象砍到只剩 A、拉长到 3 秒，末尾用**已经被真机证明能出声**的那条
/// 路补一声短促的收尾标记音，于是听感只剩两种、没有第三种。
///
/// 这个类钉的就是那个「两种、没有第三种」：计划的构成、时长、间隔，以及
/// 二选一的判据。
final class CallSelfTestAOnlyTests: XCTestCase {

    // ── 计划的构成 ──────────────────────────────────

    /// 只测 A：**A，然后一声收尾标记音**。多一条 B 或者常规的 C，用户就又
    /// 分不清自己听到的是第几声了——那正是这一轮要消掉的那个不确定。
    func testTheAOnlyPlanIsProbeAThenTheMarkAndNothingElse() {
        let plan = CallSelfTestPlan(aOnly: true)
        XCTAssertEqual(plan.steps, [.a, .mark])
        XCTAssertFalse(plan.steps.contains(.b), "B 不跑")
        XCTAssertFalse(plan.steps.contains(.c), "常规的 C 不跑（标记音走的是同一条路，但它不是探针）")
        XCTAssertFalse(plan.steps.contains(.d), "D 跑在接听那一刻，从来不归这个状态机推")
    }

    /// 三样时长间隔一个都不能错：A 3 秒、停 0.5 秒、标记音 0.4 秒。
    func testTheAOnlyPlanStretchesAAndEndsWithAShortMark() {
        var plan = CallSelfTestPlan(aOnly: true)

        let first = plan.advance()
        XCTAssertEqual(first?.probe, .a)
        XCTAssertEqual(first?.delay, 0, "didActivate 刚到，就是该立刻开播")
        XCTAssertEqual(first?.seconds, 3, "A 拉长到 3 秒，短了用户没法确定自己听没听见")

        let second = plan.advance()
        XCTAssertEqual(second?.probe, .mark)
        XCTAssertEqual(second?.delay, 0.5, "中间那 0.5 秒静默是「两声」而不是「一声」的分界")
        XCTAssertEqual(second?.seconds, 0.4, "标记音短促，和 A 那声长鸣听感上完全两样")

        XCTAssertTrue(plan.isFinished)
        XCTAssertNil(plan.advance(), "跑完就得停住，不然通话里会一直响")
    }

    /// A 那声必须明显比默认模式长——「听漏了」这个可能性就是这一轮要排除的。
    func testTheAOnlyProbeIsLongerThanTheDefaultOne() {
        XCTAssertGreaterThan(CallSelfTestPlan.aOnlyProbeSeconds, CallSelfTestPlan.probeSeconds)
        XCTAssertGreaterThan(CallSelfTestPlan.aOnlyGapSeconds, CallSelfTestPlan.gapSeconds)
        XCTAssertLessThan(CallSelfTestPlan.markSeconds, CallSelfTestPlan.aOnlyProbeSeconds)
    }

    /// **关掉这个开关，行为必须和 cb52311 逐字一样**。默认模式是这一轮唯一
    /// 不许动的东西：动了的话，上一轮那次真机结果就不再能拿来对照。
    func testTheDefaultPlanIsExactlyWhatItWasBeforeThisRound() {
        var plan = CallSelfTestPlan()
        XCTAssertFalse(plan.aOnly)
        XCTAssertEqual(plan.steps, [.a, .b, .c])
        for expected in [CallSelfTestProbe.a, .b, .c] {
            let step = plan.advance()
            XCTAssertEqual(step?.probe, expected)
            XCTAssertEqual(step?.seconds, CallSelfTestPlan.probeSeconds)
        }
        XCTAssertNil(plan.advance())
    }

    /// 时长表本身也钉一遍：默认模式下每一步都是 1.5 秒，跟探针是谁无关。
    func testTheSecondsTableFollowsTheMode() {
        XCTAssertEqual(CallSelfTestPlan.seconds(for: .a, aOnly: false), 1.5)
        XCTAssertEqual(CallSelfTestPlan.seconds(for: .c, aOnly: false), 1.5)
        XCTAssertEqual(CallSelfTestPlan.seconds(for: .a, aOnly: true), 3)
        XCTAssertEqual(CallSelfTestPlan.seconds(for: .mark, aOnly: true), 0.4)
    }

    /// A 那声 3 秒的长鸣，在 8k 上就是 24000 帧。日志里「排进多少帧」对不上
    /// 这个数，说明波形那一步就已经出问题了，后面的读数都不用看。
    func testTheThreeSecondToneIsTwentyFourThousandFrames() {
        let samples = CallSelfTestTone.float32(
            frequency: 440, sampleRate: CallSelfTestPlan.sampleRate,
            seconds: CallSelfTestPlan.aOnlyProbeSeconds
        )
        XCTAssertEqual(samples.count, 24_000)
        let mark = CallSelfTestTone.int16(
            frequency: 880, sampleRate: CallSelfTestPlan.sampleRate,
            seconds: CallSelfTestPlan.markSeconds
        )
        XCTAssertEqual(mark.count, 3_200)
    }

    // ── 收尾标记音是什么、不是什么 ──────────────────

    /// 标记音和探针 C **同频**：它走的本来就是 C 那条路，换个音就等于换了
    /// 一件被验的事。但它不叫「探针」——它证明的是自检跑完了，不是某条路通了。
    func testTheMarkRidesTheProvenPathAndIsNotCalledAProbe() {
        XCTAssertEqual(CallSelfTestProbe.mark.frequency, CallSelfTestProbe.c.frequency)
        XCTAssertEqual(CallSelfTestProbe.mark.label, "收尾标记音")
        XCTAssertEqual(CallSelfTestProbe.a.label, "探针 A")
        XCTAssertTrue(CallSelfTestProbe.mark.what.contains("AVAudioPlayer"))
    }

    /// 标记音那一行要能自己站住：排进 / 播出帧数 + 中途 `isPlaying`。
    /// 连它都哑了，我们立刻知道是整场自检没跑起来，而不是 A 的问题。
    func testTheMarkLineCarriesItsOwnNumbersAndSkipsThePlayerTimeReading() {
        let line = CallSelfTestResult(
            probe: .mark, startedAt: "12:00:00.000",
            playback: CallSelfTestPlayback(
                scheduledFrames: 3_200, playedFrames: 3_100, isPlayingMidway: true
            )
        ).logLine()
        XCTAssertTrue(line.contains("收尾标记音"))
        XCTAssertFalse(line.contains("探针 MARK"))
        XCTAssertTrue(line.contains("排进 3200 帧"))
        XCTAssertTrue(line.contains("硬件实际播出 3100 帧"))
        XCTAssertTrue(line.contains("中途 isPlaying=true"))
        XCTAssertFalse(line.contains("playerTime"), "它走的是 AVAudioPlayer，没有这个读数")
    }

    // ── A 那一行的信息量 ────────────────────────────

    /// A 这次是主角，它那一行必须把两头的引擎/节点状态都带上：
    /// 「引擎在跑但节点没播」和「两个都在、就是一帧没出去」是两种不同的病。
    func testTheProbeALineCarriesEngineAndPlayerStateOnBothSides() {
        let line = CallSelfTestResult(
            probe: .a, startedAt: "12:00:00.000",
            playback: CallSelfTestPlayback(
                scheduledFrames: 24_000,
                engineRunningBefore: false, playerPlayingBefore: false,
                engineRunningAfter: true, playerPlayingAfter: true
            )
        ).logLine()
        XCTAssertTrue(line.contains("播放前 engine.isRunning=false player.isPlaying=false"))
        XCTAssertTrue(line.contains("播放后 engine.isRunning=true player.isPlaying=true"))
        XCTAssertTrue(line.contains("一帧都没出去"))
    }

    /// 没读到这几项的时候（B、C、标记音）不许打空字段——真机日志里一行
    /// `engine.isRunning=nil` 只会让人以为读到了个假值。
    func testTheStateFieldsStayOutOfTheLineWhenNobodyReadThem() {
        let line = CallSelfTestResult(
            probe: .b, startedAt: "12:00:00.000",
            playback: CallSelfTestPlayback(scheduledFrames: 12_000, playedFrames: 12_000)
        ).logLine()
        XCTAssertFalse(line.contains("播放前"))
        XCTAssertFalse(line.contains("播放后"))
    }

    // ── 引擎身份 ────────────────────────────────────

    /// 「这台引擎的身份」那一行。**四项缺一不可**，每一项都直接决定下一步
    /// 怎么修：第几代实例 / 是哪一个实例 / 是不是纯播放引擎 / 采集在走哪条路。
    func testTheEngineIdentityLineNamesTheInstanceAndItsBirthOrder() {
        let line = CallSelfTestEngineIdentity(
            generation: 3, objectID: "600001a2b3c4", pure: true,
            createdAt: "12:00:00.100", secondsBeforeActivation: 4.25,
            captureRoute: "AVCaptureSession 兜底"
        ).logLine()
        XCTAssertTrue(line.contains("第 3 代实例"))
        XCTAssertTrue(line.contains("0x600001a2b3c4"))
        XCTAssertTrue(line.contains("纯播放引擎=true"))
        XCTAssertTrue(line.contains("12:00:00.100"))
        XCTAssertTrue(line.contains("didActivate 之前 4.250 秒"), "早于会话激活出生 = B 那个假设的前提")
        XCTAssertTrue(line.contains("AVCaptureSession 兜底"))
    }

    /// 晚于 `didActivate` 出生要说成「之后」。**这一项读反了，整轮结论就反了**
    /// ——探针 A 和探针 B 的唯一差别就是这个先后。
    func testAnEngineBornAfterActivationIsSaidSoInWords() {
        let identity = CallSelfTestEngineIdentity(
            generation: 1, objectID: "abc", pure: false,
            createdAt: "12:00:05.000", secondsBeforeActivation: -0.5,
            captureRoute: "AVAudioEngine 的 tap"
        )
        XCTAssertFalse(identity.bornBeforeActivation)
        XCTAssertTrue(identity.logLine().contains("didActivate 之后 0.500 秒"))
    }

    // ── 二选一的判据 ────────────────────────────────

    /// 用户耳朵能给的两种答案，日志里各对应一条**可执行的**下一步。
    func testTheTwoWayConclusionMatchesWhatTheEarHears() {
        // 听到「长鸣 → 滴」
        let bothSounded = CallSelfTestConclusion.readAOnly(a: true, mark: true)
        XCTAssertTrue(bothSounded.contains("本来就能播"))
        // 只听到「滴」
        let onlyMark = CallSelfTestConclusion.readAOnly(a: false, mark: true)
        XCTAssertTrue(onlyMark.contains("didActivate"))
        XCTAssertTrue(onlyMark.contains("cb52311"), "结论要指名它印证的是哪一轮的推断")

        XCTAssertNotEqual(bothSounded, onlyMark)
    }

    /// 连标记音都哑了 = 整场自检没跑起来。**这时候绝不能说「A 是哑的」**
    /// ——那正是上一轮那个"感觉"的来源，这一轮的全部意义就是把它挡掉。
    func testASilentMarkMeansTheWholeRunNeverHappenedNotThatAIsDead() {
        let nothing = CallSelfTestConclusion.readAOnly(a: false, mark: false)
        XCTAssertTrue(nothing.contains("不能据此判 A"))
        XCTAssertTrue(nothing.contains("系统音量"))

        let onlyA = CallSelfTestConclusion.readAOnly(a: true, mark: false)
        XCTAssertTrue(onlyA.contains("矛盾"), "A 响而已证明能出声的那条路哑了，先别信，去核对")

        let all = [
            CallSelfTestConclusion.readAOnly(a: true, mark: true),
            CallSelfTestConclusion.readAOnly(a: false, mark: true),
            onlyA, nothing,
        ]
        XCTAssertEqual(Set(all).count, 4, "四种组合各说各的，不能有两种撞成同一句")
    }

    // ── 开关 ────────────────────────────────────────

    /// 从属开关得有自己的键，而且**默认关**：默认开的话，用户下次做常规
    /// 三选一自检时会拿到一个只测 A 的结果，还以为 B/C 哑了。
    func testTheAOnlySwitchHasItsOwnKeyAndDefaultsOff() {
        XCTAssertNotEqual(CallSelfTest.aOnlyKey, CallSelfTest.key)
        let defaults = UserDefaults.standard
        defaults.removeObject(forKey: CallSelfTest.aOnlyKey)
        XCTAssertFalse(CallSelfTest.isAOnly)
        defaults.set(true, forKey: CallSelfTest.aOnlyKey)
        XCTAssertTrue(CallSelfTest.isAOnly)
        defaults.removeObject(forKey: CallSelfTest.aOnlyKey)
    }
}

/// Mac 网关控制台（2026-09-16）：状态帧的编解码、连接时长的措辞、退出码到
/// 状态的映射，以及最要紧的那一条——**「我主动重启」和「它自己崩了」怎么分**。
///
/// 为什么这几样值得单测：它们全是「错了也不报错，只是从此显示错的」那一类。
/// 退出码判错 = 永远显示「已停止」；状态机漏一档 = 用户按完重启看见一条
/// 和崩溃一模一样的红横幅；时长算错 = 一条刚连上的连接显示「连了 -3 小时」。
final class GatewayConsoleTests: XCTestCase {

    // ── 帧 ────────────────────────────────────────────

    func testStatusRequestIsJustATypeField() throws {
        // 服务端读的是 `elif kind == "status"`，除了 type 不看别的字段。
        XCTAssertEqual(try ClientFrame.status.jsonString(), #"{"type":"status"}"#)
    }

    func testDecodeStatusFrameIsFlatLikeReport() throws {
        let frame = ServerFrame.decode(#"""
        {"type":"status","count":2,"clients":[
          {"peer":"10.0.0.9:55123","agent_session_id":"s1","connected_seconds":95},
          {"peer":"10.0.0.9:55124","agent_session_id":null,"connected_seconds":8}]}
        """#)
        guard case .status(let status)? = frame else {
            return XCTFail("解不出 status：\(String(describing: frame))")
        }
        XCTAssertEqual(status.count, 2)
        XCTAssertEqual(status.clients.map(\.peer), ["10.0.0.9:55123", "10.0.0.9:55124"])
        XCTAssertEqual(status.clients[0].agentSessionID, "s1")
        // 停在列表页的连接 agent_session_id 是 null，不该炸、也不该变成 "null"
        XCTAssertEqual(status.clients[1].agentSessionID, "")
        XCTAssertEqual(status.clients[1].connectedSeconds, 8)
    }

    func testAGatewayWithNobodyOnItIsZeroNotAnError() throws {
        let frame = ServerFrame.decode(#"{"type":"status","count":0,"clients":[]}"#)
        guard case .status(let status)? = frame else { return XCTFail("解不出 status") }
        XCTAssertEqual(status.count, 0)
        XCTAssertEqual(status.summary, "没有客户端连着")
    }

    func testMissingFieldsDoNotSinkTheWholeFrame() {
        let status = GatewayStatus(json: [:])
        XCTAssertEqual(status.count, 0)
        XCTAssertTrue(status.clients.isEmpty)
        let peer = GatewayPeer(json: [:])
        XCTAssertEqual(peer.peer, "unknown")
        XCTAssertEqual(peer.connectedSeconds, 0)
    }

    func testCountComesFromTheServerNotTheArrayLength() {
        // 服务端数的是自己手上那个集合；clients 数组将来可能被截断。
        let status = GatewayStatus(json: [
            "count": .number(7),
            "clients": .array([.object(["peer": .string("a:1")])]),
        ])
        XCTAssertEqual(status.count, 7)
        XCTAssertEqual(status.clients.count, 1)
        XCTAssertEqual(status.summary, "7 个客户端连着")
    }

    func testTwoConnectionsFromOneDeviceKeepSeparateRows() {
        // 一部 iPhone 同时开两个 CallSession——真实发生过。IP 相同、端口不同，
        // 拿整个 `IP:port` 当 id 才不会把两行撞成一行。
        let first = GatewayPeer(peer: "100.101.102.103:55123")
        let second = GatewayPeer(peer: "100.101.102.103:55124")
        XCTAssertNotEqual(first.id, second.id)
    }

    // ── 连接时长 ──────────────────────────────────────

    func testDurationLabelGetsCoarserAsItGetsLonger() {
        func label(_ seconds: Int) -> String {
            GatewayPeer(peer: "p", connectedSeconds: seconds).durationLabel
        }
        XCTAssertEqual(label(0), "0 秒")
        XCTAssertEqual(label(59), "59 秒")
        XCTAssertEqual(label(60), "1 分")
        XCTAssertEqual(label(3599), "59 分")
        XCTAssertEqual(label(3600), "1 小时 0 分")
        XCTAssertEqual(label(9000), "2 小时 30 分")
    }

    func testANegativeDurationIsClampedNotShown() {
        XCTAssertEqual(GatewayPeer(peer: "p", connectedSeconds: -3).durationLabel, "0 秒")
    }

    // ── 退出码 → 状态 ─────────────────────────────────

    func testOnlyTheExitCodeDecidesTheState() {
        // `gatewayctl.sh` 打印的是「运行中（launchd，登录自启）」这类中文，
        // 脚本改一个字，任何字符串匹配都会**静默**失效。判据只能是退出码。
        XCTAssertEqual(GatewayConsole.run(forExitCode: 0), .running)
        XCTAssertEqual(GatewayConsole.run(forExitCode: 1), .stopped)
        XCTAssertEqual(GatewayConsole.run(forExitCode: 127), .stopped)
        // -1 是 `GatewayCtl` 自己给的：脚本压根没起来（路径填错了）。
        XCTAssertEqual(GatewayConsole.run(forExitCode: -1), .stopped)
    }

    func testAFreshConsoleIsUnknownNotStopped() {
        // 还没查过就说「已停止」，用户会以为网关挂了，然后去按一下本来不必按的启动。
        let console = GatewayConsole()
        XCTAssertEqual(console.run, .unknown)
        XCTAssertEqual(console.statusLabel, "网关：查询中…")
        XCTAssertNil(console.note)
    }

    // ── 「我主动重启」vs「它自己崩了」─────────────────

    func testACrashSaysNothingExtraSoTheRedBannerStands() {
        var console = GatewayConsole()
        console.observed(exitCode: 1)
        XCTAssertEqual(console.run, .stopped)
        XCTAssertEqual(console.statusLabel, "网关：已停止")
        // note 是 nil = 断线横幅照旧走那条红的「未连接网关」。
        XCTAssertNil(console.note)
    }

    func testMyOwnRestartSaysSoFromTheMomentIPressIt() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        XCTAssertTrue(console.begin(.restart))
        // 脚本还在跑、连接还没断——但横幅已经该改口了。
        XCTAssertEqual(console.note, "网关重启中，稍等")
        console.finished(exitCode: 0)
        XCTAssertEqual(console.note, "网关已重启，正在重新连接…")
        XCTAssertTrue(console.isWaitingForReconnect)
        console.reconnected()
        XCTAssertNil(console.note)
        XCTAssertTrue(console.isIdle)
    }

    func testAStatusQueryIsIgnoredWhileIAmRestartingIt() {
        // restart 中间必然有一段端口没人监听。照单全收的话，用户刚点完重启
        // 就看见「网关：已停止」，然后手贱再点一次启动。
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.restart)
        console.observed(exitCode: 1)
        XCTAssertEqual(console.run, .running, "脚本还在跑，这一查不算数")
        console.finished(exitCode: 0)
        console.observed(exitCode: 1)
        XCTAssertEqual(console.run, .running, "还在等重连，同样不算数")
        console.reconnected()
        console.observed(exitCode: 1)
        XCTAssertEqual(console.run, .stopped, "回到 idle，这一查才是权威的")
    }

    func testStopDoesNotWaitForAReconnect() {
        // 停了就是停了，没有什么连接会回来——挂在「正在重新连接…」上是错的。
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.stop)
        console.finished(exitCode: 0)
        XCTAssertFalse(console.isWaitingForReconnect)
        // 不等重连，但等一次新鲜的状态查询确认真停了（2026-10-05，开关回弹）。
        XCTAssertTrue(console.isConfirmingStop)
        console.observed(exitCode: 1, token: console.token)
        XCTAssertTrue(console.isIdle)
        XCTAssertEqual(console.run, .stopped)
        XCTAssertNil(console.note)
    }

    func testAFailedActionSaysWhyAndGoesBackToIdle() {
        var console = GatewayConsole()
        console.begin(.start)
        console.finished(exitCode: 1)
        XCTAssertTrue(console.isIdle)
        XCTAssertNil(console.note, "失败了就别再挂着「稍等」")
        // 2026-11-30：默认一句人话（什么没成、试什么）；退出码挪进诊断明细，照样说得出来。
        XCTAssertEqual(console.failure?.text, "网关没能打开。再拨一次开关试试，还不行就看看日志。")
        XCTAssertFalse(console.failure?.text.contains("退出码") ?? true, "默认那句不带退出码")
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("启动失败"))
        XCTAssertTrue((console.failure?.diagnostic ?? "").contains("1"), "退出码要说出来（诊断信息里），不然无从查起")
        XCTAssertEqual(console.failure?.log, .gateway)
    }

    func testASecondPressWhileBusyIsIgnored() {
        var console = GatewayConsole()
        XCTAssertTrue(console.begin(.restart))
        XCTAssertFalse(console.begin(.restart), "上一次还没跑完，第二下不该再 fork 一个 bash 出去")
        XCTAssertFalse(console.begin(.stop))
    }

    func testANewActionClearsTheLastFailure() {
        var console = GatewayConsole()
        console.begin(.start)
        console.finished(exitCode: 1)
        XCTAssertNotNil(console.failure)
        console.begin(.start)
        XCTAssertNil(console.failure, "重按一次，上一次的红字该先消失")
    }

    func testGivingUpWaitingEndsTheProgressAndSaysSo() {
        // 连接要是再也回不来，横幅会永远停在「正在重新连接…」——一个永远
        // 不结束的进度条比一条错误消息还糟。
        var console = GatewayConsole()
        console.begin(.restart)
        console.finished(exitCode: 0)
        console.gaveUpWaiting()
        XCTAssertTrue(console.isIdle)
        XCTAssertNil(console.note)
        XCTAssertTrue((console.failure?.text ?? "").contains("没能重新连上"))
        // **不改成 stopped**：网关可能好好跑着，连不上的原因在别处（地址、token）。
        XCTAssertEqual(console.run, .running)
    }

    func testReconnectingOnItsOwnIsNotMyRestartFinishing() {
        // 网关自己崩了、launchd 又把它拉起来、连接自己回来了——这不该被
        // 当成「我按的那次重启完成了」。
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.reconnected()
        XCTAssertTrue(console.isIdle)
        XCTAssertNil(console.failure)
        XCTAssertEqual(console.run, .running)
    }

    // ── 按钮 ──────────────────────────────────────────

    func testEveryButtonIsDeadWhileSomethingIsRunning() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        console.begin(.restart)
        XCTAssertFalse(console.canStart)
        XCTAssertFalse(console.canStop)
        XCTAssertFalse(console.isIdle)
    }

    func testStartIsPointlessWhenItIsAlreadyRunning() {
        var console = GatewayConsole()
        console.observed(exitCode: 0)
        XCTAssertFalse(console.canStart)
        XCTAssertTrue(console.canStop)
        console.observed(exitCode: 1)
        XCTAssertTrue(console.canStart)
        XCTAssertFalse(console.canStop)
    }

    func testBothButtonsLiveWhileTheStateIsUnknown() {
        // 还没查出来之前不该把用户的路堵死。
        let console = GatewayConsole()
        XCTAssertTrue(console.canStart)
        XCTAssertTrue(console.canStop)
    }

    func testTheActionNamesAreExactlyWhatTheScriptTakes() {
        // `gatewayctl.sh [start|stop|restart] ws`——拼错的话表现是退出码 1
        // 加一段 usage，看着和「网关没在跑」一模一样。
        XCTAssertEqual(
            GatewayConsole.Action.allCases.map(\.rawValue),
            ["start", "stop", "restart"]
        )
    }
}

// ── 空闲不占音频（2026-11-28）────────────────────────────────

/// 租约账本 / 对账 / 播报还租 / 麦克风申请的纯规则。真正动硬件的 `AudioIO.reconcile` 在 CI 上
/// 跑不起来（要麦克风和扬声器），所以每一条「什么时候该放」都在这里钉成纯函数。
final class AudioOwnershipTests: XCTestCase {
    func testStartsIdleAndNeedsNothing() {
        let o = AudioOwnership()
        XCTAssertTrue(o.isIdle(now: 0))
        XCTAssertEqual(o.phase, .idle)
        XCTAssertEqual(o.effectivePlan(now: 0), .none)
        XCTAssertNil(o.nextWake(now: 0))
    }

    func testTalkNeedsMicAndOutput() {
        var o = AudioOwnership()
        o.acquire(.talk)
        XCTAssertEqual(o.plan, AudioPlan(mic: true, output: true))
        XCTAssertEqual(o.phase, .talk)
        XCTAssertEqual(o.profile(now: 0), .voice)
    }

    func testPlaybackIsOutputOnlyAndNeverMic() {
        var o = AudioOwnership()
        o.acquire(.playback)
        XCTAssertEqual(o.plan, AudioPlan(mic: false, output: true))
        XCTAssertEqual(o.profile(now: 0), .speech)
    }

    func testDutyAloneIsSilentMixProfile() {
        var o = AudioOwnership()
        o.acquire(.duty)
        XCTAssertEqual(o.plan, AudioPlan(mic: false, output: true))
        XCTAssertEqual(o.profile(now: 0), .silent)
        o.acquire(.playback)
        XCTAssertEqual(o.profile(now: 0), .speech, "念一句话时要压低 / 暂停别人，比静音保活强")
    }

    func testReportCallHasNoMicButContinuousCallDoes() {
        var report = AudioOwnership()
        report.acquire(.call, mic: false)
        XCTAssertEqual(report.plan, AudioPlan(mic: false, output: true))
        XCTAssertEqual(report.profile(now: 0), .voice, "通话一律走 voice 档")
        var chat = AudioOwnership()
        chat.acquire(.call, mic: true)
        XCTAssertEqual(chat.plan, AudioPlan(mic: true, output: true))
        XCTAssertEqual(chat.phase, .call)
    }

    func testCallMicOnlyUpgrades() {
        var o = AudioOwnership()
        o.acquire(.call, mic: true)
        o.acquire(.call, mic: false)
        XCTAssertTrue(o.plan.mic, "后到的念播报来电不能把持续通话的麦克风冲掉")
    }

    func testPhasePriority() {
        var o = AudioOwnership()
        o.acquire(.duty); XCTAssertEqual(o.phase, .duty)
        o.acquire(.playback); XCTAssertEqual(o.phase, .playback)
        o.acquire(.talk); XCTAssertEqual(o.phase, .talk)
        o.acquire(.call); XCTAssertEqual(o.phase, .call)
    }

    func testReleasingTalkKeepsMicBrieflyThenIdle() {
        var o = AudioOwnership()
        o.acquire(.talk)
        o.release(.talk, now: 100)
        XCTAssertEqual(o.plan, .none)
        // 缓冲期内麦克风还在（松开又立刻按不用重新通电）。
        XCTAssertEqual(o.effectivePlan(now: 100.1), AudioPlan(mic: true, output: true))
        XCTAssertEqual(o.nextWake(now: 100.1) ?? 0, 100.3, accuracy: 0.0001)
        XCTAssertFalse(o.isIdle(now: 100.1))
        // 到期：空闲，别的什么都不再要。
        XCTAssertTrue(o.isIdle(now: 100.3))
        XCTAssertNil(o.nextWake(now: 100.3))
    }

    func testReacquireWithinLingerKeepsMicWithoutGap() {
        var o = AudioOwnership()
        o.acquire(.talk)
        o.release(.talk, now: 10)
        o.acquire(.talk)
        XCTAssertEqual(o.plan, AudioPlan(mic: true, output: true))
        XCTAssertEqual(o.phase, .talk)
    }

    func testPlaybackAndCallReleaseImmediately() {
        var o = AudioOwnership()
        o.acquire(.playback)
        o.release(.playback, now: 5)
        XCTAssertTrue(o.isIdle(now: 5), "播报的缓冲由 PlaybackLingerPolicy 管，账本不再叠一层")
        var c = AudioOwnership()
        c.acquire(.call, mic: true)
        c.release(.call, now: 5)
        XCTAssertTrue(c.isIdle(now: 5), "收线时会话已经在被系统收走，不留缓冲去和 CallKit 抢")
    }

    func testReleaseUnheldIsNoOp() {
        var o = AudioOwnership()
        o.release(.talk, now: 1)
        XCTAssertEqual(o, AudioOwnership())
    }

    func testTalkReleasedWhilePlaybackHeldDropsMicAfterLinger() {
        var o = AudioOwnership()
        o.acquire(.talk)
        o.acquire(.playback)
        o.release(.talk, now: 50)
        XCTAssertTrue(o.effectivePlan(now: 50.1).mic)
        let later = o.effectivePlan(now: 50.5)
        XCTAssertEqual(later, AudioPlan(mic: false, output: true), "回复还在播：只剩输出，橙点要灭")
        XCTAssertEqual(o.profile(now: 50.5), .speech)
        XCTAssertEqual(o.profile(now: 50.1), .voice, "缓冲期内档位不降，免得会话来回切")
    }

    func testBackgroundDutyOffMeansIdle() {
        var o = AudioOwnership()
        o.acquire(.duty)
        o.release(.duty, now: 3)
        XCTAssertTrue(o.isIdle(now: 3))
    }

    // ── 对账 ──

    func testReconcileDecisions() {
        let none = AudioPlan.none
        let out = AudioPlan(mic: false, output: true)
        let both = AudioPlan(mic: true, output: true)
        XCTAssertEqual(AudioReconcile.decide(applied: none, wanted: none), .keep)
        XCTAssertEqual(AudioReconcile.decide(applied: both, wanted: none), .teardown)
        XCTAssertEqual(AudioReconcile.decide(applied: out, wanted: none), .teardown)
        XCTAssertEqual(AudioReconcile.decide(applied: none, wanted: out), .acquire)
        XCTAssertEqual(AudioReconcile.decide(applied: none, wanted: both), .acquire)
        XCTAssertEqual(AudioReconcile.decide(applied: both, wanted: out), .dropMicKeepOutput)
        XCTAssertEqual(AudioReconcile.decide(applied: out, wanted: both), .acquireMic)
        XCTAssertEqual(AudioReconcile.decide(applied: both, wanted: both), .keep)
        XCTAssertEqual(AudioReconcile.decide(applied: out, wanted: out), .keep)
    }

    /// 系统打断结束 / 路由变化 / 回前台这些「自愈」入口在空闲时不许把硬件拉起来：
    /// 它们看的就是 `isIdle`，空账本必须是空闲。
    func testIdleLedgerForbidsSelfHealing() {
        let o = AudioOwnership()
        XCTAssertTrue(o.isIdle(now: 12345))
    }

    // ── 一句话的完整生命：租 → 播 → 还 → 空闲 ──

    func testSpeechLifecycle() {
        var o = AudioOwnership()
        var applied = AudioPlan.none
        func step(_ now: TimeInterval) -> AudioReconcile {
            let wanted = o.effectivePlan(now: now)
            let action = AudioReconcile.decide(applied: applied, wanted: wanted)
            applied = wanted
            return action
        }
        o.acquire(.playback)
        XCTAssertEqual(step(0), .acquire)
        XCTAssertEqual(step(1), .keep)
        o.release(.playback, now: 2)
        XCTAssertEqual(step(2), .teardown)
        XCTAssertEqual(applied, .none)
    }

    func testPushToTalkLifecycleWithReplyPlayback() {
        var o = AudioOwnership()
        var applied = AudioPlan.none
        func step(_ now: TimeInterval) -> AudioReconcile {
            let wanted = o.effectivePlan(now: now)
            let action = AudioReconcile.decide(applied: applied, wanted: wanted)
            applied = wanted
            return action
        }
        o.acquire(.talk)
        XCTAssertEqual(step(0), .acquire)
        o.release(.talk, now: 3)
        XCTAssertEqual(step(3.1), .keep, "缓冲期内不拆")
        XCTAssertEqual(step(3.4), .teardown, "话说完 0.3 秒后全放")
        o.acquire(.playback)
        XCTAssertEqual(step(5), .acquire, "回复来了只租输出")
        XCTAssertFalse(applied.mic)
        o.acquire(.talk)
        XCTAssertEqual(step(5.5), .acquireMic, "播放中按住说话（打断）：补上麦克风")
        o.release(.talk, now: 7)
        o.release(.playback, now: 7)
        XCTAssertEqual(step(7.5), .teardown)
    }
}

final class PlaybackLingerPolicyTests: XCTestCase {
    func testDoesNotReleaseWhileAudioQueued() {
        XCTAssertFalse(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: false, queuedBytes: 320, stashEmpty: true, sinceActivity: 99))
    }

    func testDoesNotReleaseWhileStashPending() {
        XCTAssertFalse(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: false, queuedBytes: 0, stashEmpty: false, sinceActivity: 99))
    }

    func testLingersBrieflyAfterQueueDrains() {
        XCTAssertFalse(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: false, queuedBytes: 0, stashEmpty: true, sinceActivity: 0.3))
        XCTAssertTrue(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: false, queuedBytes: 0, stashEmpty: true,
            sinceActivity: PlaybackLingerPolicy.linger))
    }

    func testOpenUtteranceHoldsThroughSynthesisGapsButNotForever() {
        XCTAssertFalse(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: true, queuedBytes: 0, stashEmpty: true, sinceActivity: 5))
        XCTAssertTrue(PlaybackLingerPolicy.mayRelease(
            utteranceOpen: true, queuedBytes: 0, stashEmpty: true,
            sinceActivity: PlaybackLingerPolicy.utteranceCap))
    }

    func testLingerIsBetweenHalfAndOneSecond() {
        XCTAssertGreaterThanOrEqual(PlaybackLingerPolicy.linger, 0.5)
        XCTAssertLessThanOrEqual(PlaybackLingerPolicy.linger, 1.0)
    }
}

final class MicAcquirePolicyTests: XCTestCase {
    func testIdleMicCountsAsUsableSoButtonStaysEnabled() {
        XCTAssertTrue(MicAcquirePolicy.usable(captureAlive: false, micWanted: false, failed: false))
    }

    func testWantedButDeadIsNotUsable() {
        XCTAssertFalse(MicAcquirePolicy.usable(captureAlive: false, micWanted: true, failed: false))
    }

    func testFailureStaysLoudEvenAfterLeaseReturned() {
        XCTAssertFalse(MicAcquirePolicy.usable(captureAlive: false, micWanted: false, failed: true))
    }

    func testAliveIsAlwaysUsable() {
        XCTAssertTrue(MicAcquirePolicy.usable(captureAlive: true, micWanted: true, failed: true))
    }

    func testBannerDoesNotFlashWhileAcquiring() {
        XCTAssertTrue(MicAcquirePolicy.bannerAlive(usable: false, preparing: true))
        XCTAssertFalse(MicAcquirePolicy.bannerAlive(usable: false, preparing: false))
    }

    func testPreparingButtonStaysPressableAndSaysPreparing() {
        let state = CallButtons.talkButton(
            inCall: false, agent: .idle, isTalking: false, canTalk: false, authorized: true, preparing: true
        )
        XCTAssertTrue(state.enabled, "手指还按着，按钮一灰手势会被系统取消")
        XCTAssertEqual(state.tint, .talking)
        XCTAssertFalse(state.interrupts)
        // 就绪之后（isTalking）回到「松开结束」。
        let live = CallButtons.talkButton(
            inCall: false, agent: .idle, isTalking: true, canTalk: true, authorized: true, preparing: true
        )
        XCTAssertEqual(live.tint, .talking)
        XCTAssertNotEqual(live.label, state.label)
    }

    func testTimeoutIsLongerThanTheInputRetryWindow() {
        // 0Hz 那台机器：换两次实例 + 兜底采集，最长约 5 秒。
        XCTAssertGreaterThan(MicAcquirePolicy.timeout, 5)
    }
}
