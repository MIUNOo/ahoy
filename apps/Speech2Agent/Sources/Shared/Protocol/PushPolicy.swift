// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 真推送（2026-12-05）的两张决策表：登记什么（设计 §3.2）、收到 VoIP 推送怎么办（§3.3）。
// 都是纯函数，单测把每一格都过一遍；真去调 PushKit / CallKit 的是 WP5 的 `PushRegistrar`。

/// 这台手机该向系统 / 中继 / 网关登记什么。
enum PushRegistrationPolicy {
    struct Inputs: Equatable, Sendable {
        /// 这个包编进了推送（`BuildFlavor.hasPush`）。
        var buildHasPush: Bool
        /// 包里有中继地址（`PushRelayConfig.url` 不是 nil）。
        var relayConfigured: Bool
        /// 此刻能报系统来电（`SystemCallBackend.ringsAsCall`：CallKit，或中国大陆店面的 LiveCommunicationKit）。
        var systemCallEnabled: Bool
        /// 用户选的回拨方式。
        var mode: PushCallbackMode
        /// 通知权限给了（`push_register.alert_ok`）。
        var notificationsAuthorized: Bool
    }

    /// 对系统：要哪几种令牌。
    struct SystemRegistration: Equatable, Sendable {
        /// `PKPushRegistry.desiredPushTypes = [.voIP]`；false = `[]`。
        var voip: Bool
        /// `UIApplication.registerForRemoteNotifications()`（不弹权限框）。
        var alert: Bool

        static let none = SystemRegistration(voip: false, alert: false)

        /// 这些种类该去中继换 handle。
        var kinds: [PushHandleKind] {
            var out: [PushHandleKind] = []
            if voip { out.append(.voip) }
            if alert { out.append(.alert) }
            return out
        }
    }

    /// VoIP 只在「包里有推送 + 有中继 + 能报系统来电 + 选了来电」时要（收了 VoIP 推送就必须报来电，
    /// 报不了的地方就不能要 VoIP 令牌）。alert 在「包里有推送 + 有中继 + 没关」时要：
    /// 通知模式靠它，报不了系统来电时网关也靠它响铃（`mode` 仍然是 ring）。
    static func system(_ inputs: Inputs) -> SystemRegistration {
        guard inputs.buildHasPush, inputs.relayConfigured, inputs.mode != .off else { return .none }
        return SystemRegistration(voip: inputs.mode == .ring && inputs.systemCallEnabled, alert: true)
    }

    /// 对网关：这次连上（看到 `capabilities` 之后）发什么。
    enum GatewayAction: Equatable, Sendable {
        /// 什么都不发。
        case none
        /// `push_register`：带上这几种 handle（只带此刻该有的种类里、手上真有 handle 的）。
        case register(mode: PushCallbackMode, alertOK: Bool, kinds: [PushHandleKind])
        /// `push_unregister`：用户关了回拨（或这个包 / 这个中继不能推了），把网关上的记录删掉。
        case unregister
    }

    /// - Parameters:
    ///   - gatewaySupportsPush: 网关的 `capabilities` 里有 `push_v1`。没有就什么都不发（老网关不认这些帧）。
    ///   - heldKinds: 中继那边手上有效的 handle 种类（Keychain 里存着、没过期的）。
    ///   - registeredWithGateway: 之前在这个网关上登记过（关掉时据此决定要不要发 `push_unregister`）。
    static func gateway(
        _ inputs: Inputs, gatewaySupportsPush: Bool, heldKinds: Set<PushHandleKind>, registeredWithGateway: Bool
    ) -> GatewayAction {
        guard gatewaySupportsPush else { return .none }
        let wanted = system(inputs).kinds.filter(heldKinds.contains)
        if wanted.isEmpty {
            // 不该推（关了 / 包里没推送 / 没中继），或者一个 handle 都没有（中继还没登记上）。
            // 网关上留着老记录的话删掉：留着它，网关会对一台已经不想被推的手机继续推。
            return registeredWithGateway ? .unregister : .none
        }
        return .register(mode: inputs.mode, alertOK: inputs.notificationsAuthorized, kinds: wanted)
    }

