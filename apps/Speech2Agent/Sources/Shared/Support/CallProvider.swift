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
    /// CallKit 收回音频会话（通话结束、被别的通话抢走）。
    ///
    /// **收到它绝不能 `setActive(false)`**——那一下会连带停掉引擎，而没人
    /// 负责再把它拉起来。这条线只是让 `AudioIO` 把"会话就绪"的账改回去，
    /// 下一次 `activateSession()` 才会真的去激活一次。
    var onAudioSessionDeactivated: (() -> Void)?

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

    /// 别人接走了 / 超时 / 念完了 —— 把这通"电话"结束掉。
    ///
    /// **`why` 不是装饰**（M7）：用户反馈「接听之后什么也没说就挂了」，而
    /// 「是我们自己挂的」和「是系统挂的」在日志上原来完全一样。现在自己挂的
    /// 每一次都写明为什么；系统挂的走 `CXEndCallAction`，那边另打一行。
    /// 两条日志并排，下一次真机往返就能一眼定案。
    ///
    /// **这个方法绝不能在"接听"那条路上被调到**。M7 之前 `acceptReport` 一
    /// 进来就 `clearRing()`，而收铃里顺手调了这里——于是"接听"的第一个动作
    /// 是把刚接起来的电话挂掉，播报稿那时候才刚开始合成。收铃（撤通知、收
    /// App 内横幅）和结束通话必须分开，见 `AppModel.clearRing`。
    func end(taskID: String, why: String, reason: CXCallEndedReason = .remoteEnded) {
        guard let uuid = callsByTask[taskID] else { return }
        AppLog.info("主动结束来电 \(taskID)：\(why)")
        provider.reportCall(with: uuid, endedAt: nil, reason: reason)
        forget(taskID: taskID)
    }

    /// 这条播报此刻还挂着一通 CallKit 通话吗。
    func hasCall(taskID: String) -> Bool { callsByTask[taskID] != nil }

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
            let receivedAt = CallSelfTest.stamp()
            guard let taskID = self.tasksByCall[action.callUUID] else {
                action.fail()
                return
            }
            // **接听之后这通电话要一直挂着，直到播报念完**。它是音频会话的
            // 凭据：CallKit 通话在，系统才把 `AVAudioSession` 交给我们
            // （`didActivate`），锁屏状态下才出得了声。谁在这儿顺手 `end` 一下，
            // 用户听到的就是 M7 报的那句「什么也没说就挂了」。
            AppLog.info("来电被接听 \(taskID)，通话保持到播报念完")
            // ── 四个锚点 ①②③（第七轮，只在自检开着时打）────────────
            //
            // **这几行回答的是一个到现在都没人答得上来的问题**：answer action
            // 收到、会话配置完成、`fulfill()` 完成、`didActivate` 到达，
            // 这四件事的真实先后。
            //
            // 现在这条路的实情是：**先 fulfill，再走 `onAccept`**，而 `onAccept`
            // 那条链路上一行会话配置都没有——`AudioIO.activateSession()` 第一句
            // 看见 `callKitPending` 就整个 return（见那边 `mayTouchSession` 的
            // 注释）。真正配 category 的地方是报来电**之前**的
            // `AudioIO.prepareForCallKitCall()`，而且是异步排到 `AudioIO` 自己
            // 那条队列上做的，和这里隔着好几毫秒和一次线程切换。
            //
            // 苹果的规矩是反过来的：在 answer action 的 handler 里**先**把
            // category / mode 配好，**然后**才 `fulfill()`，系统之后才去激活会话
            // 并回调 `didActivate`。探针 D 就是把这件事单独试一次。
            if CallSelfTest.isOn {
                CallSelfTestRunner.log("锚点① answer action 收到 \(receivedAt)")
                let configuredAt = self.runProbeD()
                CallSelfTestRunner.log("锚点② 会话配置完成 \(configuredAt)")
            }
            action.fulfill()
            if CallSelfTest.isOn {
                CallSelfTestRunner.log("锚点③ fulfill() 完成 \(CallSelfTest.stamp())")
            }
            self.onAccept?(taskID)
        }
    }

    /// **探针 D**：在 `fulfill()` 之前、**同步**地把 `AVAudioSession` 配成这条
    /// 链路通话该用的样子。返回配完那一刻的时间戳。
    ///
    /// **参数照抄 `AudioIO.configureSessionCategory`**（`.playAndRecord` +
    /// `.voiceChat` + `[.defaultToSpeaker, .allowBluetooth]`），一个字都不自创
    /// ——自创的话这次真机往返验的就不是同一条链路了。
    ///
    /// **不 `setActive`**：CallKit 通话里会话的激活权归系统，这里只配不激活，
    /// 这也是 `AudioIO` 全文件的铁律。
    ///
    /// **只在自检开着时才调**。关着的时候这个方法一次都不会被执行，接听那条路
    /// 和以前逐字一样。
    private func runProbeD() -> String {
        let session = AVAudioSession.sharedInstance()
        CallSelfTestRunner.log(CallSelfTestRunner.sessionSnapshot("探针 D 之前"))
        do {
            try session.setCategory(
                .playAndRecord, mode: .voiceChat,
                options: [.defaultToSpeaker, .allowBluetooth]
            )
            CallSelfTestRunner.log(
                "探针 D：fulfill 之前同步配好会话（playAndRecord / voiceChat / "
                + "defaultToSpeaker+allowBluetooth），没有 setActive"
            )
        } catch {
            CallSelfTestRunner.warn("探针 D 配会话失败：" + CallSelfTestFailure.describe(error))
        }
        CallSelfTestRunner.log(CallSelfTestRunner.sessionSnapshot("探针 D 之后"))
        return CallSelfTest.stamp()
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        MainThread.run {
            let taskID = self.tasksByCall[action.callUUID]
            action.fulfill()
            guard let taskID else { return }
            // **「谁挂的电话」在这一行和 `end(taskID:why:)` 那一行之间分家**：
            // 这里是系统/用户挂的（锁屏上按了红键、SpringBoard 自己掐的、
            // 别的来电抢走了），那里是我们自己收的线。
            AppLog.info("来电被挂断 \(taskID)（系统或用户发起的 CXEndCallAction）")
            self.forget(taskID: taskID)
            self.onDecline?(taskID)
        }
    }

    /// 系统把音频会话激活了 —— 路由此刻才切到这通"电话"上，复查一遍引擎。
    nonisolated func provider(
        _ provider: CXProvider, didActivate audioSession: AVAudioSession
    ) {
        MainThread.run {
            // 四个锚点里的最后一个。和上面那三个并排读，「配置到底早于还是晚于
            // fulfill」「fulfill 到 didActivate 隔了多久」一眼可查。
            if CallSelfTest.isOn {
                CallSelfTestRunner.log("锚点④ didActivate 到达 \(CallSelfTest.stamp())")
            }
            self.onAudioSessionActivated?()
        }
    }

    nonisolated func provider(
        _ provider: CXProvider, didDeactivate audioSession: AVAudioSession
    ) {
        MainThread.run {
            AppLog.info("CallKit 收回音频会话")
            self.onAudioSessionDeactivated?()
        }
    }
}
#endif
