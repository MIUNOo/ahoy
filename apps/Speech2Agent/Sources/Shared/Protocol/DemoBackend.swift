// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 演示模式的「假 Mac」（2026-12-09，App Review 2.1 / 4.2）──────────────────
//
// 没有 Mac 也能把 iPhone App 走一遍：会话列表、会话页、看 diff、批准、新建会话、按住说话，
// 以及最要紧的那一下——agent 干完活把电话打回来。对面不是网关，是这里的一份脚本：
// **吃 App 发出去的 `ClientFrame`，吐网关会回的那些帧**（JSON 对象，和真网关同一个形状，
// 由 `ServerFrame.decode(type:root:)` 解，走的是 App 里同一条 `handle(frame)`）。
//
// 纯值、没有时钟、没有线程：要等的事以 `DemoEffect.timer` 交给外面（`Support/DemoDriver.swift`），
// 到点了外面调 `fire(_:now:)`。单测直接喂帧、手动触发闹钟。
//
// **内容全是虚构的**：项目叫 acme-web / acme-api / acme-docs，路径是 `~/Projects/acme-*`，
// 没有真名、真主机、真密钥。演示期间什么都不出手机（没有连接、没有推送登记），
// 所以也不需要「同意并连接」那一页。
//
// 这里的项目列表是假的、只在手机里：它碰不到任何一台真 Mac 的「允许的文件夹」，
// 申请访问（`project_access_request`）一律回「演示里用不到」。

/// 脚本里每一段等多久。单测里可以全改成别的数（闹钟反正是手动触发的）。
struct DemoTiming: Equatable, Sendable {
    /// 干活时两步之间隔多久。
    var workStep: TimeInterval = 2.2
    /// 说完指令到回拨（来电）隔多久。
    var callback: TimeInterval = 9
    /// 点了「让 agent 现在回拨」到来电隔多久（留出锁屏 / 退后台的时间）。
    var callNow: TimeInterval = 4
    /// 批准之后到「推上去了」那几行隔多久。
    var followUp: TimeInterval = 1.5
    /// 一句话发下去（`say`）多久没等到手机的回执就当它念完了。
    var sayTimeout: TimeInterval = 25
}

/// 要外面定的闹钟。同一个值再排一次 = 换掉上一个。
enum DemoTimer: Hashable, Sendable {
    case work(sessionID: String, step: Int)
    case callback(sessionID: String)
    case followUp(sessionID: String)
    case sayTimeout(speechID: String)
}

enum DemoEffect: Equatable, Sendable {
    /// 发给 App 的一帧（网关帧的 JSON 对象，带 `type`）。
    case frame([String: JSONValue])
    case timer(DemoTimer, after: TimeInterval)
    case cancel(DemoTimer)
}

struct DemoBackend: Sendable {
    static let capabilities = ["client_asr", "client_tts", "projects", "lang_en", "mute"]
    /// 等批准的那条命令。
    static let pushCommand = "git push origin fix/login-flaky"
    static let diffID = "demo-diff-login"
    static let apiDiffID = "demo-diff-ratelimit"

    struct Pending: Equatable, Sendable {
        var requestID: String
        var taskID: String
        var toolUseID: String
    }

    struct Session: Equatable, Sendable {
        var id: String
        var title: String
        var workdir: String
        var status = "idle"
        var pinned = false
        var archived = false
        var unread = 0
        var provider = "claude"
        var model: String?
        var effort: String?
        var lastActive: Date
        /// transcript 事件（`event` 对象）。seq = 下标 + 1。
        var events: [[String: JSONValue]] = []
        var pending: Pending?
        var taskID = ""
    }

    private(set) var language: AppLanguage
    var timing: DemoTiming
    private(set) var sessions: [Session] = []
    private(set) var boundID: String?
    private(set) var inCall = false
    private(set) var clientASR = false
    private(set) var autoApprove = false
    /// 正在响、还没接的回拨：task_id → session_id。
    private(set) var ringing: [String: String] = [:]
    private var favorites: Set<String> = []
    private var counter = 0
    private var speaking: (id: String, text: String)?
    private var sayQueue: [String] = []
    private var lastSaid = ""

    init(language: AppLanguage, now: Date, timing: DemoTiming = DemoTiming()) {
        self.language = language
        self.timing = timing
        seed(now: now)
    }

    // ── 进来的帧 ──────────────────────────────────────

