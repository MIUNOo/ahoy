// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 会话页热键排里那个「自动」切换按钮（2026-09-30）。
//
// 用户原话：「我切换自动批准应该有明确的自动批准标记，现在这个标记有的时候显示
// 有的时候不显示，要么就把自动批准的那个按钮改成切换的按钮，按下一直处于按下状态」。
//
// 以前「自动批准已开」只在 `call_state.auto_approve` 里顺带报：通话外根本没有这个
// 值，通话一挂标记就清掉——这就是「有时显示有时不显示」。现在服务端单独发
// `auto_state {enabled}`：连上时一帧、每次按 5 之后一帧、task-server 的开关一变
// （谁切的都算）一帧。按钮和通话状态栏的小标记都读这一份。
//
// 纯状态机，不碰网络和界面：`AutoApproveTests` 按「连按若干次、通话内外、各种
// agent 状态」的交互序列逐步断言。

/// 「自动」按钮此刻的样子和它背后的那份真值。
struct AutoApproveToggle: Equatable, Sendable {
    /// 等服务端回执最多等多久。网关按 5 之后当场切、当场回 `auto_state`，正常几十到
    /// 几百毫秒；5 秒还没来说明网关是老的（不发这一帧）或者连接出了问题。
    static let replyTimeout: TimeInterval = 5

    /// 服务端说的真实值。nil = 还没听服务端说过（刚启动、老网关）。
    private(set) var truth: Bool?
    /// 按下去了、还在等服务端回执：期待切成什么、什么时候按的。
    private(set) var pending: (expected: Bool, since: TimeInterval)?

    static func == (lhs: AutoApproveToggle, rhs: AutoApproveToggle) -> Bool {
        lhs.truth == rhs.truth && lhs.pending?.expected == rhs.pending?.expected
            && lhs.pending?.since == rhs.pending?.since
    }

    /// 按钮画成按下（开）还是弹起（关）。等回执那一小会儿先按用户的意思画，回执
    /// 一到就以服务端为准。
    var isOn: Bool { pending?.expected ?? truth ?? false }

    /// 等回执期间按钮不接受第二下：连按两下在服务端是「开→关」两次切换，而回执
    /// 一来一回之间按钮画的样子会和服务端对不上。
    var isBusy: Bool { pending != nil }

    /// 状态栏小标记（「自动批准已开」）读的值：和按钮同源。
    var badgeValue: Bool? { pending?.expected ?? truth }

    /// 结果：按下 / 回执 / 超时之后，界面该说什么。
    enum Outcome: Equatable {
        /// 什么都不用说。
        case none
        /// 这一下该往网关发 `hotkey 5`。
        case send
        /// 切成了，按钮已经是服务端的真实状态。
        case confirmed(Bool)
        /// 没切成：按钮弹回服务端的真实状态，横幅上说这句话。
        case failed(String)
    }

    /// 用户按了按钮。返回 `.send` 才真的发。
    mutating func press(now: TimeInterval) -> Outcome {
        guard pending == nil else { return .none }
        pending = (expected: !(truth ?? false), since: now)
        return .send
    }

    /// 服务端发来 `auto_state`（或者 `call_state` 带着 `auto_approve`）。
    ///
    /// `resolvesPress`：这一帧是不是「按键处理完之后」的回执。只有 `auto_state`
    /// 算——`call_state` 可能是按键处理之前就排着的一帧（状态栏因为别的事变了），
    /// 带的还是切之前的值，拿它判「没切成」会冤枉人。
    mutating func serverSays(_ enabled: Bool, resolvesPress: Bool) -> Outcome {
        truth = enabled
        guard let press = pending else { return .none }
        guard resolvesPress else { return .none }
        pending = nil
        if enabled == press.expected { return .confirmed(enabled) }
        return .failed(Self.failureText(now: enabled))
    }

    /// 定时检查：等回执等太久就放弃，按钮弹回最后一次听到的真值。
    mutating func tick(now: TimeInterval) -> Outcome {
        guard let press = pending, now - press.since >= Self.replyTimeout else { return .none }
        pending = nil
        let state = truth.map { $0 ? String(localized: "开着") : String(localized: "关着") } ?? String(localized: "不知道")
        return .failed(String(localized: "自动批准的切换没收到网关回执（现在按服务端最后一次说的：\(state)）。网关可能需要重启。"))
    }

    /// 连接断了：回执不会来了，按钮弹回真值（真值留着，重连后服务端会再发一帧）。
    mutating func connectionLost() {
        pending = nil
    }

    static func failureText(now enabled: Bool) -> String {
        enabled ? String(localized: "自动批准没切换成功，现在仍是开着。") : String(localized: "自动批准没切换成功，现在仍是关着。")
    }
}
