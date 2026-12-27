// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// iPhone 设置页「回拨」那一节的字和选项（真推送 WP6，设计 §3.11）。
///
/// 纯函数：`PushRegistrationPolicy.Availability` × 地区闸 × 回拨方式 × 配对 → 一句人话。界面
/// （`SettingsView` 的「回拨」）只管摆，字全从这里出，单测把每一格都过一遍（macOS 测试 bundle 里跑）。
///
/// 默认不出任何代码、环境名；「诊断信息」打开时另有一行技术细节（`diagnostics`）。
enum PushSettingsText {
    /// 去中继登记的情况（`PushRegistrar.lastRelayError` 归一）。
    enum RelayProblem: Equatable, Sendable {
        /// 没出过错（还在登记，或者已经登记上了）。
        case none
        /// 上一次失败了，过一会儿会自己重试（限流、5xx、网络不通）。
        case transient
        /// 中继拒了，再试也一样（这个包 / 环境中继不认、令牌不对）。
        case rejected

        init(_ error: RelayError?) {
            guard let error else {
                self = .none
                return
            }
            self = error.isTransient ? .transient : .rejected
        }
    }

    struct Inputs: Equatable, Sendable {
        var availability: PushRegistrationPolicy.Availability
        /// 回拨来电此刻用哪个后端报。
        var backend: SystemCallBackend
        /// 用户存的回拨方式（`AppSettings.pushCallbackMode`）。
        var mode: PushCallbackMode
        /// 配过 Mac（网关地址不是空的）。
        var paired: Bool
        /// Mac 那边确认过这台手机的登记（收到过 `push_state active`）。
        var macRegistered: Bool
        var relayProblem: RelayProblem
    }

    /// 状态行的颜色 / 图标口径。
    enum Tone: Equatable, Sendable {
        /// 能叫到你。
        case ok
        /// 还在准备（没配对、连 Mac / 中继中）。
        case pending
        /// 用不了，要人做点什么或等一等。
        case problem
        /// 用户关了。
        case off
    }

    /// 状态行下面可以给的一个按钮。
    enum Action: Equatable, Sendable {
        /// 打开系统设置里本 App 的通知页。
        case openNotificationSettings
    }

    struct Status: Equatable, Sendable {
        var text: String
        var tone: Tone
        var action: Action?
    }

    // ── 状态行 ───────────────────────────────────────

    static func status(_ inputs: Inputs) -> Status {
        switch inputs.availability {
        case .notInBuild:
            return Status(text: String(localized: "这个版本不带推送。"), tone: .off)
        case .noRelay:
            return Status(text: String(localized: "这个版本没配推送服务，回拨用不了。"), tone: .problem)
        case .off:
            return Status(text: String(localized: "已关闭，Mac 不会叫你。"), tone: .off)
        default:
            break
        }
        // 没配对：网关那几种状态（太老 / 拒了）是上一台 Mac 的事，不提。
        guard inputs.paired else {
            return Status(text: String(localized: "还没和 Mac 配对，配对后就能用。"), tone: .pending)
        }
        switch inputs.availability {
        case .gatewayTooOld:
            return Status(text: String(localized: "Mac 上的 Ahoy 需要更新。"), tone: .problem)
        case .gatewayRefused(let state):
            if state == .disabled {
                return Status(text: String(localized: "Mac 上的 Ahoy 关掉了推送。"), tone: .problem)
            }
            return Status(text: String(localized: "Mac 上的 Ahoy 不接受这个推送服务。"), tone: .problem)
        case .needsNotificationPermission:
            return Status(
                text: String(localized: "通知没打开，Mac 叫不到你。"), tone: .problem, action: .openNotificationSettings)
        case .relayUnavailable:
            switch inputs.relayProblem {
            case .none:
                return Status(text: String(localized: "正在连接推送服务…"), tone: .pending)
            case .transient:
                return Status(text: String(localized: "暂时连不上推送服务，会自动重试。"), tone: .problem)
            case .rejected:
                return Status(text: String(localized: "推送服务不支持这个版本的 Ahoy。"), tone: .problem)
            }
        case .ringsAsCall, .ringsAsNotification, .notifyOnly:
            // 能推了，但 Mac 还没确认过这台手机的登记：连上 Mac 那一下就登记。
            guard inputs.macRegistered else {
                return Status(text: String(localized: "连上 Mac 后就能用。"), tone: .pending)
            }
            switch inputs.availability {
            case .ringsAsCall where inputs.backend == .liveCommunication:
                return Status(text: String(localized: "会像来电一样响铃，显示为横幅或灵动岛。"), tone: .ok)
            case .ringsAsCall:
                return Status(text: String(localized: "来电会在系统通话界面响铃。"), tone: .ok)
            case .ringsAsNotification:
                return Status(text: String(localized: "会用通知叫你，点开就能接听。"), tone: .ok)
            default:
                return Status(text: String(localized: "按你的选择，只发通知、不响铃。"), tone: .ok)
            }
        case .notInBuild, .noRelay, .off:
            // 上面已经处理过；编译器要穷举。
            return Status(text: String(localized: "已关闭，Mac 不会叫你。"), tone: .off)
        }
    }

    // ── 方式 ─────────────────────────────────────────

    static func label(_ mode: PushCallbackMode) -> String {
        switch mode {
        case .ring: return String(localized: "响铃")
        case .notify: return String(localized: "通知")
        case .off: return String(localized: "关")
        }
    }

    /// 分段选择里给哪几个。报不了系统来电时不给「响铃」。
    static func choices(systemCallEnabled: Bool) -> [PushCallbackMode] {
        systemCallEnabled ? [.ring, .notify, .off] : [.notify, .off]
    }

