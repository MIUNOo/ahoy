import Foundation

// 持续通话（iOS「通话派活」，2026-09-28）里所有能脱离 CallKit / 音频单测的判断。
// 决策记录见 `docs/2026-09-28-持续通话与花费门控.md`。
//
// 两个平台都编：macOS 上跑单测，界面只在 iOS 上用。

/// 状态栏「现在谁在说」。和服务端 `call_state.phase` 一一对应
/// （`session.py` 的 `PHASE_*`）。认不出的一律当「在听你说」。
enum CallPhase: String, Equatable, Sendable {
    case listening
    case thinking
    case speaking

    init(wire: String) {
        self = CallPhase(rawValue: wire) ?? .listening
    }

    var label: String {
        switch self {
        case .listening: return "在听你说"
        case .thinking: return "在想"
        case .speaking: return "agent 在说"
        }
    }
}

enum CallBar {
    /// 「03:12」「1:03:12」。
    static func clock(seconds: Int) -> String {
        let s = max(0, seconds)
        let h = s / 3600, m = s % 3600 / 60, r = s % 60
        if h > 0 { return String(format: "%d:%02d:%02d", h, m, r) }
        return String(format: "%02d:%02d", m, r)
    }

    /// 「● 在听你说 · 03:12」
    static func text(phase: CallPhase, elapsedSeconds: Int) -> String {
        "● \(phase.label) · \(clock(seconds: elapsedSeconds))"
    }
}

/// 会话页底部那两个并排按钮能不能按、写什么。
enum CallButtons {
    /// 「按住说话」：麦克风要能用（`TalkGate`），**而且不在通话里**——通话中
    /// 两个话筒开关同时开着，谁说了算就说不清了，挂断之后才能用。
    static func talkEnabled(canTalk: Bool, inCall: Bool) -> Bool {
        canTalk && !inCall
    }

    static func talkLabel(inCall: Bool, isTalking: Bool, canTalk: Bool, authorized: Bool) -> String {
        if inCall { return "通话中" }
        if isTalking { return "松开结束" }
        if canTalk { return "按住说话" }
        return authorized ? "麦克风未启动" : "麦克风未授权"
    }

    /// 「通话派活」：连着网关、麦克风能用、没按着按住说话。通话中它变成
    /// 「挂断」，挂断永远能按。
    static func callEnabled(inCall: Bool, connected: Bool, canTalk: Bool, isTalking: Bool) -> Bool {
        if inCall { return true }
        return connected && canTalk && !isTalking
    }

    static func callLabel(inCall: Bool) -> String {
        inCall ? "挂断" : "通话派活"
    }
}

/// 通话里的拨号键 → 网关热键。
///
/// 语义和 `dialog.py` 的 `_BASE_HOTKEYS` 一致：1 批准 / 2 否决 / 3 进度 /
/// 5 自动 / 0 重听。**不含 4**（plan 入口还没定）、也不含 `*`（挂断用红键）。
/// 岔路口（choice）挂着时 1–4 是选项，和按钮那条路（`AppModel.sendDigit`）同一条规则。
enum CallDtmf {
    enum Route: Equatable {
        case hotkey(Hotkey)
        case choice(Int)
        case ignored
    }

    static func route(_ digit: Character, choicePending: Bool) -> Route {
        if choicePending, let n = digit.wholeNumberValue, (1...4).contains(n) {
            return .choice(n)
        }
        guard let key = Hotkey(rawValue: String(digit)) else { return .ignored }
        return .hotkey(key)
    }

    /// `CXPlayDTMFCallAction.digits` 可能一次带好几个键。
    static func routes(_ digits: String, choicePending: Bool) -> [Route] {
        digits.map { route($0, choicePending: choicePending) }
    }
}

/// 空闲自动挂断：连续 N 分钟没人说话、agent 也没在干活，就挂。
///
/// 静音本身不花钱（服务端的门关着），所以这是电量和「忘挂」的问题，不是
/// 钱的问题。「有动静」= 听到你说话（识别出字）、agent 在想或在说、你按了键；
/// agent 在干活（有会话在跑）期间一直算有动静。
struct CallIdleClock: Equatable {
    /// 默认 10 分钟。设置页可改。
    static let defaultMinutes = 10

    private(set) var lastActivity: Date

    init(startedAt: Date) {
        lastActivity = startedAt
    }

    mutating func note(_ date: Date) {
        if date > lastActivity { lastActivity = date }
    }

    /// 该不该挂。`agentBusy` 为真时顺手把时钟拨到现在：干完活之后重新数满 N 分钟。
    mutating func shouldHangUp(now: Date, agentBusy: Bool, limitMinutes: Int) -> Bool {
        if agentBusy {
            note(now)
            return false
        }
        guard limitMinutes > 0 else { return false }
        return now.timeIntervalSince(lastActivity) >= TimeInterval(limitMinutes * 60)
    }
}
