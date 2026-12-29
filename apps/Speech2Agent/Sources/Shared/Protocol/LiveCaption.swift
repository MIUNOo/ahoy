// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 会话页终端末尾那个「正在说」的灰色气泡（2026-10-20）。
///
/// 说话时跟着识别结果长，说完（定稿）变成和「▶ 你：…」一样的黑字；网关把这句派给
/// agent、task-server 推回那一行真正的「▶ 你：…」时，它功成身退（不然同一句话出现两遍）。
/// 静音、挂断、网关不认（`utterance_drop`）、强制松手时直接撤掉——那句不会派出去。
/// 定稿之后一直没等到那一行（被当成回声丢了、汇报中不当指令……）的，过一会儿自己撤。
///
/// 两条识别路都喂它：本机识别喂 `begin/update/finish/drop`（带编号）；火山那条喂
/// `asr_partial` / `asr_final`（`serverPartial` / `serverFinal`，按住一次可能有好几段定稿，
/// 攒起来显示）。纯状态，只 import Foundation。
struct LiveCaption: Equatable {
    struct Bubble: Equatable {
        var id: String
        var text: String
        var final: Bool
        var updatedAt: Double

        /// 还没出字时显示一个省略号，让人知道「在听」。
        var displayText: String { text.isEmpty ? "…" : text }
    }

    /// 定稿之后最多挂这么久（等 task-server 推回真正的那一行）。
    static let finalLinger: Double = 8
    /// 一直没定稿、也没再变的灰字，这么久之后撤掉（识别器卡住了）。
    static let partialLinger: Double = 30
    /// 火山那条路的编号（它没有句子编号）。
    static let serverID = "volc"

    private(set) var bubble: Bubble?
    /// 火山那条路已经定稿的几段（一次按住可以有好几段）。
    private var committed = ""

    var isVisible: Bool { bubble != nil }

    // ── 本机识别 ────────────────────────────────────────

    mutating func begin(id: String, now: Double) {
        committed = ""
        bubble = Bubble(id: id, text: "", final: false, updatedAt: now)
    }

    mutating func update(id: String, text: String, now: Double) {
        guard bubble?.id == id else { return }
        bubble?.text = text
        bubble?.final = false
        bubble?.updatedAt = now
    }

    /// 定稿。空的、只有标点的（什么都没听到）直接撤掉。
    mutating func finish(id: String, text: String, now: Double) {
        guard bubble?.id == id else { return }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard ClientUtteranceTracker.hasWords(trimmed) else {
            bubble = nil
            return
        }
        bubble = Bubble(id: id, text: trimmed, final: true, updatedAt: now)
    }

    /// 作废。`id` 为 nil = 不管是哪一句。
    mutating func drop(id: String? = nil) {
        guard let current = bubble, id == nil || id == current.id else { return }
        bubble = nil
        committed = ""
    }

    /// 静音 / 挂断：还在说的那句撤掉；已经定稿的留着（它照常派出去了，等那一行来换）。
    mutating func dropUnfinished() {
        guard let current = bubble, !current.final else { return }
        bubble = nil
        committed = ""
    }

    // ── 火山 ────────────────────────────────────────────

    mutating func serverPartial(_ text: String, now: Double) {
        if let current = bubble, current.id != Self.serverID { return }
        if bubble == nil { committed = "" }
        bubble = Bubble(id: Self.serverID, text: committed + text, final: false, updatedAt: now)
    }

    mutating func serverFinal(_ text: String, now: Double) {
        if let current = bubble, current.id != Self.serverID { return }
        if bubble == nil { committed = "" }
        committed += text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard ClientUtteranceTracker.hasWords(committed) else {
            bubble = nil
            committed = ""
            return
        }
        bubble = Bubble(id: Self.serverID, text: committed, final: true, updatedAt: now)
    }

    // ── 收场 ────────────────────────────────────────────

    /// task-server 推回了一行「▶ 你：…」：说完了的那个气泡换成它（还在说的不动）。
    mutating func instructionLineArrived() {
        guard let current = bubble, current.final else { return }
        bubble = nil
        committed = ""
    }

    /// 定时清一下挂太久的。返回真 = 撤掉了。
    @discardableResult
    mutating func expire(now: Double) -> Bool {
        guard let current = bubble else { return false }
        let linger = current.final ? Self.finalLinger : Self.partialLinger
        guard now - current.updatedAt >= linger else { return false }
        bubble = nil
        committed = ""
        return true
    }
}
