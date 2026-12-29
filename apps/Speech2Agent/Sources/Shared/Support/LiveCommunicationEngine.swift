// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import AVFoundation
import Foundation
import LiveCommunicationKit

/// LiveCommunicationKit 后端（2026-12-26）：中国大陆店面的回拨来电。界面是横幅 / 灵动岛，不是 CallKit 那种全屏。
///
/// 和 CallKit 的两处要紧的不同：
/// 1. **报来电是 async 的**。PushKit 在 delegate 方法返回那一刻就查「报了没有」，没报就杀进程；主队列上起个
///    Task 再返回，一定来不及。所以用它的时候 `PKPushRegistry` 建在自己的队列上、堵住那条队列等报完
///    （`PushRegistrar.deliverBlocking`），主线程必须空着——这里的 completion 要回主线程。
/// 2. 更新 / 结束要拿 `Conversation` 对象，报来电还没回话时它可能还不存在：先攒着（`deferred`），报完补发。
@MainActor
final class LiveCommunicationEngine: SystemCallEngine {
    let backend = SystemCallBackend.liveCommunication
    weak var events: SystemCallEvents?

    private let manager: ConversationManager
    /// 正在报、系统还没回话的那几通，和这期间攒下的事件。
    private var deferred: [UUID: [Conversation.Event]] = [:]
    /// 正在报的那一次。同一个 UUID 再报（同一轮的第二条推送）排在它后面：并着报的话谁先成说不准，
    /// 输的要是第一次，`CallProvider` 会以为这通没响起来。
    private var reporting: [UUID: Task<Void, Never>] = [:]

    init() {
        manager = ConversationManager(configuration: .init(
            ringtoneName: nil,
            iconTemplateImageData: nil,
            maximumConversationGroups: 1,
            maximumConversationsPerConversationGroup: 1,
            includesConversationInRecents: false,
            supportsVideo: false,
            supportedHandleTypes: [.generic]
        ))
        manager.delegate = self
    }

    func reportIncoming(uuid: UUID, handle: String, name: String, completion: @escaping @MainActor (Error?) -> Void) {
        // 同一个 UUID 再报一次（重复推送）时，前一次攒着的别冲掉。
        if deferred[uuid] == nil { deferred[uuid] = [] }
        let manager = manager
        let update = Self.update(name: name)
        let previous = reporting[uuid]
        // 不继承主 actor：报来电这一步不能排在主线程后面。
        let task = Task.detached(priority: .userInitiated) {
            await previous?.value
            var failure: Error?
            do {
                try await manager.reportNewIncomingConversation(uuid: uuid, update: update)
            } catch {
                failure = error
            }
            let result = failure
            MainThread.run {
                let events = self.deferred.removeValue(forKey: uuid) ?? []
                completion(result)
                for event in events { self.send(event, uuid: uuid) }
            }
        }
        reporting[uuid] = task
        Task { @MainActor [weak self] in
            await task.value
            if self?.reporting[uuid] == task { self?.reporting[uuid] = nil }
        }
    }

    func reportEnded(uuid: UUID, reason: SystemCallEndReason) {
        let mapped: Conversation.EndedReason
        switch reason {
        case .failed: mapped = .failed
        case .remoteEnded: mapped = .remoteEnded
        case .unanswered: mapped = .unanswered
        }
        send(.conversationEnded(Date(), mapped), uuid: uuid)
    }

    func updateName(uuid: UUID, handle: String, name: String) {
        send(.conversationUpdated(Self.update(name: name)), uuid: uuid)
    }

    /// App 内横幅 / 通知上按了接听：请系统接这通，它回头发 `callAnswered`。直接念的话系统那边还在响铃，
    /// 音频会话也不会交给我们。
    func requestAnswer(uuid: UUID, onFailure: @escaping @MainActor (Error) -> Void) {
        perform(JoinConversationAction(conversationUUID: uuid), onFailure: onFailure)
    }

    func requestEnd(uuid: UUID, onFailure: @escaping @MainActor (Error) -> Void) {
        perform(EndConversationAction(conversationUUID: uuid), onFailure: onFailure)
    }

    func requestMute(uuid: UUID, muted: Bool, onFailure: @escaping @MainActor (UUID, Error) -> Void) -> UUID {
        let action = MuteConversationAction(conversationUUID: uuid, isMuted: muted)
        let actionID = action.uuid
        perform(action) { onFailure(actionID, $0) }
        return actionID
    }

    /// 只看得到自己名下的：查蜂窝电话要 CallKit 的 `CXCallObserver`，这个地区不碰它。
    func hasOtherCall(isReport: (UUID) -> Bool) -> Bool {
        manager.conversations.contains { $0.state != .left && !isReport($0.uuid) }
    }

