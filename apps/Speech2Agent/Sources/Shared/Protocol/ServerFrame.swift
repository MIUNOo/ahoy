// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// S→C 的文本帧。
///
/// 解码故意宽容：先当成一个 JSON 对象读进来，再按 `type` 挑字段。理由是
/// 服务端随时可能往某帧上加字段（M6 的 `report` 就是这么加进来的），而
/// `JSONDecoder` 配 struct 的严格解码遇到形状不符会整帧抛错 —— 表现是屏幕
/// 突然不再更新，日志里只有一句 typeMismatch。认不出的帧走 `.unknown`，
/// 记一行日志接着跑。
enum ServerFrame: Equatable {
    case asrPartial(text: String)
    case asrFinal(text: String)
    case sayStart(text: String)
    case sayEnd
    /// 这句作废了（2026-09-29）：它说的事已经过去了（比如「要你批准」念到一半
    /// 你已经批了）。已经缓冲的音频立刻清掉，紧接着会来这一句的 `say_end`。
    /// `speechID`（2026-10-21）：手机本机播报时带上那句的编号，手机只停这一句（合成和播放一起停）。
    case sayAbort(reason: String, speechID: String? = nil)
    /// 手机本机播报（2026-10-21）：网关不推这句的音频，请手机自己合成、播放，播完回 `say_ack`。
    case say(SayRequest)
    /// 网关确认这条连接的播报在哪合成（2026-10-21）：`client` = 手机本机。
    case ttsMode(client: Bool)
    case sessionList(sessions: [AgentSessionInfo])
    /// `bound == true` 表示「你现在绑在这个会话上」（可能是 session_open 的
    /// 答复，也可能是没发 session_open 就派活、服务端替我们选的那个）；
    /// 否则只是某个会话状态变了，列表页更新一行。
    case sessionEvent(session: AgentSessionInfo, bound: Bool)
    case transcript(TranscriptEvent)
    case permissionRequest(PermissionRequest)
    case taskEvent(task: [String: JSONValue])
    /// 有一条播报要念给你听 —— 响铃（M6）。
    case report(IncomingReport)
    /// 铃收起来：别人接走了 / 超时 / 被拒。
    /// `ended`：`reason` 是 stale 时，那一轮其实是怎么结束的（老网关不带）。
    case reportTaken(taskID: String, reason: String, ended: String? = nil)
    /// 接听时带了 `hold` 的那通汇报电话（2026-12-29）：`now` = 马上念的是哪条、念完先别挂；
    /// nil = 在等的都念完了，可以挂。`taskID` 是接起来的那条。
    case reportCall(taskID: String, now: String?)
    /// 「这个网关上此刻谁连着」——答 C→S 的 `status`（Mac 控制台，2026-09-16）。
    case status(GatewayStatus)
    /// 持续通话状态（2026-09-28）：还在不在通话里、现在谁在说。
    /// `autoApprove`：自动批准开着没（2026-09-28 晚）。老网关 / 服务端查不到就是 nil。
    /// `capabilities`：网关认哪些通话能力（2026-10-13，通话中才带，比如 `mute`）。
    /// 老网关不带 = nil。
    case callState(active: Bool, phase: CallPhase, autoApprove: Bool? = nil, capabilities: [String]? = nil)
    /// 自动批准开关的真实值（2026-09-30）：连上时、每次按 5 之后、谁切了开关时各来
    /// 一帧，通话内外都有。会话页的「自动」切换按钮照它显示（`AutoApproveToggle`）。
    case autoState(enabled: Bool)
    /// 一次文件改动的完整 diff（2026-10-02），答 C→S 的 `diff_fetch`。取不到时
    /// 是 `.failed`（帧里带 `error`）。
    case diff(id: String, load: DiffLoad)
    /// 置顶 / 归档 / 恢复的答复（2026-10-05）。`ok == false` 时带中文 `message`，
    /// App 回滚那一行的乐观更新（`SessionBook.finish`）。
    case sessionOp(op: String, sessionID: String, ok: Bool, session: AgentSessionInfo?, message: String?)
    /// `code`：服务端给的错误种类（没有就是 nil）。`no_audio` = 上行没声音
    /// （`noAudioCode`，2026-10-15 起 App 认它：取消静音时撤这条横幅）。
    case error(message: String, code: String? = nil)
    /// 握手后网关报一次它认哪些能力（2026-10-20，比如 `mute`、`client_asr`）。老网关不发。
    /// `server`（2026-12-06）：网关的版本和协议（`ServerVersionInfo`）；老网关不带 = nil。
    case capabilities([String], server: ServerVersionInfo? = nil)
    /// 网关确认这条连接的识别在哪做（2026-10-20）：`client` = 手机本机识别（手机停送音频）。
    case asrMode(client: Bool)
    /// 本机识别的这一句网关不认 / 作废了（2026-10-20）：不在听、静音、挂断、切换识别方式。
    case utteranceDrop(id: String, reason: String)
    /// 握手时 token 不对：`error {code: "unauthorized"}`，服务端紧接着以 close
    /// code 4003 关连接（2026-09-24）。单拆一个 case，因为客户端对它的反应和
    /// 别的 error 完全不同——**停止自动重试**（见 `ConnectionFailure`）。
    case unauthorized(message: String)
    /// 答 `image_upload`（2026-11-01）：`ok` 时带服务端给的 id 和尺寸，否则带中文 `message`。
    case imageAck(uploadID: String, sessionID: String, ok: Bool, image: ImageRef?, message: String?)
    /// 这个会话此刻「待发」的图（整份）。绑定会话时一帧，之后每次变一帧。托盘照它显示。
    case imagePending(sessionID: String, images: [ImageRef])
    /// 答 `image_fetch`：一张图的字节（base64）或取不到的原因。
    case image(ImageFetchResult)
    /// 答 `providers_fetch`（2026-11-05）：新建会话页能选哪几家 AI 接口、默认哪家。没有 Key。
    case providers(ProviderMenu)
    /// 答 `models_fetch`（2026-11-14）：这家有哪些模型、每个有哪几档强度。
    case models(ModelMenu)
    /// 答 `hello.lang` / `set_language`（2026-11-28）：网关确认这条连接的语言；
    /// `clientSpeechRequired` = 这门语言要手机本机识别和播报（英文就是）。
    case language(lang: AppLanguage, clientSpeechRequired: Bool)
    /// 答 `projects_fetch` / `project_favorite`（2026-11-28）：选项目的列表 + 默认选谁。
    case projects(ProjectList)
    /// 申请访问的进度 / 结果（2026-11-28）：`pending` → Mac 上点了之后 `allowed_once` / `added` / `denied` / `expired`。
    case projectAccess(ProjectAccess)
    /// 建会话时目录没过校验（2026-11-28）：`error` 带 `code`（`workdir_not_allowed` 等）和
    /// `project_id` / `can_request`。单拆一个 case：它驱动选择器和「申请」按钮，不是红横幅。
    case projectError(ProjectError)
    /// 真推送登记的状态（2026-12-05）：答 `push_register`，以及连上时这台设备的记录不可用时发一次。
    case pushState(PushState)
    /// 答 C→S `push_test`。
    case pushTest(PushTestResult)
    case unknown(type: String)

