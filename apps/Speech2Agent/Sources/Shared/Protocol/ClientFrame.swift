// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// C→S 的文本帧。
///
/// 事实来源是 `voice_gateway/src/voice_gateway/ws_server.py` 里的
/// `WsConnection.handshake` / `WsTransport.events` / `AppClient.handle_control`
/// 三处分支，以及 `scripts/ws-client.py` 里已经跑通的用法 —— 文档表格和代码
/// 有出入时以代码为准（`hello` 的设备字段代码里叫 `device_token`，文档写的是
/// `device`）。
enum ClientFrame: Equatable {
    /// 握手。必须是连接上的第一帧，5 秒内不到就被踢。
    /// `token` 为空时干脆不带这个字段：服务端 `expected_token` 为空是「不校验」，
    /// 带一个空串反而在配了 token 的服务端上必然失败。
    /// `openReport` 是冷启动直达：Bark 通知点开、URL scheme 唤起时带上
    /// 「我是来听这条播报的」，服务端等同一次 `report_accept`。
    /// `platform` 是 `ios` / `macos`（2026-09-24），Mac 控制台靠它认出哪条
    /// 连接是手机；不传就不带这个字段（服务端当老客户端）。
    /// `asr`（2026-10-20）：`"client"` = 想用手机本机识别（引擎就绪才带）。网关认就回
    /// `asr_mode {mode: "client"}`，App 收到才停送音频；老网关不认这个字段，照旧收音频。
    /// `tts`（2026-10-21）：`"client"` = 想用手机本机播报（iPhone、选了本机、有中文语音才带）。
    /// 网关认就回 `tts_mode {mode: "client"}`，App 收到才自己合成；老网关不认，照旧推音频。
    /// `lang`（2026-11-28）：`"zh"` / `"en"`，这条连接说哪门语言。带了网关才回 `language`；
    /// 老网关不认这个字段，照旧说中文（界面字照样跟着系统走）。
    /// `deviceID` / `presence`（2026-12-05 真推送）：每次安装一个的设备 id（`DeviceIdentity`）和
    /// 前后台 / 保活状态。不给就不带（帧和以前一字不差）；老网关不认 hello 里多出来的键，带了也安全。
    /// `app`（2026-12-06，协议版本）：`{version, build, protocol}`（`AppVersionInfo`）。不给就不带；
    /// 老网关只按名字取它认识的键，多出来的 `app` 不看。
    case hello(token: String?, deviceToken: String?, openReport: String? = nil, platform: String? = nil, asr: String? = nil, tts: String? = nil, lang: String? = nil, deviceID: String? = nil, presence: PushPresence? = nil, app: AppVersionInfo? = nil, openReportHold: Bool = false)
    /// 按住说话按下。服务端据此打断当前播报。
    case talkStart
    /// 松开。服务端把攒着的尾巴补一帧再判端点。
    case talkEnd
    /// 不是用户松的手，是 App 替他松的（切后台 / 上滑退出，2026-10-01）：
    /// `talk_end {reason: "forced"}`。没松手 = 没说完，服务端把这句丢掉、不派活——
    /// 被截断的半句（「删掉这个……」）派给 agent 只能猜着执行。老网关不认 reason，
    /// 照常当松手。
    case talkEndForced
    /// 「按住打断」按下（2026-09-28）：agent 在干活时按住说话。服务端先停掉
    /// 当前任务、再停掉正在念的，然后像按住说话一样开始录；松开照旧 `talkEnd`。
    /// 持续通话里也认（通话里 `talkStart` 是被忽略的）。
    case talkInterrupt
    /// 1/2/3/5/0 热键，等价于电话按键。
    case hotkey(key: String)
    /// 绑定这条连接的当前 agent 会话。`sessionID` 可以是具体 id、`"new"`、`"latest"`。
    /// `provider`（2026-11-05）：`"new"` 时新会话钉哪家 AI 接口；nil = 不带（服务端用默认那家）。
    /// `model` / `effort`（2026-11-14）：`"new"` 时选的模型和强度；nil = 那家的默认。
    /// `projectID`（2026-11-28，选项目）：`"new"` 时选的项目，优先于 `workdir`；网关只认 `p_<16位十六进制>`。
    /// `workdir` 手输的路径**原样发**（`~/code/foo` 不在手机上展开，由 Mac 上的服务端展开）。
    case sessionOpen(sessionID: String, afterSeq: Int, workdir: String?, provider: String? = nil,
                     model: String? = nil, effort: String? = nil, projectID: String? = nil)
    /// 要选项目的列表（2026-11-28）。网关回 `projects`；`refresh` = 强制重扫（下拉刷新）。老网关不认，不回。
    case projectsFetch(refresh: Bool = false)
    /// 收藏 / 取消收藏一个项目（2026-11-28）。网关成功后回一帧最新的 `projects`。
    case projectFavorite(id: String, on: Bool)
    /// 申请在 Mac 上允许一个白名单之外的项目（2026-11-28）：给 `id`（列表里的）或 `path`（手输的）。
    /// 网关立刻回 `project_access {pending}`，Mac 上点了之后再推最终结果。**手机只能申请，不能批。**
    case projectAccessRequest(id: String?, path: String?)
    /// 问一句新建会话页能选哪几家 AI 接口（2026-11-05）。网关回 `providers`；老网关不认，不回。
    case providersFetch
    /// 问一句这家有哪些模型、每个有哪几档强度（2026-11-14）。网关回 `models`；老网关不认，不回。
    case modelsFetch(provider: String)
    /// 会话里换模型 / 强度（2026-11-14）。**整份**：nil = 回到默认。网关回 `session_op {op: "model"}`，
    /// 成功时还有 `session_event`（所有设备的胶囊一起变）。从下一句起生效。
    case sessionModel(sessionID: String, model: String?, effort: String?)
    /// 退出会话页：解绑，服务端停推该会话的 transcript。**不断连接** ——
    /// 列表页还要靠这条连接收别的会话的状态变化。
    case sessionClose
    /// 权限按钮：allow / deny / allow_always。
    case permission(requestID: String, decision: PermissionDecision)
    /// 回答 agent 的多选提问（AskUserQuestion）。
    case answer(requestID: String, choice: JSONValue)
    /// 接听一条播报：服务端在这条连接上绑好会话、念出来、念完销账。
    /// `hold`（2026-12-29）：念完就要挂的那种（没开「接着通话」）。网关据此把在等的几条在这一通里接着念，
    /// 都念完了才说可以挂（`ServerFrame.reportCall`）。老网关不认，念完一条就挂，和以前一样。
    case reportAccept(taskID: String, hold: Bool = false)
    /// 「稍后」。所有在线连接都拒了这次响铃才算失败。
    /// `ringing`（2026-12-29）：响铃时按的「稍后」，不是接了又挂。做完 / 出错的那条网关不再响。
    case reportDecline(taskID: String, ringing: Bool = false)
    /// 问一句「这个网关上此刻谁连着」（Mac 控制台，2026-09-16）。服务端回一帧
    /// `status`。**没有字段**——问题只有一个，答案全在回帧里。
    ///
    /// 走 WS 帧而不是新开一个 HTTP `GET /status`：连接已经在那儿、鉴权
    /// （`hello`）也已经在那儿，加一条帧类型是最小改动；新端口要另外操心
    /// 鉴权和 ATS 例外（理由写在 `docs/2026-09-16-Mac控制台方案.md`）。
    case status
    /// 进入持续通话（iOS「通话派活」，2026-09-28）。之后麦克风音频一直送，
    /// 服务端用 VAD 决定哪几段送识别。`greet`：主动拨过去的要应一声「在呢，
    /// 你说。」；接听回拨转过来的不要（刚念完汇报）。
    case callStart(greet: Bool)
    /// 挂断持续通话，回到按住说话。连接不断。
    case callEnd
    /// 持续通话里临时静音 / 恢复（2026-10-13）：`{"type":"mute","muted":true|false}`。
    /// 静音期间手机本来就不送音频；这一帧让网关把静音那一刻没说完的半句丢掉、清掉
    /// VAD 和预录缓冲（恢复后的第一句不带静音前的音频）。老网关不认，只记一行日志。
    case mute(muted: Bool)
    /// 取一次文件改动的完整 diff（「全屏查看」，2026-10-02）。服务端回一帧 `diff`。
    /// `sessionID` 为空就不带，服务端用这条连接绑着的会话。
    case diffFetch(diffID: String, sessionID: String?)
    /// 这条连接此刻在**前台**看着哪个会话（2026-10-05，红点「显示过就算读过」）。
    /// App 在前台、会话页开着、不在持续通话里时是会话 id，否则是 nil（帧里 `null`）。
    /// 有人在看的会话，汇报来了服务端不响铃——等 App 显示出来发 `reportsSeen`。
    case viewing(sessionID: String?)
    /// 这个会话的 transcript 已经在前台显示到了第 `uptoSeq` 条（2026-10-05）：
    /// 文字全在屏幕上的汇报记成已读，红点灭、不再回拨。「要你批准」不受影响。
    case reportsSeen(sessionID: String, uptoSeq: Int)
    /// 主动结束会话。服务端的读循环收到就 return。
    /// 置顶 / 取消置顶 / 归档 / 恢复（2026-10-05）。网关答 `session_op`。
    case sessionOp(SessionOp, sessionID: String)
    /// 这条连接的识别在哪做（2026-10-20）：`client` = 手机本机识别，`server` = 回到火山
    /// （本机识别出错时自动切回来）。只在网关报过 `client_asr` 能力时才发。
    case asrMode(client: Bool)
    /// 本机识别：一句话开始了（2026-10-20）。`ptt` = 按住说话 / 按住打断里那一句（紧跟在
    /// `talk_start` / `talk_interrupt` 后面）；否则是持续通话里「手机听到人声了，请开门」。
    case utteranceStart(id: String, ptt: Bool)
    /// 本机识别出的字（2026-10-20）。`final` = 这一句的定稿兼结束；定稿带手机量的延迟。
    case transcript(id: String, text: String, final: Bool, latency: UtteranceLatency? = nil)
    /// 这条连接的播报在哪合成（2026-10-21）：`client` = 手机本机，`server` = 回到网关（火山）。
    /// 只在网关报过 `client_tts` 能力时才发。
    case ttsMode(client: Bool)
    /// 手机本机播报的回执（2026-10-21）：开念 / 播完 / 停了 / 合成不出来。
    case sayAck(SayAckFrame)
    /// 发图片（2026-11-01）：挑完图立刻传（`ImagePrep` 处理过的 JPEG，base64）。网关回 `image_ack`。
    /// `uploadID` 是本机编的号，回执靠它认领托盘上那一格。
    case imageUpload(uploadID: String, sessionID: String, data: String, thumb: String, width: Int, height: Int)
    /// 托盘上点 ✕：删一张待发的。
    case imageDiscard(sessionID: String, imageID: String)
    /// 取一张图（缩略图 / 原图）。网关回 `image`。
    case imageFetch(sessionID: String, imageID: String, variant: ImageVariant)
    /// 换这条连接的语言（2026-11-28）：`zh` / `en`。网关回 `language`。只在网关报过 `lang_en` 时发。
    case setLanguage(lang: String)
    // ── 真推送（2026-12-05，设计 §1.3）：下面五种只在网关报了 `push_v1` 时发（`PushCapability`）。
    /// App 在不在前台、会不会一直活着。场景变化、`keep` 变化时发。
    case presence(PushPresence)
    /// 把中继给的 handle 交给网关（每次连上都发，幂等）。网关回 `push_state`。
    case pushRegister(PushRegistration)
    /// 撤销这台设备在网关上的推送登记（关了回拨 / 解除配对）。
    case pushUnregister
    /// 「这通铃我在响」：收到 WS `report` 时的回执，或被推送叫醒连上来之后报到。
    /// 这一轮已经结束了网关回 `report_taken {reason: "stale"}`。
    case ringing(taskID: String, ringID: String)
    /// 设置页「发一条试试」。网关回 `push_test`。
    case pushTest(what: PushTestWhat)
    case bye