    func invalidate() { manager.invalidate() }

    // ── 内部 ─────────────────────────────────────────

    /// `value` 也写来电名，不写 task_id（2026-12-29 真机）：系统横幅会把 `value` 亮出来，用户看到的是
    /// 一串像提交号的东西。认哪通电话只靠 UUID，没有人回头读这个值，所以调用方给的 `handle` 这边不用。
    private static func update(name: String) -> Conversation.Update {
        Conversation.Update(
            members: [Handle(type: .generic, value: name, displayName: name)],
            // 拨号键：通话里按 1 批准、2 否决……见 `CallDtmf`。不给保持 / 合并 / 视频。
            capabilities: [.playingTones]
        )
    }

    private func perform(_ action: ConversationAction, onFailure: @escaping @MainActor (Error) -> Void) {
        let manager = manager
        Task.detached(priority: .userInitiated) {
            do {
                try await manager.perform([action])
            } catch {
                MainThread.run { onFailure(error) }
            }
        }
    }

    private func conversation(_ uuid: UUID) -> Conversation? {
        manager.conversations.first { $0.uuid == uuid }
    }

    private func send(_ event: Conversation.Event, uuid: UUID) {
        if deferred[uuid] != nil {
            deferred[uuid]?.append(event)
            return
        }
        guard let conversation = conversation(uuid) else {
            AppLog.warn("LiveCommunicationKit：\(uuid) 已经不在系统那边了，事件没发")
            return
        }
        manager.reportConversationEvent(event, for: conversation)
    }

    private func handle(_ action: ConversationAction) {
        let uuid = action.conversationUUID
        guard let events else {
            action.fail()
            return
        }
        switch action {
        case let action as JoinConversationAction:
            events.callAnswered(uuid: uuid, fulfill: {
                // 连的是已经在的（或正在重连的）WS，没有拨号过程：当场算接通。
                let now = Date()
                self.send(.conversationStartedConnecting(now), uuid: uuid)
                self.send(.conversationConnected(now), uuid: uuid)
                action.fulfill(dateConnected: now)
            }, fail: { action.fail() })
        case let action as EndConversationAction:
            action.fulfill(dateEnded: Date())
            events.callEndRequested(uuid: uuid)
        case let action as MuteConversationAction:
            action.fulfill()
            events.callMuteRequested(uuid: uuid, actionID: action.uuid, muted: action.isMuted)
        case let action as PlayToneAction:
            action.fulfill()
            // 另外两种 tone 是拨号串里的停顿，不是按键。
            if action.tone == .single { events.callDigits(action.digits) }
        default:
            AppLog.info("LiveCommunicationKit：不支持的动作 \(type(of: action))")
            action.fail()
        }
    }
}

extension LiveCommunicationEngine: ConversationManagerDelegate {
    // 框架没写明在哪个线程回调，一律经 `MainThread.run`（已经在主线程就同步跑完）。
    nonisolated func conversationManagerDidBegin(_ manager: ConversationManager) {
        AppLog.info("LiveCommunicationKit 就绪")
    }

    nonisolated func conversationManagerDidReset(_ manager: ConversationManager) {
        MainThread.run { self.events?.callsReset(by: self.backend) }
    }

    nonisolated func conversationManager(_ manager: ConversationManager, conversationChanged conversation: Conversation) {
        let uuid = conversation.uuid
        let state = conversation.state
        MainThread.run {
            AppLog.info("LiveCommunicationKit：\(uuid) → \(state)")
            // 没经过 EndConversationAction 就没了的，在这里收尾（经过的话 `CallProvider` 早忘了它，是空操作）。
            // 还在报的不算：报失败有自己的收尾，不能当成用户拒接。
            guard state == .left, self.deferred[uuid] == nil else { return }
            self.events?.callVanished(uuid: uuid)
        }
    }

    nonisolated func conversationManager(_ manager: ConversationManager, perform action: ConversationAction) {
        MainThread.run { self.handle(action) }
    }

    nonisolated func conversationManager(_ manager: ConversationManager, timedOutPerforming action: ConversationAction) {
        AppLog.warn("LiveCommunicationKit：动作超时 \(type(of: action))")
    }

    nonisolated func conversationManager(_ manager: ConversationManager, didActivate audioSession: AVAudioSession) {
        MainThread.run { self.events?.callAudioActivated() }
    }

    nonisolated func conversationManager(_ manager: ConversationManager, didDeactivate audioSession: AVAudioSession) {
        MainThread.run { self.events?.callAudioDeactivated(by: self.backend) }
    }
}
#endif