    /// 鉴权失败那帧 error 的 `code`。和服务端 `ws_server.ERROR_CODE_UNAUTHORIZED` 一字不差。
    static let unauthorizedCode = "unauthorized"
    /// 上行没声音那帧 error 的 `code`（`ws_server._uplink_notifier`）。
    static let noAudioCode = "no_audio"
    /// 握手没走完那帧 error 的 `code`（`ws_server.ERROR_CODE_HANDSHAKE`，2026-10-31）。
    static let handshakeCode = "handshake"

    /// 这条 error 是不是「这条连接没握上手」——是的话连接层自己会重连，不挂红横幅
    /// （2026-10-31 iroh 真机：中继慢、握手超时，重连上之后「握手超时」还一直挂着）。
    /// 老网关不带 code，按文案认（握手时网关还不知道这条连接的语言，文案总是中文；
    /// 英文那句也认上，免得哪天网关改了）。
    static func isHandshakeFailure(message: String, code: String?) -> Bool {
        code == handshakeCode || message.hasPrefix("握手") || message.lowercased().hasPrefix("handshake")
    }
    /// 鉴权失败时服务端关连接用的 close code（`ws_server.CLOSE_UNAUTHORIZED`）。
    static let unauthorizedCloseCode = 4003

    static func decode(_ text: String) -> ServerFrame? {
        guard let data = text.data(using: .utf8),
              let root = try? JSONDecoder().decode([String: JSONValue].self, from: data),
              let type = root["type"]?.stringValue
        else { return nil }
        return decode(type: type, root: root)
    }