    mutating func handle(_ frame: ClientFrame, now: Date) -> [DemoEffect] {
        var out: [DemoEffect] = []
        switch frame {
        case .hello(_, _, _, _, let asr, _, let lang, _, _, _, _):
            if let lang { language = AppLanguage.fromWire(lang) }
            clientASR = asr == "client"
            out.append(.frame([
                "type": .string("capabilities"),
                "capabilities": .array(Self.capabilities.map(JSONValue.string)),
                "server": .object([
                    "version": .string("demo"), "build": .string("0"),
                    "protocol": .number(Double(ProtocolVersion.current)), "min_client_protocol": .number(1),
                ]),
            ]))
            out.append(.frame(["type": .string("language"), "lang": .string(language.wire), "client_speech_required": .bool(false)]))
            // 播报一律手机自己合成（系统语音）：演示里没有 Mac 替它合成。
            out.append(.frame(["type": .string("tts_mode"), "mode": .string("client")]))
            if clientASR { out.append(.frame(["type": .string("asr_mode"), "mode": .string("client")])) }
            out.append(.frame(["type": .string("auto_state"), "enabled": .bool(autoApprove)]))
            out.append(sessionListFrame())
        case .providersFetch:
            out.append(.frame(providersFrame()))
        case .modelsFetch(let provider):
            out.append(.frame(modelsFrame(provider: provider)))
        case .projectsFetch:
            out.append(.frame(projectsFrame(now: now)))
        case .projectFavorite(let id, let on):
            if on { favorites.insert(id) } else { favorites.remove(id) }
            out.append(.frame(projectsFrame(now: now)))
        case .projectAccessRequest:
            out.append(.frame([
                "type": .string("error"), "code": .string("access_demo"),
                "message": .string(t("演示里用不到申请：示例项目都已经允许了。", "Nothing to request in the demo: the sample projects are already allowed.")),
            ]))
        case .sessionOpen(let sessionID, let afterSeq, let workdir, let provider, let model, let effort, let projectID):
            out += open(sessionID: sessionID, afterSeq: afterSeq, workdir: workdir, provider: provider,
                        model: model, effort: effort, projectID: projectID, now: now)
        case .sessionClose:
            boundID = nil
        case .viewing:
            break
        case .reportsSeen(let sessionID, _):
            if let i = index(sessionID), sessions[i].unread > 0 {
                sessions[i].unread = 0
                out.append(sessionEvent(i, bound: false))
            }
        case .permission(let requestID, let decision):
            if let i = sessions.firstIndex(where: { $0.pending?.requestID == requestID }) {
                out += decide(i, allow: decision != .deny, now: now)
            }
        case .answer:
            break
        case .hotkey(let key):
            out += hotkey(key, now: now)
        case .talkStart:
            // 用户开口了：排着没念的不念了（手机自己会停掉正在念的那句，并回 `say_ack aborted`）。
            sayQueue.removeAll()
        case .talkInterrupt:
            sayQueue.removeAll()
            if let i = boundIndex { out += interrupt(i, now: now) }
        case .talkEnd:
            // 手机用不了本机识别时，音频本该送到 Mac 去识别；演示里没有 Mac，按一句示例指令算。
            if !clientASR {
                let text = t("修一下登录测试", "Fix the flaky login test")
                out.append(.frame(["type": .string("asr_final"), "text": .string(text)]))
                out += instruct(text, now: now)
            }
        case .talkEndForced, .utteranceStart:
            break
        case .transcript(_, let text, let final, _):
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if final, !trimmed.isEmpty { out += instruct(trimmed, now: now) }
        case .asrMode(let client):
            clientASR = client
            out.append(.frame(["type": .string("asr_mode"), "mode": .string(client ? "client" : "server")]))
        case .ttsMode:
            out.append(.frame(["type": .string("tts_mode"), "mode": .string("client")]))
        case .sayAck(let ack):
            if ack.event != .started, speaking?.id == ack.speechID { out += finishSpeech() }
        case .reportAccept(let taskID, _):
            out += accept(taskID: taskID, now: now)
        case .reportDecline(let taskID, _):
            ringing[taskID] = nil
        case .callStart(let greet):
            inCall = true
            out.append(callState(active: true, phase: "listening"))
            if greet {
                // 通话里的话靠手机本机识别；用不了的话（系统低于 iOS 26、模型没装好）演示里听不到人说话，照实说。
                out += say(clientASR
                    ? t("我在。直接说要做什么，或者按 3 听进度。", "I'm here. Tell me what to do, or press 3 for a status update.")
                    : t("我在。这台 iPhone 现在用不了本机识别，演示的通话里听不到你说话。可以按 3 听进度，或者挂断后点「让 agent 现在回拨」。",
                        "I'm here. On-device speech recognition isn't available on this iPhone right now, so the demo can't hear you during a call. Press 3 for a status update, or hang up and tap Have the agent call me now."))
            }
        case .callEnd:
            inCall = false
            sayQueue.removeAll()
            if speaking != nil { out += finishSpeech() }
            out.append(callState(active: false, phase: "listening"))
        case .diffFetch(let diffID, let sessionID):
            out.append(.frame(diffFrame(diffID: diffID, sessionID: sessionID)))
        case .sessionModel(let sessionID, let model, let effort):
            guard let i = index(sessionID) else { break }
            sessions[i].model = model
            sessions[i].effort = effort
            out.append(.frame([
                "type": .string("session_op"), "op": .string("model"), "session_id": .string(sessionID),
                "ok": .bool(true), "session": .object(sessionJSON(sessions[i])),
            ]))
        case .sessionOp(let op, let sessionID):
            guard let i = index(sessionID) else { break }
            switch op {
            case .pin: sessions[i].pinned = true
            case .unpin: sessions[i].pinned = false
            case .archive: sessions[i].archived = true
            case .unarchive: sessions[i].archived = false
            }
            out.append(.frame([
                "type": .string("session_op"), "op": .string(op.wire), "session_id": .string(sessionID),
                "ok": .bool(true), "session": .object(sessionJSON(sessions[i])),
            ]))
        case .setLanguage(let lang):
            language = AppLanguage.fromWire(lang)
            out.append(.frame(["type": .string("language"), "lang": .string(language.wire), "client_speech_required": .bool(false)]))
        case .mute, .status, .imageUpload, .imageDiscard, .imageFetch, .presence, .pushRegister, .pushUnregister,
             .ringing, .pushTest, .bye:
            break
        }
        return out
    }

