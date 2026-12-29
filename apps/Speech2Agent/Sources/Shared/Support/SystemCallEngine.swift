// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation

/// 系统来电的一个后端（2026-12-26）：`CallKitEngine`（中国大陆以外）或 `LiveCommunicationEngine`
/// （中国大陆店面，CallKit 在那儿不许用）。用哪个由 `SystemCallBackend.choose` 定。
///
/// 后端只管和系统框架说话；「哪通电话是哪条播报、持续通话、回声、谁挂的」都在 `CallProvider`，
/// 两边共用一份。所有回调（completion、`SystemCallEvents`）都在主线程上。
@MainActor
protocol SystemCallEngine: AnyObject {
    var backend: SystemCallBackend { get }
    var events: SystemCallEvents? { get set }

    /// 报一通来电。`handle` 是 task_id（只有 CallKit 用；LiveCommunicationKit 会把它显示出来，那边不用），
    /// `name` 是显示的来电名。
    func reportIncoming(uuid: UUID, handle: String, name: String, completion: @escaping @MainActor (Error?) -> Void)
    /// 我们这边结束了这通（收铃、念完、失败）。
    func reportEnded(uuid: UUID, reason: SystemCallEndReason)
    func updateName(uuid: UUID, handle: String, name: String)
    /// 请系统挂断；成功的话系统回头发 `callEndRequested`。
    func requestEnd(uuid: UUID, onFailure: @escaping @MainActor (Error) -> Void)
    /// 请系统改静音键。返回这次请求的 action id（认回声用）。
    func requestMute(uuid: UUID, muted: Bool, onFailure: @escaping @MainActor (UUID, Error) -> Void) -> UUID
    /// 系统里还有没有别的一通（`isReport` = 这个 UUID 是我们报的回拨来电，不算）。
    func hasOtherCall(isReport: (UUID) -> Bool) -> Bool
    /// 撤掉（会结束名下所有通话，等空了再调）。
    func invalidate()
}

/// 后端报给 `CallProvider` 的事。
@MainActor
protocol SystemCallEvents: AnyObject {
    /// 名下的通话全部作废。
    func callsReset(by backend: SystemCallBackend)
    /// 按了接听。两个闭包二选一、必须调一个。
    func callAnswered(uuid: UUID, fulfill: () -> Void, fail: () -> Void)
    /// 挂断 / 拒接（用户、系统，或我们自己 `requestEnd` 的）。
    func callEndRequested(uuid: UUID)
    /// 没经过挂断动作，系统自己把这通结束了（只有 LiveCommunicationKit 会报）。
    func callVanished(uuid: UUID)
    func callDigits(_ digits: String)
    func callMuteRequested(uuid: UUID, actionID: UUID, muted: Bool)
    func callAudioActivated()
    func callAudioDeactivated(by backend: SystemCallBackend)
}

/// 我们结束一通电话的原因，两个框架各自翻译。
enum SystemCallEndReason {
    case failed, remoteEnded, unanswered
}
#endif