    /// 日志里认得出是哪一种帧。**不带任何字段值**——token 和工作目录都在
    /// payload 里，整条打出来等于把凭据写进日志文件。
    var kindForLog: String {
        payload["type"]?.stringValue ?? "?"
    }

    /// 编成一行 JSON。键序固定（sortedKeys）纯粹是为了单测好写断言，
    /// 服务端不关心顺序。
    func jsonString() throws -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(payload)
        guard let text = String(data: data, encoding: .utf8) else {
            throw EncodingError.invalidValue(self, .init(codingPath: [], debugDescription: "编不出 UTF-8"))
        }
        return text
    }

    var payload: [String: JSONValue] {
        switch self {
        case .hello(let token, let deviceToken, let openReport, let platform, let asr, let tts, let lang, let deviceID, let presence, let app, let openReportHold):
            var fields: [String: JSONValue] = ["type": .string("hello")]
            if let token, !token.isEmpty { fields["token"] = .string(token) }
            if let deviceToken, !deviceToken.isEmpty {
                fields["device_token"] = .string(deviceToken)
            }
            if let openReport, !openReport.isEmpty {
                var open: [String: JSONValue] = ["task_id": .string(openReport)]
                if openReportHold { open["hold"] = .bool(true) }
                fields["open_report"] = .object(open)
            }
            if let platform, !platform.isEmpty { fields["platform"] = .string(platform) }
            if let asr, !asr.isEmpty { fields["asr"] = .string(asr) }
            if let tts, !tts.isEmpty { fields["tts"] = .string(tts) }
            if let lang, !lang.isEmpty { fields["lang"] = .string(lang) }
            if let deviceID, !deviceID.isEmpty { fields["device_id"] = .string(deviceID) }
            if let presence { fields["presence"] = .object(presence.json) }
            if let app { fields["app"] = .object(app.json) }
            return fields
        case .talkStart:
            return ["type": .string("talk_start")]
        case .talkEnd:
            return ["type": .string("talk_end")]
        case .talkEndForced:
            return ["type": .string("talk_end"), "reason": .string("forced")]
        case .talkInterrupt:
            return ["type": .string("talk_interrupt")]
        case .hotkey(let key):
            return ["type": .string("hotkey"), "key": .string(key)]
        case .sessionOpen(let sessionID, let afterSeq, let workdir, let provider, let model, let effort, let projectID):
            var fields: [String: JSONValue] = [
                "type": .string("session_open"),
                "session_id": .string(sessionID),
                "after_seq": .number(Double(afterSeq)),
            ]
            if let workdir, !workdir.isEmpty { fields["workdir"] = .string(workdir) }
            if let provider, !provider.isEmpty { fields["provider"] = .string(provider) }
            if let model, !model.isEmpty { fields["model"] = .string(model) }
            if let effort, !effort.isEmpty { fields["effort"] = .string(effort) }
            if let projectID, !projectID.isEmpty { fields["project_id"] = .string(projectID) }
            return fields
        case .projectsFetch(let refresh):
            var fields: [String: JSONValue] = ["type": .string("projects_fetch")]
            if refresh { fields["refresh"] = .bool(true) }
            return fields
        case .projectFavorite(let id, let on):
            return ["type": .string("project_favorite"), "id": .string(id), "on": .bool(on)]
        case .projectAccessRequest(let id, let path):
            var fields: [String: JSONValue] = ["type": .string("project_access_request")]
            if let id, !id.isEmpty { fields["id"] = .string(id) }
            if let path, !path.isEmpty { fields["path"] = .string(path) }
            return fields
        case .providersFetch:
            return ["type": .string("providers_fetch")]
        case .modelsFetch(let provider):
            return ["type": .string("models_fetch"), "provider": .string(provider)]
        case .sessionModel(let sessionID, let model, let effort):
            return [
                "type": .string("session_model"),
                "session_id": .string(sessionID),
                "model": model.flatMap { $0.isEmpty ? nil : JSONValue.string($0) } ?? .null,
                "effort": effort.flatMap { $0.isEmpty ? nil : JSONValue.string($0) } ?? .null,
            ]
        case .sessionClose:
            return ["type": .string("session_close")]
        case .permission(let requestID, let decision):
            return [
                "type": .string("permission"),
                "request_id": .string(requestID),
                "decision": .string(decision.rawValue),
            ]
        case .answer(let requestID, let choice):
            return [
                "type": .string("answer"),
                "request_id": .string(requestID),
                "choice": choice,
            ]
        case .reportAccept(let taskID, let hold):
            var fields: [String: JSONValue] = ["type": .string("report_accept"), "task_id": .string(taskID)]
            if hold { fields["hold"] = .bool(true) }
            return fields
        case .reportDecline(let taskID, let ringing):
            var fields: [String: JSONValue] = ["type": .string("report_decline"), "task_id": .string(taskID)]
            if ringing { fields["ringing"] = .bool(true) }
            return fields
        case .status:
            return ["type": .string("status")]
        case .callStart(let greet):
            return ["type": .string("call_start"), "greet": .bool(greet)]
        case .callEnd:
            return ["type": .string("call_end")]
        case .mute(let muted):
            return ["type": .string("mute"), "muted": .bool(muted)]
        case .diffFetch(let diffID, let sessionID):
            var fields: [String: JSONValue] = [
                "type": .string("diff_fetch"),
                "diff_id": .string(diffID),
            ]
            if let sessionID, !sessionID.isEmpty { fields["session_id"] = .string(sessionID) }
            return fields
        case .viewing(let sessionID):
            let id: JSONValue = sessionID.map { $0.isEmpty ? .null : .string($0) } ?? .null
            return ["type": .string("viewing"), "session_id": id]
        case .reportsSeen(let sessionID, let uptoSeq):
            return [
                "type": .string("reports_seen"),
                "session_id": .string(sessionID),
                "upto_seq": .number(Double(uptoSeq)),
            ]
        case .sessionOp(let op, let sessionID):
            var fields: [String: JSONValue] = [
                "type": .string(op.frameType), "session_id": .string(sessionID),
            ]
            if case .archive(let stop) = op { fields["stop"] = .bool(stop) }
            return fields
        case .asrMode(let client):
            return ["type": .string("asr_mode"), "mode": .string(client ? "client" : "server")]
        case .utteranceStart(let id, let ptt):
            return ["type": .string("utterance_start"), "utterance_id": .string(id), "ptt": .bool(ptt)]
        case .transcript(let id, let text, let final, let latency):
            var fields: [String: JSONValue] = [
                "type": .string("transcript"),
                "utterance_id": .string(id),
                "text": .string(text),
                "final": .bool(final),
            ]
            if let latency, !latency.json.isEmpty { fields["latency"] = .object(latency.json) }
            return fields
        case .ttsMode(let client):
            return ["type": .string("tts_mode"), "mode": .string(client ? "client" : "server")]
        case .sayAck(let ack):
            return ack.json
        case .imageUpload(let uploadID, let sessionID, let data, let thumb, let width, let height):
            return [
                "type": .string("image_upload"),
                "upload_id": .string(uploadID),
                "session_id": .string(sessionID),
                "data": .string(data),
                "thumb": .string(thumb),
                "width": .number(Double(width)),
                "height": .number(Double(height)),
            ]
        case .imageDiscard(let sessionID, let imageID):
            return ["type": .string("image_discard"), "session_id": .string(sessionID), "image_id": .string(imageID)]
        case .imageFetch(let sessionID, let imageID, let variant):
            return [
                "type": .string("image_fetch"), "session_id": .string(sessionID),
                "image_id": .string(imageID), "variant": .string(variant.rawValue),
            ]
        case .setLanguage(let lang):
            return ["type": .string("set_language"), "lang": .string(lang)]
        case .presence(let presence):
            return presence.json.merging(["type": .string("presence")]) { _, new in new }
        case .pushRegister(let registration):
            return registration.json
        case .pushUnregister:
            return ["type": .string("push_unregister")]
        case .ringing(let taskID, let ringID):
            return ["type": .string("ringing"), "task_id": .string(taskID), "ring_id": .string(ringID)]
        case .pushTest(let what):
            return ["type": .string("push_test"), "what": .string(what.rawValue)]
        case .bye:
            return ["type": .string("bye")]
        }
    }
}

