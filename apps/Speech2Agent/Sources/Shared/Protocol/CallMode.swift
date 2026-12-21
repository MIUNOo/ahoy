// SPDX-License-Identifier: AGPL-3.0-only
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
    /// agent 在干活，服务端的语音门关着（2026-09-28）。要插话只能「按住打断」。
    case working
    /// 任务停下来等你决定，门也关着（2026-09-28 晚）：只认拨号键 1 / 2 / 5 和
    /// 屏幕上的按钮。按住打断 = 拒绝这次请求、停掉任务、录新指令。
    case waiting
    /// 正在接通（2026-09-30）：拨出去到「问候语念完、麦克风送上真声音」之间。门关着，
    /// 这时说话 Mac 听不见——以前这一段先写「在听你说」、再跳「agent 在说」，
    /// 用户照着开口，第一句就被吞了。
    case connecting

    init(wire: String) {
        self = CallPhase(rawValue: wire) ?? .listening
    }

    var label: String {
        switch self {
        case .connecting: return String(localized: "正在接通…")
        case .listening: return String(localized: "在听你说")
        case .thinking: return String(localized: "在想")
        case .speaking: return String(localized: "agent 在说")
        case .working: return String(localized: "agent 在干活 · 语音已关")
        case .waiting: return String(localized: "等你批准 · 按 1 批准 2 拒绝")
        }
    }

    /// 刚发起 / 刚接起一通电话、服务端的 `call_state` 还没到时状态栏写什么。
    /// 外呼：正在接通（门关着，问候语还没念）。接听回拨转过来的：汇报正在念。
    static func initial(greet: Bool) -> CallPhase {
        greet ? .connecting : .speaking
    }

    /// 状态栏实际显示哪一档。服务端的 `call_state` 只在它那边的状态变化时才来，
    /// 而 agent 开始干活 / 停下来等你的消息（`session_event`）App 这边可能先到——
    /// 那一刻服务端还说「在听」，门其实已经关了。门关着的两档（干活 / 等你）
    /// 以 App 看得到的会话状态为准；服务端说「在想」「在说」时照服务端。
    static func shown(wire: CallPhase, agent: AgentActivity) -> CallPhase {
        switch wire {
        case .thinking, .speaking, .connecting:
            return wire
        case .listening, .working, .waiting:
            switch agent {
            case .working: return .working
            case .waiting: return .waiting
            case .idle: return .listening
            }
        }
    }
}

/// 绑着的 agent 会话此刻在干什么。服务端会话状态 idle / running / waiting 的
/// 三档（2026-09-28）：决定语音门开不开、右边那个按钮是「按住说话」还是
/// 「按住打断」。
enum AgentActivity: Equatable, Sendable {
    /// 没有任务在跑。
    case idle
    /// 任务在跑：语音门关着，按住就是打断。
    case working
    /// 任务停下来等你（批准 / 选项 / 计划）：门**关着**（2026-09-28 晚改），
    /// 决定只认拨号键和屏幕按钮；按住就是打断（拒绝这次请求、停掉任务）。
    case waiting

