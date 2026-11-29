// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 会话列表的置顶 / 归档 / 恢复（2026-10-05，`docs/2026-10-05-会话列表.md`）。
//
// 规矩都在这个文件里、不在视图里：视图和 `AppModel` 不进单测目标，这里进。

/// 左滑 / 右键菜单上的四个操作。线上名字和网关的 `session_*` 帧一一对应。
enum SessionOp: Equatable, Sendable {
    case pin
    case unpin
    /// `stop`：先停掉会话里在跑 / 等批准 / 排队的活再归档（见 `ArchiveGuard`）。
    case archive(stop: Bool)
    case unarchive

    /// C→S 帧的 `type`。
    var frameType: String {
        switch self {
        case .pin: return "session_pin"
        case .unpin: return "session_unpin"
        case .archive: return "session_archive"
        case .unarchive: return "session_unarchive"
        }
    }

    /// `session_op` 回帧里的 `op`。
    var wire: String {
        switch self {
        case .pin: return "pin"
        case .unpin: return "unpin"
        case .archive: return "archive"
        case .unarchive: return "unarchive"
        }
    }

    /// 乐观更新：这个操作落定之后行该长什么样。
    func applied(to session: AgentSessionInfo) -> AgentSessionInfo {
        var s = session
        switch self {
        case .pin: s.pinned = true
        case .unpin: s.pinned = false
        case .archive: s.archived = true
        case .unarchive: s.archived = false
        }
        return s
    }

    /// 失败时说哪件事没成。
    var failureLabel: String {
        switch self {
        case .pin: return String(localized: "置顶")
        case .unpin: return String(localized: "取消置顶")
        case .archive: return String(localized: "归档")
        case .unarchive: return String(localized: "恢复")
        }
    }
}

/// 列表顺序：**置顶的在最上面**，置顶区内、其余各自按最近活跃排（新的在前）。
///
/// 在 App 这头排而不是让服务端排：增量的 `session_event` 本来就要重排（某个会话
/// 刚有动静就该往上走），而服务端的「最近活跃」还是派活的默认归宿，不能让置顶
/// 改了它的顺序。`last_active_at` 是同一族 ISO 串，字典序就是时间序。
enum SessionOrdering {
    static func active(_ sessions: [AgentSessionInfo]) -> [AgentSessionInfo] {
        sessions.filter { !$0.archived }.sorted(by: before)
    }

    /// 已归档页：不分置顶，按最近活跃。
    static func archived(_ sessions: [AgentSessionInfo]) -> [AgentSessionInfo] {
        sessions.filter(\.archived).sorted { $0.lastActiveAt > $1.lastActiveAt }
    }

    static func before(_ a: AgentSessionInfo, _ b: AgentSessionInfo) -> Bool {
        if a.pinned != b.pinned { return a.pinned }
        if a.lastActiveAt != b.lastActiveAt { return a.lastActiveAt > b.lastActiveAt }
        return a.id < b.id  // 同一时刻的两条别来回跳
    }
}

/// App 手上的全部会话（含已归档的）+ 还没得到答复的乐观操作。
///
/// **乐观更新**：滑一下就先改本地，服务端答 `session_op ok=false`（或者帧根本没
/// 发出去）再改回来。改回来只动这个操作碰过的那一个标记，不整行回退——等答复的
/// 这一会儿里会话的状态 / 红点可能已经被别的事件更新过了。
struct SessionBook: Equatable, Sendable {
    private(set) var sessions: [AgentSessionInfo] = []
    /// 会话 id → 还在等答复的那个操作和它之前的那一行。一个会话同时只认最后一个。
    private(set) var pending: [String: Pending] = [:]

    struct Pending: Equatable, Sendable {
        var op: SessionOp
        var before: AgentSessionInfo
    }

    var active: [AgentSessionInfo] { SessionOrdering.active(sessions) }
    var archived: [AgentSessionInfo] { SessionOrdering.archived(sessions) }

    func session(_ id: String) -> AgentSessionInfo? { sessions.first { $0.id == id } }

    /// 握手 / 重连后的快照：服务端说了算。还在等答复的操作照样叠上去
    /// （快照可能是在服务端处理它之前拍的），答复来了自然落定或回滚。
    mutating func replaceAll(_ list: [AgentSessionInfo]) {
        sessions = list.map(overlay)
        pending = pending.filter { id, _ in sessions.contains { $0.id == id } }
    }

    /// 一个会话变了（`session_event`）。新会话也收（已归档页要看得到）。
    mutating func upsert(_ session: AgentSessionInfo) {
        let row = overlay(session)
        if let index = sessions.firstIndex(where: { $0.id == session.id }) {
            sessions[index] = row
        } else {
            sessions.append(row)
        }
    }