    /// 闹钟到点了。
    mutating func fire(_ timer: DemoTimer, now: Date) -> [DemoEffect] {
        switch timer {
        case .work(let sessionID, let step):
            guard let i = index(sessionID), sessions[i].status == "running" else { return [] }
            var out = append(i, workEvents(step: step, taskID: sessions[i].taskID), now: now)
            if step + 1 < Self.workSteps {
                out.append(.timer(.work(sessionID: sessionID, step: step + 1), after: timing.workStep))
            }
            return out
        case .callback(let sessionID):
            guard let i = index(sessionID) else { return [] }
            return callBack(i, now: now)
        case .followUp(let sessionID):
            guard let i = index(sessionID), sessions[i].status == "running" else { return [] }
            return pushed(i, now: now)
        case .sayTimeout(let speechID):
            guard speaking?.id == speechID else { return [] }
            return finishSpeech(cancelTimer: false)
        }
    }

    /// 会话页上「让 agent 现在回拨」：几秒后来电。这个会话没有在等批准的事，就先补一件。
    mutating func callNow(sessionID: String?, now: Date) -> [DemoEffect] {
        guard let i = sessionID.flatMap(index) ?? boundIndex ?? sessions.indices.first else { return [] }
        var out: [DemoEffect] = []
        if sessions[i].pending == nil {
            // 正在干的活停掉，直接跳到「干完了，等你批准」那一步。
            out += cancelWork(sessions[i].id)
            if sessions[i].taskID.isEmpty || sessions[i].status == "idle" { sessions[i].taskID = nextID("demo-task") }
            sessions[i].status = "running"
            out += append(i, [
                event("assistant_text", taskID: sessions[i].taskID,
                      ["text": .string(t("（演示）我这就给你打电话。", "(Demo) I'll call you now."))]),
            ], now: now)
        }
        out.append(.timer(.callback(sessionID: sessions[i].id), after: timing.callNow))
        return out
    }

    // ── 查询（给驱动和界面用）─────────────────────────────

    func session(_ id: String) -> Session? { sessions.first { $0.id == id } }

    var isSpeaking: Bool { speaking != nil }

    // ── 脚本 ─────────────────────────────────────────

    static let workSteps = 3

    private func t(_ zh: String, _ en: String) -> String { language == .en ? en : zh }

    private mutating func nextID(_ prefix: String) -> String {
        counter += 1
        return "\(prefix)-\(counter)"
    }

    private func index(_ id: String) -> Int? { sessions.firstIndex { $0.id == id } }

    private var boundIndex: Int? { boundID.flatMap(index) }

    private mutating func seed(now: Date) {
        // 1. 等你批准：修登录测试，最后要推分支。
        var web = Session(id: "demo-web", title: t("修复登录测试偶发失败", "Fix flaky login test"),
                          workdir: "~/Projects/acme-web", lastActive: now.addingTimeInterval(-120))
        web.taskID = "demo-task-web"
        web.events = [
            event("user_instruction", taskID: web.taskID, ["text": .string(
                t("登录那个测试老是偶发失败，帮我修一下，修好了推上去。", "The login test keeps failing at random. Fix it and push the branch."))]),
        ]
        for step in 0..<Self.workSteps { web.events += workEvents(step: step, taskID: web.taskID) }
        web.events += finishedEvents(taskID: web.taskID, toolUseID: "demo-tu-web-push")
        web.pending = Pending(requestID: "demo-req-web", taskID: web.taskID, toolUseID: "demo-tu-web-push")
        web.status = "waiting"
        web.model = "sonnet"

        // 2. 干完了，汇报还没看。
        var api = Session(id: "demo-api", title: t("给 /orders 加限流", "Add rate limiting to /orders"),
                          workdir: "~/Projects/acme-api", lastActive: now.addingTimeInterval(-25 * 60))
        api.taskID = "demo-task-api"
        api.unread = 1
        api.model = "sonnet"
        api.events = [
            event("user_instruction", taskID: api.taskID, ["text": .string(
                t("给 /orders 接口加上限流，每个 key 每分钟 60 次。", "Add rate limiting to the /orders endpoint: 60 requests per minute per API key."))]),
            event("assistant_text", taskID: api.taskID, ["text": .string(
                t("我加一个限流中间件，挂到 /orders 的路由上，再补一条测试。", "I'll add a rate-limit middleware, attach it to the /orders routes, and cover it with a test."))]),
            event("tool_use", taskID: api.taskID, [
                "name": .string("Write"), "tool_use_id": .string("demo-tu-api-1"),
                "input": .object(["file_path": .string("src/middleware/rateLimit.ts")]),
            ]),
            event("file_diff", taskID: api.taskID, apiDiffSummary()),
            event("tool_use", taskID: api.taskID, [
                "name": .string("Bash"), "tool_use_id": .string("demo-tu-api-2"),
                "input": .object(["command": .string("npm test")]),
            ]),
            event("tool_result", taskID: api.taskID, [
                "tool_use_id": .string("demo-tu-api-2"), "is_error": .bool(false),
                "content": .string("Tests: 58 passed, 58 total\nTime: 6.1 s"),
            ]),
            event("assistant_text", taskID: api.taskID, ["text": .string(
                t("做完了：/orders 现在按 API key 限流，每分钟 60 次，超了返回 429。58 条测试全过，改动还没提交。",
                  "Done: /orders is now limited to 60 requests per minute per API key and returns 429 beyond that. All 58 tests pass. The change is not committed yet."))]),
            event("result", taskID: api.taskID, ["duration_ms": .number(94_000)]),
        ]

        // 3. 空闲的老会话。
        var docs = Session(id: "demo-docs", title: t("更新 README 的安装步骤", "Update the README setup steps"),
                           workdir: "~/Projects/acme-docs", lastActive: now.addingTimeInterval(-26 * 3600))
        docs.taskID = "demo-task-docs"
        docs.provider = "codex"
        docs.model = "gpt-5"
        docs.events = [
            event("user_instruction", taskID: docs.taskID, ["text": .string(
                t("README 里的安装步骤过时了，照现在的脚本改一下。", "The setup steps in the README are out of date. Update them to match the current scripts."))]),
            event("assistant_text", taskID: docs.taskID, ["text": .string(
                t("改好了：安装步骤从五步减到三步，命令和 package.json 里的脚本对上了。", "Updated: setup is down from five steps to three, and the commands now match the scripts in package.json."))]),
            event("result", taskID: docs.taskID, ["duration_ms": .number(41_000)]),
        ]
        sessions = [web, api, docs]
    }