    /// 分段选择上显示哪一格。报不了系统来电时存着的「响铃」显示成「通知」（网关那时就是用通知叫你）。
    static func displayed(_ stored: PushCallbackMode, systemCallEnabled: Bool) -> PushCallbackMode {
        (!systemCallEnabled && stored == .ring) ? .notify : stored
    }

    /// 用户点了哪一格 → 存什么。报不了系统来电时点「通知」存成「响铃」：那时两者都是通知，
    /// 但「响铃」让网关按一通来电去叫（时效性通知、等你接），回到能用系统来电的地方也就自动恢复响铃。
    /// 已经存着「通知」的不动。
    static func stored(picked: PushCallbackMode, current: PushCallbackMode, systemCallEnabled: Bool) -> PushCallbackMode {
        guard !systemCallEnabled, picked == .notify else { return picked }
        return current == .notify ? .notify : .ring
    }

    /// 分段选择下面那一行说明：只在报不了系统来电、又没关的时候有。
    static func modeNote(systemCallEnabled: Bool, mode: PushCallbackMode) -> String? {
        guard !systemCallEnabled, mode != .off else { return nil }
        return String(localized: "你所在的地区不使用系统通话界面，所以用通知叫你。")
    }

    /// 选了这个方式要不要先问通知权限（没问过时系统才会弹框；问过的直接回答当前状态）。
    static func needsNotificationPermission(_ mode: PushCallbackMode) -> Bool {
        mode != .off
    }

    // ── 说明 ─────────────────────────────────────────

    /// 这一节底下的小字。`dutyOn`：值班此刻开着（自己编的包才可能）——那时关了推送 App 在后台也连着，照样响。
    static func footer(mode: PushCallbackMode, dutyOn: Bool) -> String {
        guard mode == .off else {
            return String(localized: "任务完成或需要你时，Mac 会叫你。推送里不带任何内容。")
        }
        if dutyOn {
            return String(localized: "关着时 Mac 不经推送叫你；值班开着，App 在后台也连着，照样能响铃。")
        }
        return String(localized: "关着时 Mac 不会叫你，汇报等你打开 Ahoy 再送到。")
    }

    // ── 发一个测试通知 ────────────────────────────────

    enum TestOutcome: Equatable, Sendable {
        /// 帧没发出去。`connected`：连着 Mac（那就是网关不认 `push_v1`）。
        case notSent(connected: Bool)
        /// 发出去了，等了一阵 Mac 没回。
        case timedOut
        /// Mac 回了 `push_test`。
        case answered(PushTestResult)
    }

    struct TestLine: Equatable, Sendable {
        var text: String
        var ok: Bool
    }

    /// 等 Mac 回 `push_test` 最多这么久（网关去中继的超时默认 5 秒）。
    static let testTimeoutSeconds = 12

    static func test(_ outcome: TestOutcome) -> TestLine {
        switch outcome {
        case .notSent(let connected):
            return connected
                ? TestLine(text: String(localized: "Mac 上的 Ahoy 需要更新。"), ok: false)
                : TestLine(text: String(localized: "没连上 Mac，连上后再试。"), ok: false)
        case .timedOut:
            return TestLine(text: String(localized: "Mac 没有回应，稍后再试。"), ok: false)
        case .answered(let result):
            if result.ok {
                return TestLine(text: String(localized: "已发出，几秒内应该会收到一条通知。"), ok: true)
            }
            switch result.code {
            case "too_soon":
                return TestLine(text: String(localized: "刚发过，稍等一会儿再试。"), ok: false)
            case "not_registered":
                return TestLine(text: String(localized: "Mac 还没登记这台 iPhone，稍后再试。"), ok: false)
            case "unsupported":
                return TestLine(text: String(localized: "Mac 上的 Ahoy 需要更新。"), ok: false)
            case "disabled":
                return TestLine(text: String(localized: "Mac 上的 Ahoy 关掉了推送。"), ok: false)
            default:
                return TestLine(text: String(localized: "没发出去，稍后再试。"), ok: false)
            }
        }
    }

    // ── 诊断（「诊断信息」打开时）──────────────────────────

    /// 一行技术细节，不翻译：`APNs sandbox · held voip,alert · relay ok · gateway active [voip,alert]`。
    static func diagnostics(
        environment: ApsEnvironment?, heldKinds: Set<PushHandleKind>, relayError: RelayError?,
        gatewaySupportsPush: Bool?, gatewayState: PushState?
    ) -> String {
        let env = environment?.rawValue ?? "-"
        let held = PushHandleKind.allCases.filter(heldKinds.contains).map(\.rawValue).joined(separator: ",")
        let relay = relayError.map { "\($0.code) (\($0.status))" } ?? "ok"
        let gateway: String
        if let state = gatewayState {
            let kinds = state.kinds.map(\.rawValue).joined(separator: ",")
            gateway = "\(wire(state.status)) [\(kinds)]" + (state.reason.map { " \($0)" } ?? "")
        } else if gatewaySupportsPush == false {
            gateway = "no push_v1"
        } else {
            gateway = "-"
        }
        return "APNs \(env) · held \(held.isEmpty ? "-" : held) · relay \(relay) · gateway \(gateway)"
    }

    private static func wire(_ status: PushState.Status) -> String {
        switch status {
        case .active: return "active"
        case .reregister: return "reregister"
        case .disabled: return "disabled"
        case .relayRefused: return "relay_refused"
        case .unknown(let raw): return raw
        }
    }
}