    static func decode(type: String, root: [String: JSONValue]) -> ServerFrame {
        func str(_ key: String) -> String { root[key]?.stringValue ?? "" }
        switch type {
        case "asr_partial": return .asrPartial(text: str("text"))
        case "asr_final": return .asrFinal(text: str("text"))
        case "say_start": return .sayStart(text: str("text"))
        case "say_end": return .sayEnd
        case "say_abort": return .sayAbort(reason: str("reason"), speechID: root["speech_id"]?.stringValue)
        case "say":
            guard let request = SayRequest(json: root) else { return .unknown(type: "say（缺字段）") }
            return .say(request)
        case "tts_mode": return .ttsMode(client: str("mode") == "client")
        case "session_list":
            let rows = (root["sessions"]?.arrayValue ?? []).compactMap(\.objectValue)
            return .sessionList(sessions: rows.map(AgentSessionInfo.init(json:)))
        case "session_event":
            let session = AgentSessionInfo(json: root["session"]?.objectValue ?? [:])
            return .sessionEvent(session: session, bound: root["bound"]?.boolValue ?? false)
        case "transcript":
            return .transcript(TranscriptEvent(
                sessionID: str("session_id"),
                seq: root["seq"]?.intValue ?? 0,
                event: root["event"]?.objectValue ?? [:]
            ))
        case "permission_request":
            // 这一帧是平铺的（`send_text("permission_request", **request)`），
            // 没有嵌一层 payload —— 别照着别的帧的样子去掏 root["request"]。
            return .permissionRequest(PermissionRequest(json: root))
        case "task_event":
            return .taskEvent(task: root["task"]?.objectValue ?? [:])
        case "report":
            // 和 permission_request 一样是平铺的（`send_text("report", ...)`）。
            return .report(IncomingReport(json: root))
        case "report_taken":
            return .reportTaken(taskID: str("task_id"), reason: str("reason"), ended: root["ended"]?.stringValue)
        case "report_call":
            return .reportCall(taskID: str("task_id"), now: root["now"]?.stringValue)
        case "status":
            // 和 permission_request / report 一样是平铺的
            // （`send_text("status", **snapshot)`），没有嵌一层 payload。
            return .status(GatewayStatus(json: root))
        case "call_state":
            return .callState(
                active: root["active"]?.boolValue ?? false,
                phase: CallPhase(wire: str("phase")),
                autoApprove: root["auto_approve"]?.boolValue,
                capabilities: root["capabilities"]?.arrayValue?.compactMap(\.stringValue)
            )
        case "auto_state":
            return .autoState(enabled: root["enabled"]?.boolValue ?? false)
        case "diff":
            // 平铺的（`send_text("diff", **data)`）。
            let id = str("diff_id")
            if let message = root["error"]?.stringValue {
                return .diff(id: id, load: .failed(message))
            }
            return .diff(id: id, load: .loaded(FileDiffDetail(json: root)))
        case "session_op":
            return .sessionOp(
                op: str("op"),
                sessionID: str("session_id"),
                ok: root["ok"]?.boolValue ?? false,
                session: root["session"]?.objectValue.map(AgentSessionInfo.init(json:)),
                message: root["message"]?.stringValue
            )
        case "language":
            return .language(lang: AppLanguage.fromWire(root["lang"]?.stringValue),
                             clientSpeechRequired: root["client_speech_required"]?.boolValue ?? false)
        case "capabilities":
            return .capabilities(root["capabilities"]?.arrayValue?.compactMap(\.stringValue) ?? [],
                                 server: ServerVersionInfo(json: root["server"]))
        case "asr_mode":
            return .asrMode(client: str("mode") == "client")
        case "utterance_drop":
            return .utteranceDrop(id: str("utterance_id"), reason: str("reason"))
        case "image_ack":
            return .imageAck(
                uploadID: str("upload_id"),
                sessionID: str("session_id"),
                ok: root["ok"]?.boolValue ?? false,
                image: root["image"]?.objectValue.flatMap(ImageRef.init(json:)),
                message: root["message"]?.stringValue
            )
        case "image_pending":
            return .imagePending(sessionID: str("session_id"), images: ImageRef.list(root["images"]))
        case "image":
            // 平铺的（`send_text("image", ...)`），和 diff 一样。
            return .image(ImageFetchResult(json: root))
        case "providers":
            // 平铺的（`send_text("providers", **data)`）。
            return .providers(ProviderMenu(json: root))
        case "models":
            return .models(ModelMenu(json: root))
        case "projects":
            return .projects(ProjectList(json: root))
        case "project_access":
            return .projectAccess(ProjectAccess(json: root))
        case "push_state":
            return .pushState(PushState(json: root))
        case "push_test":
            return .pushTest(PushTestResult(json: root))
        case "error":
            if str("code") == unauthorizedCode {
                return .unauthorized(message: str("message"))
            }
            if ProjectError.codes.contains(str("code")) {
                return .projectError(ProjectError(
                    message: str("message"), code: str("code"),
                    projectID: root["project_id"]?.stringValue,
                    canRequest: root["can_request"]?.boolValue ?? false))
            }
            return .error(message: str("message"), code: root["code"]?.stringValue)
        default:
            return .unknown(type: type)
        }
    }
}