/// 本机是哪个平台，给 `hello.platform` 用。
enum ClientPlatform {
    #if os(iOS)
    static let current = "ios"
    #else
    static let current = "macos"
    #endif
}

/// 权限请求的三个答案。字符串必须和 `AppClient._permission` 的白名单一字不差，
/// 拼错的话服务端回一帧 error 而按钮看着像没反应。
enum PermissionDecision: String, CaseIterable, Sendable {
    case allow
    case deny
    case allowAlways = "allow_always"

    /// 按钮上的字。顺序照 ws-client 的 y / n / a。
    var label: String {
        switch self {
        case .allow: return String(localized: "允许")
        case .deny: return String(localized: "拒绝")
        case .allowAlways: return String(localized: "本会话总是")
        }
    }
}

/// 热键。语义原样搬自 `dialog.py` 的 `hotkeys_for`，一个不改。
enum Hotkey: String, CaseIterable, Sendable {
    case approve = "1"
    case deny = "2"
    case status = "3"
    case auto = "5"
    case repeatLast = "0"

    var label: String {
        switch self {
        case .approve: return String(localized: "批准")
        case .deny: return String(localized: "否决")
        case .status: return String(localized: "进度")
        case .auto: return String(localized: "自动")
        case .repeatLast: return String(localized: "重听")
        }
    }
}
