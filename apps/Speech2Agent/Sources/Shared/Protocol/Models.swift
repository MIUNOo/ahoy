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
    /// 这个会话此刻挂着几条权限请求（模型阻塞着等人按按钮）。
    var pendingPermissions: Int
    /// 有结果但还没念给用户听的任务数。
    var unreadReports: Int

    init(json: [String: JSONValue]) {
        id = json["id"]?.stringValue ?? ""
        title = json["title"]?.stringValue ?? ""
        workdir = json["workdir"]?.stringValue ?? ""
        status = json["status"]?.stringValue ?? "idle"
        lastActiveAt = json["last_active_at"]?.stringValue ?? ""
        archived = json["archived"]?.boolValue ?? false
        pendingPermissions = json["pending_permissions"]?.intValue ?? 0
        unreadReports = json["unread_reports"]?.intValue ?? 0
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
    ///
    /// 计数（M5）优先于状态字段：一个会话可能同时挂着好几条请求，而
    /// `status` 只有一个值；反过来，任务已经跑完但播报还没念，状态是
    /// idle，红点也该亮着 —— 那正是"有结果在等你听"。
    var needsAttention: Bool {
        status == "waiting" || pendingPermissions > 0 || unreadReports > 0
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

    var id: String { taskID }

    init(json: [String: JSONValue]) {
        sessionID = json["session_id"]?.stringValue ?? ""
        taskID = json["task_id"]?.stringValue ?? ""
        text = json["text"]?.stringValue ?? ""
        kind = json["kind"]?.stringValue ?? "done"
    }

    init(sessionID: String, taskID: String, text: String, kind: String) {
        self.sessionID = sessionID
        self.taskID = taskID
        self.text = text
        self.kind = kind
    }

    /// 在等你拍板，而不是干完了。标题、CallKit 来电名都看它。
    var needsDecision: Bool {
        kind == "needs_confirm" || kind == "needs_plan" || kind == "needs_choice"
    }

    var title: String { needsDecision ? "需要你批准" : "任务完成" }

    /// 通知正文：播报稿前 60 字。通知栏本来也放不下更多，而全文接听后会念。
    var preview: String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.count > 60 ? String(trimmed.prefix(60)) + "…" : trimmed
    }
}

// ── Mac 网关控制台（2026-09-16）────────────────────────────────
//
// 方案见 `docs/2026-09-16-Mac控制台方案.md`。这三个类型放在 Protocol 这个
// 文件里，有一条不那么体面但很实在的理由：**这个工程不能随便加 .swift 文件**
// ——`project.pbxproj` 用的是手写 UUID 的显式文件引用，新文件不改它就编不
// 进去，而那个文件里有用户手填的 DEVELOPMENT_TEAM，是禁区。能编进单测
// target 的文件就这么几个（见 pbxproj 里 Speech2AgentTests 的 Sources 段），
// 而下面这套东西——帧的解码、时长的措辞、"我主动重启"和"它自己崩了"的
// 区分——恰恰是这次最该被测钉住的部分。所以它们住在这儿。

/// `status` 帧里的一条连接：谁连着、连了多久、绑在哪个会话上。
///
/// 字段照服务端 `AppClient.snapshot()`。**`peer` 是 `IP:port`，不是设备名**
/// ——仓库里目前没有任何字段能给出「你的 iPhone」这种人话标签（`hello` 里
/// 只有不可读的 `device_token`）。补一个 `device_name` 是另一件事，见方案
/// 文档的「已知缺口」。这里如实显示地址，不去猜。
struct GatewayPeer: Identifiable, Equatable, Sendable {
    var peer: String
    /// 这条连接此刻绑在哪个 agent 会话上。停在列表页时是空的。
    var agentSessionID: String
    var connectedSeconds: Int

    /// `IP:port` 里的端口每条连接都不同，拿它当 id 够唯一——**这一点是要紧
    /// 的**：一台设备可以同时开好几条连接（用户的 iPhone 真这么干过，同一台
    /// 手机两个 CallSession），用 IP 当 id 的话两行会撞成一行。
    var id: String { peer }

