import Foundation

/// task-server 那边的一条 Claude 对话。字段照 `taskclient.AgentSession.as_dict()`。
///
/// 所有字段都给了默认值：会话列表是服务端说了算的东西，将来那边加字段、
/// 某一条恰好缺 `workdir`，不该让整帧解不出来、列表页整个空掉。
struct AgentSessionInfo: Identifiable, Equatable, Sendable {
    var id: String
    var title: String
    var workdir: String
    var status: String
    var lastActiveAt: String
    var archived: Bool

    init(json: [String: JSONValue]) {
        id = json["id"]?.stringValue ?? ""
        title = json["title"]?.stringValue ?? ""
        workdir = json["workdir"]?.stringValue ?? ""
        status = json["status"]?.stringValue ?? "idle"
        lastActiveAt = json["last_active_at"]?.stringValue ?? ""
        archived = json["archived"]?.boolValue ?? false
    }

    var displayTitle: String { title.isEmpty ? "（未命名）" : title }

    /// 列表页那一列中文状态。服务端的枚举是 idle / running / waiting。
    var statusLabel: String {
        switch status {
        case "running": return "在跑"
        case "waiting": return "等你批准"
        case "idle": return "空闲"
        default: return status
        }
    }

    /// `waiting` 要在列表上一眼看得见 —— 它意味着模型正阻塞着等人按按钮。
    var needsAttention: Bool { status == "waiting" }
}

/// transcript 里的一条事件。`payload` 每种 kind 一套字段，不解释，取用时现拿。
struct TranscriptEvent: Identifiable, Equatable, Sendable {
    var sessionID: String
    var seq: Int
    var kind: String
    var ts: String
    var taskID: String?
    var payload: [String: JSONValue]

    /// seq 是会话内递增的，拿它当 id 正好（服务端按 seq 去重，见 `_send_transcript`）。
    var id: Int { seq }

    init(sessionID: String, seq: Int, event: [String: JSONValue]) {
        self.sessionID = sessionID
        self.seq = seq
        kind = event["kind"]?.stringValue ?? ""
        ts = event["ts"]?.stringValue ?? ""
        taskID = event["task_id"]?.stringValue
        payload = event["payload"]?.objectValue ?? [:]
    }

    func text(_ key: String) -> String { payload[key]?.stringValue ?? "" }
}

/// 一条挂着的权限请求。字段照 `executor._request_view`。
///
/// `kind` 服务端有三种：confirm（要授权的工具调用）、choice（多选提问）、
/// plan（计划待批）。前者答 `permission`，choice 答 `answer` —— 两条不同的
/// 上行帧，混了就是按了没反应。
struct PermissionRequest: Identifiable, Equatable, Sendable {
    var requestID: String
    var taskID: String
    var sessionID: String
    var kind: String
    var tool: String
    var toolUseID: String
    var description: String
    var input: [String: JSONValue]
    var question: String
    var options: [String]
    var planText: String

    var id: String { requestID }

    init(json: [String: JSONValue]) {
        requestID = json["request_id"]?.stringValue ?? ""
        taskID = json["task_id"]?.stringValue ?? ""
        sessionID = json["session_id"]?.stringValue ?? ""
        kind = json["kind"]?.stringValue ?? "confirm"
        tool = json["tool"]?.stringValue ?? ""
        toolUseID = json["tool_use_id"]?.stringValue ?? ""
        description = json["description"]?.stringValue ?? ""
        input = json["input"]?.objectValue ?? [:]
        question = json["question"]?.stringValue ?? ""
        options = (json["options"]?.arrayValue ?? []).map(\.displayText)
        planText = json["plan_text"]?.stringValue ?? ""
    }

    /// 是不是「岔路口」——选项按钮那种，而不是允许/拒绝那种。
    var isChoice: Bool { kind == "choice" }

    /// 行内那句话。confirm 用 description，choice 用 question（缺了退回 description）。
    var prompt: String {
        if isChoice {
            return question.isEmpty ? description : question
        }
        return description
    }
}