    /// 干活的三步（跑测试 → 看结果、说打算 → 改文件）。
    private func workEvents(step: Int, taskID: String) -> [[String: JSONValue]] {
        switch step {
        case 0:
            return [
                event("assistant_text", taskID: taskID, ["text": .string(
                    t("这是演示，我来跑一遍示例任务：先把登录测试跑起来看看。", "This is a demo, so I'll run the sample task. First I'll run the login test to see it fail."))]),
                event("tool_use", taskID: taskID, [
                    "name": .string("Bash"), "tool_use_id": .string("\(taskID)-tu-1"),
                    "input": .object(["command": .string("npm test -- login")]),
                ]),
            ]
        case 1:
            return [
                event("tool_result", taskID: taskID, [
                    "tool_use_id": .string("\(taskID)-tu-1"), "is_error": .bool(false),
                    "content": .string("FAIL tests/login.spec.ts\n  ✕ redirects to the dashboard after sign-in (5003 ms)\n\nTests: 1 failed, 41 passed, 42 total"),
                ]),
                event("assistant_text", taskID: taskID, ["text": .string(
                    t("找到了：测试点完登录只等 500 毫秒，页面跳转慢一点就失败。改成等跳转完成。",
                      "Found it: the test waits a fixed 500 ms after clicking sign-in, so a slow redirect makes it fail. I'll wait for the navigation instead."))]),
            ]
        default:
            return [
                event("tool_use", taskID: taskID, [
                    "name": .string("Edit"), "tool_use_id": .string("\(taskID)-tu-2"),
                    "input": .object(["file_path": .string("tests/login.spec.ts")]),
                ]),
                event("file_diff", taskID: taskID, loginDiffSummary(toolUseID: "\(taskID)-tu-2")),
            ]
        }
    }

    /// 干完了：测试全过，想推分支（那条 Bash 等批准）。
    private func finishedEvents(taskID: String, toolUseID: String) -> [[String: JSONValue]] {
        [
            event("tool_use", taskID: taskID, [
                "name": .string("Bash"), "tool_use_id": .string("\(taskID)-tu-3"),
                "input": .object(["command": .string("npm test")]),
            ]),
            event("tool_result", taskID: taskID, [
                "tool_use_id": .string("\(taskID)-tu-3"), "is_error": .bool(false),
                "content": .string("Tests: 42 passed, 42 total\nTime: 8.4 s"),
            ]),
            event("assistant_text", taskID: taskID, ["text": .string(
                t("修好了，42 条测试全过。改动已经提交到 fix/login-flaky 分支，推上去需要你批准。",
                  "Fixed. All 42 tests pass. The change is committed on the fix/login-flaky branch; pushing it needs your approval."))]),
            event("tool_use", taskID: taskID, [
                "name": .string("Bash"), "tool_use_id": .string(toolUseID),
                "input": .object(["command": .string(Self.pushCommand)]),
            ]),
        ]
    }

    private func event(_ kind: String, taskID: String, _ payload: [String: JSONValue]) -> [String: JSONValue] {
        ["kind": .string(kind), "task_id": .string(taskID), "payload": .object(payload)]
    }

    // ── 会话 ─────────────────────────────────────────

    private mutating func open(sessionID: String, afterSeq: Int, workdir: String?, provider: String?, model: String?,
                               effort: String?, projectID: String?, now: Date) -> [DemoEffect] {
        if sessionID == "new" {
            let path: String
            if let projectID, let project = Self.projects.first(where: { $0.id == projectID }) {
                path = project.path
            } else if let workdir, !workdir.isEmpty {
                guard let project = Self.projects.first(where: { $0.path == workdir }) else {
                    return [.frame([
                        "type": .string("error"), "code": .string(ProjectError.notAllowed), "can_request": .bool(false),
                        "message": .string(t("演示里只有示例项目，从列表里选一个。", "The demo only has the sample projects. Pick one from the list.")),
                    ])]
                }
                path = project.path
            } else {
                path = Self.projects[0].path
            }
            var session = Session(id: nextID("demo-new"), title: t("新会话", "New session"), workdir: path, lastActive: now)
            session.provider = Self.providers.contains { $0.id == provider } ? provider ?? "claude" : "claude"
            session.model = model ?? Self.defaultModel(session.provider)
            session.effort = effort
            sessions.insert(session, at: 0)
            boundID = session.id
            return [sessionEvent(0, bound: true)]
        }
        guard let i = index(sessionID) else {
            return [.frame(["type": .string("error"), "message": .string(t("演示里没有这个会话。", "The demo has no such session."))])]
        }
        boundID = sessionID
        var out: [DemoEffect] = [sessionEvent(i, bound: true)]
        out += transcriptFrames(i, after: afterSeq)
        if let frame = permissionFrame(i) { out.append(frame) }
        return out
    }

