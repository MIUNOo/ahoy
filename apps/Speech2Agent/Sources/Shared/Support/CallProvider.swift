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
/// **M7：这条路以前一次都没通过**。真机和模拟器上每报一次来电就紧跟一条
/// `providerDidReset`（日志里那句「CallKit 复位」），而 `reportNewIncomingCall`
/// 的 completion 既不成功也不报错——安静得像没这回事。根子不在这个文件里，在
/// Info.plist：少了 `UIBackgroundModes: voip`，`callservicesd` 直接拒绝给我们
/// 建 call source（`Denying creation of CXXPCCallSource … hasVoIPBackgroundMode: 0`），
/// 把 XPC 连接掐了，App 侧看到的就是一条复位。补上那条键之后模拟器上三次响铃
/// 三次「CallKit 已报来电」、零复位。详见 `project.yml` 里那段注释。
///
/// **锁屏全屏来电 UI 仍未在 iPhone 上验过**：模拟器起不来那套 UI（报成功之后
/// 一秒多就被 SpringBoard 自己挂断了），坑记在 `project.yml`。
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
        // `queue: nil` = CallKit 在**主队列**上回调（CXProvider.h 写死的语义）。
        // 下面那几个 delegate 方法因此用 `MainThread.run` 而不是 `Task { @MainActor }`：
        // 前者在主线程上是同步跑完的，`action.fulfill()` 就落在系统给的那一轮里；
        // 后者会把 fulfill 推到下一轮 runloop，而 CXAction 有超时（超时=系统当你
        // 没处理）。不在主线程时 `MainThread.run` 才排队，行为退回原来那样。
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
            // 这个回调不保证在主线程上，而 `forget` 动的是 @MainActor 的两张表。
            MainThread.run {
                if let error {
                    // 最常见的原因是「勿扰模式 + 未开启紧急旁路」或者进程已经被
                    // 冻住。不静默：那时用户只会觉得"回拨又不响了"。
                    AppLog.warn("报来电失败 \(report.taskID)：\(error.localizedDescription)")
                    self.forget(taskID: report.taskID)
                } else {
                    AppLog.info("CallKit 已报来电 \(report.taskID) \(title)")
                }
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
    /// CallKit 把这个 provider 复位了：它手上记的来电全部作废。
    ///
    /// **正常时机只有一个**：App 刚起来，系统告诉你「你名下没有通话」。除此之外
    /// 每响一次就复位一次的话，说明 `reportNewIncomingCall` 被 `callservicesd`
    /// 拒了——见 `Info.plist` 里 `UIBackgroundModes` 那条 `voip` 的注释。
    ///
    /// **复位之后 provider 还能用**：它只是丢了自己那份通话表，下一次
    /// `reportNewIncomingCall` 会重新建 XPC 连接照常报。所以这里只清表、不重建
    /// provider，也**不动 `AppModel.incomingReport`**——那条播报在服务端还挂着，
    /// 系统通知也还在通知中心里，用户照样能从那条路接听。CallKit 这半边挂了不该
    /// 顺手把另一半也收掉。
    nonisolated func providerDidReset(_ provider: CXProvider) {
        MainThread.run {
            AppLog.warn("CallKit 复位，所有来电作废（通知那条路不受影响）")
            self.callsByTask.removeAll()
            self.tasksByCall.removeAll()
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        MainThread.run {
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
        MainThread.run {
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
        MainThread.run {
            self.onAudioSessionActivated?()
        }
    }

    nonisolated func provider(
        _ provider: CXProvider, didDeactivate audioSession: AVAudioSession
    ) {
        MainThread.run { AppLog.info("CallKit 收回音频会话") }
    }
}
#endif
