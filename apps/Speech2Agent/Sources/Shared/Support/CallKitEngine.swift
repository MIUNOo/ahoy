// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import AVFoundation
import CallKit
import Foundation

/// CallKit 后端：`CXProvider` + `CXCallController`。中国大陆店面不建它（`SystemCallBackend`）。
@MainActor
final class CallKitEngine: NSObject, SystemCallEngine {
    let backend = SystemCallBackend.callKit
    weak var events: SystemCallEvents?

    private let provider: CXProvider
    /// 发起外呼、请求挂断都要经过它（CallKit 的规矩：App 自己发起的动作走
    /// controller，系统回头再调 provider 的 perform）。
    private let controller = CXCallController()

    override init() {
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallsPerCallGroup = 1
        config.maximumCallGroups = 1
        // 只留一种"号码"：我们的来电名是会话标题，不是电话号码。
        config.supportedHandleTypes = [.generic]
        // 「打给 Mac」这种电话不该进系统通话记录，点一下又拨出去一次。
        config.includesCallsInRecents = false
        provider = CXProvider(configuration: config)
        super.init()
        // `queue: nil` = CallKit 在**主队列**上回调（CXProvider.h 写死的语义）。
        // 下面那几个 delegate 方法因此用 `MainThread.run` 而不是 `Task { @MainActor }`：
        // 前者在主线程上是同步跑完的，`action.fulfill()` 就落在系统给的那一轮里；
        // 后者会把 fulfill 推到下一轮 runloop，而 CXAction 有超时（超时=系统当你
        // 没处理）。不在主线程时 `MainThread.run` 才排队，行为退回原来那样。
        provider.setDelegate(self, queue: nil)
    }

    func reportIncoming(uuid: UUID, handle: String, name: String, completion: @escaping @MainActor (Error?) -> Void) {
        let update = Self.update(name: name)
        update.remoteHandle = CXHandle(type: .generic, value: handle)
        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            // 这个回调不保证在主线程上。
            MainThread.run { completion(error) }
        }
    }

    func reportEnded(uuid: UUID, reason: SystemCallEndReason) {
        let mapped: CXCallEndedReason
        switch reason {
        case .failed: mapped = .failed
        case .remoteEnded: mapped = .remoteEnded
        case .unanswered: mapped = .unanswered
        }
        provider.reportCall(with: uuid, endedAt: nil, reason: mapped)
    }

    func updateName(uuid: UUID, handle: String, name: String) {
        let update = CXCallUpdate()
        update.localizedCallerName = name
        provider.reportCall(with: uuid, updated: update)
    }

    /// 发起外呼（「打给 Mac」）。只有 CallKit 有：中国大陆店面的外呼照旧在 App 里打。
    func startOutgoing(uuid: UUID, handle: String, completion: @escaping @MainActor (Error?) -> Void) {
        let action = CXStartCallAction(call: uuid, handle: CXHandle(type: .generic, value: handle))
        action.isVideo = false
        controller.request(CXTransaction(action: action)) { error in
            MainThread.run { completion(error) }
        }
    }

    func requestEnd(uuid: UUID, onFailure: @escaping @MainActor (Error) -> Void) {
        controller.request(CXTransaction(action: CXEndCallAction(call: uuid))) { error in
            guard let error else { return }
            MainThread.run { onFailure(error) }
        }
    }

    func requestMute(uuid: UUID, muted: Bool, onFailure: @escaping @MainActor (UUID, Error) -> Void) -> UUID {
        let action = CXSetMutedCallAction(call: uuid, muted: muted)
        let actionID = action.uuid
        controller.request(CXTransaction(action: action)) { error in
            guard let error else { return }
            MainThread.run { onFailure(actionID, error) }
        }
        return actionID
    }

    func hasOtherCall(isReport: (UUID) -> Bool) -> Bool {
        CXCallObserver().calls.contains { !$0.hasEnded && !isReport($0.uuid) }
    }

    func invalidate() { provider.invalidate() }

    private static func update(name: String) -> CXCallUpdate {
        let update = CXCallUpdate()
        update.localizedCallerName = name
        update.hasVideo = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsHolding = false
        // 拨号键打开（2026-09-28）：通话里按 1 批准、2 否决……见 `CallDtmf`。
        update.supportsDTMF = true
        return update
    }
}

extension CallKitEngine: CXProviderDelegate {
    nonisolated func providerDidReset(_ provider: CXProvider) {
        MainThread.run { self.events?.callsReset(by: self.backend) }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        MainThread.run {
            guard let events = self.events else {
                action.fail()
                return
            }
            events.callAnswered(uuid: action.callUUID, fulfill: { action.fulfill() }, fail: { action.fail() })
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        MainThread.run {
            // 这通「电话」连的是一条已经在的 WS，不存在真的拨号过程：报「开始
            // 连接」、fulfill、立刻报「已接通」。系统之后回调 didActivate，
            // 那一刻才是能出声、能收音的时候（AppModel 在那儿发 call_start）。
            provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: nil)
            action.fulfill()
            provider.reportOutgoingCall(with: action.callUUID, connectedAt: nil)
            provider.reportCall(with: action.callUUID, updated: Self.update(name: String(localized: "打给 Mac")))
            AppLog.info("外呼已接通 \(action.callUUID)，等系统交出音频会话")
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXPlayDTMFCallAction) {
        MainThread.run {
            let digits = action.digits
            action.fulfill()
            self.events?.callDigits(digits)
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        MainThread.run {
            let muted = action.isMuted
            action.fulfill()
            self.events?.callMuteRequested(uuid: action.callUUID, actionID: action.uuid, muted: muted)
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        MainThread.run {
            action.fulfill()
            self.events?.callEndRequested(uuid: action.callUUID)
        }
    }

    nonisolated func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        MainThread.run { self.events?.callAudioActivated() }
    }

    nonisolated func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        MainThread.run { self.events?.callAudioDeactivated(by: self.backend) }
    }
}
#endif