    init(json: [String: JSONValue]) {
        peer = json["peer"]?.stringValue ?? "unknown"
        agentSessionID = json["agent_session_id"]?.stringValue ?? ""
        connectedSeconds = json["connected_seconds"]?.intValue ?? 0
    }

    init(peer: String, agentSessionID: String = "", connectedSeconds: Int = 0) {
        self.peer = peer
        self.agentSessionID = agentSessionID
        self.connectedSeconds = connectedSeconds
    }

    /// 「连了多久」。菜单栏面板一行就那么宽，精确到秒没人看——超过一分钟
    /// 就只报分钟，超过一小时就报小时+分钟。
    var durationLabel: String {
        let seconds = max(0, connectedSeconds)
        if seconds < 60 { return "\(seconds) 秒" }
        if seconds < 3600 { return "\(seconds / 60) 分" }
        return "\(seconds / 3600) 小时 \(seconds % 3600 / 60) 分"
    }
}

/// `status` 帧：这个网关进程上此刻谁连着。
struct GatewayStatus: Equatable, Sendable {
    var count: Int
    var clients: [GatewayPeer]

    init(json: [String: JSONValue]) {
        let rows = (json["clients"]?.arrayValue ?? []).compactMap(\.objectValue)
        clients = rows.map(GatewayPeer.init(json:))
        // 服务端给的 count 优先：它数的是自己手上那个集合，而 clients 数组
        // 将来可能被截断（连接多到一屏放不下时）。缺了才拿数组长度兜底。
        count = json["count"]?.intValue ?? clients.count
    }

    init(count: Int, clients: [GatewayPeer]) {
        self.count = count
        self.clients = clients
    }

    var summary: String {
        count == 0 ? "没有客户端连着" : "\(count) 个客户端连着"
    }
}

/// Mac 控制台的状态机：网关这个常驻进程在不在跑，以及**我按下的那次启停
/// 走到哪了**。
///
/// 两件事必须分开，这是整块功能里最容易做错的一处：
///
/// 1. **「网关活不活」≠「我这条 WS 连接活不活」。** `GatewayClient.status ==
///    .connected` 只证明握手成功过一次；网关崩了之后 `URLSessionWebSocketTask`
///    要等 `receive()` 抛异常才感知得到，中间有几秒到十几秒的滞后。所以
///    `run` 的真值只能来自一次独立查询（`gatewayctl.sh status ws` 的**退出
///    码**），不能拿连接状态顶替。
/// 2. **自己重启自己会打断自己的连接。** 点「重启」，`launchctl kickstart -k`
///    杀掉进程再拉起，App 自己那条 WS 必然断一次、重连一次，会话页会闪一条
///    「未连接网关」的红横幅——和「网关自己崩了」长得一模一样。用户只能猜
///    是不是自己按坏了。`phase` 就是用来把这两种断线分开的：只要它不是
///    `.idle`，这次断线就是我按出来的，横幅换个说法（见 `note`）。
///
/// 只管状态和判断（能单测），真正的副作用——跑 `Process()`、发 `status`
/// 帧、起闹钟——都交给 `AppModel`。和 `ReportHandoff` 同一个套路。
struct GatewayConsole: Equatable {
    /// 控制台上那三个按钮。`rawValue` 直接就是 `gatewayctl.sh` 的动作名。
    enum Action: String, CaseIterable, Sendable {
        case start
        case stop
        case restart

        var label: String {
            switch self {
            case .start: return "启动"
            case .stop: return "停止"
            case .restart: return "重启"
            }
        }
    }

    /// 网关进程此刻在不在跑。**`unknown` 不等于 `stopped`**：还没查过就说
    /// 「已停止」，用户会以为自己的网关挂了，然后去按一下本来不必按的启动。
    enum Run: Equatable, Sendable {
        case unknown
        case running
        case stopped
    }