    /// 往会话里加几条 transcript；正绑着它的话顺手推给 App。
    private mutating func append(_ i: Int, _ events: [[String: JSONValue]], now: Date) -> [DemoEffect] {
        let before = sessions[i].events.count
        sessions[i].events += events.map { stamp($0, now: now) }
        sessions[i].lastActive = now
        return sessions[i].id == boundID ? transcriptFrames(i, after: before) : []
    }

    private func stamp(_ event: [String: JSONValue], now: Date) -> [String: JSONValue] {
        var e = event
        e["ts"] = .string(Self.iso(now))
        return e
    }

    private func transcriptFrames(_ i: Int, after seq: Int) -> [DemoEffect] {
        let session = sessions[i]
        guard seq < session.events.count else { return [] }
        return (max(0, seq)..<session.events.count).map { n in
            .frame([
                "type": .string("transcript"), "session_id": .string(session.id),
                "seq": .number(Double(n + 1)), "event": .object(session.events[n]),
            ])
        }
    }

    private func permissionFrame(_ i: Int) -> DemoEffect? {
        let session = sessions[i]
        guard let pending = session.pending else { return nil }
        return .frame([
            "type": .string("permission_request"), "request_id": .string(pending.requestID),
            "task_id": .string(pending.taskID), "session_id": .string(session.id),
            "kind": .string("confirm"), "tool": .string("Bash"), "tool_use_id": .string(pending.toolUseID),
            "description": .string(t("运行 \(Self.pushCommand)", "Run \(Self.pushCommand)")),
            "input": .object(["command": .string(Self.pushCommand)]), "options": .array([]),
        ])
    }

    func sessionJSON(_ s: Session) -> [String: JSONValue] {
        let provider = Self.providers.first { $0.id == s.provider } ?? Self.providers[0]
        var json: [String: JSONValue] = [
            "id": .string(s.id), "title": .string(s.title), "workdir": .string(s.workdir),
            "status": .string(s.status), "last_active_at": .string(Self.iso(s.lastActive)),
            "archived": .bool(s.archived), "pinned": .bool(s.pinned),
            "pending_permissions": .number(s.pending == nil ? 0 : 1),
            "unread_reports": .number(Double(s.unread)),
            "provider": .string(provider.id), "provider_name": .string(provider.name),
            "effort_supported": .bool(true),
        ]
        if let model = s.model, let choice = provider.models.first(where: { $0.id == model }) {
            json["model"] = .string(model)
            json["model_label"] = .string(choice.name)
        } else if let model = s.model {
            json["model"] = .string(model)
            json["model_label"] = .string(model)
            json["model_custom"] = .bool(true)
        }
        if let effort = s.effort { json["effort"] = .string(effort) }
        return json
    }

    private func sessionEvent(_ i: Int, bound: Bool) -> DemoEffect {
        .frame(["type": .string("session_event"), "session": .object(sessionJSON(sessions[i])), "bound": .bool(bound)])
    }

    private func sessionListFrame() -> DemoEffect {
        .frame(["type": .string("session_list"), "sessions": .array(sessions.map { .object(sessionJSON($0)) })])
    }

    private func callState(active: Bool, phase: String) -> DemoEffect {
        .frame([
            "type": .string("call_state"), "active": .bool(active), "phase": .string(phase),
            "auto_approve": .bool(autoApprove), "capabilities": .array([.string("mute")]),
        ])
    }

    // ── 派活、回拨、批准 ───────────────────────────────

    /// 用户说了一句（本机识别的定稿 / 打的字 / 演示替它识别的那句）。
    private mutating func instruct(_ text: String, now: Date) -> [DemoEffect] {
        guard let i = boundIndex ?? sessions.indices.first else { return [] }
        var out = interrupt(i, now: now)
        sessions[i].taskID = nextID("demo-task")
        sessions[i].status = "running"
        if sessions[i].events.isEmpty { sessions[i].title = String(text.prefix(40)) }
        out += append(i, [event("user_instruction", taskID: sessions[i].taskID, ["text": .string(text)])], now: now)
        out.append(sessionEvent(i, bound: false))
        out += say(inCall
            ? t("好的，这就去做。做完了告诉你。", "On it. I'll tell you when it's done.")
            : t("好的，这就去做。做完了给你回电话。", "On it. I'll call you back when it's done."))
        out.append(.timer(.work(sessionID: sessions[i].id, step: 0), after: timing.workStep))
        out.append(.timer(.callback(sessionID: sessions[i].id), after: timing.callback))
        return out
    }

    private func cancelWork(_ sessionID: String) -> [DemoEffect] {
        (0..<Self.workSteps).map { .cancel(.work(sessionID: sessionID, step: $0)) }
            + [.cancel(.callback(sessionID: sessionID)), .cancel(.followUp(sessionID: sessionID))]
    }

    /// 按住打断 / 新指令：停掉正在干的，等批准的按拒绝算。
    private mutating func interrupt(_ i: Int, now: Date) -> [DemoEffect] {
        var out = cancelWork(sessions[i].id)
        if sessions[i].pending != nil {
            out += decide(i, allow: false, now: now, quiet: true)
        } else if sessions[i].status != "idle" {
            sessions[i].status = "idle"
            out.append(sessionEvent(i, bound: false))
        }
        return out
    }