    /// 设置页状态行的依据（WP6 照它出字）。
    enum Availability: Equatable, Sendable {
        /// 这个包没编推送（免费账号自己编的包）。
        case notInBuild
        /// 包里没有中继地址。
        case noRelay
        /// 用户关了。
        case off
        /// 网关太老，不认 `push_v1`（让用户更新 Mac 上的 Ahoy）。
        case gatewayTooOld
        /// 网关报了推送状态但不可用（`push_state` 的 disabled / relay_refused）。
        case gatewayRefused(PushState.Status)
        /// 还没从中继拿到可用的 handle（中继连不上 / 拒了）。
        case relayUnavailable
        /// 通知权限没给，而此刻能用的推送方式全靠通知（通知模式，或报不了系统来电时的来电）。
        case needsNotificationPermission
        /// 来电走系统来电界面。
        case ringsAsCall
        /// 来电走时效性通知（报不了系统来电时）。
        case ringsAsNotification
        /// 只发通知。
        case notifyOnly
    }

    /// - Parameter gatewayState: 网关最近一次 `push_state` 的状态；nil = 还没收到过（或网关没报 `push_v1`）。
    static func availability(
        _ inputs: Inputs, gatewaySupportsPush: Bool, gatewayState: PushState.Status?, heldKinds: Set<PushHandleKind>
    ) -> Availability {
        guard inputs.buildHasPush else { return .notInBuild }
        guard inputs.relayConfigured else { return .noRelay }
        guard inputs.mode != .off else { return .off }
        guard gatewaySupportsPush else { return .gatewayTooOld }
        if let state = gatewayState {
            switch state {
            case .disabled, .relayRefused: return .gatewayRefused(state)
            case .active, .reregister, .unknown: break
            }
        }
        let wanted = system(inputs)
        let voip = wanted.voip && heldKinds.contains(.voip)
        let alert = wanted.alert && heldKinds.contains(.alert)
        switch inputs.mode {
        case .ring:
            if voip { return .ringsAsCall }
            guard alert else { return .relayUnavailable }
            return inputs.notificationsAuthorized ? .ringsAsNotification : .needsNotificationPermission
        case .notify:
            guard alert else { return .relayUnavailable }
            return inputs.notificationsAuthorized ? .notifyOnly : .needsNotificationPermission
        case .off:
            return .off
        }
    }
}

/// 收到一条 VoIP 推送之后怎么办（设计 §3.3 第 5 步）。
///
/// **铁律：每一条 VoIP 推送都要报一通来电**——包括解不开的、过期的、来自老 Mac 的、CallKit 本该
/// 关着的。不报的后果是进程被杀，屡次不报系统就不再给这个 App 投 VoIP 推送。所以这里的每个结果
/// 都带一个要报的 `callUUID`，区别只在报完之后做什么。
enum VoipPushDecision {
    /// 推送在路上超过这么多秒就不响了（铃早该收了；网关那边 60 秒等接听）。
    static let maxAgeSeconds = 90

    enum EndReason: Equatable, Sendable {
        /// 负载解不开 / 不是响铃。
        case invalid(String)
        /// `g` 对不上：来自已经解除配对 / 换掉的 Mac。
        case staleMac
        /// 在路上太久了。
        case expired
        /// 此刻报不了系统来电（照理不该发生：那时不要 VoIP 令牌）。
        case systemCallOff
    }

