// SPDX-License-Identifier: AGPL-3.0-only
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
    /// 置顶（2026-10-05）：列表里固定在最上面（`SessionOrdering`）。
    var pinned: Bool
    /// 这个会话此刻挂着几条权限请求（模型阻塞着等人按按钮）。
    var pendingPermissions: Int
    /// 有结果、但用户既没听过也没看过的汇报数（做完了 / 出错了）。2026-10-05 起
    /// **不含「要你批准」**（那是 `pendingPermissions` 的事），会话页上看到文字就清零。
    var unreadReports: Int
    /// 钉在哪家 AI 接口上（2026-11-05，多接口）。老网关 / 老 task-server 不带 = nil，列表那一行
    /// 就不显示接口名。
    var provider: String?
    var providerName: String?
    /// 模型和强度（2026-11-14，选模型和强度）。老网关 / 老 task-server 不带 = `model` 为 nil，
    /// 会话页顶上不出那颗胶囊。`model` 是这一轮会用的（没选 = 那家的默认），`modelCustom` =
    /// 会话里选过；`effort` 是选的档（nil = 默认），`effortLabel` 是胶囊上显示的那个字。
    var model: String?
    var modelLabel: String
    var modelCustom: Bool
    var effort: String?
    var effortLabel: String
    var effortSupported: Bool

    init(json: [String: JSONValue]) {
        id = json["id"]?.stringValue ?? ""
        title = json["title"]?.stringValue ?? ""
        workdir = json["workdir"]?.stringValue ?? ""
        status = json["status"]?.stringValue ?? "idle"
        lastActiveAt = json["last_active_at"]?.stringValue ?? ""
        archived = json["archived"]?.boolValue ?? false
        pinned = json["pinned"]?.boolValue ?? false
        pendingPermissions = json["pending_permissions"]?.intValue ?? 0
        unreadReports = json["unread_reports"]?.intValue ?? 0
        provider = json["provider"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        providerName = json["provider_name"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 } ?? provider
        let modelID = json["model"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        model = modelID
        // 服务端给的名字是中文写的（「Opus（最新）」「高」），英文界面上换成读得懂的（`ServerText` / `EffortNames`）。
        modelLabel = json["model_label"]?.stringValue.flatMap { $0.isEmpty ? nil : ServerText.modelName($0, id: modelID ?? $0) } ?? modelID ?? ""
        modelCustom = json["model_custom"]?.boolValue ?? false
        let effortID = json["effort"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        effort = effortID
        effortLabel = json["effort_label"]?.stringValue.map { EffortNames.display(label: $0, effort: effortID) }
            ?? effortID.map(EffortNames.label) ?? ""
        effortSupported = json["effort_supported"]?.boolValue ?? false
    }

    /// 会话页顶上那颗胶囊上的字：`gpt-6.1-sol · 高`。没有强度这回事 / 不知道默认档就只有模型名。
    /// nil = 不显示胶囊（老服务端）。
    var modelChipText: String? {
        guard model != nil, !modelLabel.isEmpty else { return nil }
        return effortLabel.isEmpty ? modelLabel : "\(modelLabel) · \(effortLabel)"
    }

    /// 列表那一行右下角：`DeepSeek · 11-05 14:20`。没有接口名就只有时间。
    func providerLine(time: String) -> String {
        guard let providerName else { return time }
        return time.isEmpty ? providerName : "\(providerName) · \(time)"
    }

    var displayTitle: String { title.isEmpty ? String(localized: "（未命名）") : title }

    /// 找不到这个会话时标题位置上的字。中文和列表标题「会话」是同一个词，英文不是（Sessions / Session），
    /// 所以单独一个键（2026-12-12）。
    static var fallbackTitle: String { String(localized: "SESSION_FALLBACK_TITLE", defaultValue: "会话") }

    /// 列表页那一列中文状态。服务端的枚举是 idle / running / waiting。
    var statusLabel: String {
        switch status {
        case "running": return String(localized: "在跑")
        case "waiting": return String(localized: "等你批准")
        case "idle": return String(localized: "空闲")
        default: return status
        }
    }

    /// `waiting` 要在列表上一眼看得见 —— 它意味着模型正阻塞着等人按按钮。
    ///
    /// 计数（M5）优先于状态字段：一个会话可能同时挂着好几条请求，而
    /// `status` 只有一个值；反过来，任务已经跑完但播报还没念，状态是
    /// idle，红点也该亮着 —— 那正是"有结果在等你听"。
    var needsAttention: Bool {
        needsDecision || unreadReports > 0
    }

    /// 在等你拍板（2026-10-05 起和「有新汇报」分开说）：看过不算处理，批准 /
    /// 拒绝 / 取消之后才不等。
    var needsDecision: Bool { waitingCount > 0 }

    /// 等你拍板的件数。状态是 waiting 但计数还没跟上（老 task-server、或者推送
    /// 顺序）时至少算一件。
    var waitingCount: Int {
        max(pendingPermissions, status == "waiting" ? 1 : 0)
    }

    /// 红点旁边那个数字。两个计数加一起 —— 用户要的是"这个会话有几件事
    /// 等我"，不是"其中几件是权限、几件是播报"（点进去自然看得见）。
    var attentionCount: Int { pendingPermissions + unreadReports }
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

/// 一条等着念给你听的播报（M6 的回拨）。
///
/// 字段照服务端 `AppClient.send_report`。`kind` 就是任务状态，不另分一套：
/// 权限请求和回合结束走同一套通知——它们的交互（响铃、接听、在会话页里
/// 听）一模一样，分成两条帧只会让 App 维护两份响铃逻辑。
struct IncomingReport: Identifiable, Equatable, Sendable {
    var sessionID: String
    var taskID: String
    var text: String
    var kind: String
    /// 这一轮响铃的 id（2026-12-05 真推送）：同一轮的 WS 铃和推送铃共用它，CallKit 的 UUID 由它算
    /// （`RingID.callUUID`），App 拿它去重。只有报了 `hello.device_id` 的连接、新网关才带；nil = 老样子。
    var ringID: String?

    var id: String { taskID }

    init(json: [String: JSONValue]) {
        sessionID = json["session_id"]?.stringValue ?? ""
        taskID = json["task_id"]?.stringValue ?? ""
        text = json["text"]?.stringValue ?? ""
        kind = json["kind"]?.stringValue ?? "done"
        let ring = json["ring_id"]?.stringValue
        ringID = ring.flatMap { RingID.isPlausible($0) ? $0 : nil }
    }

    init(sessionID: String, taskID: String, text: String, kind: String, ringID: String? = nil) {
        self.sessionID = sessionID
        self.taskID = taskID
        self.text = text
        self.kind = kind
        self.ringID = ringID
    }

    /// 在等你拍板，而不是干完了。标题、CallKit 来电名都看它。
    var needsDecision: Bool {
        kind == "needs_confirm" || kind == "needs_plan" || kind == "needs_choice"
    }

    var title: String { needsDecision ? String(localized: "需要你批准") : String(localized: "任务完成") }

    /// 通知正文：播报稿前 60 字。通知栏本来也放不下更多，而全文接听后会念。
    var preview: String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.count > 60 ? String(trimmed.prefix(60)) + "…" : trimmed
    }
}