    /// 干完了：补上最后几行，挂一条等批准的请求，然后把电话打回去（通话里就直接说）。
    private mutating func callBack(_ i: Int, now: Date) -> [DemoEffect] {
        var out = cancelWork(sessions[i].id)
        if sessions[i].pending == nil {
            let taskID = sessions[i].taskID
            let toolUseID = "\(taskID)-tu-push"
            out += append(i, finishedEvents(taskID: taskID, toolUseID: toolUseID), now: now)
            if autoApprove {
                // 自动批准开着：不问，直接推，回拨说的是「做完了」。
                sessions[i].status = "running"
                out += append(i, [event("permission_decision", taskID: taskID, ["allow": .bool(true)])], now: now)
                out += pushed(i, now: now, speak: false)
                return out + ring(i, kind: "done", text: t(
                    "登录测试修好了，42 条测试全过，分支也推上去了。",
                    "The login test is fixed, all 42 tests pass, and the branch is pushed."))
            }
            sessions[i].pending = Pending(requestID: nextID("demo-req"), taskID: taskID, toolUseID: toolUseID)
            sessions[i].status = "waiting"
        }
        out.append(sessionEvent(i, bound: false))
        if sessions[i].id == boundID, let frame = permissionFrame(i) { out.append(frame) }
        return out + ring(i, kind: "needs_confirm", text: reportText())
    }

    private func reportText() -> String {
        t("我是你的 agent。登录测试修好了，42 条测试全过。把分支推上去需要你批准：要运行 \(Self.pushCommand)。按 1 批准，按 2 拒绝。",
          "This is your agent. The login test is fixed and all 42 tests pass. I need your approval to push the branch with \(Self.pushCommand). Press 1 to approve or 2 to deny.")
    }

    /// 回拨：不在通话里就发 `report`（App 那头响铃 / 来电）；已经在通话里就直接说。
    private mutating func ring(_ i: Int, kind: String, text: String) -> [DemoEffect] {
        if inCall { return say(text) }
        let taskID = sessions[i].taskID
        ringing[taskID] = sessions[i].id
        return [.frame([
            "type": .string("report"), "session_id": .string(sessions[i].id), "task_id": .string(taskID),
            "text": .string(text), "kind": .string(kind),
        ])]
    }

    /// 接听了：绑到那个会话上（页面跟着这一帧走），把汇报念出来。
    private mutating func accept(taskID: String, now: Date) -> [DemoEffect] {
        guard let sessionID = ringing[taskID] ?? sessions.first(where: { $0.taskID == taskID })?.id,
              let i = index(sessionID) else { return [] }
        ringing[taskID] = nil
        var out: [DemoEffect] = []
        if boundID != sessionID {
            boundID = sessionID
            out.append(sessionEvent(i, bound: true))
            out += transcriptFrames(i, after: 0)
            if let frame = permissionFrame(i) { out.append(frame) }
        } else {
            out.append(sessionEvent(i, bound: true))
        }
        let text = sessions[i].pending != nil
            ? reportText()
            : t("登录测试修好了，42 条测试全过，分支也推上去了。", "The login test is fixed, all 42 tests pass, and the branch is pushed.")
        return out + say(text, kind: "report")
    }

    /// 批准 / 拒绝了那条推分支的请求。
    private mutating func decide(_ i: Int, allow: Bool, now: Date, quiet: Bool = false) -> [DemoEffect] {
        guard let pending = sessions[i].pending else { return [] }
        sessions[i].pending = nil
        sessions[i].status = allow ? "running" : "idle"
        var out = append(i, [event("permission_decision", taskID: pending.taskID, ["allow": .bool(allow)])], now: now)
        out.append(.frame(["type": .string("task_event"), "task": .object([
            "id": .string(pending.taskID), "status": .string(allow ? "running" : "cancelled"),
        ])]))
        // 电话还在响（没接）就已经在 App 里点了：收铃。接听之后的不发——那通电话还要接着说。
        if ringing.removeValue(forKey: pending.taskID) != nil {
            out.append(.frame(["type": .string("report_taken"), "task_id": .string(pending.taskID), "reason": .string("decided")]))
        }
        if allow {
            out.append(sessionEvent(i, bound: false))
            if !quiet { out += say(t("批准了，正在推。", "Approved. Pushing now.")) }
            out.append(.timer(.followUp(sessionID: sessions[i].id), after: timing.followUp))
        } else {
            if !quiet {
                out += append(i, [
                    event("assistant_text", taskID: pending.taskID, ["text": .string(
                        t("好，不推。改动留在你 Mac 上的 fix/login-flaky 分支里。", "Okay, I won't push. The change stays on the fix/login-flaky branch on your Mac."))]),
                    event("result", taskID: pending.taskID, ["duration_ms": .number(38_000)]),
                ], now: now)
                out += say(t("好，不推。改动留在本地分支里。", "Okay, I won't push. The change stays on the local branch."))
            }
            out.append(sessionEvent(i, bound: false))
        }
        return out
    }

