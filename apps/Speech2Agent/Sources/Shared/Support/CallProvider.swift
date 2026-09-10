#if os(iOS)
import AVFoundation
import CallKit
import Foundation

/// iOS：把一条播报报成一通来电（M6）。
///
/// **为什么值得**：`reportNewIncomingCall` 给的是**锁屏全屏来电 UI**——响铃、
/// 可穿透静音、不用解锁就能接。和付费 PushKit 方案的体验一模一样，差别只在
/// 唤醒方式：那边靠苹果推，这边靠自己活着（`audio` 后台模式 + 静音会话，
/// 见 `AudioIO.setKeepAlive`）。免费账号能用的就是后者。
///
/// **本地报来电是允许的**：CallKit 框架本身不要开发者账号，收费的只有
/// PushKit 那条远程唤醒。付费之后这半边代码原样复用，只是触发源换成
/// VoIP push。
///
/// **未在真机验证**（M6 只保证编译通过）：验收要在 iPhone 上做，见 README。
@MainActor
final class CallProvider: NSObject, ObservableObject {
    /// 用户按了接听 —— 等同 `report_accept`。
    var onAccept: ((String) -> Void)?
    /// 挂断 / 拒接。
    var onDecline: ((String) -> Void)?
    /// CallKit 把音频会话交给我们了。
    ///
    /// **不要把引擎的启动 gate 在这条回调上**（M6 的报告里写反了）：不在
    /// 来电里的普通使用永远等不到它，那样问候语和按住说话就全是哑的。引擎
    /// 在 App 启动时就该跑着，这里只是「CallKit 刚换过路由，复查一遍」——
    /// 已经在跑就什么都不做，见 `AudioIO.handleCallKitActivation()`。
    var onAudioSessionActivated: (() -> Void)?

    private let provider: CXProvider
    /// task_id ↔ CallKit 的 UUID。CallKit 只认 UUID，我们只认 task_id。
    private var callsByTask: [String: UUID] = [:]
    private var tasksByCall: [UUID: String] = [:]

    override init() {
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallsPerCallGroup = 1
        config.maximumCallGroups = 1
        // 只留一种"号码"：我们的来电名是会话标题，不是电话号码。
        config.supportedHandleTypes = [.generic]
        provider = CXProvider(configuration: config)
        super.init()
        provider.setDelegate(self, queue: nil)
    }

    /// 响铃。`title` 是会话标题——锁屏上要看得出这通电话是哪件事。
    func report(_ report: IncomingReport, title: String) {
        let uuid = UUID()
        callsByTask[report.taskID] = uuid
        tasksByCall[uuid] = report.taskID

        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: report.taskID)
        update.localizedCallerName = "Speech2Agent · \(title)"
        update.hasVideo = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsHolding = false
        update.supportsDTMF = false

        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            if let error {
                // 最常见的原因是「勿扰模式 + 未开启紧急旁路」或者进程已经被
                // 冻住。不静默：那时用户只会觉得"回拨又不响了"。
                AppLog.warn("报来电失败 \(report.taskID)：\(error.localizedDescription)")
                Task { @MainActor in self.forget(taskID: report.taskID) }
            } else {
                AppLog.info("CallKit 已报来电 \(report.taskID) \(title)")
            }
        }
    }

    /// 别人接走了 / 超时 / 自己接完了 —— 把这通"电话"结束掉。
    func end(taskID: String, reason: CXCallEndedReason = .remoteEnded) {
        guard let uuid = callsByTask[taskID] else { return }
        provider.reportCall(with: uuid, endedAt: nil, reason: reason)
        forget(taskID: taskID)
    }

    private func forget(taskID: String) {
        if let uuid = callsByTask.removeValue(forKey: taskID) {
            tasksByCall.removeValue(forKey: uuid)
        }
    }
}

extension CallProvider: CXProviderDelegate {
    nonisolated func providerDidReset(_ provider: CXProvider) {
        Task { @MainActor in
            AppLog.warn("CallKit 复位，所有来电作废")
            self.callsByTask.removeAll()
            self.tasksByCall.removeAll()
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        Task { @MainActor in
            guard let taskID = self.tasksByCall[action.callUUID] else {
                action.fail()
                return
            }
            AppLog.info("来电被接听 \(taskID)")
            action.fulfill()
            self.onAccept?(taskID)
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        Task { @MainActor in
            let taskID = self.tasksByCall[action.callUUID]
            action.fulfill()
            guard let taskID else { return }
            AppLog.info("来电被挂断 \(taskID)")
            self.forget(taskID: taskID)
            self.onDecline?(taskID)
        }
    }

    /// 系统把音频会话激活了 —— 路由此刻才切到这通"电话"上，复查一遍引擎。
    nonisolated func provider(
        _ provider: CXProvider, didActivate audioSession: AVAudioSession
    ) {
        Task { @MainActor in
            self.onAudioSessionActivated?()
        }
    }

    nonisolated func provider(
        _ provider: CXProvider, didDeactivate audioSession: AVAudioSession
    ) {
        Task { @MainActor in AppLog.info("CallKit 收回音频会话") }
    }
}
#endif