    init(sessionStatus: String?) {
        switch sessionStatus {
        case "running": self = .working
        case "waiting": self = .waiting
        default: self = .idle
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

    /// 状态栏旁边那个小标记（2026-09-28 晚）：自动批准开着就写出来——等批准
    /// 的时候用户最想知道「它会不会自己就过了」。服务端没报（老网关、查不到）
    /// 就不显示，不编一个值。
    static func autoBadge(_ autoApprove: Bool?) -> String? {
        autoApprove == true ? String(localized: "自动批准已开") : nil
    }

    /// 状态栏上的当前音频路由（2026-10-06）：「🎧 Bose QC Headphones」「扬声器」「听筒」。
    /// 还不知道（空串）就不显示。
    static func routeBadge(_ label: String) -> String? {
        let trimmed = label.trimmingCharacters(in: .whitespaces)
        return trimmed.isEmpty ? nil : trimmed
    }

    /// 「麦克风没活着」横幅的字（2026-10-06）。通话里采集起不来时 `AudioIO` 会在
    /// 后台慢慢自动重试，用户不用点「重试」，但该知道还有一条退路。
    static func captureDeadText(inCall: Bool) -> String {
        inCall
            ? String(localized: "麦克风没接上，正在自动重试…也可以挂断改用按住说话")
            : String(localized: "麦克风没能启动，只能听不能说")
    }
}

/// 持续通话中离开会话页 = 挂断（2026-10-06，**用户改的规则**，推翻 2026-10-05
/// 「离开会话页不挂断」）。用户原话：「有的时候在通话过程中退出会话，即回到会话列表，
/// 此时还有播报的声音，退出会话就应该进行挂断」。
///
/// 判据是会话页的导航状态（iOS 列表页上那个 `openedSessionID`）从「开着某个会话」
/// 变成「没开」——也就是用户点了返回 / 侧滑回到列表。下面这些都**不算**离开：
/// - App 切后台、锁屏（导航状态不变）；
/// - 看全屏 diff（盖上来的 cover，不 pop）；
/// - 服务端把连接换绑到另一个会话（念另一个会话的汇报 / 请求）、页面跟着跳过去：
///   导航状态从 A 变成 B，不是变成「没开」；
/// - 接听回拨时 App 被拉到前台、停在列表页：本来就不在会话页上，没有「离开」这一下；
///   服务端随后绑定会话、页面推出来，之后再返回列表才挂。
enum SessionPageExit {
    static func hangsUp(inCall: Bool, openedBefore: String?, openedAfter: String?) -> Bool {
        inCall && openedBefore != nil && openedAfter == nil
    }
}

/// 连接被绑到某个会话时，列表页要不要把那个会话页推出来、推哪个。
///
/// 纯规则：绑定的是 nil、或者页面已经开在这个会话上 → 什么都不做（nil）；否则返回要开的 id
/// （列表页上、或开着另一个会话时被换绑，都跳过去）。
/// iOS 上 VoIP 推送冷启动时，网关可能在列表页建好之前就把连接绑上了会话；`onChange` 不会为
/// 建好那一刻已有的值触发，所以列表页建好时也要按这条规则补一次（见 `SessionListView`）。
enum SessionAutoOpen {
    static func target(boundID: String?, openedID: String?) -> String? {
        guard let boundID, boundID != openedID else { return nil }
        return boundID
    }
}

/// 右边那个按钮（「按住说话」/「按住打断」）此刻长什么样、按下去发什么。
struct TalkButtonState: Equatable, Sendable {
    enum Tint: Equatable, Sendable {
        /// 平时的蓝色「按住说话」。
        case normal
        /// 橙色「按住打断」：agent 在干活，按下就停掉它。
        case interrupt
        /// 正按着：红色。
        case talking
        /// 灰掉。
        case off
    }

    var label: String
    var enabled: Bool
    var tint: Tint
    /// 按下时发 `talk_interrupt`（先停任务）而不是 `talk_start`。
    var interrupts: Bool
}

/// 会话页底部那两个并排按钮能不能按、写什么。
enum CallButtons {
    /// 右边那个按钮（2026-09-28 规则）。
    ///
    /// |          | 空闲          | agent 在干活       | agent 等你         |
    /// |----------|---------------|--------------------|--------------------|
    /// | 不在通话 | 按住说话      | **按住打断**（橙） | **按住打断**（橙） |
    /// | 通话中   | 通话中（灰）  | **按住打断**（橙） | **按住打断**（橙） |
    /// | 通话中·静音 | 已静音（灰） | 已静音（灰）     | 已静音（灰）       |
    ///
    /// 通话里平时灰掉：门在服务端（VAD），直接说就行，两个话筒开关同时开着
    /// 谁说了算就说不清。agent 干活时门关着，按住打断是唯一的插话方式。
    /// 等你的时候（2026-09-28 晚改）门也关着，决定只认拨号键 1 / 2 / 5 和屏幕
    /// 按钮；按住就是打断——拒绝这次请求、停掉任务、录新指令。
    ///
    /// **通话里静音时**（2026-10-15，推翻 10-13 的「静音时变回蓝色按住说话」）：
    /// 不管 agent 在干什么，一律灰色「已静音」、按不动——用户原话「不会出现这种情况，
    /// 要说话就取消静音」。静音的主控件是两个大按钮中间那个静音球。
    static func talkButton(
        inCall: Bool, agent: AgentActivity, isTalking: Bool, canTalk: Bool, authorized: Bool,
        muted: Bool = false, preparing: Bool = false
    ) -> TalkButtonState {
        let interrupts = agent == .working || agent == .waiting
        // 按下了、麦克风还在通电（2026-11-28，空闲不占音频）：红色「准备中」，**保持可按**——
        // 手指还按在上面，按钮一灰手势就会被系统取消。就绪后自动变成「松开结束」。
        if preparing && !isTalking {
            return TalkButtonState(label: String(localized: "准备中…"), enabled: true, tint: .talking, interrupts: false)
        }
        if isTalking {
            return TalkButtonState(label: String(localized: "松开结束"), enabled: true, tint: .talking, interrupts: interrupts)
        }
        if inCall && muted {
            return TalkButtonState(label: CallMuteState.talkLabel, enabled: false, tint: .off, interrupts: false)
        }
        guard canTalk else {
            let label = inCall ? String(localized: "通话中") : (authorized ? String(localized: "麦克风未启动") : String(localized: "麦克风未授权"))
            return TalkButtonState(label: label, enabled: false, tint: .off, interrupts: false)
        }
        if interrupts {
            return TalkButtonState(label: String(localized: "按住打断"), enabled: true, tint: .interrupt, interrupts: true)
        }
        if inCall {
            return TalkButtonState(label: String(localized: "通话中"), enabled: false, tint: .off, interrupts: false)
        }
        return TalkButtonState(label: String(localized: "按住说话"), enabled: true, tint: .normal, interrupts: false)
    }

    /// 「按住说话」能不能按（老接口，等价于 `talkButton(...).enabled`）。
    static func talkEnabled(canTalk: Bool, inCall: Bool, agent: AgentActivity = .idle) -> Bool {
        talkButton(inCall: inCall, agent: agent, isTalking: false, canTalk: canTalk, authorized: true).enabled
    }

    static func talkLabel(
        inCall: Bool, isTalking: Bool, canTalk: Bool, authorized: Bool, agent: AgentActivity = .idle
    ) -> String {
        talkButton(inCall: inCall, agent: agent, isTalking: isTalking, canTalk: canTalk, authorized: authorized).label
    }

    /// 「通话派活」：连着网关、麦克风能用、没按着按住说话。通话中它变成
    /// 「挂断」，挂断永远能按。
    static func callEnabled(inCall: Bool, connected: Bool, canTalk: Bool, isTalking: Bool) -> Bool {
        if inCall { return true }
        return connected && canTalk && !isTalking
    }

    static func callLabel(inCall: Bool) -> String {
        inCall ? String(localized: "挂断") : String(localized: "通话派活")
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

    /// `choiceOptions`：挂着的岔路口有几个选项（0 = 没挂着）。
    ///
    /// **只占用真有的那几个数字**（2026-10-01 第九轮）：以前 choice 挂着时 1–4 一律
    /// 当选项，只有 2 个选项时按 3 发出去的是「选第 3 个」，服务端不认；现在 3 还是
    /// 「听进度」。电话上念选项时说的就是「按 1 选…，按 2 选…」，没念到的数字不该被吞。
    static func route(_ digit: Character, choiceOptions: Int) -> Route {
        if let n = digit.wholeNumberValue, n >= 1, n <= min(4, choiceOptions) {
            return .choice(n)
        }
        guard let key = Hotkey(rawValue: String(digit)) else { return .ignored }
        return .hotkey(key)
    }

    /// 老写法：只知道「有没有挂着」时按 4 个选项算。
    static func route(_ digit: Character, choicePending: Bool) -> Route {
        route(digit, choiceOptions: choicePending ? 4 : 0)
    }

    /// `CXPlayDTMFCallAction.digits` 可能一次带好几个键。
    static func routes(_ digits: String, choiceOptions: Int) -> [Route] {
        digits.map { route($0, choiceOptions: choiceOptions) }
    }

    static func routes(_ digits: String, choicePending: Bool) -> [Route] {
        routes(digits, choiceOptions: choicePending ? 4 : 0)
    }
}

/// 会话页那排热键按钮 → 发什么（2026-10-01 第九轮）。
///
/// 和拨号键不一样：屏幕上的按钮**写着字**。「进度」「重听」无论什么时候都是进度和
/// 重听——以前岔路口挂着时「进度」发出去的是「选第 3 个」（一个不可逆的选择），
/// 「重听」发出去的是「选第 0 个」（服务端报错）。岔路口有自己那排选项按钮。
/// 「批准」「否决」在岔路口挂着时照旧当 1 / 2 号选项（和拨号键一致，没改）。
enum ScreenHotkey {
    static func route(_ key: Hotkey, choiceOptions: Int) -> CallDtmf.Route {
        switch key {
        case .status, .repeatLast, .auto:
            return .hotkey(key)
        case .approve, .deny:
            return CallDtmf.route(Character(key.rawValue), choiceOptions: choiceOptions)
        }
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

/// `call_start` 有没有真的交到网关手上（2026-12-06）。
///
/// 以前「发了」就记成发了：`GatewayClient.send` 在 socket 还没开出来时（推送叫醒、经 iroh 选路
/// 那几秒）返回假、这一帧就丢了，网关压根不知道有这通电话，手机这头却以为在通话里——汇报念完
/// 门不开、说什么都没人收。现在欠着的连上就补发；网关从没听说过这通电话时连接抖一下也不挂。
struct CallStartDelivery: Equatable, Sendable {
    /// 本地已经开始通话（`didActivate` / App 内通话），`call_start` 还没交给 socket。
    private(set) var owed = false
    /// 已经交给过 socket（这条连接上网关知道这通电话）。
    private(set) var delivered = false

    mutating func reset() { self = CallStartDelivery() }

    /// 发了一次 `call_start`：`sent` = `GatewayClient.send` 的返回值。
    mutating func attempted(sent: Bool) {
        owed = !sent
        if sent { delivered = true }
    }

    /// 连上了：欠着就该补发。
    var resendOnConnect: Bool { owed }

    /// 连接断了，这通电话要不要跟着挂。
    ///
    /// - 网关知道这通电话（发出去过）：它那头的通话随连接没了，挂（照旧）；
    /// - 欠着没发出去：网关根本不知道，等连上补发；
    /// - 还没到发的时候（等 `didActivate`）：接听回拨在等汇报开口的，交给那个闹钟
    ///   （`ReportHandoff`：等开口时连接断开是正常状态）；别的照旧挂。
    func hangsUpOnDisconnect(awaitingReport: Bool) -> Bool {
        if delivered { return true }
        if owed { return false }
        return !awaitingReport
    }
}