    /// 推上去了：最后几行，会话回到空闲。
    private mutating func pushed(_ i: Int, now: Date, speak: Bool = true) -> [DemoEffect] {
        let taskID = sessions[i].taskID
        sessions[i].status = "idle"
        var out = append(i, [
            event("tool_result", taskID: taskID, [
                "tool_use_id": .string(sessions[i].events.last(where: { $0["kind"] == .string("tool_use") })?["payload"]?
                    .objectValue?["tool_use_id"]?.stringValue ?? ""),
                "is_error": .bool(false),
                "content": .string("To origin\n * [new branch]      fix/login-flaky -> fix/login-flaky"),
            ]),
            event("assistant_text", taskID: taskID, ["text": .string(
                t("推上去了：fix/login-flaky。这件事做完了。", "Pushed fix/login-flaky. That's everything for this task."))]),
            event("change_summary", taskID: taskID, ["files": .array([.object([
                "diff_id": .string(Self.diffID), "path": .string("tests/login.spec.ts"), "name": .string("login.spec.ts"),
                "dir": .string("tests"), "change": .string("modified"), "added": .number(4), "removed": .number(2),
                "has_full": .bool(true),
            ])])]),
            event("result", taskID: taskID, ["duration_ms": .number(52_000)]),
        ], now: now)
        out.append(sessionEvent(i, bound: false))
        if speak { out += say(t("推上去了。这件事做完了。", "Pushed. That's everything for this task.")) }
        return out
    }

    private mutating func hotkey(_ key: String, now: Date) -> [DemoEffect] {
        switch Hotkey(rawValue: key) {
        case .approve, .deny:
            let target = boundIndex.flatMap { sessions[$0].pending != nil ? $0 : nil }
                ?? sessions.firstIndex { $0.pending != nil }
            guard let i = target else {
                return say(t("现在没有等你批准的事。", "Nothing is waiting for your approval right now."))
            }
            return decide(i, allow: Hotkey(rawValue: key) == .approve, now: now)
        case .status:
            guard let i = boundIndex ?? sessions.indices.first else { return [] }
            switch sessions[i].status {
            case "running": return say(t("还在干活，做完了告诉你。", "Still working. I'll tell you when it's done."))
            case "waiting": return say(t("在等你批准：要运行 \(Self.pushCommand)。", "Waiting for your approval to run \(Self.pushCommand)."))
            default: return say(t("现在闲着，没有在跑的任务。", "Idle. Nothing is running right now."))
            }
        case .auto:
            autoApprove.toggle()
            return [.frame(["type": .string("auto_state"), "enabled": .bool(autoApprove)])]
                + say(autoApprove ? t("自动批准已打开。", "Auto-approve is on.") : t("自动批准已关闭。", "Auto-approve is off."))
        case .repeatLast:
            return lastSaid.isEmpty ? [] : say(lastSaid)
        case nil:
            return []
        }
    }

    // ── 说话 ─────────────────────────────────────────

    /// 让手机念一句（`say_start` + `say`，念完手机回 `say_ack`，这边再发 `say_end`）。正在念就排队。
    private mutating func say(_ text: String, kind: String = "reply") -> [DemoEffect] {
        lastSaid = text
        guard speaking == nil else {
            sayQueue.append(text)
            return []
        }
        return startSpeech(text, kind: kind)
    }

    private mutating func startSpeech(_ text: String, kind: String) -> [DemoEffect] {
        let id = nextID("demo-say")
        speaking = (id, text)
        var out: [DemoEffect] = []
        if inCall { out.append(callState(active: true, phase: "speaking")) }
        out.append(.frame(["type": .string("say_start"), "text": .string(text)]))
        out.append(.frame(["type": .string("say"), "speech_id": .string(id), "text": .string(text), "kind": .string(kind)]))
        out.append(.timer(.sayTimeout(speechID: id), after: timing.sayTimeout))
        return out
    }

    private mutating func finishSpeech(cancelTimer: Bool = true) -> [DemoEffect] {
        guard let current = speaking else { return [] }
        speaking = nil
        var out: [DemoEffect] = cancelTimer ? [.cancel(.sayTimeout(speechID: current.id))] : []
        out.append(.frame(["type": .string("say_end")]))
        if !sayQueue.isEmpty {
            out += startSpeech(sayQueue.removeFirst(), kind: "reply")
        } else if inCall {
            out.append(callState(active: true, phase: "listening"))
        }
        return out
    }

    // ── 新会话页要的清单 ───────────────────────────────

    struct Provider: Sendable {
        var id: String
        var name: String
        var models: [(id: String, name: String)]
    }

    static let providers: [Provider] = [
        Provider(id: "claude", name: "Claude", models: [("sonnet", "Sonnet"), ("opus", "Opus")]),
        Provider(id: "codex", name: "Codex (GPT)", models: [("gpt-5", "GPT-5"), ("gpt-5-mini", "GPT-5 mini")]),
    ]

    static func defaultModel(_ provider: String) -> String {
        (providers.first { $0.id == provider } ?? providers[0]).models[0].id
    }

    static let projects: [(id: String, name: String, path: String, lastUsed: TimeInterval?)] = [
        ("demo-proj-web", "acme-web", "~/Projects/acme-web", 120),
        ("demo-proj-api", "acme-api", "~/Projects/acme-api", 25 * 60),
        ("demo-proj-docs", "acme-docs", "~/Projects/acme-docs", nil),
    ]

    private func providersFrame() -> [String: JSONValue] {
        [
            "type": .string("providers"), "default": .string("claude"),
            "providers": .array(Self.providers.map {
                .object(["id": .string($0.id), "name": .string($0.name), "vision": .bool(true)])
            }),
        ]
    }

    private func modelsFrame(provider id: String) -> [String: JSONValue] {
        let provider = Self.providers.first { $0.id == id } ?? Self.providers[0]
        let efforts: JSONValue = .array(["low", "medium", "high"].map { .object(["id": .string($0)]) })
        return [
            "type": .string("models"), "provider": .string(provider.id),
            "default_model": .string(provider.models[0].id), "source": .string("builtin"), "effort": .bool(true),
            "models": .array(provider.models.map {
                .object(["id": .string($0.id), "name": .string($0.name), "efforts": efforts, "default_effort": .string("medium")])
            }),
        ]
    }