    /// 先改本地。找不到这个会话就什么都不做、返回 false。
    @discardableResult
    mutating func begin(_ op: SessionOp, sessionID: String) -> Bool {
        guard let index = sessions.firstIndex(where: { $0.id == sessionID }) else { return false }
        let current = sessions[index]
        // 同一个会话上一个操作还没答复：回滚时要回到最早那一份，不是中间态。
        let before = pending[sessionID]?.before ?? current
        pending[sessionID] = Pending(op: op, before: before)
        sessions[index] = op.applied(to: current)
        return true
    }

    /// 服务端的答复（或者帧没发出去，`ok == false`）。
    ///
    /// 成功：带回来的那一行直接用（`session_event` 也会到，先到后到都一样）。
    /// 失败：把这个操作碰过的标记改回去，返回给用户看的一句话。
    /// 答复对不上（已经被更新的操作顶掉了）就不动。
    @discardableResult
    mutating func finish(
        op: String, sessionID: String, ok: Bool, session: AgentSessionInfo? = nil, message: String? = nil
    ) -> String? {
        guard let entry = pending[sessionID], entry.op.wire == op else {
            if ok, let session { upsert(session) }
            return nil
        }
        pending[sessionID] = nil
        if ok {
            if let session { upsert(session) }
            return nil
        }
        if let index = sessions.firstIndex(where: { $0.id == sessionID }) {
            var row = sessions[index]
            switch entry.op {
            case .pin, .unpin: row.pinned = entry.before.pinned
            case .archive, .unarchive: row.archived = entry.before.archived
            }
            sessions[index] = row
        }
        let reason = (message?.isEmpty == false) ? message! : String(localized: "没连上 Mac")
        return String(localized: "\(entry.op.failureLabel)没成功：\(reason)")
    }

    private func overlay(_ session: AgentSessionInfo) -> AgentSessionInfo {
        guard let entry = pending[session.id] else { return session }
        return entry.op.applied(to: session)
    }
}

/// 归档前要不要先问一句（2026-10-05）。
///
/// **归档会停掉会话里的活**（`session_archive {stop: true}`）：归档进去还在后台跑、
/// 或者卡在一条列表里看不见的「要你批准」上，模型就一直阻塞在那儿，而用户已经
/// 看不见它了。所以忙着的会话先弹确认、说清楚会停；闲着的直接归档（有撤销条兜底）。
/// 正在通话的那个会话：确认之后先挂断。
enum ArchiveGuard {
    struct Confirmation: Equatable, Sendable {
        var title: String
        var message: String
        var confirmLabel: String
        /// 归档帧带 `stop: true`。
        var stopsTasks: Bool
        /// 先挂断持续通话。
        var hangsUp: Bool
    }

    enum Decision: Equatable, Sendable {
        case archiveNow
        case confirm(Confirmation)
    }

    static func decide(
        _ session: AgentSessionInfo, localDecision: Bool = false, callSessionID: String? = nil
    ) -> Decision {
        let waiting = max(session.waitingCount, localDecision ? 1 : 0)
        let running = session.status == "running"
        let inCall = callSessionID != nil && callSessionID == session.id
        guard waiting > 0 || running || inCall else { return .archiveNow }

        var lines: [String] = []
        if waiting > 0 {
            lines.append(waiting > 1
                ? String(localized: "有 \(waiting) 件事在等你批准，归档会按拒绝处理并停掉任务。")
                : String(localized: "有一件事在等你批准，归档会按拒绝处理并停掉任务。"))
        } else if running {
            lines.append(String(localized: "任务还在跑，归档会先让它停在当前这一步，不会在后台接着跑。"))
        }
        if inCall {
            lines.append(String(localized: "你正在这个会话的通话里，归档会先挂断。"))
        }
        lines.append(String(localized: "对话记录都留着，在「已归档的会话」里能恢复。"))
        let stops = waiting > 0 || running
        let label: String
        switch (stops, inCall) {
        case (true, true): label = String(localized: "挂断、停止并归档")
        case (true, false): label = String(localized: "停止并归档")
        default: label = String(localized: "挂断并归档")
        }
        return .confirm(Confirmation(
            title: String(localized: "归档「\(session.displayTitle)」？"),
            message: lines.joined(separator: "\n"),
            confirmLabel: label,
            stopsTasks: stops,
            hangsUp: inCall
        ))
    }
}

/// 底部那条「已归档 · 撤销」（约 5 秒）。
struct ArchiveUndo: Equatable, Sendable {
    static let duration: TimeInterval = 5

    var sessionID: String
    var title: String
    /// 归档时顺手停掉了任务：撤销只恢复会话，停掉的任务回不来，文案要说。
    var stoppedTasks: Bool
    var shownAt: Date

    var text: String { stoppedTasks ? String(localized: "已归档，任务已停") : String(localized: "已归档「\(title)」") }

    func expired(at now: Date) -> Bool { now.timeIntervalSince(shownAt) >= Self.duration }
}