    /// 「我正在动它」走到哪了。
    enum Phase: Equatable, Sendable {
        case idle
        /// 脚本还在跑（`launchctl` 那一下要两三秒）。
        case acting(Action)
        /// 脚本跑完了，在等我自己那条 WS 重新连上来。
        ///
        /// 为什么要多这一档：脚本一退出就把状态清成 `.idle` 的话，接下来
        /// 那几秒重连期间横幅又变回「未连接网关」的红色——用户刚按完重启
        /// 就看见一条报错，正是这一档要避免的体验。
        case waitingForReconnect(Action)
    }

    private(set) var run: Run = .unknown
    private(set) var phase: Phase = .idle
    /// 上一次操作失败了的话，这里是给人看的那句话。
    private(set) var failure: String?

    /// 退出码 → 状态。**只看退出码**：`gatewayctl.sh` 打印的是
    /// 「运行中（launchd，登录自启）」这类给人读的中文，脚本改一个字，
    /// 任何字符串匹配都会**静默**失效（不报错，只是从此永远显示错的）。
    static func run(forExitCode code: Int32) -> Run {
        code == 0 ? .running : .stopped
    }

    /// 查到了一次状态。
    ///
    /// **我正在动它的时候，查到什么都不算数**：`restart` 中间必然有一小段
    /// 端口没人监听，这时的查询结果是「已停止」——照单全收的话，用户刚点
    /// 完重启就看见「网关：已停止」，然后手贱再点一次启动。
    mutating func observed(exitCode: Int32) {
        guard phase == .idle else { return }
        run = Self.run(forExitCode: exitCode)
    }

    /// 按下了一个按钮。返回 false = 上一个动作还没跑完，这一下不该再发。
    @discardableResult
    mutating func begin(_ action: Action) -> Bool {
        guard phase == .idle else { return false }
        phase = .acting(action)
        failure = nil
        return true
    }

    /// 脚本跑完了。
    mutating func finished(exitCode: Int32) {
        guard case .acting(let action) = phase else { return }
        guard exitCode == 0 else {
            phase = .idle
            failure = "\(action.label)失败（退出码 \(exitCode)），日志在 ~/Library/Logs/speech2agent/"
            return
        }
        failure = nil
        switch action {
        case .stop:
            // 停成功了就是停了，没有什么要等的。
            run = .stopped
            phase = .idle
        case .start, .restart:
            // 乐观写一下：`gatewayctl.sh start` 自己会先确认 launchd 起来了
            // 才退 0。不过这个值只顶到下一次 `observed()`，那才是权威的。
            run = .running
            phase = .waitingForReconnect(action)
        }
    }

    /// 我那条 WS 连回来了。
    mutating func reconnected() {
        guard case .waitingForReconnect = phase else { return }
        phase = .idle
    }

    /// 等太久了还没连回来。**不把 run 改成 stopped**：网关可能好好地跑着，
    /// 连不上的原因在别处（地址改了、token 不对）。只说清楚"没连回来"。
    mutating func gaveUpWaiting() {
        guard case .waitingForReconnect(let action) = phase else { return }
        phase = .idle
        failure = "\(action.label)之后一直没能重新连上网关，检查设置页的地址和 token"
    }

    var isIdle: Bool { phase == .idle }

    var isWaitingForReconnect: Bool {
        if case .waitingForReconnect = phase { return true }
        return false
    }

    /// 断线横幅那句话。**只有我自己按出来的那次断线才有值**——网关自己崩了
    /// 照旧走原来那条红的（见 `ConnectionBanner`）。
    var note: String? {
        switch phase {
        case .idle: return nil
        case .acting(let action): return "网关\(action.label)中，稍等"
        case .waitingForReconnect(let action): return "网关已\(action.label)，正在重新连接…"
        }
    }

    /// 菜单栏面板上那一行。
    var statusLabel: String {
        if let note { return note }
        switch run {
        case .unknown: return "网关：查询中…"
        case .running: return "网关：运行中"
        case .stopped: return "网关：已停止"
        }
    }

    /// 已经在跑了就没必要按「启动」；正在忙的时候三个都不给按。
    var canStart: Bool { isIdle && run != .running }
    var canStop: Bool { isIdle && run != .stopped }
}