    private func projectsFrame(now: Date) -> [String: JSONValue] {
        [
            "type": .string("projects"), "default_id": .string(Self.projects[0].id),
            "items": .array(Self.projects.map { project in
                var item: [String: JSONValue] = [
                    "id": .string(project.id), "name": .string(project.name), "path": .string(project.path),
                    "allowed": .bool(true), "access": .string("listed"), "branch": .string("main"),
                    "favorite": .bool(favorites.contains(project.id)),
                ]
                if let ago = project.lastUsed { item["last_used"] = .number(now.timeIntervalSince1970 - ago) }
                return .object(item)
            }),
        ]
    }

    // ── diff ─────────────────────────────────────────

    private static func row(_ mark: String, _ old: Int?, _ new: Int?, _ text: String) -> JSONValue {
        .array([.string(mark), old.map { .number(Double($0)) } ?? .null, new.map { .number(Double($0)) } ?? .null, .string(text)])
    }

    private static let loginRows: [JSONValue] = [
        row("@", nil, nil, "@@ -14,7 +14,9 @@ test('redirects to the dashboard after sign-in', async ({ page }) => {"),
        row(" ", 14, 14, "  await page.fill('#email', 'user@example.com');"),
        row(" ", 15, 15, "  await page.fill('#password', 'not-a-real-password');"),
        row("-", 16, nil, "  await page.click('button[type=submit]');"),
        row("-", 17, nil, "  await page.waitForTimeout(500);"),
        row("+", nil, 16, "  await Promise.all(["),
        row("+", nil, 17, "    page.waitForURL('**/dashboard'),"),
        row("+", nil, 18, "    page.click('button[type=submit]'),"),
        row("+", nil, 19, "  ]);"),
        row(" ", 18, 20, "  expect(page.url()).toContain('/dashboard');"),
        row(" ", 19, 21, "});"),
    ]

    private static let apiRows: [JSONValue] = [
        row("@", nil, nil, "@@ -0,0 +1,12 @@"),
        row("+", nil, 1, "import type { Request, Response, NextFunction } from 'express';"),
        row("+", nil, 2, ""),
        row("+", nil, 3, "const WINDOW_MS = 60_000;"),
        row("+", nil, 4, "const LIMIT = 60;"),
        row("+", nil, 5, "const hits = new Map<string, number[]>();"),
        row("+", nil, 6, ""),
        row("+", nil, 7, "export function rateLimit(req: Request, res: Response, next: NextFunction) {"),
        row("+", nil, 8, "  const key = req.header('x-api-key') ?? req.ip ?? 'anonymous';"),
        row("+", nil, 9, "  const recent = (hits.get(key) ?? []).filter((t) => t > Date.now() - WINDOW_MS);"),
        row("+", nil, 10, "  if (recent.length >= LIMIT) return res.status(429).json({ error: 'rate_limited' });"),
        row("+", nil, 11, "  hits.set(key, [...recent, Date.now()]);"),
        row("+", nil, 12, "  next();"),
        row("+", nil, 13, "}"),
    ]

    private func loginDiffSummary(toolUseID: String) -> [String: JSONValue] {
        [
            "diff_id": .string(Self.diffID), "tool_use_id": .string(toolUseID), "tool": .string("Edit"),
            "path": .string("tests/login.spec.ts"), "name": .string("login.spec.ts"), "dir": .string("tests"),
            "change": .string("modified"), "added": .number(4), "removed": .number(2),
            "preview": .array(Array(Self.loginRows[3...8])), "preview_more": .number(0), "has_full": .bool(true),
        ]
    }

    private func apiDiffSummary() -> [String: JSONValue] {
        [
            "diff_id": .string(Self.apiDiffID), "tool_use_id": .string("demo-tu-api-1"), "tool": .string("Write"),
            "path": .string("src/middleware/rateLimit.ts"), "name": .string("rateLimit.ts"),
            "dir": .string("src/middleware"), "change": .string("created"), "added": .number(13), "removed": .number(0),
            "preview": .array(Array(Self.apiRows[1...6])), "preview_more": .number(7), "has_full": .bool(true),
        ]
    }

    private func diffFrame(diffID: String, sessionID: String?) -> [String: JSONValue] {
        var frame: [String: JSONValue] = ["type": .string("diff"), "diff_id": .string(diffID)]
        if let sessionID { frame["session_id"] = .string(sessionID) }
        switch diffID {
        case Self.diffID:
            frame.merge(loginDiffSummary(toolUseID: "")) { old, _ in old }
            frame["rows"] = .array(Self.loginRows)
        case Self.apiDiffID:
            frame.merge(apiDiffSummary()) { old, _ in old }
            frame["rows"] = .array(Self.apiRows)
        default:
            frame["error"] = .string(t("演示里没有这份改动。", "The demo has no such change."))
        }
        return frame
    }

    // ── 时间 ─────────────────────────────────────────

    /// 会话列表那一行右下角的时间读的是这个串的前 16 位（`2026-12-09T10:32`），用本地时间。
    static func iso(_ date: Date, timeZone: TimeZone = .current) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        let c = calendar.dateComponents([.year, .month, .day, .hour, .minute, .second], from: date)
        return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0,
                      c.hour ?? 0, c.minute ?? 0, c.second ?? 0)
    }
}