extension ServerFrame {
    /// 给主线程卡顿检测（`MainThreadWatchdog.mark`）用的一个短名字：只有帧的种类，
    /// 不带内容——每一帧都要调，拼一整段 transcript 进来不值当。
    var kindForWatchdog: String {
        switch self {
        case .asrPartial: return "asr_partial"
        case .asrFinal: return "asr_final"
        case .sayStart: return "say_start"
        case .sayEnd: return "say_end"
        case .sayAbort: return "say_abort"
        case .say: return "say"
        case .ttsMode: return "tts_mode"
        case .sessionList: return "session_list"
        case .sessionEvent: return "session_event"
        case .transcript: return "transcript"
        case .permissionRequest: return "permission_request"
        case .taskEvent: return "task_event"
        case .report: return "report"
        case .reportTaken: return "report_taken"
        case .reportCall: return "report_call"
        case .status: return "status"
        case .callState: return "call_state"
        case .autoState: return "auto_state"
        case .diff: return "diff"
        case .sessionOp: return "session_op"
        case .error: return "error"
        case .capabilities: return "capabilities"
        case .asrMode: return "asr_mode"
        case .utteranceDrop: return "utterance_drop"
        case .unauthorized: return "unauthorized"
        case .imageAck: return "image_ack"
        case .imagePending: return "image_pending"
        case .image: return "image"
        case .providers: return "providers"
        case .models: return "models"
        case .projects: return "projects"
        case .projectAccess: return "project_access"
        case .projectError: return "project_error"
        case .language: return "language"
        case .pushState: return "push_state"
        case .pushTest: return "push_test"
        case .unknown(let type): return "unknown(\(type))"
        }
    }
}
