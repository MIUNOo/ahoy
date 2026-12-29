// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 「接听 → 服务端念稿 → 手机出声 → 收线」这条路在 App 这一侧的状态机。
///
/// **为什么要把它单独抽出来**：M7 真机验收报的第一条就是
/// 「锁屏来电响了、也接了，但电话里什么也没说就挂了」。事后复盘，这条路上
/// 有三个坑同时存在，而每一个单独看都不像是 bug：
///
/// 1. **接听的第一件事是把这通电话挂掉**。`acceptReport` 一进来就调
///    `clearRing()` 收铃，而收铃里顺手 `calls.end(taskID:)` —— 那是
///    `CXProvider.reportCall(endedAt:reason:)`，等于告诉系统「这通电话结束
///    了」。于是接听后 CallKit 立刻收掉通话 UI，顺带把刚交给我们的音频会话
///    收回去（`didDeactivate`），引擎跟着停。**播报稿这时候才刚开始合成**，
///    几秒后到达的音频帧落在一个停掉的引擎上，一个字也出不来。
///    收铃（撤通知、收 App 内横幅）和结束通话是两件事，必须分开。
/// 2. **`report_accept` 在连接断开时被静默丢弃**。`GatewayClient.send` 里
///    `guard let socket else { return }`，后台待久了连接断掉的话，接听这一下
///    什么都没发出去，服务端那边零日志。要重连并把 task 托给下一发 hello。
/// 3. **没人知道服务端到底念没念**。要有一个「接了但迟迟没出声」的超时，
///    到点就把通话收掉并留一行明确的日志，而不是让用户举着一部安静的手机。
///
/// 这个类型只管状态和判断（能单测），真正的副作用——发帧、重连、起/停
/// CallKit 通话——都交给 `AppModel`。
struct ReportHandoff: Equatable {
    enum Step: Equatable {
        case idle
        /// `report_accept` 已经交付出去（直接发，或托给下一发 hello），
        /// 在等服务端的第一声。
        case waitingForVoice(taskID: String)
        /// 服务端开念了（`say_start` 到了）。
        case speaking(taskID: String)
    }

    /// 接听这一下该怎么把 `report_accept` 送出去。
    enum AcceptPlan: Equatable {
        /// 连接开着，直接发一帧。
        case sendNow(taskID: String)
        /// 连接断了：记进 `open_report`，催一次重连，让下一发 hello 带上去。
        /// 服务端把 hello 里的 `open_report` 当成一次 `report_accept`。
        case reconnectAndCarry(taskID: String)
    }

    /// 这通"电话"为什么收线。日志里必须分得开——用户问的是「是谁挂的」。
    enum Close: Equatable {
        /// 念完了，正常收线。
        case spokenThrough(taskID: String)
        /// 接了，但等了半天服务端一声没出。
        case neverSpoke(taskID: String, seconds: Int)
        /// 连接断了，这条播报这一轮没戏了。
        case gatewayLost(taskID: String)

        var taskID: String {
            switch self {
            case .spokenThrough(let id): return id
            case .neverSpoke(let id, _): return id
            case .gatewayLost(let id): return id
            }
        }

        /// 正常念完的那一种。只有它值得给播放队列留一点收尾时间。
        var isSpokenThrough: Bool {
            if case .spokenThrough = self { return true }
            return false
        }

        var reason: String {
            switch self {
            case .spokenThrough:
                return "播报念完，正常收线"
            case .neverSpoke(_, let seconds):
                return "接听后 \(seconds) 秒没等到服务端开口，收线"
                    + "（去网关日志找「收到 report_accept」那一行：没有就是帧没到，"
                    + "有就看后面的「开始合成播报稿」和「这句念完」）"
            case .gatewayLost:
                return "等播报期间网关连接断了，收线"
            }
        }
    }

    /// 这通"电话"是怎么来的（2026-12-05 真推送）。被推送叫醒的进程接听时，连 Mac 要从头拨
    /// （iroh 打洞要几秒），所以多等一会儿再判「没出声」。
    enum Origin: Equatable, Sendable {
        /// WS 上来的 `report`（连接本来就开着），或者老的通知 / URL scheme 冷启动。
        case ws
        /// VoIP / alert 推送叫醒的。
        case push

        /// 接听后等服务端第一声的秒数（设计 §3.4：WS 20 秒，推送 30 秒）。
        var voiceTimeoutSeconds: Int {
            switch self {
            case .ws: return 20
            case .push: return 30
            }
        }
    }

    private(set) var step: Step = .idle
    /// 当前（或上一通）"电话"的来路。`accept` 时定下。
    private(set) var origin: Origin = .ws

    /// 网关说「这一通里还接着念，先别挂」时，它正在念的那条（2026-12-29，`ServerFrame.reportCall`）。
    /// nil = 念完就挂（老网关，或者网关已经说都念完了）。
    private(set) var heldNow: String?
    /// 上一通收线时念的是哪条：一通念好几条时和接起来的那条不是同一条。
    private(set) var endedOn: String?

    /// 此刻正在走这条路的 task。`nil` = 没有。
    var taskID: String? {
        switch step {
        case .idle: return nil
        case .waitingForVoice(let id), .speaking(let id): return id
        }
    }

