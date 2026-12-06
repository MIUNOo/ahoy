// SPDX-License-Identifier: AGPL-3.0-only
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
///
/// **真推送（2026-12-05，编进了推送的包，`BuildFlavor.hasPush`）**：触发源多了一条 PushKit 的
/// VoIP 推送（`PushRegistrar` → `AppModel.handleVoipPush` → `reportPushCall`）。iOS 的规矩是**收到
/// 每一条 VoIP 推送都必须报一通来电**，所以那条路上 provider 不看 `isEnabled` 也要建
/// （`ensureProviderForPush`），解不开 / 来自老 Mac / 地区闸关着的推送报完立刻结束。来电的 UUID 由
/// 这一轮铃的 ring id 算（`RingID.callUUID`），WS 铃和推送铃同一轮只有一通；推送叫醒时还不知道
/// 是哪件事，来电名先写「Ahoy!」，连上 Mac 拿到 `report` 后 `updateCallerName` 换成标题。
/// 默认的包里没有 PushKit，这一段一行都不会跑。
///
/// **可以整个关掉**（2026-12-03）：App Store 中国大陆店面不许用 CallKit（`CallKitRegion`）。
/// `CXProvider` / `CXCallController` 因此不在 `init` 里建，`setEnabled(true)` 才建；关着时
/// 一个都不存在，`report` / `startOutgoing` 什么都不做、返回假，`AppModel` 改走 App 内那条路
/// （通知 + 横幅 + 普通播放；App 内通话）。开着时中途被关：手上的通话照常打完，没有通话了
/// 才把 provider `invalidate()` 掉。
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

    // ── 持续通话（「通话派活」，2026-09-28）────────────────
    /// 外呼没打出去（系统拒了 CXStartCallAction）。参数是写进日志和横幅的原因。
    var onOutgoingFailed: ((String) -> Void)?
    /// 持续通话被挂断了（用户按了红键 / 系统掐的 / 我们自己请求的）。
    var onContinuousEnded: ((String) -> Void)?
    /// 通话里按了拨号键。`digits` 可能一次好几个。
    var onDigits: ((String) -> Void)?
    /// 持续通话的静音被**系统那边**改了（2026-10-13；2026-10-15 改成只报系统的）：
    /// 系统通话界面 / 锁屏上的静音键。App 里的静音球是乐观落地的，它请求的
    /// `CXSetMutedCallAction` 回来时是回声（`MuteEchoFilter`），不再报——不然连点两下
    /// 时第一下的回声会把第二下拨回去。
    var onMuteChanged: ((Bool) -> Void)?
    /// 我们请求的静音 action 还没回来的那几个（认回声用）。只在主线程读写。
    private var muteEchoes = MuteEchoFilter()

    /// 手上的来电 / 持续通话变了（有了、没了）。`AppModel` 据此重算 `presence.keep`（真推送）。
    var onCallsChanged: (() -> Void)?

    /// 只在 CallKit 开着（`isEnabled`）时存在；被 VoIP 推送叫醒时不看开关也建（`ensureProviderForPush`）。
    private var provider: CXProvider?
    /// 发起外呼、请求挂断都要经过它（CallKit 的规矩：App 自己发起的动作走
    /// controller，系统回头再调 provider 的 perform）。和 `provider` 同生同死。
    private var controller: CXCallController?
    /// 此刻能不能用 CallKit 开**新**的通话（`setEnabled`）。默认关：`AppModel` 一起来就按地区判断设一次。
    private(set) var isEnabled = false
    /// 此刻那通**持续通话**的 UUID。外呼出来的、以及接听回拨后转过来的，
    /// 都记在这里；nil = 不在持续通话里。
    private(set) var continuousCall: UUID? {
        didSet { if oldValue != continuousCall { onCallsChanged?() } }
    }
    /// task_id ↔ CallKit 的 UUID。CallKit 只认 UUID，我们只认 task_id。
    private var callsByTask: [String: UUID] = [:] {
        didSet { if oldValue.isEmpty != callsByTask.isEmpty { onCallsChanged?() } }
    }
    private var tasksByCall: [UUID: String] = [:]

    /// 手上有没有任何一通（来电在响 / 在念 / 持续通话）。`presence.keep` 看它。
    var hasAnyCall: Bool { !callsByTask.isEmpty || continuousCall != nil }
    /// 此刻挂着的回拨来电的 UUID（`VoipPushDecision` 拿它认「这一轮已经在响了」）。
    var reportedCallUUIDs: Set<UUID> { Set(callsByTask.values) }
    /// 系统里还有没有别的一通（蜂窝电话、别的 App 的通话、我们自己的持续通话）——不算这些回拨来电。
    var systemHasOtherCall: Bool {
        CXCallObserver().calls.contains { !$0.hasEnded && tasksByCall[$0.uuid] == nil }
    }

    override init() {
        super.init()
    }

    /// 开关 CallKit（`CallKitRegionGate` 的判断）。幂等。
    func setEnabled(_ on: Bool, why: String) {
        guard on != isEnabled else { return }
        isEnabled = on
        if on {
            AppLog.info("CallKit 开：\(why)")
            makeProviderIfNeeded()
        } else {
            AppLog.info("CallKit 关：\(why)。之后回拨走通知和 App 内横幅，通话在 App 里打")
            retireProviderIfIdle()
        }
    }

    private func makeProviderIfNeeded() {
        guard provider == nil else { return }
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallsPerCallGroup = 1
        config.maximumCallGroups = 1
        // 只留一种"号码"：我们的来电名是会话标题，不是电话号码。
        config.supportedHandleTypes = [.generic]
        // 「打给 Mac」这种电话不该进系统通话记录，点一下又拨出去一次。
        config.includesCallsInRecents = false
        let provider = CXProvider(configuration: config)
        self.provider = provider
        controller = CXCallController()
        // `queue: nil` = CallKit 在**主队列**上回调（CXProvider.h 写死的语义）。
        // 下面那几个 delegate 方法因此用 `MainThread.run` 而不是 `Task { @MainActor }`：
        // 前者在主线程上是同步跑完的，`action.fulfill()` 就落在系统给的那一轮里；
        // 后者会把 fulfill 推到下一轮 runloop，而 CXAction 有超时（超时=系统当你
        // 没处理）。不在主线程时 `MainThread.run` 才排队，行为退回原来那样。
        provider.setDelegate(self, queue: nil)
    }

    /// 关掉之后、手上也没有通话了：把 provider 撤掉（`invalidate` 会结束它名下所有通话，
    /// 所以一定等空了再撤）。开着时什么都不做。
    private func retireProviderIfIdle() {
        guard !isEnabled, let provider, callsByTask.isEmpty, continuousCall == nil else { return }
        provider.invalidate()
        self.provider = nil
        controller = nil
        AppLog.info("CallKit 已撤掉（关着、手上没有通话）")
    }

    /// 响铃。`title` 是会话标题——锁屏上要看得出这通电话是哪件事。
    ///
    /// 返回假 = CallKit 关着，什么都没报（调用方要在**调之前**就看 `isEnabled`：
    /// 报来电前的 `AudioIO.prepareForCallKitCall()` 只能在真的要报时才做）。
    @discardableResult
    func report(_ report: IncomingReport, title: String) -> Bool {
        guard isEnabled, let provider else {
            AppLog.info("CallKit 关着，不报来电 \(report.taskID)（通知和 App 内横幅照常）")
            return false
        }
        // 带 ring id（新网关、报了 device_id 的连接）：UUID 由它算，和同一轮的 VoIP 推送是同一通
        // （设计 §3.5）。不带：和以前一样每次一个新的。
        let uuid = report.ringID.map(RingID.callUUID) ?? UUID()
        callsByTask[report.taskID] = uuid
        tasksByCall[uuid] = report.taskID

        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: report.taskID)
        update.localizedCallerName = PushCallerName.named(title)
        update.hasVideo = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsHolding = false
        // 拨号键打开（2026-09-28）：通话里按 1 批准、2 否决……见 `CallDtmf`。
        update.supportsDTMF = true

        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            // 这个回调不保证在主线程上，而 `forget` 动的是 @MainActor 的两张表。
            MainThread.run {
                if let error {
                    // 最常见的原因是「勿扰模式 + 未开启紧急旁路」或者进程已经被
                    // 冻住。不静默：那时用户只会觉得"回拨又不响了"。
                    AppLog.warn("报来电失败 \(report.taskID)：\(error.localizedDescription)")
                    self.forget(taskID: report.taskID)
                } else {
                    AppLog.info("CallKit 已报来电 \(report.taskID) 标题", content: title)
                }
            }
        }
        return true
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
        provider?.reportCall(with: uuid, endedAt: nil, reason: reason)
        forget(taskID: taskID)
        // 这通回拨已经被定成「念完转持续通话」了：它一挂，持续通话也就没了。
        if continuousCall == uuid { finishContinuous(uuid: uuid, why: why) }
    }

    /// 这条播报此刻还挂着一通 CallKit 通话吗。
    func hasCall(taskID: String) -> Bool { callsByTask[taskID] != nil }

    // ── 真推送（2026-12-05）────────────────────────────

    /// 被 VoIP 推送叫醒：不管地区闸开没开都把 provider 建出来——这条推送**必须**报一通来电
    /// （设计 §3.3 第 3 步）。闸关着时，报完、结束、手上空了就由 `retireProviderIfIdle` 撤掉。
    func ensureProviderForPush() {
        if provider == nil {
            AppLog.info("VoIP 推送：建 CallKit provider（CallKit 开关=\(isEnabled)）")
            makeProviderIfNeeded()
        }
    }

    /// 报一通推送叫醒的来电。`completion` 在系统回话之后调（成功失败都调）——PushKit 的 completion
    /// 就挂在这里：苹果要求「报完来电再回 PushKit」。
    ///
    /// - `taskID` 为 nil（负载解不开）：不进 task 表，只报。
    /// - 这个 UUID 已经在表里（同一轮的 WS 铃先到 / 重复推送）：照报（系统回 `callUUIDAlreadyExists`），
    ///   **表一个字都不动**——那是正在响的那通。
    func reportPushCall(uuid: UUID, taskID: String?, callerName: String = PushCallerName.generic,
                        completion: @escaping (Error?) -> Void) {
        ensureProviderForPush()
        guard let provider else {
            completion(nil)
            return
        }
        let duplicate = tasksByCall[uuid] != nil
        if let taskID, !duplicate {
            callsByTask[taskID] = uuid
            tasksByCall[uuid] = taskID
        }
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: taskID ?? "ahoy")
        update.localizedCallerName = callerName
        update.hasVideo = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsHolding = false
        update.supportsDTMF = true
        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            MainThread.run {
                if let error {
                    AppLog.warn("VoIP 推送报来电，系统回：\(error.localizedDescription)（\(duplicate ? "同一轮已经在响" : "这通没响起来")）")
                    if !duplicate, let taskID, self.callsByTask[taskID] == uuid { self.forget(taskID: taskID) }
                } else {
                    AppLog.info("CallKit 已报来电（VoIP 推送）\(taskID ?? "（负载解不开）")")
                }
                completion(error)
            }
        }
    }

    /// 推送报的这通立刻结束（解不开 / 老 Mac / 过期 / 地区闸关着，`VoipPushDecision.reportAndEnd`）。
    func endPushCall(uuid: UUID, why: String) {
        AppLog.info("VoIP 推送的来电立刻结束：\(why)")
        provider?.reportCall(with: uuid, endedAt: nil, reason: .failed)
        if let taskID = tasksByCall[uuid] {
            forget(taskID: taskID)
        } else {
            retireProviderIfIdle()
        }
    }

    /// 推送叫醒时来电名是「Ahoy!」，连上 Mac 拿到 `report` 之后换成标题（设计 §3.3）。
    func updateCallerName(taskID: String, title: String) {
        guard let uuid = callsByTask[taskID], let provider else { return }
        let update = CXCallUpdate()
        update.localizedCallerName = PushCallerName.named(title)
        provider.reportCall(with: uuid, updated: update)
        AppLog.info("来电 \(taskID) 换上标题", content: title)
    }

    // ── 持续通话 ──────────────────────────────────────

    /// 「打给 Mac」：发起一通 CallKit 外呼。之后锁屏、贴耳、AirPods、切 App 都不断，
    /// 系统状态栏有绿色通话标记。
    func startOutgoing(title: String) {
        guard isEnabled, let controller else {
            // `AppModel.placeOutgoingCall` 看见 CallKit 关着就不会走到这里；万一走到了，按外呼失败收尾。
            AppLog.warn("CallKit 关着，不报外呼")
            onOutgoingFailed?(String(localized: "这里不能用系统通话界面"))
            return
        }
        let uuid = UUID()
        continuousCall = uuid
        let handle = CXHandle(type: .generic, value: "Ahoy · \(title)")
        let action = CXStartCallAction(call: uuid, handle: handle)
        action.isVideo = false
        controller.request(CXTransaction(action: action)) { error in
            MainThread.run {
                guard let error else {
                    AppLog.info("已请求外呼「打给 Mac」\(uuid)")
                    return
                }
                AppLog.warn("外呼没打出去：\(error.localizedDescription)")
                if self.continuousCall == uuid { self.continuousCall = nil }
                self.onOutgoingFailed?(error.localizedDescription)
            }
        }
    }

    /// 回拨那通来电念完了汇报，不挂，转成持续通话。之后挂断走持续通话那条路。
    func adoptAsContinuous(taskID: String) {
        guard let uuid = callsByTask[taskID] else { return }
        // 先记成持续通话再 forget：forget 里会看「手上还有没有通话」决定撤不撤 provider。
        continuousCall = uuid
        forget(taskID: taskID)
        AppLog.info("回拨来电 \(taskID) 转成持续通话 \(uuid)")
    }

    /// 回拨来电还没念完就要转成持续通话（接听那一刻就定下了）——只把 UUID 记下，
    /// task 那张表不动，念完之前按红键仍然走「拒接/挂断播报」那条路。
    func markContinuous(taskID: String) {
        continuousCall = callsByTask[taskID]
    }

    /// 我们自己要挂持续通话（按了「挂断」、空闲自动挂断、连接断了）。
    /// 走 controller 请求 CXEndCallAction，系统回头调 perform，那里统一收尾。
    func endContinuous(why: String) {
        guard let uuid = continuousCall, let controller else {
            onContinuousEnded?(why)
            return
        }
        AppLog.info("请求挂断持续通话 \(uuid)：\(why)")
        pendingEndReason = why
        controller.request(CXTransaction(action: CXEndCallAction(call: uuid))) { error in
            guard let error else { return }
            MainThread.run {
                // 系统不认这通电话了（早就没了）：直接当它挂了。
                AppLog.warn("请求挂断被拒（\(error.localizedDescription)），直接当已挂断")
                self.provider?.reportCall(with: uuid, endedAt: nil, reason: .remoteEnded)
                self.finishContinuous(uuid: uuid, why: why)
            }
        }
    }

    /// App 里的静音球（2026-10-13；2026-10-15 改成乐观的）：App 已经当场落地了，这里
    /// 只请 CallKit 把系统界面上的静音键同步过去。perform 回来的那一下是回声，不再落地。
    /// 返回假 = 没有 CallKit 持续通话（不用同步）。
    ///
    /// 被系统拒了（这通电话 CallKit 已经不认了之类）：App 里的状态不回滚——用户按的
    /// 就是他要的；CallKit 都不认这通电话了，系统那边也就谈不上替它静音。
    @discardableResult
    func requestMute(_ muted: Bool) -> Bool {
        guard let uuid = continuousCall, let controller else { return false }
        let action = CXSetMutedCallAction(call: uuid, muted: muted)
        muteEchoes.requested(action.uuid)
        controller.request(CXTransaction(action: action)) { error in
            guard let error else { return }
            MainThread.run {
                self.muteEchoes.failed(action.uuid)
                AppLog.warn("请求\(muted ? "静音" : "取消静音")被系统拒了（\(error.localizedDescription)），App 里已经生效，不回滚")
            }
        }
        return true
    }

    /// 我们自己请求挂断时的原因，等 perform 回来时用。
    private var pendingEndReason: String?

    private func finishContinuous(uuid: UUID, why: String) {
        guard continuousCall == uuid else { return }
        continuousCall = nil
        pendingEndReason = nil
        onContinuousEnded?(why)
        retireProviderIfIdle()
    }

    private func forget(taskID: String) {
        if let uuid = callsByTask.removeValue(forKey: taskID) {
            tasksByCall.removeValue(forKey: uuid)
        }
        retireProviderIfIdle()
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
            if let uuid = self.continuousCall {
                self.finishContinuous(uuid: uuid, why: "CallKit 复位")
            }
            self.retireProviderIfIdle()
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

    nonisolated func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        MainThread.run {
            // 这通「电话」连的是一条已经在的 WS，不存在真的拨号过程：报「开始
            // 连接」、fulfill、立刻报「已接通」。系统之后回调 didActivate，
            // 那一刻才是能出声、能收音的时候（AppModel 在那儿发 call_start）。
            provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: nil)
            action.fulfill()
            provider.reportOutgoingCall(with: action.callUUID, connectedAt: nil)
            let update = CXCallUpdate()
            update.localizedCallerName = String(localized: "打给 Mac")
            update.supportsDTMF = true
            update.supportsHolding = false
            update.supportsGrouping = false
            update.supportsUngrouping = false
            update.hasVideo = false
            provider.reportCall(with: action.callUUID, updated: update)
            AppLog.info("外呼已接通 \(action.callUUID)，等系统交出音频会话")
        }
    }

    /// 拨号键（2026-09-28）。映射见 `CallDtmf`，发送见 `AppModel.handleDtmf`。
    nonisolated func provider(_ provider: CXProvider, perform action: CXPlayDTMFCallAction) {
        MainThread.run {
            let digits = action.digits
            action.fulfill()
            AppLog.info("通话里按了拨号键 \(digits)")
            self.onDigits?(digits)
        }
    }

    /// 静音键（2026-10-13）：系统通话界面 / 锁屏上按的从这里落地；App 里的静音球经
    /// `requestMute` 请求的回来是回声，只 fulfill、不再报（App 早就落地了）。
    /// **只记状态、不碰音频会话**：静音 = App 不把麦克风的帧发出去（`UplinkMuteGate`），
    /// 音频图和会话原样跑着（`CallKitAudioPolicy.mayTouchSession` 那条铁律）。iOS 17 起
    /// 系统自己还会把这通电话的麦克风输入压成全 0——采集巡查为此在静音时冻住
    /// （`CaptureFlowPolicy.decide(muted:)`）。
    ///
    /// 不是持续通话的那几通（回拨念汇报、还没定成转持续通话）本来就不送麦克风：
    /// 照样 fulfill（系统界面上的键别弹回去），不往上报。
    nonisolated func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        MainThread.run {
            let muted = action.isMuted
            action.fulfill()
            if self.muteEchoes.isEcho(action.uuid) {
                AppLog.info("持续通话\(muted ? "静音" : "取消静音")：App 自己请求的回声，App 里早已生效")
                return
            }
            guard self.continuousCall == action.callUUID else {
                AppLog.info("不是持续通话的那通电话按了\(muted ? "静音" : "取消静音")，本来就不送麦克风，忽略")
                return
            }
            AppLog.info("持续通话\(muted ? "静音" : "取消静音")（CXSetMutedCallAction）")
            self.onMuteChanged?(muted)
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        MainThread.run {
            let taskID = self.tasksByCall[action.callUUID]
            action.fulfill()
            if self.continuousCall == action.callUUID {
                let why = self.pendingEndReason ?? "用户或系统挂断（CXEndCallAction）"
                AppLog.info("持续通话被挂断 \(action.callUUID)：\(why)")
                if let taskID {
                    // 回拨那通还没念完汇报就被挂了：按老规矩当拒接处理。
                    self.forget(taskID: taskID)
                    self.onDecline?(taskID)
                }
                self.finishContinuous(uuid: action.callUUID, why: why)
                return
            }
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
