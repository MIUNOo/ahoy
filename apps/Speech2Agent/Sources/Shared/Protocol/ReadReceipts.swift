// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 红点「显示过就算读过」（2026-10-05）────────────────────────
//
// 用户原话：「如果我们都显示在屏幕上的对话并且用户打开显示过就说明用户已经读了，
// 不应该还存有红点」。规则：
//
// - **汇报**（做完了 / 出错了）：文字已经显示在用户**正在前台看**的会话页上，就算
//   读过。App 发 `reports_seen {session_id, upto_seq}`，task-server 把 transcript 已经
//   全部显示到 `upto_seq` 之内的汇报记成已读（和「念给你听过了」同一个标志）：
//   `unread_reports` 不再数、不再响铃回拨推 Bark；会话事件把新计数推给所有设备。
// - **要你批准**：看过不算处理，红点留着，批准 / 拒绝 / 取消之后才灭。
// - **持续通话里**不发：通话里的汇报照常当场念（念了本身就算读过）。
// - App 在后台 / 锁屏、会话页没开：不算在看，照旧红点 + 回拨。
//
// 「正在看」还要提前告诉网关（`viewing {session_id}`）：任务一做完，分发器几毫秒内就
// 会响铃，等 App 显示出来再发 `reports_seen` 已经晚了——iPhone 上 CallKit 来电都弹出来
// 了。网关看到有人在看这个会话，汇报就先不响，等这边记成已读。
//
// 只管判断（能单测），发帧、计时交给 `AppModel`。

struct ReadReceipts: Equatable {
    /// 这条连接上最近一次告诉网关的「正在看」。`viewingKnown == false` 表示这条连接
    /// 上还没说过（刚连上），不管目标是什么都要说一次。
    private(set) var announcedViewing: String?
    private var viewingKnown = false
    /// 上一次发出去的 `reports_seen`：同一个会话、同一个位置、服务端说的未读数也没变，
    /// 再发一遍不会有不同的结果（剩下的那几条文字还没显示全）。
    private var lastSeen: SeenKey?

    private struct SeenKey: Equatable {
        var session: String
        var upto: Int
        var unread: Int
    }

    /// 此刻算不算「正在看」某个会话：App 在前台、会话页开着（绑着一个真会话）、
    /// 不在持续通话里。
    static func viewingSession(appActive: Bool, boundSessionID: String?, inCall: Bool) -> String? {
        guard appActive, !inCall, let id = boundSessionID, !id.isEmpty,
              id != "new", id != "latest" else { return nil }
        return id
    }

    /// 网关这一侧认为我在看哪个会话（还没说过就当没在看）。
    var viewing: String? { viewingKnown ? announcedViewing : nil }

    /// 连接重建了：网关那边是一条新连接，什么都不知道。
    mutating func connectionReset() {
        viewingKnown = false
        announcedViewing = nil
        lastSeen = nil
    }

    /// 「正在看」可能变了。返回要发的 `viewing` 帧内容：`.some(nil)` = 发 `null`；
    /// `nil` = 没变，不用发。
    mutating func viewingChanged(to target: String?) -> String?? {
        if viewingKnown, announcedViewing == target { return .none }
        viewingKnown = true
        announcedViewing = target
        if target == nil { lastSeen = nil }
        return .some(target)
    }

    /// 该不该发一帧 `reports_seen`，发的话是哪个会话、显示到第几条。
    ///
    /// `unread`：服务端说这个会话有几条没读的汇报。是 0 就没什么可记的——这也是触发
    /// 条件：汇报一到（任务做完、会话事件带着 unread 1 推过来）就发，不用 App 自己
    /// 去猜哪一行是「汇报」。`upto`：这个会话的 transcript 已经显示到第几条。
    mutating func seenToSend(unread: Int, upto: Int) -> (sessionID: String, uptoSeq: Int)? {
        guard let session = viewing, unread > 0, upto > 0 else { return nil }
        let key = SeenKey(session: session, upto: upto, unread: unread)
        guard key != lastSeen else { return nil }
        lastSeen = key
        return (session, upto)
    }

    /// 服务端还是推来了一条 `report`（「正在看」那一帧还没到它那儿的一瞬间）：
    /// 是我正在看的会话的汇报，就别响铃——文字就在眼前，显示出来就记成已读。
    /// 「要你批准」照响。
    func shouldSkipRing(for report: IncomingReport) -> Bool {
        guard let session = viewing, report.sessionID == session else { return false }
        return report.kind == "done" || report.kind == "failed"
    }
}

/// 列表页那个点长什么样（2026-10-05）。**两种颜色，两件事**：
///
/// - 橙色 = 等你批准。看过不算处理，批了 / 拒了 / 取消了才灭。数字 = 挂着几条请求。
/// - 蓝色 = 有新汇报没看。打开会话页看到文字就灭。数字 = 几条汇报。
///
/// 两样都有时只画橙色：要你动手的那件更急，而点进去汇报自然就看到了、蓝点也就灭了。
/// 合成一个数字的话（以前是两个计数相加），「3」到底是三件要批的还是三条看看就行的，
/// 用户分不出来。
enum AttentionDot: Equatable {
    case none
    case decision(count: Int)
    case unread(count: Int)

    static func of(_ session: AgentSessionInfo, localDecision: Bool) -> AttentionDot {
        if session.waitingCount > 0 || localDecision {
            return .decision(count: max(session.waitingCount, 1))
        }
        if session.unreadReports > 0 {
            return .unread(count: session.unreadReports)
        }
        return .none
    }
}