    enum Action: Equatable, Sendable {
        /// 报来电，立刻以失败结束。`postLocalAlert`：再发一条本地通知「Mac 在找你，打开 Ahoy」，
        /// 并停掉 VoIP 登记（只在 `systemCallOff` 时）。
        case reportAndEnd(EndReason, postLocalAlert: Bool)
        /// 这一轮已经在响了（同一个 ring id，WS 铃或更早的推送）：用同一个 UUID 报一次（CallKit 回
        /// `callUUIDAlreadyExists`），别的什么都不做。**不能**结束它——那是正在响的那通。
        case reportDuplicate
        /// 正常响：报来电、连 Mac、连上后发 `ringing`、起 55 秒本地超时。`alongsideOtherCall`：
        /// 手上已经有另一通（持续通话 / 蜂窝电话），系统会显示呼叫等待或拒掉——照报不误。
        case ring(VoipPush.Ring, alongsideOtherCall: Bool)
    }

    struct Outcome: Equatable, Sendable {
        /// 报来电用的 UUID。要响的、已经在响的是这一轮的（`RingID.callUUID`）；**报完就结束的一律用一次性的**
        /// （2026-12-29）：同一轮可能还有一条真的推送（重装过的手机在网关上有几条记录，各推一条），
        /// 用同一个 UUID 报了再结束，会把后到的那通也掐掉——响一下就没了。
        var callUUID: UUID
        var action: Action
    }

    /// - Parameters:
    ///   - existingCallUUIDs: 此刻挂着的（正在报的、响铃中或通话中的）Ahoy 来电的 UUID。
    ///   - otherCallActive: 手上有另一通电话（持续通话 / 蜂窝电话）。
    ///   - knownFingerprints: 手机按当前登记的 secret 算出来的 `g`（VoIP 和 alert 各一个）。
    ///     空 = 不知道（开机后还没解锁过、钥匙串读不出来）→ 不核对。
    ///   - now: 当前 unix 秒。
    ///   - fallbackUUID: 报完就结束的那种用的随机 UUID（调用方传 `UUID()`，单测传固定值）。
    static func decide(
        _ push: VoipPush,
        gateEnabled: Bool,
        existingCallUUIDs: Set<UUID>,
        otherCallActive: Bool,
        knownFingerprints: Set<String>,
        now: Int,
        fallbackUUID: UUID
    ) -> Outcome {
        let ring: VoipPush.Ring
        switch push {
        case .invalid(let why):
            return Outcome(callUUID: fallbackUUID, action: .reportAndEnd(.invalid(why), postLocalAlert: false))
        case .ring(let parsed):
            ring = parsed
        }
        let uuid = RingID.callUUID(ring.ringID)
        // 先认重复：同一轮已经在响，后面任何「立刻结束」都会把那通正在响的掐掉。
        if existingCallUUIDs.contains(uuid) {
            return Outcome(callUUID: uuid, action: .reportDuplicate)
        }
        if !gateEnabled {
            return Outcome(callUUID: fallbackUUID, action: .reportAndEnd(.systemCallOff, postLocalAlert: true))
        }
        if !knownFingerprints.isEmpty {
            guard let g = ring.g, knownFingerprints.contains(g) else {
                return Outcome(callUUID: fallbackUUID, action: .reportAndEnd(.staleMac, postLocalAlert: false))
            }
        }
        if now - ring.ts > maxAgeSeconds {
            return Outcome(callUUID: fallbackUUID, action: .reportAndEnd(.expired, postLocalAlert: false))
        }
        return Outcome(callUUID: uuid, action: .ring(ring, alongsideOtherCall: otherCallActive))
    }
    /// 真的那通系统没让响：要是刚报过一通「报完就结束」的，多半是它还占着唯一的位子（两个后端都只许
    /// 一通），等一会儿再报。返回等几秒；nil = 不再试，当没响起来。
    /// - Parameters:
    ///   - attempt: 已经失败了几次（从 1 起）。
    ///   - sinceThrowaway: 上一通「报完就结束」的过去多少秒；nil = 没有过。
    static func retryDelay(attempt: Int, sinceThrowaway: Double?) -> Double? {
        guard let sinceThrowaway, sinceThrowaway < 5, attempt <= 4 else { return nil }
        return 0.4 * Double(attempt)
    }
}