    /// 服务端已经开口了没。UI 和日志都要这个真值。
    var isSpeaking: Bool {
        if case .speaking = step { return true }
        return false
    }

    /// 用户按了接听。
    ///
    /// 覆盖式赋值：上一条还挂着就直接被这一条顶掉——同一时刻只有一通"电话"，
    /// 留着上一条只会让超时定时器去收一通已经不存在的通话。
    mutating func accept(taskID: String, connectionOpen: Bool, origin: Origin = .ws) -> AcceptPlan {
        step = .waitingForVoice(taskID: taskID)
        heldNow = nil
        self.origin = origin
        return connectionOpen ? .sendNow(taskID: taskID) : .reconnectAndCarry(taskID: taskID)
    }

    /// 收到一帧 `say_start`。返回「这是不是我们在等的那第一声」——
    /// 是的话超时定时器就该撤了。
    mutating func sayStarted() -> Bool {
        guard case .waitingForVoice(let id) = step else { return false }
        step = .speaking(taskID: id)
        return true
    }

    /// 收到一帧 `say_end`。念完了才返回一个 `Close`；还没开口过的
    /// `say_end`（别的会话在念别的东西）一律不当回事。网关说先别挂的，等 `released`。
    mutating func sayEnded() -> Close? {
        guard heldNow == nil, case .speaking(let id) = step else { return nil }
        close(on: id)
        return .spokenThrough(taskID: id)
    }

    /// 网关：这一通马上念 `now`，念完先别挂。
    mutating func hold(taskID: String, now: String) {
        guard self.taskID == taskID else { return }
        heldNow = now
    }

    /// 网关：在等的都念完了（或者等它说下一句等太久了）。一声都没出过的不算念完，留给超时闹钟。
    mutating func released(taskID: String) -> Close? {
        guard self.taskID == taskID, heldNow != nil else { return nil }
        guard case .speaking = step else {
            heldNow = nil
            return nil
        }
        close(on: heldNow ?? taskID)
        return .spokenThrough(taskID: taskID)
    }

    private mutating func close(on id: String) {
        step = .idle
        endedOn = id
        heldNow = nil
    }

    /// 超时到了。**只有还没开口才算超时**：已经在念的不能被定时器掐掉，
    /// 一段长播报念上二三十秒是正常的。
    mutating func timedOut(taskID: String, seconds: Int) -> Close? {
        guard case .waitingForVoice(let id) = step, id == taskID else { return nil }
        close(on: id)
        return .neverSpoke(taskID: id, seconds: seconds)
    }

    /// 连接断了。
    ///
    /// **只有"已经在念"才算断**：还在 `waitingForVoice` 时连接断开是这条路上
    /// 的**正常状态**——接听那一刻发现 socket 是死的，我们就是靠"立刻重连 +
    /// 把 task 交给下一发 hello"把它接上去的，中间必然要经过一次 `.waiting`。
    /// 在那儿就收线的话，重连还没成功播报就已经被自己判死刑了（模拟器上实测：
    /// 网关晚 5 秒起来，日志里是「立刻重连」紧跟着「网关连接断了，收线」）。
    /// 等不等得到，由 20 秒那个闹钟说了算。
    ///
    /// 反过来，念到一半断了是真的断了：后面的音频不会再来，留一通不说话的
    /// 通话在锁屏上是最差的结果。
    mutating func connectionLost() -> Close? {
        guard case .speaking(let id) = step else { return nil }
        close(on: heldNow ?? id)
        return .gatewayLost(taskID: id)
    }

    /// 这条播报被别人接走了 / 用户自己挂断了 / 按了稍后。不产生 `Close`：
    /// 通话由那条路各自收掉，这里只是把状态清干净。
    mutating func forget(taskID: String) {
        guard self.taskID == taskID else { return }
        step = .idle
        heldNow = nil
    }
}

/// 接听回拨之后，汇报念完要不要转成持续通话（「汇报念完不挂断，接着通话」，2026-12-06 补全）。
///
/// 转持续通话 = 这通电话要麦克风：**接听那一刻**才租（响铃时不占），并且要在没有界面的时候也能
/// 通上——被推送叫醒、锁屏上接听的，`start()` 一直没跑（见 `AppModel.startCore`）。
///
/// 麦克风没授权（没问过 / 被拒 / 受限）：后台弹不出授权框，转了持续通话也是一通听不见你的电话。
/// 那就**只念汇报**（念完照常收线），念完发一条本地通知说清楚为什么没接着通话、怎么打开。
enum ReportCallContinuation: Equatable, Sendable {
    /// 不是这种情况（设置关着、不是 CallKit 来电、已经在通话里）：照旧。
    case notApplicable
    /// 转持续通话：租带麦的 `.call`，汇报念完接着听。
    case continueWithMic
    /// 只念汇报，念完收线并提示去开麦克风权限。
    case reportOnlyMicUnavailable

    static func decide(
        continueSetting: Bool, hasCallKitCall: Bool, alreadyInCall: Bool, micAuthorized: Bool
    ) -> ReportCallContinuation {
        guard continueSetting, hasCallKitCall, !alreadyInCall else { return .notApplicable }
        return micAuthorized ? .continueWithMic : .reportOnlyMicUnavailable
    }
}
