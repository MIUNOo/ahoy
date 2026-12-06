// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import Foundation
import os

/// 麦克风采集 + TTS 播放，两头都收敛到 8kHz / 16bit / mono。
///
/// **为什么是 8k**：`ws_server.py` 顶上写着 —— M1 沿用电话链路的 8k，16k 升级
/// 和火山 ASR/TTS 的采样率参数纠缠在一起，留到后面一并做。App 这边跟着走，
/// 不自作主张（发 16k 过去，服务端会把它当 8k 播，听起来是慢放）。
/// 一帧 20ms = 160 采样 = 320 字节，和 `constants.BYTES_PER_FRAME` 对齐。
///
/// **回声**：Mac 上不开 voice-processing IO —— 它会重设输入节点的格式、在部分
/// 外接声卡上直接起不来，而我们本来就靠「未按住不收音频」堵住了回声环路
/// （服务端同样按这个假设写的）。iOS 上走 `AVAudioSession` 的 `.voiceChat`
/// 模式，AEC 是白送的，开着没有坏处。
///
/// **这个类是 iOS 上 AVAudioSession 的唯一 owner**（M7）。谁都别再去
/// `setCategory` / `setActive` —— 首次真机验收整个音频不工作，根子就是
/// 「会话被谁停了、引擎被谁停了」这两件事没人负责：
///
/// - 引擎被系统停掉（打断/换路由/媒体服务复位）之后没人拉起来，往下所有
///   `scheduleBuffer` 只在控制台留一行 `Engine is not running`；
/// - 会话没激活时 `inputFormat(forBus:0)` 给的是 `2 ch, 0 Hz`，被当成
///   「没有麦克风」一次放弃，tap 永远装不上。
///
/// **（2026-11-28 更新：空闲不占音频——下面「只加不减」的规矩改成了租约制，见 `ownership` / `reconcile`
/// 和 docs/2026-11-28-空闲不占音频.md；放会话之前先把引擎实例整个丢掉，所以不再有「停了没人拉」。）**
///
/// 现在的规矩是：**只加不减**。任何要用引擎的地方先过 `ensureEngineRunning()`，
/// 出问题就 `repair()`，全文件不再有任何 `setActive(false)`。
///
/// **M7 第三轮真机日志推翻了「停引擎就能拆掉 I/O 单元」这个假设**。iPhone 15
/// 上打出来的是：十次重试、两次 `stop()` + `reset()`，每一次读回的
/// `AVAudioFormat` 都是**同一个对象地址** `0x10db78370`，`2 ch, 0 Hz`；
/// 同时会话侧一切正常（内建麦克风在路由里、1 通道、48kHz）。同一个对象地址
/// 说明连对象都没重新造过——输入格式是被钉死在**这个 `AVAudioEngine` 实例**
/// 里的，`reset()` 拆不掉它。于是这一版做了三件事：
///
/// 1. **实例可换**：`engine` / `player` / `keepAlivePlayer` 不再是 `let`，
///    三个一起装在 `Rig` 里整体替换（`rebuildEngine(reason:)`）。换实例是
///    唯一能让 `inputNode` 重新向系统要格式的办法。
/// 2. **实例晚生**：以前 `start()` 的顺序是「激活会话 → 起引擎 → 申请麦克风
///    权限」，首装那次必然在没有录音权限时就把 I/O 单元建了出来，当场钉死。
///    现在改成惰性——会话激活且录音权限到手之后才第一次建（见
///    `EngineLifecyclePolicy`）。播放不等权限：下行音频先到时先建一个「只播放」
///    的引擎并挂上标记，权限一到手第一件事就是整个换掉。
/// 3. **有兜底**：换两次实例还是 0Hz，就绕开 `AVAudioEngine.inputNode`，
///    改用 `AVCaptureSession` + `AVCaptureAudioDataOutput` 采集（iOS 才编）。
///    上层完全无感——`isCapturing` 照常为真、帧计数照常走。播放仍旧走
///    `AVAudioEngine`，两者共存在同一个 `AVAudioSession` 上。
///
/// 全文件的 `engine.stop()` 只剩两类：`installInput()` 里装完 tap 那一次
/// （改了图，引擎必须重启才认），以及 `rebuildEngine()` 里把旧实例送走那一次。
/// 两处停完都立刻拉起来、补播 stash、重挂值班静音，别再加第三类。
///
/// **第六轮**：CallKit 通话内播放硬件一帧都没渲染（`.dataPlayedBack` 恒为
/// 0），而通话期间会话管理那条假设已经排除了——整通电话只在 `didActivate`
/// override 过一次输出路由。剩下的怀疑落在引擎本身：`AURemoteIO.cpp:1135`
/// 那行失败日志里的 `enable 2` 说明输入输出两端都被启用了，而这台机器的
/// 输入端本来就是钉死的 0Hz。病根很可能是——**读 `inputNode` 这个属性本身
/// 就会把 I/O 单元的输入端点亮**，而上面第 1、3 两条为了诊断/重试，在
/// `currentInputFormat()` 等好几处反复读过它，即使从没装过 tap，也已经把
/// 引擎染成了「输入输出都启用、输入侧是废格式」的怪引擎。自己
/// `setActive(true)` 时系统能忍这具怪引擎，CallKit 激活的会话下大概率不忍。
///
/// 解法：**采集一旦真的落到 `AVCaptureSession` 兜底**（麦克风这条路已经
/// 判死刑，不会再有任何理由碰 `inputNode`），播放就换一台从出生起就没读过
/// `inputNode` 的**纯播放引擎**（`Rig.neverTouchInput`）。约束固化在类型上，
/// 不是靠注释：全文件唯一允许出现 `engine.inputNode` 字样的地方是
/// `Rig.inputNodeIfAllowed(context:)` 内部，其余每一处都要经过它，纯播放
/// 引擎会拿到 `nil`（DEBUG 下额外 `assertionFailure`，线上只留一行 error）。
/// 判定时机见 `PurePlaybackEnginePolicy.shouldSwitchToPure` 和
/// `ensurePureRigIfNeeded(reason:)`：兜底采集刚起来那一刻，以及
/// `didActivate` 里发现「采集早就在兜底、引擎却还是脏的那台」这种形状。
final class AudioIO: @unchecked Sendable {
    static let sampleRate: Double = 8000
    static let frameSamples = 160
    static let frameBytes = frameSamples * 2

    /// 攒够一帧就调一次。**在音频实时线程上调**，里面别做重活。
    var onFrame: ((Data) -> Void)?

    /// 手机本机识别（2026-10-20）：采集到的**原样** PCM（还没降到 8k）和这一块的峰值。
    /// 和 `onFrame` 同一道闸（按住 / 通话里送麦克风、没静音）之后才调，**在采集线程上调**
    /// （引擎 tap 的实时线程，或兜底采集的回调队列）：buffer 只在这次调用里有效，
    /// 接的人当场转换 / 拷走。两条采集路（`AVAudioEngine` tap、`AVCaptureSession` 兜底）都
    /// 经过 `capture()`，所以都有；这条线不碰音频图、不碰会话（CallKit 铁律不受影响）。
    var onCapturePCM: ((AVAudioPCMBuffer, Int) -> Void)?

    /// 采集这半边活没活过来/死掉了。**在 `queue` 上调**，不是主线程。
    ///
    /// **为什么必须有这条回调**：M7 之前 UI 只知道「系统授权给了没有」，
    /// 不知道 tap 到底装上没有。授权给了但 tap 没装上时（真机上 0Hz 那条路），
    /// 按钮照亮、`talk_start` 照发、音频一帧没有，界面上零迹象——这条回调
    /// 就是把那个真值捅到界面上去，让失败是响的。
    var onCaptureAliveChanged: ((Bool) -> Void)?

    /// 音频路由变了（连上 / 断开耳机、用户手选输出），参数是给界面看的当前输出
    /// （「🎧 AirPods」「扬声器」「听筒」，见 `AudioRoutePolicy.label`）。在 `queue` 上调，
    /// 接的人自己切回主线程。iOS 才会调；目前没人接（会话页通话状态栏想显示路由时接它）。
    var onRouteChanged: ((String) -> Void)?

    /// **通话内播放判定失败，已经降级**（第五轮）。参数是写进日志的原因。
    ///
    /// **在 `queue` 上调**，不是主线程——接这条线的人自己跳回去。
    ///
    /// 调用方（`AppModel`）要做的只有一件事：把这一通 CallKit 通话结束掉。
    /// 会话怎么收回、音频怎么从头重放，`AudioIO` 在调完这条回调之后自己接着做。
    /// **只结束这一通**，不许因此永久关掉 CallKit：下一条播报照样报来电、
    /// 照样走锁屏全屏 UI。
    var onCallKitPlaybackFailed: ((String) -> Void)?
    /// 一句的音频从硬件播完了（`PlaybackTally` 封口之后、播出帧追上排进队列的帧那一刻，
    /// 2026-10-21 手机本机播报）。**在播放完成回调的线程上调**：接收方只许转手（`async`），
    /// 不许碰引擎、不许同步等任何队列（bc5ea64 那把死锁）。
    var onPlaybackDrained: (() -> Void)?

    /// 一代引擎实例：引擎 + 挂在它上面的播放节点，三样绑死在一起。
    ///
    /// **为什么打包**：播放节点是 attach 到某一个 `AVAudioEngine` 上的，
    /// 引擎一换，节点也必须跟着换（旧节点 attach 在一个已经没人用的引擎上，
    /// `scheduleBuffer` 只会石沉大海）。三个分开放三个 `var` 的话，总有一条
    /// 路会拿到「新引擎 + 旧节点」这种半拉子组合——打包成一个不可变的值，
    /// 换的时候整体换，就没有中间态。
    private struct Rig {
        let engine: AVAudioEngine
        let player: AVAudioPlayerNode
        #if os(iOS)
        let keepAlivePlayer: AVAudioPlayerNode
        #endif
        /// 造它的时候还没拿到录音权限。**这种引擎的输入侧是死的**（I/O 单元
        /// 在无权限的会话上建起来，格式被钉成 0Hz），权限一到手就得整个换掉。
        /// 见 `EngineLifecyclePolicy.onRecordPermissionGranted`。
        let bornWithoutRecordPermission: Bool
        /// 第几代。观察者按这个认人（`AVAudioEngineConfigurationChange` 是按
        /// object 注册的，换实例必须重新注册）。
        let generation: Int
        /// 这台实例是什么时候造出来的。**第八轮加的诊断，别的地方不读它**：
        /// 探针 A 和探针 B 唯一的差别就是「引擎是在 `didActivate` 之前还是
        /// 之后创建的」，不记下这一刻，那个差别就只能靠猜。
        /// 见 `CallSelfTestEngineIdentity`。
        let createdAt: Date
        /// **一旦为真，这一代实例终身不许碰 `engine.inputNode`**（第六轮）。
        ///
        /// 造它的时候采集已经确定走 `AVCaptureSession` 兜底
        /// （`PurePlaybackEnginePolicy.shouldSwitchToPure`）：这台机器的
        /// `inputNode` 已经被反复读格式的代码钉成了 `enable 2`（输入输出都
        /// 启用、输入侧 0Hz），CallKit 通话内播放疑似就是被这具「输入端亮着
        /// 却没人接」的怪引擎拖累的。别再造一台一模一样命运的实例——唯一的
        /// 活法是从出生起就没人读过 `inputNode` 这个属性，因为**读它本身就
        /// 会重配 I/O 单元、把输入端点亮**（文件头已经踩过这个坑）。
        ///
        /// **不是只靠注释挡着**：全文件唯一允许出现 `engine.inputNode` 字样
        /// 的地方是 `inputNodeIfAllowed(context:)` 内部，别的地方都要经过它。
        let neverTouchInput: Bool

        /// **触碰 `inputNode` 的唯一入口。** 纯播放引擎（`neverTouchInput`）
        /// 返回 `nil`，并且留一行 error（DEBUG 下额外 `assertionFailure`）——
        /// 线上不崩溃，但开发/单测时但凡有新代码想绕开这道闸直接写
        /// `engine.inputNode`，跑一次就会当场炸出来，不用等下一次真机往返。
        func inputNodeIfAllowed(context: String) -> AVAudioInputNode? {
            guard !neverTouchInput else {
                AppLog.error(
                    "代码想碰纯播放引擎（第 \(generation) 代）的 inputNode（\(context)）"
                    + "——已经拦下，这本该是死代码"
                )
                assertionFailure("纯播放引擎不许碰 inputNode：\(context)")
                return nil
            }
            return engine.inputNode
        }
    }

    /// 当前这一代。**可能是 `nil`**——引擎现在是惰性创建的，会话就绪且录音
    /// 权限到手之前它压根不存在（见文件头第 2 条）。
    ///
    /// **为什么要上锁**：以前 `engine` 是 `let`，任何线程随便读都安全。现在它
    /// 会被整个替换，而读它的地方横跨三种线程：`queue`（起停）、MainActor
    /// （`play()`）、音频实时线程（`capture()`）。不上锁的话「换实例」那一瞬
    /// 就是一个真实的数据竞争。
    private let rigLock = OSAllocatedUnfairLock<Rig?>(uncheckedState: nil)

    #if os(iOS)
    /// 后台保活专用的第二个播放节点，一直循环播一段静音（M6）。
    ///
    /// **为什么要第二个节点**：保活的静音和真正的播报共用一个节点的话，
    /// 静音块会插在播报的音频块中间，听起来一卡一卡的。各占一个节点，
    /// 混音器把它们叠在一起，互不干扰。
    ///
    /// **为什么要保活**：免费账号没有 PushKit，App 进程一死就再也叫不醒。
    /// `audio` 后台模式 + 一个活着的音频会话 = 进程不死、WS 不断，那声铃
    /// 才响得出来。代价是耗电，所以挂在「值班开关」后面（见 AppSettings）。
    /// （节点本身住在 `Rig.keepAlivePlayer` 里，随实例一起换。）
    #endif
    private let keepingAlive = OSAllocatedUnfairLock(initialState: false)
    /// 播放端的格式：8k 单声道 float。播放节点只吃 float，而引擎会替我们把
    /// 8k 升到输出设备的原生采样率，不用自己写升采样。
    private let playFormat = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
    /// 上行格式：8k / 16bit / mono 交错，就是要发到 WS 上的那串字节。
    private let wireFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16, sampleRate: sampleRate, channels: 1, interleaved: true
    )!

    private var converter: AVAudioConverter?
    /// 转换出来的字节先攒着，只吐整帧。转换器给的块大小不保证是 160 采样。
    private let pending = OSAllocatedUnfairLock(initialState: Data())
    private let talking = OSAllocatedUnfairLock(initialState: false)
    /// 装上麦克风了没。跨线程读（播放在 MainActor，起停在 `queue`），上锁。
    private let hasInput = OSAllocatedUnfairLock(initialState: false)
    /// 这一次按住说话发了多少帧。按下清零、松开报数，见 `TalkTally`。
    private let tally = OSAllocatedUnfairLock(initialState: TalkTally())
    /// 进过会话页、要采集了。授权弹窗是异步的，用户点「允许」的时候
    /// `startInput()` 早就返回了 —— 靠这个标记让授权回调把 tap 补上。
    private let wantsInput = OSAllocatedUnfairLock(initialState: false)
    /// 引擎停摆期间收到的下行音频。**不能直接丢**：丢掉的表现是「它明明
    /// 说了，我一个字没听见」，和服务端根本没合成长得一模一样。
    private let stash = OSAllocatedUnfairLock(initialState: [Data]())
    /// 攒多少段封顶。一段是服务端一次推的量，400 段够几秒钟；再多说明引擎
    /// 是真的修不好了，留着只是白占内存。
    private static let stashLimit = 400
    /// 一次只排一个修复任务。下行音频是 20ms 一帧，不去重的话引擎一停就往
    /// 队列里灌几百个 repair。
    private let repairPending = OSAllocatedUnfairLock(initialState: false)
    /// 这一句下行播报的账：收到多少、排进队列多少、丢了多少（M7）。
    ///
    /// **为什么非有不可**：用户反馈「经常只有文字、没有声音」。没有这本账的话，
    /// 「服务端没发」和「发了但我们没播」在 App 日志里长得一模一样——上一轮
    /// 只有一行「收到第一个下行音频帧」，而且只打一次，第二句起就全是黑的。
    /// 规则和读法见 `PlaybackTally`。
    private let playbackTally = OSAllocatedUnfairLock(initialState: PlaybackTally())
    /// 这一句播报的整段副本，降级之后从头重放要用。见 `UtteranceRecording`。
    ///
    /// **和 `stash` 是两回事**：那个是「引擎没跑时才攒」的，引擎一活过来就被
    /// `flushStash()` 清空了；而要重放的恰恰是**已经排进队列、账面上一切正常、
    /// 就是没出声**的那一段，stash 那时候是空的。
    private let recording = OSAllocatedUnfairLock(initialState: UtteranceRecording())
    /// 「通话内到底有没有真的出声」的看门狗。见 `CallPlaybackWatchdog`。
    private let watchdog = OSAllocatedUnfairLock(initialState: CallPlaybackWatchdog())
    /// 引擎的起停全在这条队列上。理由见 `start()`。
    private let queue = DispatchQueue(label: "audio-io")
    /// 下行这一路（`play` / `beginUtterance` / `utteranceSummary` / `flushPlayback`）
    /// 由调用方排在这条串行队列上调（`AppModel.playbackLane` 就是它，B1：主线程不碰
    /// 播放引擎）。放在这儿是因为抖动缓冲的死线闹钟也得排回同一条队列：排到 `queue`
    /// 上的话，闹钟放出来的那一段和 `play()` 同时在排，先后就乱了（2026-10-19）。
    let downlinkLane = DispatchQueue(label: "app-playback-lane", qos: .userInitiated)
    /// 主 rig 的抖动缓冲（2026-10-19）：每句开头、播放队列被网络饿空之后先攒一点
    /// 余量再放。规则在 `CallPlaybackPrimer`（和通话专用引擎共用一套）。
    /// 只在 `downlinkLane` 上做决定；锁是给 `prepareForNewCall` 那几条别的队列上的
    /// 清空路径用的。
    private let mainPrimer = OSAllocatedUnfairLock(initialState: CallPlaybackPrimer.streaming())
    /// 主 rig 播放节点里排着、硬件还没播完的字节（2026-10-19）。为什么不拿
    /// `playbackTally` 减见 `PlaybackQueueDepth`。`.dataPlayedBack` 回调里减。
    private let mainDepth = OSAllocatedUnfairLock(initialState: PlaybackQueueDepth())

    // 下面这几个只在 `queue` 上读写，所以是裸的。
    /// 造过几个引擎实例了。观察者按它认人，日志里也带着，真机上一眼看得出
    /// 「这次读到的 0Hz 到底是不是新实例给的」。
    private var rigGeneration = 0
    /// 谁注册过什么通知。**不能再用一个布尔挡着**，理由见 `AudioObserverLedger`。
    private var observers = AudioObserverLedger()
    /// 引擎级那条订阅的凭证（`AVAudioEngineConfigurationChange`，按 object 注册）。
    /// 换实例时拿它把上一代摘掉——不摘就是观察者泄漏。
    private var engineObserverToken: NSObjectProtocol?
    private var sessionActive = false
    /// **CallKit 通话期间，`AVAudioSession` 归系统管，不归我们管**（M7）。
    ///
    /// 这是「接听后一声不吭」那条路上的第二颗钉子。苹果的规矩是：报来电**之前**
    /// 把 category 配好，接听之后**等 `provider(_:didActivate:)`** 再动音频；
    /// 通话期间自己 `setActive(true)` 是在和 `callservicesd` 抢同一个会话，
    /// 失败时抛的是 `AVAudioSessionErrorCodeCannotStartPlaying` 一类，
    /// 而我们这边 `activateSession()` 只会记一行 error 就继续往下走——
    /// 表现就是"接听了、引擎好像也起来了、就是没声音"。
    ///
    /// 两个标记分开：`callKitPending` = 已经报了来电、还没接（会话随时会被
    /// 系统接管）；`callKitActive` = 系统已经把会话交给我们了。任一为真就
    /// 不许自己 `setActive`。**必须有人负责清掉它们**，不然通话结束后
    /// 会话再也激活不了——清的地方是 `endCallKitCall()`，由 `AppModel`
    /// 在收铃（接听完/拒接/被别人接走/挂断）时一定会调到。
    private var callKitPending = false
    private var callKitActive = false
    private var callKitOwnsSession: Bool { callKitPending || callKitActive }
    /// 这通电话里用户在系统通话界面里手选过输出（扬声器 / 听筒 / AirPods）：
    /// 选过就不再碰输出路由（`AudioRoutePolicy`）。`didActivate` 时清零。只在 `queue` 上读写。
    private var callUserChoseOutput = false
    /// 我们最近一次 `overrideOutputAudioPort(.speaker)` 的时刻：随后那条 `.override`
    /// 路由通知算我们自己的，不算用户手选。只在 `queue` 上读写（iOS）。
    private var lastOwnOverrideAt: TimeInterval?
    /// `callKitOwnsSession` 的一份**任何线程都能读**的副本。
    ///
    /// `play()` 是从 WS 那条线上直接调进来的（不在 `queue` 上），而看门狗要在
    /// 那一刻判断「此刻会话是不是在 CallKit 手里」。为这一个判断把整套 CallKit
    /// 标记都搬进锁太吵，镜一份只读的出来最省事——写的地方只有下面那几处，
    /// 全在 `queue` 上，每次都跟着 `callKitOwnsSession` 一起改。
    ///
    /// **镜的是 owns 而不是 active**：还有一种真机上会死得很难看的形状——
    /// 用户接了、`didActivate` 却始终没来。那时 `callKitPending` 一直挂着，
    /// `ensureEngineRunning` 一直拒绝启动引擎，音频全进 stash，一个字都不出，
    /// 而 `callKitActive` 从头到尾是 false。只盯 active 的话看门狗根本不上弦，
    /// 这条路就永远没人兜底。
    private let callKitOwnsMirror = OSAllocatedUnfairLock(initialState: false)
    /// 挂断之后 / 重拨之前、下一句开念之前的下行音频一律不播（2026-09-30 问题 2，
    /// 见 `StaleCallAudioGate`）。任何线程都能读写。
    private let staleCallAudio = OSAllocatedUnfairLock(initialState: StaleCallAudioGate())
    /// 系统此刻是不是还把会话交在我们手上（`didActivate` 之后、`didDeactivate` 之前）。
    /// 重拨要等它收回去（`CallRedialPolicy`）。
    private let callSessionHeld = OSAllocatedUnfairLock(initialState: false)

    // ── 空闲不占音频（2026-11-28）──────────────────────────
    //
    // 用户原话：「应用在没有通话的时候不应该占用扬声器和麦克风」。上面文件头那句「只加不减」
    // 的前提是引擎一直活着；现在推翻它：**租约账本** `ownership` 说谁在要音频，
    // `reconcile()` 把硬件摆成账本要的样子——要就起，全还清就整个放掉（停引擎、拆 tap、
    // 停兜底采集、`setActive(false, .notifyOthersOnDeactivation)`）。
    //
    // 「全文件不再有任何 setActive(false)」那条铁律的**理由**是：停了会话会连带停掉引擎，
    // 而没人负责拉起来。现在放会话之前先把引擎和 tap 整个拆掉（实例丢掉），下一次要用
    // 一律从租约走（`reconcile` → `repair`），不存在「停了没人拉」的中间态；
    // **CallKit 通话期间照旧一行会话都不碰**（`callKitOwnsSession` 为真时 `reconcile` 只记账）。

    /// 租约账本。纯值，规矩在 `AudioOwnership`（有单测）。任何线程都能改，改完排一次 `reconcile`。
    private let ownership = OSAllocatedUnfairLock(initialState: AudioOwnership())
    /// 已经摆好的硬件。只在 `queue` 上读写。
    private var appliedPlan = AudioPlan.none
    #if os(iOS)
    /// 会话当前配的那一档（只在 `queue` 上读写）：档变了要重配。
    private var appliedProfile: AudioSessionProfile?
    #endif
    /// 上一次申请麦克风的时刻（systemUptime），就绪时算「申请→就绪」耗时打进日志。
    private let micRequestedAt = OSAllocatedUnfairLock<TimeInterval?>(initialState: nil)
    /// 播报租约要看的动静：最后一次有音频动静的时刻、这一句有没有收口。
    private struct PlaybackActivity {
        var lastAt: TimeInterval = 0
        var utteranceOpen = false
    }
    private let playbackActivity = OSAllocatedUnfairLock(initialState: PlaybackActivity())
    /// 只在 `queue` 上读写：播报租约的巡查排上了没有。
    private var playbackWatchArmed = false

    #if DEBUG
    /// 联调后门（仅 DEBUG）：`-forceCallKitDegrade YES` = 不管通话内播放是不是
    /// 真的哑了，看门狗一律判失败，走降级重放那条路。
    ///
    /// **为什么非要有它**：降级这条路在模拟器上根本跑不到。这一轮实测的时序是
    /// ——「CallKit 已报来电」之后 **58 毫秒**，SpringBoard 就自己发了一个
    /// `CXEndCallAction` 把它掐了（它那套来电全屏 UI 在模拟器上起不来），而那
    /// 时候服务端连念都还没开始，一帧音频都还没排进队列。于是「结束通话 → 收回
    /// 会话 → 重新绑定 → 从头重放」这一整段新代码，不给个后门就一次都验不到，
    /// 只能直接送到用户的 iPhone 上碰运气。
    ///
    /// 和 `-autoTalk` / `-autoAcceptReport` 同一个理由、同一种做法，
    /// Release 包里整个消失。
    static let forceDegrade = UserDefaults.standard.bool(forKey: "forceCallKitDegrade")
    #endif

    /// 看门狗眼里「会话此刻是不是归 CallKit」。DEBUG 后门能把它按成真。
    private var watchdogSeesCall: Bool {
        #if DEBUG
        if Self.forceDegrade { return true }
        #endif
        return callKitOwnsMirror.withLock { $0 }
    }
    #if os(iOS)
    /// **通话专用播放引擎**（第九轮）。`didActivate` 之后才 new 出来，通话一
    /// 结束就 stop + 放掉。它是什么、为什么长这样，见 `CallPlaybackEngine`。
    ///
    /// **它和主 rig 是两台毫不相干的引擎**：主 rig 那套自愈（`repair()` /
    /// `rebuildEngine()` / 路由变化修复）一行都碰不到它；它也不采集、不保活、
    /// 从生到死没有一行代码读过它的 `inputNode`。
    private let callRigLock = OSAllocatedUnfairLock<CallPlaybackEngine?>(uncheckedState: nil)
    /// 通话内那条兜底出声路（WAV + `AVAudioPlayer`，真机上探针 C 走的就是它）。
    /// 只有看门狗第一级触发之后才有，见 `CallFilePlayback`。
    private let callFileLock = OSAllocatedUnfairLock<CallFilePlayback?>(uncheckedState: nil)
    /// 两个槽位任何线程都能读；真正**使唤**它们只在 `queue` 上（理由见
    /// `CallPlaybackEngine`：探针 B 那几步也是在一条串行队列上连着跑的）。
    private var callRig: CallPlaybackEngine? { callRigLock.withLockUnchecked { $0 } }
    private var callFile: CallFilePlayback? { callFileLock.withLockUnchecked { $0 } }
    /// 通话这半边此刻接不接管报告音频。
    private var callPlaybackOwnsAudio: Bool { callRig != nil || callFile != nil }
    #endif
    private var inputAttempt = 0
    /// 这一轮为了拿输入格式换过几次引擎实例。到 2 还不行就走兜底采集，
    /// 见 `CaptureRoutePolicy`。
    private var rebuildsDone = 0
    /// 此刻的音频从哪来。只在 `queue` 上改；`dropInput()` 要靠它决定摘 tap
    /// 还是停采集会话。
    private var captureRoute: CaptureRoute = .audioEngine
    /// 这台机器上 `AVAudioEngine.inputNode` 已经被判死刑了。
    ///
    /// **为什么要记住**：不记的话，每一次路由变化 / 进会话页都要重新烧掉
    /// 10 次重试 + 2 次换实例（约 5 秒）才又走到兜底，用户每次都得等。
    /// 只有媒体服务复位（整个音频栈被系统重启）才清掉它再给正路一次机会。
    private var engineInputHopeless = false
    /// 已经排了一次延迟重试。**没有它就不是重试而是空转**：`repair()` 会从
    /// 播放、路由、打断恢复等好几条路进来，每条都调一次
    /// `installInputIfPossible()`；不挡住的话 6 次重试机会在几十毫秒里就被
    /// 烧光了（模拟器上实测：0.5 秒的间隔实际只隔了 10 毫秒）。
    private var inputRetryScheduled = false
    /// 这一轮试到底了、确实没有输入设备。挡住 `repair()` 那几条路，别让
    /// 「没有可用的音频输入设备」每秒刷十几行。回前台/换路由/重新授权时
    /// 由 `resetInputRetry()` 清掉，再试一轮。
    private var inputGaveUp = false
    /// 装 tap 时用的那个输入格式。引擎重配后拿它和新格式比，决定要不要重装。
    private var installedInputFormat: AVAudioFormat?

    /// 引擎此刻**真的**在跑没有。
    ///
    /// 以前这里叫 `isReady`，是我们自己维护的一个 Bool ——「就绪=true」和
    /// 控制台上的 `Engine is not running` 同时出现，日志因此在骗人。现在直接
    /// 问引擎。
    var isEngineRunning: Bool { rig?.engine.isRunning ?? false }

    /// 当前这一代引擎。任何线程都能读；`nil` 表示还没造出来。
    private var rig: Rig? { rigLock.withLockUnchecked { $0 } }

    /// 麦克风采集**此刻是不是真的活着**（tap 装上了、转换器建好了）。
    ///
    /// 给 UI 和 `AppModel.startTalking()` 那道闸用。和「系统授权给了没有」
    /// 是两回事：授权是用户点的，这个是音频图的实况——真机上后者塌了而前者
    /// 好好的，正是「按住说话一帧都没发出去」的形状。
    var isCapturing: Bool { hasInput.withLock { $0 } }

    /// 这一次按住说话到目前为止的账（发了多少帧）。松开时读一次打进日志。
    var talkTally: TalkTally { tally.withLock { $0 } }

    /// 持续通话里的静音闸（2026-10-15 从 `AppModel.onFrame` 挪进来）。音频线程在
    /// `capture()` 里读，主线程经 `setUplinkMuted` 写。
    let uplinkMute = UplinkMuteGate()

    /// 持续通话静音 / 取消静音（2026-10-15）。**只拨闸、不碰音频图和会话**：
    /// 采集一直跑着，取消静音 = 下一块音频（≤ 20ms）就送出去。
    ///
    /// 闸关着时帧不记账（`talkTally` 记的是「送出去的」）、不进 `onFrame`、半帧缓冲
    /// 清掉（静音前那不到 20ms 的尾巴不许拼进取消静音后的第一帧）。iOS 上顺带冻住
    /// 兜底采集的巡查（`CaptureFlowPolicy.decide(muted:)`），取消静音时把它的基线拨回
    /// 此刻、按「用户开口」那样从头看一轮。
    func setUplinkMuted(_ muted: Bool) {
        uplinkMute.set(sending: !muted)
        pending.withLock { $0.removeAll(keepingCapacity: true) }
        #if os(iOS)
        queue.async { [self] in
            guard captureWatchdogMuted != muted else { return }
            captureWatchdogMuted = muted
            guard !muted else {
                AppLog.info("通话静音：兜底采集巡查冻住（静音时系统可能把输入压成全 0，不算断流）")
                return
            }
            captureFlow.withLock { $0.resumeAfterMute(at: ProcessInfo.processInfo.systemUptime) }
            guard wantsInput.withLock({ $0 }) else { return }
            // 和「用户开口」同一套（见 `isTalking` 的 setter）：上一轮停了手 / 没在跑就
            // 从头再来；在跑就照常巡查一次（不 urgent——刚放开的输入先给它宽限）。
            if CaptureRecoveryPolicy.newRoundOnTalk(
                engineInputHopeless: engineInputHopeless, gaveUp: captureGaveUp,
                captureRunning: captureSession?.isRunning ?? false
            ) {
                AppLog.info("取消静音，兜底采集却停了手 / 没在跑：从头再来一轮；\(captureDiagnostics())")
                captureRestartsInARow = 0
                captureGaveUp = false
                reviveCaptureInCall(reason: "取消静音，采集没在跑")
                return
            }
            checkCaptureFlow(trigger: "取消静音")
        }
        #endif
    }

    /// 麦克风的系统授权状态。给 UI 层（会话页顶部横幅、说话按钮置灰）用的
    /// 一个只读入口 —— 状态查询本身很便宜（读 TCC 缓存，不碰音频图），
    /// 不需要经过 `queue`，也不用像 `installInputIfPossible()` 那样等音频
    /// 引擎的事。这里只是不想让 `AVCaptureDevice.authorizationStatus(for:)`
    /// 这一句在文件内外散着抄好几份。
    static var microphoneAuthorization: AVAuthorizationStatus {
        AVCaptureDevice.authorizationStatus(for: .audio)
    }

    /// 按住说话期间为真。为假时 tap 拿到的音频直接扔掉 —— 这是回声环路的
    /// 那道闸，M1 时撞过一次，服务端也按这个前提写的。
    var isTalking: Bool {
        get { talking.withLock { $0 } }
        set {
            talking.withLock { $0 = newValue }
            if newValue {
                pending.withLock { $0.removeAll(keepingCapacity: true) }
                // 按下就清零。不清的话「本次发出 N 帧」会把上一次的也算进来，
                // 而这行日志存在的全部意义就是 N=0 时那个铁证。
                tally.withLock { $0.reset() }
                #if os(iOS)
                // 按下（或通话开始送麦克风）这一刻查一次采集还在不在流：断了
                // 就当场重起，不等那个 1 秒一次的巡查——用户已经开口了。
                queue.async { [self] in
                    // 兜底采集上一轮停了手（两档都试完了）或者压根没在跑：用户开口
                    // （按住说话、按住打断、通话开始送麦克风）就是新的一轮，从头再来
                    // （2026-10-06：以前停了手就只等进会话页 / 点「重试」）。
                    if wantsInput.withLock({ $0 }), CaptureRecoveryPolicy.newRoundOnTalk(
                        engineInputHopeless: engineInputHopeless, gaveUp: captureGaveUp,
                        captureRunning: captureSession?.isRunning ?? false
                    ) {
                        AppLog.info("开口了，兜底采集却停了手 / 没在跑：从头再来一轮；\(captureDiagnostics())")
                        captureRestartsInARow = 0
                        captureGaveUp = false
                        reviveCaptureInCall(reason: "用户开口，采集没在跑")
                        return
                    }
                    checkCaptureFlow(trigger: "开始送麦克风", urgent: true)
                }
                #endif
            }
        }
    }

    // ── 起停 ────────────────────────────────────────────

    /// App 启动时调一次：**只起播放**，外加把麦克风授权先问掉。
    ///
    /// **为什么播放要这么早起**：服务端可能在用户还没进会话页的时候就往下推
    /// 音频（问候语、M6 的播报）。引擎没起来那几帧就没了，表现是「它明明说了，
    /// 我一个字没听见」。
    ///
    /// **幂等**：`acceptReport()`、CallKit 交出会话时都会再调一次。以前这里
    /// 每调一次就 `attach` 一遍播放节点 —— 同一个节点重复 attach 是未定义
    /// 行为，轻则日志噪音重则图接错。现在只有第一次真的搭图。
    ///
    /// **整段都在自己的串行队列上跑，绝不占主线程。** 这不是洁癖：
    /// `AVAudioEngine.inputNode` 内部是一次 dispatch_sync 到 CoreAudio 的
    /// IO 队列，而首次访问麦克风时那条队列会一直卡在 TCC 授权弹窗上 ——
    /// 在主线程上碰它，App 整个界面就冻住，连会话列表都画不出来（实测过：
    /// 主线程停在 `AVAudioEngineImpl::UpdateInputNode`，屏幕全白）。
    ///
    /// 失败只记日志不抛：没有麦克风也该能看 transcript，整个 App 因为音频
    /// 起不来而白屏是最差的结果。
    ///
    /// **顺序变了（M7 第三轮）**：以前是「激活会话 → 起引擎 → 申请麦克风权限」。
    /// 首次安装那一次，引擎必然是在「录音权限还没拿到」的时候把 I/O 单元建出来
    /// 的，输入侧当场被钉成 `2 ch, 0 Hz`，而那个钉子在实例内拆不掉。现在权限
    /// 先问，引擎惰性建（见 `ensureRig`）——权限已经有了的话（第二次以后启动）
    /// 下面那句 `ensureEngineRunning` 当场就把它建出来，没有的话等授权回调。
    ///
    /// **2026-11-28 起不再起播放**：空闲时不占扬声器和麦克风。这里只剩装观察者 + 把麦克风
    /// 授权问掉（问授权不占设备）。要播的时候 `play()` / `beginUtterance()` 自己租播放，
    /// 要说的时候 `acquire(.talk)`，用完放掉。下行音频先到时走 stash，租约起来就补播，不丢。
    ///
    /// `requestPermission: false`（2026-12-06）：被推送叫醒、界面没出来时接听——后台弹不出授权框，
    /// 只装观察者；没授权的话 `AppModel` 不把这通电话转成持续通话（`ReportCallContinuation`）。
    func start(requestPermission: Bool = true) {
        queue.async { [self] in
            installSessionObserversIfNeeded()
            if requestPermission { requestMicrophoneAccess() }
        }
    }

    /// 接听回拨、汇报念完要接着通话：这通电话要麦克风了（2026-12-06）。
    ///
    /// **接听之后才调**（响铃时不占麦克风）。报来电时 `.call` 租的是不带麦的（念播报的来电不要
    /// 麦克风）；以前转持续通话时没人把它升成带麦的，麦克风全凭这个进程以前有没有把
    /// `engineInputHopeless` 判成真——冷启动（推送叫醒）的进程没有，整通电话收不到声音。
    /// 现在：租约升成带麦（只升不降），已经接通的当场起兜底采集，还没接通的 `didActivate` 时起
    /// （`CaptureRecoveryPolicy.startOnActivation` 的 `callWantsMic`）。
    func enableCallMic(reason: String) {
        acquire(.call, mic: true, reason: reason)
        #if os(iOS)
        queue.async { [self] in
            guard CaptureRecoveryPolicy.startForCallMic(
                phase: callCapturePhase,
                captureAlive: hasInput.withLock { $0 },
                captureRunning: captureSession?.isRunning ?? false
            ) else { return }
            reviveCaptureInCall(reason: reason)
        }
        #endif
    }

    // ── 租约 ────────────────────────────────────────────

    /// 租音频。**任何线程都能调**，幂等。真正动硬件的是随后排在 `queue` 上的 `reconcile()`。
    ///
    /// `mic`：这张租约要不要麦克风。不传 = 按种类默认（`.talk` 要，其余不要）；
    /// 持续通话传 `true`，念播报的来电不传。
    func acquire(_ lease: AudioLease, mic: Bool? = nil, reason: String) {
        let now = ProcessInfo.processInfo.systemUptime
        let (newly, micWanted) = ownership.withLock { o -> (Bool, Bool) in
            let was = o.isHeld(lease)
            o.acquire(lease, mic: mic)
            return (!was, o.effectivePlan(now: now).mic)
        }
        wantsInput.withLock { $0 = micWanted }
        if micWanted, micRequestedAt.withLock({ $0 }) == nil, !isCapturing {
            micRequestedAt.withLock { $0 = now }
        }
        if newly { AppLog.info("音频租约 +\(lease.rawValue)（\(reason)）") }
        queue.async { [self] in
            if micWanted, !hasInput.withLock({ $0 }) { newMicRound() }
            reconcile(reason: "租 \(lease.rawValue)·\(reason)", force: newly)
        }
    }

    /// 还音频。幂等。还完不一定马上放：麦克风留 0.3 秒、播报由 `playbackWatch` 按队列空了多久来还。
    func release(_ lease: AudioLease, reason: String) {
        let now = ProcessInfo.processInfo.systemUptime
        let (was, micWanted) = ownership.withLock { o -> (Bool, Bool) in
            let was = o.isHeld(lease)
            o.release(lease, now: now)
            return (was, o.effectivePlan(now: now).mic)
        }
        wantsInput.withLock { $0 = micWanted }
        if !micWanted { micRequestedAt.withLock { $0 = nil } }
        if was { AppLog.info("音频租约 -\(lease.rawValue)（\(reason)）") }
        queue.async { [self] in reconcile(reason: "还 \(lease.rawValue)·\(reason)") }
    }

    /// 此刻有没有任何租约（含还没到期的缓冲）。给日志和测试看；任何线程都能读。
    var isIdle: Bool {
        let now = ProcessInfo.processInfo.systemUptime
        return ownership.withLock { $0.isIdle(now: now) }
    }

    /// 一轮新的麦克风尝试：上一轮的放弃、重试计数、兜底采集的连续重起数全部清零。
    /// （以前 `startInput()` 干的就是这个。）只在 `queue` 上调。
    private func newMicRound() {
        resetInputRetry()
        #if os(iOS)
        captureRestartsInARow = 0
        captureGaveUp = false
        #endif
    }

    /// **把硬件摆成账本要的样子。** 只在 `queue` 上调；幂等；租约一变就排一次，缓冲到期自己再排。
    ///
    /// `force`：就算「该有的」没变也补一次幂等修复（刚租到、通话收线、CallKit 收回会话之后用）。
    private func reconcile(reason: String, force: Bool = false) {
        let now = ProcessInfo.processInfo.systemUptime
        let (wanted, wake, profile) = ownership.withLock {
            ($0.effectivePlan(now: now), $0.nextWake(now: now), $0.profile(now: now))
        }
        wantsInput.withLock { $0 = wanted.mic }
        if let wake {
            queue.asyncAfter(deadline: .now() + max(0.02, wake - now + 0.02)) { [self] in
                reconcile(reason: "缓冲到期")
            }
        }
        // 通话 / 响铃：会话归系统，只记账，一根手指都不动（CallKit 铁律）。
        // 收线时 `endCallKitCall` 先清掉归属标记，再 `reconcile(force:)` 才轮到放。
        if callKitOwnsSession {
            appliedPlan = wanted
            return
        }
        let action = AudioReconcile.decide(applied: appliedPlan, wanted: wanted)
        #if os(iOS)
        let profileChanged = !wanted.isEmpty && appliedProfile != nil && appliedProfile != profile
        #else
        let profileChanged = false
        #endif
        if action != .keep || force || profileChanged {
            AppLog.info(
                "音频对账（\(reason)）：已摆 mic=\(appliedPlan.mic) out=\(appliedPlan.output) → "
                + "该有 mic=\(wanted.mic) out=\(wanted.output)，动作=\(action)"
            )
        }
        switch action {
        case .keep:
            if (force || profileChanged) && !wanted.isEmpty { repair(reason: reason) }
        case .teardown:
            teardownAll(reason: reason)
        case .dropMicKeepOutput:
            // 不要麦克风了、输出还要（按住说话松开时回复正在播）：先拆 tap / 兜底采集，
            // 再把引擎换成从不碰 `inputNode` 的纯播放实例——只摘 tap 不够，输入端点亮了就是橙点。
            dropInput()
            rebuildEngine(reason: "麦克风放掉，输出还要", pure: true)
        case .acquireMic:
            newMicRound()
            // 手上是纯播放实例（只为念一句话建的）：换成能装 tap 的。采集已判死刑走兜底的机器
            // `rebuildEngine` 自己会按策略继续给纯播放实例，不用在这里操心。
            if rig?.neverTouchInput == true, !engineInputHopeless, captureRoute != .captureSession {
                rebuildEngine(reason: "要麦克风了，纯播放实例换掉", pure: false)
            }
            repair(reason: reason)
        case .acquire:
            if wanted.mic { newMicRound() }
            repair(reason: reason)
        }
        appliedPlan = wanted
        #if os(iOS)
        appliedProfile = wanted.isEmpty ? nil : profile
        #endif
    }

    /// **全放掉。** 引擎、tap、兜底采集、会话一个不留；别的 App 的音乐接着放（`notifyOthers`）。
    /// 只在 `queue` 上调，且不在 CallKit 手里时才调。
    private func teardownAll(reason: String) {
        let started = ProcessInfo.processInfo.systemUptime
        wantsInput.withLock { $0 = false }
        dropInput()
        if let old = rig {
            old.player.stop()
            #if os(iOS)
            old.keepAlivePlayer.stop()
            #endif
            old.engine.stop()
            removeEngineObserver()
            rigLock.withLockUnchecked { $0 = nil }
            AppLog.info("引擎实例已放掉（第 \(old.generation) 代）")
        }
        mainDepth.withLock { $0.reset() }
        _ = mainPrimer.withLock { $0.discardPending() }
        sessionActive = false
        #if os(iOS)
        deactivateSession(reason: reason, attempt: 0)
        appliedProfile = nil
        #endif
        appliedPlan = .none
        micRequestedAt.withLock { $0 = nil }
        let ms = Int((ProcessInfo.processInfo.systemUptime - started) * 1000)
        AppLog.info("空闲：音频全部放掉（\(reason)，耗时 \(ms) 毫秒）——麦克风、扬声器、会话都不占了")
    }

    #if os(iOS)
    /// 放会话，带 `notifyOthersOnDeactivation`（别人的音乐 / 播客据此恢复）。
    /// 系统还握着会话（CallKit 的 `didDeactivate` 没来）就不碰，等它自己收；
    /// 失败（`!pla`：还有 I/O 没停干净）隔 0.3 秒再试，最多 3 次，之后只记一行 warn。
    private func deactivateSession(reason: String, attempt: Int) {
        guard !callSessionHeld.withLock({ $0 }) else {
            AppLog.info("系统还握着会话（等 didDeactivate），不自己放（\(reason)）")
            return
        }
        let ok = mutateSession("setActive(false, notifyOthersOnDeactivation)", reason: reason) {
            try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
        guard !ok, attempt < 3 else { return }
        queue.asyncAfter(deadline: .now() + 0.3) { [self] in
            // 这 0.3 秒里又有人租了，就别放了。
            guard isIdle else { return }
            deactivateSession(reason: reason, attempt: attempt + 1)
        }
    }
    #endif

    // ── 播报租约 ────────────────────────────────────────

    /// 有下行音频 / 一句开头：租播报（没租过才租），并记下动静。任何线程都能调。
    /// 通话里不租（会话归 CallKit，`.call` 租约已经占着）。
    private func touchPlayback(open: Bool? = nil, reason: String) {
        guard !callKitOwnsMirror.withLock({ $0 }) else { return }
        let now = ProcessInfo.processInfo.systemUptime
        playbackActivity.withLock {
            $0.lastAt = now
            if let open { $0.utteranceOpen = open }
        }
        guard !ownership.withLock({ $0.isHeld(.playback) }) else { return }
        acquire(.playback, reason: reason)
        queue.async { [self] in armPlaybackWatch() }
    }

    /// 只在 `queue` 上调。
    private func armPlaybackWatch() {
        guard !playbackWatchArmed else { return }
        playbackWatchArmed = true
        queue.asyncAfter(deadline: .now() + 0.25) { [self] in
            playbackWatchArmed = false
            guard ownership.withLock({ $0.isHeld(.playback) }) else { return }
            let now = ProcessInfo.processInfo.systemUptime
            let activity = playbackActivity.withLock { $0 }
            let release = PlaybackLingerPolicy.mayRelease(
                utteranceOpen: activity.utteranceOpen,
                queuedBytes: mainDepth.withLock { $0.bytes },
                stashEmpty: stash.withLock { $0.isEmpty },
                sinceActivity: now - activity.lastAt
            )
            if release {
                self.release(.playback, reason: "队列播空，安静了一阵")
            } else {
                armPlaybackWatch()
            }
        }
    }

    /// 回到前台时调。
    ///
    /// **为什么前台要专门捅一下**：后台待过之后，会话可能被系统收走、引擎
    /// 可能被停掉，而 iOS 不保证一定发一条 interruption 通知给你（锁屏、
    /// 别的 App 抢音频、系统内存压力都可能悄悄收走）。回前台这一刻是唯一
    /// 一个「用户马上要用它了」的确定时机，把会话、引擎、tap 全部复查一遍
    /// 最省事，全都是幂等操作。
    func resumeForeground() {
        queue.async { [self] in
            #if os(iOS)
            // **通话中回到前台只接上界面**（2026-09-30 问题 4）：锁屏接听、解锁回
            // App 那一下以前整条 `repair()` 都跑——起主引擎、按「采集走引擎」去装
            // tap（通话里被挡掉）。现在通话里一概不动会话和主引擎；兜底采集确实
            // 没在跑才按既有规矩当场起一次（它不在音频图上，通话中允许）。
            switch CaptureRecoveryPolicy.onForeground(
                phase: callCapturePhase,
                engineInputHopeless: engineInputHopeless,
                captureRunning: captureSession?.isRunning ?? false
            ) {
            case .fullRepair:
                break
            case .nothing:
                AppLog.info("响铃中回到前台：音频归系统来电，什么都不动，等接通")
                return
            case .captureOnly(let restart):
                AppLog.info(
                    "通话中回到前台：只接上界面，不碰会话、不起主引擎、不装 tap"
                    + (restart ? "；兜底采集没在跑，当场起一次" : "；采集在跑，不动")
                    + "。\(captureDiagnostics())"
                )
                if restart { reviveCaptureInCall(reason: "通话中回到前台，采集没在跑") }
                return
            }
            #endif
            activateSession(reason: "回到前台")
            // 上一轮放弃过就再给一次机会：用户很可能正是去系统设置里把麦克风
            // 打开了才切回来的。
            resetInputRetry()
            #if os(iOS)
            // 兜底采集停了手也一样（2026-10-06，真机 19:54:23：挂断后十几秒里快档全
            // 撞上「运行时出错」停了手，回前台那一下只留了句「上一轮已停手」）。
            captureRestartsInARow = 0
            captureGaveUp = false
            #endif
            repair(reason: "回到前台")
        }
    }

    /// **重试麦克风**（横幅上的「重试」、按住说话时发现采集没活着）：把上一轮的放弃清掉，重开一轮。
    ///
    /// 2026-11-28 起它**不再是「进会话页就装 tap」**：麦克风是租来的（`acquire(.talk)` /
    /// 持续通话的 `.call`），没人租的时候这里什么都不动——空闲不占麦克风。
    /// 以前进会话页预装 tap 是为了让按住说话零延迟，代价是整个会话页期间橙点常亮；
    /// 现在按下去才申请，等待期间 UI 写「准备中」（见 `AppModel.startTalking`）。
    func startInput() {
        queue.async { [self] in
            guard wantsInput.withLock({ $0 }) else {
                AppLog.info("重试麦克风：当前没人租麦克风（空闲），不动")
                return
            }
            newMicRound()
            repair(reason: "重试麦克风")
        }
    }

    /// 马上要报一通来电了（iOS，M7）。**在 `reportNewIncomingCall` 之前调。**
    ///
    /// 苹果对 CallKit 的要求是「报来电前把 category 配好，接听后等
    /// `didActivate` 再动音频」。这里做前半句：把 `.playAndRecord/.voiceChat`
    /// 配上，但**不再自己 `setActive(true)`** —— 从这一刻起会话的归属交给
    /// 系统，理由见 `callKitPending` 上的注释。
    ///
    /// **顺序不能反**（第五轮）：先配会话、再立 `callKitPending`。反过来的话
    /// 配置那一句会被「通话期间完全放手」那道闸自己挡掉
    /// （`activateSession` 第一句就 return），报来电时会话根本没配过——而苹果
    /// 的规矩恰恰是「报来电**之前**把 category 配好」。这是整通电话里最后一次
    /// 碰会话，此后直到收线都不再动它。
    ///
    /// `withMic`：这通电话要不要麦克风。持续通话（用户打给 Mac）要，**必须在这之前就租好**
    /// （`acquire(.call, mic: true)`，AppModel 先等麦克风就绪再来这里——通话里不许装 tap）；
    /// 念播报的来电不要麦克风（2026-11-28：以前它也顺带占着麦克风）。
    func prepareForCallKitCall(withMic: Bool = false) {
        #if os(iOS)
        queue.async { [self] in
            // 租约要在配 category 之前就在账上：`configureSessionCategory` 按账本选档（通话 = voice）。
            // **这里直接改账、不走 `acquire`**：`acquire` 会排一次 `reconcile`，那时 `callKitPending`
            // 还没立，会去激活会话、起引擎——响铃前不许碰（苹果的规矩：配好 category 就放手）。
            let now = ProcessInfo.processInfo.systemUptime
            let micWanted = ownership.withLock { o -> Bool in
                o.acquire(.call, mic: withMic)
                return o.effectivePlan(now: now).mic
            }
            wantsInput.withLock { $0 = micWanted }
            AppLog.info("音频租约 +call（报来电，带麦克风=\(withMic)）")
            AppLog.info("要报来电了：在报之前把音频 category 配好，之后整通电话都不再碰会话")
            configureSessionCategory(reason: "报来电之前（整通电话最后一次碰会话）")
            callKitPending = true
            callKitOwnsMirror.withLock { $0 = callKitOwnsSession }
            // 归属标记立好之后再对账：`reconcile` 看见 CallKit 握着就只记账。
            reconcile(reason: "报来电")
            AppLog.info("从这一刻起会话归 CallKit，我们完全放手：\(sessionSnapshot())")
        }
        #endif
    }

    /// CallKit 把音频会话交给我们了（iOS，M6/M7）。
    ///
    /// **这是接听之后唯一可靠的「现在可以出声了」时机**。引擎在 App 启动时
    /// 就该跑着了（不在通话里的普通使用根本等不到这个回调——首次真机验收
    /// 怀疑过是这条 gate 卡住的），所以这里不是"第一次启动"，而是：
    /// 系统刚换过路由、刚把会话激活，复查引擎并把停摆期间攒下的音频补播出去。
    func handleCallKitActivation() {
        callSessionHeld.withLock { $0 = true }
        queue.async { [self] in
            callKitActive = true
            callKitPending = false
            callKitOwnsMirror.withLock { $0 = callKitOwnsSession }
            // 系统已经激活了，我们的"就绪"标记要跟上——否则
            // `EngineLifecyclePolicy.birth` 那道 `sessionActive` 闸会一直
            // 拦着不让建引擎，接听之后引擎压根不存在。
            sessionActive = true
            AppLog.info(
                "CallKit 交出音频会话（引擎在跑=\(isEngineRunning)，"
                + "stash 里压着 \(stash.withLock { $0.count }) 段），"
                + "建通话专用播放引擎并补播（主 rig 不动）"
            )
            #if os(iOS)
            // 先定路由再建通话专用引擎：引擎 start 的那一刻会按当时的输出路由
            // 去协商格式，反过来的话协商到的是旧路由。（探针 B 当初也是在这一
            // 句跑完之后才被 new 出来的，顺序照着来。）
            applyCallKitOutputRoute()
            // **主 rig 从这一刻起彻底放手**（第九轮）。上一轮那套
            // `rebindEngineForCallKit()`（对旧实例 stop→start 重新协商 I/O）
            // 在 iPhone 15 上验过，不管用；而它每次都要把正在跑的主引擎停一下，
            // 纯属白折腾。通话内的报告音频改走下面这台全新的通话专用引擎。
            makeCallPlaybackEngine()
            // 麦克风回到我们手上了（2026-09-30 问题 4）：响铃时兜底采集被系统来电
            // 打断、重起被挡着的，这一刻当场起。采集在跑（哪怕还在送全 0）就交给
            // 断流巡查，不在这一刻去拆它。
            if CaptureRecoveryPolicy.startOnActivation(
                engineInputHopeless: engineInputHopeless,
                captureRunning: captureSession?.isRunning ?? false,
                deferred: captureDeferredToCall,
                callWantsMic: wantsInput.withLock { $0 },
                captureAlive: hasInput.withLock { $0 }
            ) {
                reviveCaptureInCall(reason: "CallKit 交出会话，麦克风回到我们手上")
            }
            #endif
            // `repair()` 留着：它只补播、只把停着的引擎拉起来，不 stop、不换
            // 实例。通话中 `flushStash()` 会把响铃期间攒下的音频送进通话专用
            // 引擎，不送主 rig。
            repair(reason: "CallKit 交出会话")
            // 通话里不再替它建主 rig（`ensureRig`），`repair` 在那儿提前返回，所以响铃期间攒在
            // stash 里的音频要在这里明着送进通话专用引擎。
            flushStash()
        }
    }

    /// CallKit 收回音频会话（通话结束、或被别的通话抢走）。
    ///
    /// **这里仍然不 `setActive(false)`**：会话是系统在收，不是我们放。这里只把"会话就绪"
    /// 的账改回去，让下一次 `activateSession()` 真的去激活一次；要不要放干净归 `reconcile`。
    func handleCallKitDeactivation() {
        #if os(iOS)
        queue.async { [self] in
            callSessionHeld.withLock { $0 = false }
            callKitActive = false
            callKitOwnsMirror.withLock { $0 = callKitOwnsSession }
            sessionActive = false
            AppLog.info("CallKit 收回音频会话（引擎在跑=\(isEngineRunning)），等下一次激活")
            // 通话专用引擎的命就绑在这通电话上，会话一收回它就该走了。
            releaseCallPlayback(reason: "CallKit 收回音频会话")
            // **降级那条路上不能等**：会话刚被系统收回，而我们正要（或正在）
            // 从头重放这一句。不当场自己激活的话，重放出去的音频落在一个没人
            // 激活的会话上，降级救的这一句照样是哑的——那就白降了。
            guard watchdog.withLock({ $0.degraded }) else { return }
            AppLog.info("这一句已经降级到普通播放，会话一收回就立刻自己激活，别让重放也哑掉")
            activateSession(reason: "降级后 CallKit 收回会话")
            forceOutputToSpeaker(reason: "降级后 CallKit 收回会话")
            ensureEngineRunning(reason: "降级后 CallKit 收回会话", playbackWanted: true)
        }
        #endif
    }

    /// 这通"电话"整个结束了（念完收线、拒接、被别人接走、用户挂断）。
    ///
    /// **一定要有人调它**：不调的话 `callKitPending` 永远挂着，
    /// `activateSession()` 就再也不会 `setActive(true)`，整个 App 的音频从此
    /// 静默失效。唯一的调用点是 `AppModel.clearRing()` —— 那是收铃的独木桥。
    func endCallKitCall(reason: String) {
        #if os(iOS)
        queue.async { [self] in
            if callKitOwnsSession {
                callKitPending = false
                callKitActive = false
                callKitOwnsMirror.withLock { $0 = false }
                // 这通电话完了，看门狗那本账也跟着作废：下一句播报要能重新上弦。
                watchdog.withLock { $0.reset() }
                AppLog.info("CallKit 通话结束（\(reason)），音频会话的归属交回给我们")
                // 电话没了，通话专用引擎和兜底文件播放也一起收摊。之后的播报回到
                // 普通那条路（那条本来就是好的——自动挂断之后能听到完整播报的就是它）。
                releaseCallPlayback(reason: reason)
                sessionActive = false
            }
            // **租约一定要还**（2026-11-28），不管系统有没有接手过：持续通话在报来电之前就先租了
            // 麦克风，外呼被拒 / 超时时 CallKit 从没拿过会话，这里不还的话麦克风就永远占着。
            // 要先清掉上面的归属标记再还：`reconcile` 看见 CallKit 还握着就只记账、不放。
            release(.call, reason: reason)
            // 收线后账本空了就整个放掉；值班 / 播报还在要的话，会话是系统激活的、已经被收走，
            // 要自己补激活一次（以前这里是无条件 `repair`，现在只在有人要时才补）。
            reconcile(reason: "CallKit 通话结束", force: true)
        }
        #endif
    }

    /// 值班保活：退到后台时保持音频会话活着，进程不死、WS 不断（M6）。
    ///
    /// **它只管静音节点**：不停引擎、不停会话。M7 之前这里也没停过，但
    /// 「保活开了又关」在日志上紧挨着 `Engine is not running`，把排查带偏了
    /// 好一阵——现在开保活前先确保引擎在跑，顺便把这个歧义消掉。
    ///
    /// macOS 上是空操作——那边没有后台限制，App 挂着就一直活着，这正是
    /// 「Mac 常驻是保证送达的那条通道」的由来。
    ///
    /// **2026-11-28：它是一张租约（`.duty`），不是「永远挂着」**。用户显式打开「值班」设置、
    /// 且 App 退到后台时才租；回前台就还（`ScenePhasePolicy` 管），租约空了整个会话放掉。
    /// 设置默认关（`AppSettings.onDuty`）——因为「静音循环 + 活着的音频会话」本身就是在
    /// 占用输出：别的 App 的音乐会被打断 / 蓝牙耳机会被占住。要后台回拨不被回收就得付这个价。
    func setKeepAlive(_ on: Bool) {
        #if os(iOS)
        // 上架包里没有值班（2026-12-03，`BuildFlavor`）：静音循环一次都不许挂。这是最后一道闸——
        // 设置读出来本来就是关（`AppSettings.onDuty`），`RootView` 也就不会来要。整个 return 掉
        // （关也不用做：从来没开过），Release 优化时下面这段连同静音节点那几个方法一起被删掉。
        guard DutyAvailability.isOffered(isStore: BuildFlavor.isStore) else {
            if on { AppLog.warn("上架包里没有值班，不挂静音保活") }
            return
        }
        queue.async { [self] in
            let already = keepingAlive.withLock { $0 }
            guard already != on else { return }
            keepingAlive.withLock { $0 = on }
            if on {
                // 通话中（锁屏接听、通话里切后台）：进程有这通电话吊着，不会被回收；
                // 租约照租，`reconcile` 看见 CallKit 握着就只记账，收线后 `endCallKitCall`
                // 的 `reconcile(force:)` → `repair()` → `restoreKeepAlive()` 补上静音。
                acquire(.duty, reason: "值班保活")
                AppLog.info("值班保活已开启（退后台期间挂静音，进程不被回收；这期间会占着输出）")
            } else {
                rig?.keepAlivePlayer.stop()
                release(.duty, reason: "值班保活关")
                AppLog.info("值班保活已关闭")
            }
        }
        #else
        _ = on
        #endif
    }

    // ── 引擎自愈 ────────────────────────────────────────

    /// 要用引擎之前先过这一道。返回引擎此刻在不在跑。
    ///
    /// `playbackWanted` 是「此刻有下行音频等着播」。为真时，即使录音权限还没
    /// 下来也允许先造一个只播放的引擎——用户等的是声音，不该为了一个还没点的
    /// 权限弹窗把问候语丢掉。
    @discardableResult
    private func ensureEngineRunning(reason: String, playbackWanted: Bool = false) -> Bool {
        // **空闲不起引擎**（2026-11-28）：没有任何租约时，系统打断结束、路由变化、回前台这些
        // 「自愈」入口都不许把引擎拉起来——它们是用来修「正在用」的东西的，不是用来开机的。
        // 要用音频的人先 `acquire`，租约一在账上这道闸就放行。
        guard !isIdle else {
            AppLog.info("空闲，不起引擎（\(reason)）")
            return false
        }
        // **响铃期间一律不启动引擎**（第四轮真机日志定的案，见
        // `CallKitAudioPolicy`）。那几秒会话还归 `callservicesd` 管，这时候
        // 起来的引擎绑的是 CallKit 激活**之前**的 I/O 配置，而 `didActivate`
        // 里看见「已经在跑」就不会再重绑——声音于是全播进一个作废的通道，
        // 账面上却是「排进播放队列 136960 字节」一切正常。
        //
        // 注意这道闸**不能靠 `EngineLifecyclePolicy.birth` 代劳**：那个管的是
        // 「造不造引擎」，而这条路上引擎早就造好了（`ensureRig` 第一句就把
        // 已有实例直接返回），birth 压根不会被问到。
        guard CallKitAudioPolicy.mayStartEngine(callKitPending: callKitPending) else {
            AppLog.info(
                "响铃中（还没等到 didActivate），先不启动引擎（\(reason)）——"
                + "音频进 stash，接听后一起补播，一个字都不会丢"
            )
            return false
        }
        guard let rig = ensureRig(reason: reason, playbackWanted: playbackWanted) else { return false }
        switch EngineGuard.ensureRunning(rig.engine) {
        case .alreadyRunning:
            break
        case .restarted:
            AppLog.info(
                "音频引擎已启动（\(reason)，第 \(rig.generation) 代实例，"
                + "播放 \(Int(Self.sampleRate))Hz，一帧 \(Self.frameBytes) 字节）"
            )
        case .failed(let message):
            logEngineStartFailure(reason: reason, message: message)
            return false
        }
        if !rig.player.isPlaying { rig.player.play() }
        // **引擎一活过来就立刻补播**（M7）。以前补播只挂在 `repair()` /
        // `installInput()` / `rebuildEngine()` 三条路上，而 `start()`、
        // 值班保活、装 tap 前复查这几条也会把引擎拉起来——从那几条进来的话，
        // stash 里压着的问候语/播报稿要一直等到下一次 `repair()` 才出得来，
        // 等不到就是「它明明说了，我一个字没听见」。放在这儿是唯一的收口。
        flushStash()
        return true
    }

    /// 拿到当前这一代引擎；还没有就按 `EngineLifecyclePolicy` 决定造不造。
    /// 只在 `queue` 上调。
    ///
    /// `pure`：造出来的这一代要不要是「终身不碰 `inputNode`」的纯播放引擎
    /// （见 `Rig.neverTouchInput`）。只有 `rebuildEngine(reason:pure:)` 会传
    /// `true`；`rig` 已经存在时这个参数不起作用——换成纯播放引擎必须先把旧
    /// 实例整个丢掉（`rebuildEngine` 已经这么做了），不然「已经有一个」这条
    /// 分支会把脏实例原样返回。
    @discardableResult
    private func ensureRig(reason: String, playbackWanted: Bool, pure: Bool = false) -> Rig? {
        if let existing = rig { return existing }
        // **通话里不替它新建主 rig**（2026-11-28）：以前主 rig 从 App 启动就在，通话里「一根手指都不动」；
        // 现在空闲时它不存在，通话里新建一台等于违反那条铁律。响铃期间攒的音频归通话专用引擎。
        // （持续通话在报来电之前就租好麦克风、建好了主 rig，不受影响。）
        guard !callKitOwnsSession else {
            AppLog.info("通话中、主 rig 不存在：不替它新建（\(reason)），播放归通话专用引擎")
            return nil
        }
        // 只要输出（念一句话 / 值班静音）→ 纯播放实例，**从生到死不碰 `inputNode`**：
        // 没有输入端就没有橙点、Mac 上不占输入设备、蓝牙耳机不切通话档。
        // 输入端已判死刑的机器（兜底采集在役）同理，省得先建一台普通的再换。
        let outputOnly = !ownership.withLock({ $0.effectivePlan(now: ProcessInfo.processInfo.systemUptime).mic })
        let pure = pure || outputOnly || engineInputHopeless
        if pure, sessionActive {
            // 纯播放实例不依赖录音权限（那颗 0Hz 钉子长在输入端）。
            return makeRig(bornWithoutRecordPermission: false, pure: true, reason: reason)
        }
        let granted = Self.microphoneAuthorization == .authorized
        switch EngineLifecyclePolicy.birth(
            sessionActive: sessionActive, recordGranted: granted, playbackWanted: playbackWanted
        ) {
        case .wait:
            // 这不是错误，是刻意的等待。打成 info 是因为「引擎为什么还没有」
            // 在真机日志里必须是明写的，否则和「引擎起不来」长得一样。
            AppLog.info(
                "引擎先不建（\(reason)）：会话就绪=\(sessionActive) 录音权限=\(granted) "
                + "有音频等着播=\(playbackWanted)——等权限到手再建，I/O 单元才拿得到真实输入格式"
            )
            return nil
        case .createFull:
            return makeRig(bornWithoutRecordPermission: false, pure: pure, reason: reason)
        case .createPlaybackOnly:
            AppLog.warn(
                "录音权限还没到手，但有音频要播——先建一个只播放的引擎（\(reason)）；"
                + "它的输入侧注定是 0Hz，权限一到手第一件事就是整个换掉"
            )
            return makeRig(bornWithoutRecordPermission: true, pure: pure, reason: reason)
        }
    }

    /// 造一代新的：新引擎 + 新播放节点，接好线、prepare、装上引擎级观察者。
    /// 只在 `queue` 上调。
    private func makeRig(bornWithoutRecordPermission: Bool, pure: Bool = false, reason: String) -> Rig {
        rigGeneration += 1
        let engine = AVAudioEngine()
        let player = AVAudioPlayerNode()
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        #if os(iOS)
        let keepAlive = AVAudioPlayerNode()
        engine.attach(keepAlive)
        engine.connect(keepAlive, to: engine.mainMixerNode, format: playFormat)
        let fresh = Rig(
            engine: engine, player: player, keepAlivePlayer: keepAlive,
            bornWithoutRecordPermission: bornWithoutRecordPermission, generation: rigGeneration,
            createdAt: Date(), neverTouchInput: pure
        )
        #else
        let fresh = Rig(
            engine: engine, player: player,
            bornWithoutRecordPermission: bornWithoutRecordPermission, generation: rigGeneration,
            createdAt: Date(), neverTouchInput: pure
        )
        #endif
        engine.prepare()
        rigLock.withLockUnchecked { $0 = fresh }
        installEngineObserver(for: fresh)
        AppLog.info(
            "新建 AVAudioEngine 实例（第 \(rigGeneration) 代，\(reason)，"
            + "带录音权限=\(!bornWithoutRecordPermission)，纯播放=\(pure)）"
        )
        return fresh
    }

    /// **把整个引擎实例换掉**——0Hz 那颗钉子唯一的拔法。
    ///
    /// **为什么必须换实例而不是 `stop()` + `reset()`**：iPhone 15 第三轮日志里，
    /// 停了、reset 了、重读了，`AVAudioFormat` 回来的还是**同一个对象地址**。
    /// 同一个地址 = 连对象都没重新造，`reset()` 只复位图上的节点，不拆 I/O 单元。
    /// 输入格式是钉在这个 `AVAudioEngine` 实例上的，实例不死它就不松。
    ///
    /// 代价：旧实例上排队的下行音频全丢。所以只在两处调——
    /// `InputFormatPolicy.shouldRebuildEngineInstance` 说的那两次，以及「录音
    /// 权限刚到手而引擎是无权限时建的」那一次。走到这一步说明采集本来就是坏的，
    /// 拿正在播的几百毫秒换一条能说话的链路，这笔账划得来；何况 stash 会补播。
    ///
    /// `pure`：换出来的这一代要不要是纯播放引擎（见 `Rig.neverTouchInput`、
    /// `ensurePureRigIfNeeded`）。第六轮新增——采集一旦确定走
    /// `AVCaptureSession` 兜底，播放这台引擎也该整个换成一台从没被问过
    /// `inputNode` 的干净实例。
    ///
    /// `pure` 不传（2026-09-28 改）：**按此刻的采集状态自己定**——兜底在役或
    /// 引擎输入已判死刑，就还换一台纯播放引擎。以前默认是 false，于是
    /// 「降级后重新绑定」这类跟采集无关的换实例会悄悄把纯播放引擎换回一台
    /// 普通引擎，之后的代码就又可以去读它的 `inputNode` 了。只有媒体服务复位
    /// 那条路（先清 `engineInputHopeless`、先 `dropInput()`）会自然落回普通引擎。
    @discardableResult
    private func rebuildEngine(reason: String, pure: Bool? = nil) -> Rig? {
        let pure = pure ?? PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: false, engineInputHopeless: engineInputHopeless, captureRoute: captureRoute
        )
        // **通话期间不许换实例**（第五轮）：旧实例带走的是正在播的那一整句。
        //
        // **第九轮起 `isDidActivate` 恒为假**，这条闸从此没有例外：`didActivate`
        // 不再动主 rig 一根手指。那次「对旧实例 stop→start 重新协商 I/O」真机上
        // 验过，不管用；通话内的报告音频改走一台全新的通话专用引擎
        // （`CallPlaybackEngine`），主 rig 整通电话保持现状。
        guard CallKitAudioPolicy.mayReshapeGraph(
            callKitActive: callKitActive, isDidActivate: false
        ) else {
            AppLog.info("通话中，这次不换引擎实例（\(reason)）——换掉就等于把正在播的这一句扔了")
            return rig
        }
        guard !isIdle else {
            AppLog.info("空闲，不换引擎实例（\(reason)）")
            return rig
        }
        AppLog.warn("整个重建 AVAudioEngine 实例（\(reason)）——reset() 拆不掉 I/O 单元，换实例才是唯一出路")
        if let old = rig {
            // 先摘 tap 再停：反过来的话 tap 回调可能正踩在一个正在拆的图上。
            if hasInput.withLock({ $0 }), EngineInputAccessPolicy.mayTouchEngineInput(
                rigIsPure: old.neverTouchInput, captureRoute: captureRoute
            ) {
                old.inputNodeIfAllowed(context: "rebuildEngine 换实例前摘 tap")?.removeTap(onBus: 0)
            }
            old.player.stop()
            // 换实例：旧节点里排着的都没了，抖动缓冲的队列账从零记（2026-10-19）。
            mainDepth.withLock { $0.reset() }
            #if os(iOS)
            old.keepAlivePlayer.stop()
            #endif
            old.engine.stop()
            // 按 object 注册的订阅必须跟着实例一起走，不摘就是观察者泄漏，
            // 而且新实例的重配通知一条都收不到。
            removeEngineObserver()
            rigLock.withLockUnchecked { $0 = nil }
        }
        // 旧 tap 已经不在了：采集状态、转换器、装 tap 用的格式全部作废。
        // （兜底采集不挂在引擎上，换实例不影响它，所以那条路不动。）
        if captureRoute == .audioEngine {
            setCaptureAlive(false)
            converter = nil
            installedInputFormat = nil
        }
        activateSession(reason: "换实例·\(reason)")
        // 换实例之后的第一件事是把播放拉回来：stash 里可能正压着问候语。
        guard let fresh = ensureRig(reason: reason, playbackWanted: true, pure: pure) else {
            AppLog.warn("换实例后暂时不建引擎（会话或权限还没就绪），等下一次机会")
            return nil
        }
        // 响铃期间连新实例也不许启动，理由同 `ensureEngineRunning`：这时候起来
        // 的引擎绑的是 CallKit 激活之前那套 I/O。`startInput()` 是能绕过
        // `repair()` 直接走到这儿的，所以这道闸在这里也得有一份。
        guard CallKitAudioPolicy.mayStartEngine(callKitPending: callKitPending) else {
            AppLog.info("响铃中，换出来的新实例先不启动（\(reason)）——等 didActivate 再绑")
            return fresh
        }
        switch EngineGuard.ensureRunning(fresh.engine) {
        case .alreadyRunning, .restarted:
            break
        case .failed(let message):
            logEngineStartFailure(reason: "新实例·\(reason)", message: message)
            return fresh
        }
        fresh.player.play()
        restoreKeepAlive()
        flushStash()
        return fresh
    }

    /// 采集已经确定走 `AVCaptureSession` 兜底之后，把播放引擎也换成一台
    /// 终身不碰 `inputNode` 的纯播放引擎（第六轮，见 `PurePlaybackEnginePolicy`
    /// 和 `Rig.neverTouchInput` 上的注释）。
    ///
    /// **为什么不能让原来那台继续用**：它在退到兜底之前，已经在
    /// `installInputIfPossible()` 的重试循环里被 `currentInputFormat()` 读过
    /// 好几次 `inputNode`——读的那几次已经把它的 I/O 单元染脏了（输入端被
    /// 点亮、格式钉在 0Hz）。染脏的实例继续拿来播放，CallKit 通话内播放极可能
    /// 还是啃到同一颗钉子。唯一干净的办法是整个换一个从没被问过 `inputNode`
    /// 的新实例。
    ///
    /// 幂等：当前已经是纯播放引擎就什么都不做（`PurePlaybackEnginePolicy`
    /// 那道判断）。**第九轮起只剩一个调用点**：`startCaptureSessionFallback()`
    /// （兜底采集刚起来那一刻）。原来还有一个在 `rebindEngineForCallKit()` 里，
    /// 那个函数连同「didActivate 重绑主 rig」整条路一起删了——通话内播报现在
    /// 走 `CallPlaybackEngine`，主 rig 是不是纯播放引擎跟播报已经没关系了。
    ///
    /// **摆在这个不分平台的区块里**：`captureRoute` / `engineInputHopeless`
    /// 两个字段本来就不分平台。macOS 上 `captureRoute` 恒为 `.audioEngine`、
    /// `engineInputHopeless` 恒为 `false`，
    /// `PurePlaybackEnginePolicy.shouldSwitchToPure` 恒为假，
    /// 这个函数在那边纯粹是个 no-op。
    ///
    /// 返回「这一下真的换过了」。
    @discardableResult
    private func ensurePureRigIfNeeded(reason: String) -> Bool {
        guard PurePlaybackEnginePolicy.shouldSwitchToPure(
            currentRigIsPure: rig?.neverTouchInput ?? false,
            engineInputHopeless: engineInputHopeless,
            captureRoute: captureRoute
        ) else { return false }
        // 通话中不换实例（音频铁律 `mayReshapeGraph`）：通话里把兜底采集救回来那一下
        // （2026-09-30）不许顺手把主 rig 换掉，收线之后的 `repair()` 会再走到这里。
        guard CallKitAudioPolicy.mayReshapeGraph(callKitActive: callKitActive, isDidActivate: false) else {
            AppLog.info("采集在用兜底，本该换纯播放引擎，但通话中不动音频图，收线后再换（\(reason)）")
            return false
        }
        AppLog.info(
            "采集已经在用 AVCaptureSession 兜底，播放引擎换成一台终身不碰 "
            + "inputNode 的纯播放引擎（\(reason)）"
        )
        rebuildEngine(reason: "换纯播放引擎·\(reason)", pure: true)
        return true
    }

    /// 引擎起不来这件事该记多重。
    ///
    /// **CallKit 手上那几次不算故障**：响铃/通话期间会话归 `callservicesd`，
    /// 系统拒绝我们 start 是它在说「现在不是你的音频」（真机日志里的
    /// `AUIOClient_StartIO failed (2003329396)` 和 `561017449`——后者是
    /// `'!pri'`，优先级不够）。上一轮那三行血红的 `ERROR 音频引擎启动失败`
    /// 全是这个，既吓人又把注意力从真正的病根上引开。第九轮起通话内的报告
    /// 音频走的是另一台引擎（`CallPlaybackEngine`），主 rig 在通话里起不起得来
    /// 已经不影响播报了。
    private func logEngineStartFailure(reason: String, message: String) {
        guard CallKitAudioPolicy.startFailureIsExpected(callKitOwnsSession: callKitOwnsSession) else {
            AppLog.error("音频引擎启动失败（\(reason)）：\(message)")
            return
        }
        AppLog.info(
            "音频引擎这次没起来（\(reason)）：\(message)——会话此刻归 CallKit 管"
            + "（待接听=\(callKitPending) 通话中=\(callKitActive)），系统不让启动是预期的，"
            + "等 didActivate 再绑"
        )
    }

    /// 播放这半边此刻的实况。**「没声音」的时候第一眼看这行。**
    ///
    /// 五个真值缺一不可：引擎在不在跑、播放节点在不在播（两者都为真、声音
    /// 却没出来，那就是绑错了 I/O）、`outputNode` 协商出来的输出格式
    /// （采样率 0 或者和会话对不上都是线索）、
    /// 输出路由和音量，以及**这一代是不是纯播放引擎**（第六轮加的——通话内
    /// 播放要是又哑了，第一件事就是看这台是不是还在用染脏过 `inputNode` 的
    /// 普通引擎）。
    private func playbackDiagnostics() -> String {
        guard let rig else { return "引擎还没建出来" }
        var line = "引擎在跑=\(rig.engine.isRunning)"
            + " 播放节点在播=\(rig.player.isPlaying)"
            + " 引擎类型=\(rig.neverTouchInput ? "纯播放" : "普通")"
            + " outputNode=\(describe(rig.engine.outputNode.outputFormat(forBus: 0)))"
            + " mainMixer=\(describe(rig.engine.mainMixerNode.outputFormat(forBus: 0)))"
        #if os(iOS)
        line += " " + outputDiagnostics()
        #endif
        return line
    }

    /// `.dataPlayedBack` 回调：这一块**真的从扬声器出去了**。
    ///
    /// 在 `AVAudioEngine` 的内部队列上调（不是实时渲染线程），可以打日志。
    ///
    /// **这里一个 AVAudioEngine / AVAudioPlayerNode 的 API 都不许碰**（2026-10-06，
    /// 「接通之后录不进声音、只能退出再进」的病根）。真机两份崩溃报告
    /// （`Speech2Agent-iOS-2026-10-05-195457.ips`、`-194632.ips`，都是
    /// `0x8BADF00D` 看门狗杀进程）抓到的是一把 AB-BA 死锁：
    ///
    /// - `audio-io` 队列上 `prepareForNewCall()` / `rebuildEngine()` 在调
    ///   `player.stop()`：手里攥着引擎的锁，等播放节点的消息锁；
    /// - 播放节点的回调队列手里攥着消息锁，正在同步执行这个回调，而以前这里会
    ///   `logDrainSummary()` → `playbackDiagnostics()` → `engine.isRunning`：等引擎的锁。
    ///
    /// 两边互等，`audio-io` 队列从此再不动——每秒巡查、全 0 重起、体检要求的重起全
    /// 排在它后面，通话一开头系统交还麦克风那两三秒的全 0 就成了整通电话的全 0
    /// （网关：「上行开始全 0」「收到的全是静音」）；主线程随后在 `isEngineRunning`
    /// 上也卡死，切回 App 那一下被系统看门狗杀掉、重开，才「好了」。
    ///
    /// 所以这里只动我们自己的锁（账本、录音副本），要读引擎状态的那行日志扔到
    /// `queue` 上异步打——`async` 不等，死锁就成不了环。
    private func notePlayedBack(frames: Int) {
        // 硬件还在出声 = 播报租约还不能还（只记时刻，不改「句子开没开」）。
        playbackActivity.withLock { $0.lastAt = ProcessInfo.processInfo.systemUptime }
        guard playbackTally.withLock({ $0.playedBack(frames: frames) }) else { return }
        // 手机本机播报（2026-10-21）：整句从硬件播完了 = 回网关 `say_ack done`。
        // 只转手，不碰引擎、不等（这里在播放完成回调里，见上面那段死锁的说明）。
        onPlaybackDrained?()
        // 整句从硬件播完了，副本没用了，放掉（一句可以有兆字节级的 PCM）。
        recording.withLock { $0.reset() }
        // 账本这一刻的样子先拍下来（纯锁，不碰引擎），引擎那半句诊断到 `queue` 上再补。
        let summary = playbackTally.withLock { $0.drainSummary() }
        queue.async { [self] in AppLog.info(summary + "；" + playbackDiagnostics()) }
    }

    // ── 通话内播放的看门狗与降级（第五轮）────────────────

    /// 这一句的音频开始往外走了，给看门狗上弦。**一句只上一次弦。**
    ///
    /// 从 `play()` 进来，也就是**不在 `queue` 上**——所以「在不在通话里」读的是
    /// `callActiveMirror` 那份镜像，判重则在 `watchdog` 自己的锁里做。两道都过
    /// 了才往 `queue` 上排那个延迟检查，于是一句播报只多一次 dispatch，
    /// 而不是每 20ms 一次。
    private func armPlaybackWatchdogIfNeeded() {
        #if os(iOS)
        guard watchdogSeesCall else { return }
        guard watchdog.withLock({ $0.arm(callActive: true) }) else { return }
        let seconds = CallPlaybackWatchdog.silenceSeconds
        AppLog.info(
            "通话内播放看门狗上弦：\(seconds) 秒后要是硬件一帧都没播出，先在通话内"
            + "改用 WAV + AVAudioPlayer 兜底（不挂电话）；那条也哑了才结束通话、"
            + "收回会话、从头重放。**这一轮它本不该响**——通话内播报已经改走"
            + "一台逐字复刻探针 B 的新引擎，而 B 在真机上是出过声的"
        )
        queue.asyncAfter(deadline: .now() + seconds) { [self] in checkPlaybackWatchdog() }
        #endif
    }

    /// 1.5 秒到了，问硬件那一侧要个真话。只在 `queue` 上跑。
    private func checkPlaybackWatchdog() {
        #if os(iOS)
        let level = watchdog.withLock { $0.rescueLevel }
        var (played, scheduledFrames) = playbackTally.withLock { ($0.playedFrames, $0.scheduledFrames) }
        // **兜底上马之后换一把尺子**：那条路走的是 `AVAudioPlayer`，它不回调
        // `.dataPlayedBack`，硬件到底走了多少帧只能问它自己的 `currentTime`。
        // 还拿 `playbackTally` 那个数去判的话，一段放得好好的 WAV 会被读成
        // 0 帧，然后白白把电话挂掉。
        if level >= 1 { played = callFile?.playedFrames ?? 0 }
        #if DEBUG
        // 后门：假装硬件一帧都没播出，把两级兜底整个走一遍（见 `forceDegrade`）。
        if Self.forceDegrade { played = 0 }
        #endif
        let verdict = watchdog.withLock {
            $0.verdict(
                playedFrames: played, scheduledFrames: scheduledFrames, callActive: watchdogSeesCall
            )
        }
        switch verdict {
        case .alreadyDegraded:
            return
        case .keepWaiting:
            if level == 0 {
                AppLog.info(
                    "通话内播放看门狗撤岗：通话专用播放引擎已播出 \(played) 帧 / 排进 "
                    + "\(scheduledFrames) 帧（通话中=\(callKitActive)）——逐字复刻探针 B 这条路是通的"
                )
            } else {
                AppLog.info(
                    "通话内播放看门狗撤岗：兜底的 WAV + AVAudioPlayer 已播出 \(played) 帧"
                    + "（通话中=\(callKitActive)）——用户在通话里听得到，只是起播晚了一点"
                )
            }
        case .degrade:
            runRescue(
                level: watchdog.withLock { $0.rescueLevel }, scheduledFrames: scheduledFrames
            )
        }
        #endif
    }

    /// **最后一手：结束通话、收回会话、用普通播放从头重放。**
    ///
    /// 第五轮加的保障，第九轮降成了**第二级**——通话内还有一条真机验过能出声
    /// 的路（WAV + `AVAudioPlayer`，探针 C）排在它前面。走到这里说明连那条都
    /// 哑了：不再陪着耗，把电话挂掉，会话拿回自己手里，整句重来。
    ///
    /// **只降这一句**：`CallPlaybackWatchdog.exhausted` 挡着不会再降，也
    /// **绝不因此永久关掉 CallKit**——下一条播报照样报来电、照样走锁屏全屏 UI。
    private func degradeToPlainPlayback(scheduledFrames: Int) {
        #if os(iOS)
        AppLog.warn(
            "通话内两条路都没出声（逐字复刻探针 B 的新引擎、以及 WAV + AVAudioPlayer），"
            + "最后一手：结束通话、改用普通播放从头重放"
            + "（\(CallPlaybackWatchdog.silenceSeconds) 秒里排进 \(scheduledFrames) 帧、"
            + "硬件实际播出 0 帧）；\(playbackDiagnostics())"
        )
        // 通话这半边全部收摊，别让它们和马上要开始的重放叠在一起。
        releaseCallPlayback(reason: "降到最后一手：结束通话重播")
        // 重放走普通播放：租一张播报租约，通话租约稍后随 `endCallKitCall` 还掉时账本里还有人要输出。
        acquire(.playback, reason: "降级重放")
        playbackActivity.withLock { $0.lastAt = ProcessInfo.processInfo.systemUptime }
        armPlaybackWatch()
        // 1. 先让上层把这一通 CallKit 通话结束掉。要抢在收回会话之前：通话还
        //    挂着的时候我们自己 setActive 是在和 `callservicesd` 抢，抢输了
        //    只留一行 error（这正是前几轮踩过的坑）。
        onCallKitPlaybackFailed?("通话内播放没出声，降级到普通播放")
        // 2. 会话的归属立刻收回自己手里。`didDeactivate` 稍后还会来一趟，
        //    那边看见 `degraded` 会再激活一次，两条路都是幂等的。
        callKitPending = false
        callKitActive = false
        callKitOwnsMirror.withLock { $0 = false }
        sessionActive = false
        activateSession(reason: "降级到普通播放")
        forceOutputToSpeaker(reason: "降级到普通播放")
        // 3. 引擎按刚拿回来的这套 I/O 重新绑一遍，再从头把整句放出来。
        rebindEngineAfterDegrade()
        #endif
    }

    #if os(iOS)
    /// 降级之后把引擎重新绑到「我们自己的」那套 I/O 上，然后重放。
    ///
    /// stop → start → 重排。这时候电话已经挂掉、会话是我们自己激活的，
    /// 所以「通话期间不许动主 rig」那道闸本来就不拦这一下。
    private func rebindEngineAfterDegrade() {
        guard let rig = ensureRig(reason: "降级到普通播放", playbackWanted: true) else {
            AppLog.error("降级了却建不出引擎，这一句是真的救不回来了")
            return
        }
        rig.player.stop()
        mainDepth.withLock { $0.reset() }
        rig.engine.stop()
        do {
            rig.engine.prepare()
            try rig.engine.start()
        } catch {
            AppLog.error("降级后重新绑定引擎失败：\(error.localizedDescription)——整个换实例再来一次")
            // 这时候 `callKitActive` 已经是 false 了，换实例那道闸不会挡。
            guard let fresh = rebuildEngine(reason: "降级后重新绑定失败") else { return }
            replayUtterance(on: fresh)
            return
        }
        rig.player.play()
        restoreKeepAlive()
        AppLog.info("降级后重新绑定完成：\(playbackDiagnostics())")
        replayUtterance(on: rig)
    }

    /// 把这一句从头再排一遍。
    ///
    /// **已知小瑕疵的修法（第六轮）**：`play()` 不在 `queue` 上跑，
    /// 和「结束通话 → 收回会话 → 重新绑定」这一整套（全在 `queue` 上）是并发
    /// 的。降级决定做出之后、引擎重新绑定完成之前那一小段窗口里，服务端流式
    /// 推来的下一帧照样会到 `play()`：那时引擎还没起来，帧会走 `stash` 分支——
    /// 但 `play()` 顶上 `recording.append(pcm)` 是无条件先做的，所以这一帧
    /// **同时**也进了下面这份 `snapshot` 里。不清掉 `stash` 的话，这一帧会被
    /// 播两遍：一遍是这里的整句重放，另一遍是随便哪次 `ensureEngineRunning()`
    /// 收尾时无条件调的 `flushStash()`（降级这条路上，`handleCallKitDeactivation()`
    /// 看见 `degraded` 就会调一次）——用户听到的是这句开头被重复播了一小段
    /// （20ms 一帧，一次竞态通常也就抢进一帧）。
    private func replayUtterance(on rig: Rig) {
        let snapshot = recording.withLock { $0 }
        // 到这一刻引擎已经重新起来、播放节点已经在播了（调用方都是在
        // `engine.start()` + `player.play()` 之后才调这个函数），此后任何
        // 新到的 `play()` 都会走 `schedule()` 快路径，不会再落进 stash——
        // 所以这里清一次就够，不用担心清完又有新的竞态帧溜进来。
        let raced = stash.withLock { buf -> Int in
            let bytes = buf.reduce(0) { $0 + $1.count }
            buf.removeAll(keepingCapacity: true)
            return bytes
        }
        if raced > 0 {
            AppLog.info(
                "重放前清掉降级窗口里抢跑进 stash 的 \(raced) 字节"
                + "（已经在下面这份重放副本里，留着不清会被 flushStash() 再播一遍）"
            )
        }
        guard !snapshot.chunks.isEmpty else {
            AppLog.warn("降级了却没有可重放的副本（这一句一个字节都没收到过？），只能等下一句")
            return
        }
        AppLog.info(
            "从头重放这一句：\(snapshot.chunks.count) 段 / \(snapshot.bytes) 字节"
            + (snapshot.truncated ? "（副本到过 \(UtteranceRecording.byteLimit) 字节上限，尾部有截断）" : "")
        )
        // 账要跟着从头记：不清的话 `scheduled` 会翻倍，收尾那行「实际播出 N 帧
        // / 应播 M 帧」永远对不上，而那一行正是判读「有没有声音」的正主。
        playbackTally.withLock { $0.beginReplay() }
        for chunk in snapshot.chunks { schedule(chunk, on: rig) }
    }

    // ── 通话专用播放引擎（第九轮）────────────────────────

    /// `didActivate` 之后 new 出一台通话专用播放引擎。只在 `queue` 上调。
    ///
    /// **这一步只 new，不 start**：真机上出过声的探针 B，
    /// `prepare()` → `start()` → `scheduleBuffer` → `play()` 是连着做完的四步，
    /// 中间没有一台空转着等音频的引擎。所以启动推迟到第一段报告音频攒够
    /// （`CallPlaybackPrimer.primeMilliseconds` 毫秒）那一刻，和排帧、开播一起做。
    private func makeCallPlaybackEngine() {
        guard callRig == nil else { return }
        guard let engine = CallPlaybackEngine(sampleRate: Self.sampleRate) else {
            AppLog.error("通话专用播放引擎造不出来（8k 单声道格式都建不了），这通电话只能靠兜底出声")
            return
        }
        callRigLock.withLockUnchecked { $0 = engine }
        engine.observeConfigurationChange { [weak self] in
            self?.queue.async { [weak self] in
                self?.reviveCallPlaybackIfStopped(trigger: "通话专用引擎收到配置变化")
            }
        }
        AppLog.info(
            "didActivate：通话专用播放引擎已 new 出来（AVAudioEngine + 一个全新的 "
            + "AVAudioPlayerNode → mainMixer；不采集、不保活、终身不碰 inputNode"
            + "——逐字复刻真机上唯一出过声的探针 B）。prepare→start→scheduleBuffer→play "
            + "要等第一段报告音频攒够 \(CallPlaybackPrimer.primeMilliseconds) 毫秒再连着做完；"
            + "主 rig 这通电话里一根手指都不动它"
        )
    }

    /// 通话结束：停掉并放掉通话这半边的全部东西。**幂等**，三条路都会调到
    /// （`didDeactivate`、`endCallKitCall`、降到最后一手时）。只在 `queue` 上调。
    private func releaseCallPlayback(reason: String) {
        let engine = callRigLock.withLockUnchecked { slot -> CallPlaybackEngine? in
            let held = slot
            slot = nil
            return held
        }
        let file = callFileLock.withLockUnchecked { slot -> CallFilePlayback? in
            let held = slot
            slot = nil
            return held
        }
        if let engine {
            AppLog.info("通话结束（\(reason)），停掉并放掉通话专用播放引擎：\(engine.diagnostics())")
            engine.stop()
        }
        if let file {
            AppLog.info(
                "通话结束（\(reason)），停掉通话内兜底文件播放"
                + "（放完 \(file.segmentsPlayed) 段、硬件走了 \(file.playedFrames) 帧）"
            )
            file.stop()
        }
    }

    /// 通话中，这一段报告音频归通话这半边接。只在 `queue` 上调。
    private func routeToCallPlayback(_ pcm: Data, fromStash: Bool = false) {
        // 兜底一旦上马，后面的音频就跟着它走：那条路是一段接一段往下续播的。
        if let file = callFile {
            file.append(pcm)
            playbackTally.withLock { $0.flushed(pcm.count) }
            return
        }
        guard let engine = callRig else {
            // 通话在「排进队列」和「真的跑到这儿」之间那一小段窗口里结束了。
            // 别把这一帧丢了，退回普通那条路。
            if !fromStash { stashForPlayback(pcm) }
            requestRepair(reason: "通话刚结束，报告音频退回普通播放")
            return
        }
        let now = ProcessInfo.processInfo.systemUptime
        let underrunsBefore = engine.underruns
        let submission = engine.accept(pcm, now: now) { [weak self] frames in
            self?.notePlayedBack(frames: frames)
        }
        if engine.underruns > underrunsBefore {
            noteDownlinkUnderrun(
                path: "通话专用引擎", count: engine.underruns, logDue: engine.underrunLogDue(now: now)
            )
        }
        switch submission {
        case .scheduled(let bytes):
            // `flushed` 而不是 `addScheduled`：攒着没播的那几段之前记在
            // `stashed` 名下，开播这一下要把它们挪过来。没攒过的话 `stashed`
            // 是 0，`flushed` 正好退化成 `addScheduled`，一个函数管两种情形。
            playbackTally.withLock { $0.flushed(bytes) }
        case .held:
            if !fromStash { playbackTally.withLock { $0.addStashed(pcm.count) } }
            if engine.armPrimeDeadline() {
                queue.asyncAfter(deadline: .now() + CallPlaybackPrimer.primeSeconds) { [self] in
                    flushCallPrime(
                        reason: "攒够 \(CallPlaybackPrimer.primeMilliseconds) 毫秒那条死线到了"
                    )
                }
            } else if let cycle = engine.armRebufferDeadline() {
                // 开播之后的抖动缓冲（2026-10-19）：网络慢得攒不够也得到点就放。
                // 同在 `queue` 上，和 `routeToCallPlayback` 不会抢先后。
                queue.asyncAfter(deadline: .now() + CallPlaybackPrimer.holdDeadlineSeconds) { [self] in
                    releaseCallRebuffer(cycle: cycle)
                }
            }
        case .engineDead(let why):
            claimRescueNow(why: why)
        }
    }

    /// 通话专用引擎抖动缓冲那一轮的死线到了（2026-10-19）。只在 `queue` 上调。
    private func releaseCallRebuffer(cycle: Int) {
        guard let engine = callRig else { return }
        let submission = engine.rebufferDeadlinePassed(cycle: cycle) { [weak self] frames in
            self?.notePlayedBack(frames: frames)
        }
        switch submission {
        case .scheduled(let bytes):
            playbackTally.withLock { $0.flushed(bytes) }
        case .held:
            break
        case .engineDead(let why):
            claimRescueNow(why: why)
        }
    }

    /// `say_end`：通话专用引擎这一句封口，攒着的立刻放（2026-10-19）。只在 `queue` 上调。
    ///
    /// 还没开播的话就是以前那一下 `flushCallPrime`——整句还不到 400 毫秒的短句，
    /// 攒着的那点音频等不到死线就没人放它出来。
    private func sealCallPlayback() {
        guard let engine = callRig else { return }
        let submission = engine.seal { [weak self] frames in
            self?.notePlayedBack(frames: frames)
        }
        switch submission {
        case .scheduled(let bytes):
            AppLog.info("通话专用播放引擎：say_end，这一句到此为止，把攒着的 \(bytes) 字节一次排进去")
            playbackTally.withLock { $0.flushed(bytes) }
        case .held:
            break
        case .engineDead(let why):
            claimRescueNow(why: why)
        }
    }
    #endif

    /// 下行播放队列被网络饿空了一次（2026-10-19）。账记进这一句的 `PlaybackTally`
    /// （say_end 那行和整句播完那行会带上次数）；日志按 `logDue` 节流，网络烂的时候
    /// 不至于每秒刷几行。
    private func noteDownlinkUnderrun(path: String, count: Int, logDue: Bool) {
        playbackTally.withLock { $0.noteUnderrun() }
        guard logDue else { return }
        AppLog.warn(
            "下行断供（\(path)）：一句念到一半播放队列被网络饿空了，耳朵里已经有一个缝"
            + "——先攒 \(CallPlaybackPrimer.cushionMilliseconds) 毫秒余量"
            + "（最多等 \(CallPlaybackPrimer.holdDeadlineMilliseconds) 毫秒）再放。"
            + "这句第 \(count) 次；同类日志 \(Int(CallPlaybackPrimer.underrunLogIntervalSeconds)) 秒内只打一条，"
            + "总数看 say_end 那行账"
        )
    }
    #if os(iOS)

    /// 攒着的那点音频别再等了，现在就开播。死线到了、`say_end` 了都会调。
    /// 只在 `queue` 上调。
    private func flushCallPrime(reason: String) {
        guard let engine = callRig else { return }
        let submission = engine.flushPrime { [weak self] frames in
            self?.notePlayedBack(frames: frames)
        }
        switch submission {
        case .scheduled(let bytes):
            AppLog.info("通话专用播放引擎：\(reason)，把攒着的 \(bytes) 字节一次排进去并开播")
            playbackTally.withLock { $0.flushed(bytes) }
        case .held:
            break
        case .engineDead(let why):
            claimRescueNow(why: why)
        }
    }

    /// 通话专用引擎连 `start()` 都失败了：不等看门狗那 1.5 秒，当场走下一级。
    ///
    /// **为什么不能等**：一帧都没排进去的话 `PlaybackTally.scheduledFrames`
    /// 恒为 0，而看门狗看见 0 会判「这一句根本没有音频」然后撤岗——这条路上
    /// 没人来救（见 `CallPlaybackSubmission.engineDead`）。
    private func claimRescueNow(why: String) {
        AppLog.error(
            "通话专用播放引擎起不来（\(why)）——不等看门狗那 "
            + "\(CallPlaybackWatchdog.silenceSeconds) 秒了，当场走通话内兜底文件播放"
        )
        let level = watchdog.withLock { $0.claimRescue() }
        runRescue(level: level, scheduledFrames: 0)
    }

    /// 通话内播放判死之后，走哪一级兜底。只在 `queue` 上调。
    private func runRescue(level: Int, scheduledFrames: Int) {
        let snapshot = recording.withLock { $0 }
        switch CallPlaybackRescuePolicy.next(level: level, haveAudio: !snapshot.chunks.isEmpty) {
        case .filePlayerInCall:
            AppLog.warn(
                "**通话专用播放引擎也哑了**——这台是 didActivate 之后才 new 出来的、"
                + "逐字复刻真机上出过声的探针 B 的那台，不是前几轮那台老引擎"
                + "（\(CallPlaybackWatchdog.silenceSeconds) 秒里排进 \(scheduledFrames) 帧、"
                + "硬件播出 0 帧）；\(callRig?.diagnostics() ?? "引擎已经不在了")"
            )
            startCallFilePlayback(snapshot)
        case .endCallAndReplay:
            degradeToPlainPlayback(scheduledFrames: scheduledFrames)
        case .nothing:
            AppLog.warn(
                "通话内播放没出声，但这一句一个字节都没收到过——没什么可救的，"
                + "去网关日志看那一句的「这句念完 合成字节/发出帧」"
            )
        }
    }

    /// 第一级兜底：通话内改用 WAV + `AVAudioPlayer` 把已收到的整段放出来。
    /// **不挂电话**——用户还在这通电话里，只是起播晚了一点。只在 `queue` 上调。
    private func startCallFilePlayback(_ snapshot: UtteranceRecording) {
        // 复刻 B 的那台已经判死，停掉并放掉，别让两条路的声音叠在一起。
        let dead = callRigLock.withLockUnchecked { slot -> CallPlaybackEngine? in
            let held = slot
            slot = nil
            return held
        }
        dead?.stop()
        var joined = Data()
        joined.reserveCapacity(snapshot.bytes)
        for chunk in snapshot.chunks { joined.append(chunk) }
        AppLog.warn(
            "改走通话内兜底：把已收到的 \(joined.count) 字节写成 WAV 用 AVAudioPlayer 播"
            + "（真机上探针 C 走的就是这条，出过声）"
            + (snapshot.truncated ? "；副本到过上限，尾部有截断" : "")
        )
        let file = CallFilePlayback()
        callFileLock.withLockUnchecked { $0 = file }
        // 账从头记：`scheduled` 记的是刚才排给那台死引擎的，已经对不上了。
        playbackTally.withLock { tally in
            tally.beginReplay()
            tally.flushed(joined.count)
        }
        file.append(joined)
        // 再给它一个死线：这条也哑了才轮到最后一手。
        guard watchdog.withLock({ $0.rearm() }) else { return }
        queue.asyncAfter(deadline: .now() + CallPlaybackWatchdog.silenceSeconds) { [self] in
            checkPlaybackWatchdog()
        }
    }
    #endif

    /// 一次把会话、引擎、攒下的音频、保活静音、tap 全复查一遍。全都幂等。
    ///
    /// **顺序有讲究**：先补播、最后才碰输入。装 tap（以及 `inputNode` 这个
    /// 属性本身）会动音频图，模拟器上实测能把刚起来的引擎又弄停 —— 把
    /// `flushStash()` 排在它后面的话，攒下的问候语正好卡在那一下里，永远补
    /// 不出去。用户等的是声音，先给声音。
    private func repair(reason: String) {
        guard !isIdle else {
            AppLog.info("空闲，不修复音频（\(reason)）——没有租约就不去占扬声器和麦克风")
            return
        }
        activateSession(reason: reason)
        // `playbackWanted` 取「stash 里现在压着东西」这个真值：压着就说明下行
        // 音频已经在等，值得为它先建一个只播放的引擎；没压着就老老实实等录音
        // 权限，别在无权限时把 I/O 单元建出来（那正是 0Hz 的病根）。
        let waiting = stash.withLock { !$0.isEmpty }
        guard ensureEngineRunning(reason: reason, playbackWanted: waiting) else { return }
        flushStash()
        restoreKeepAlive()
        installInputIfPossible()
    }

    /// 从实时线程/主线程排一次修复。同一时刻只排一个。
    private func requestRepair(reason: String) {
        let already = repairPending.withLock { pending -> Bool in
            if pending { return true }
            pending = true
            return false
        }
        guard !already else { return }
        queue.async { [self] in
            repairPending.withLock { $0 = false }
            repair(reason: reason)
        }
    }

    // ── 音频会话（iOS 独有）──────────────────────────────

    /// 配好并激活音频会话。幂等，随便调。
    ///
    /// **为什么是 `.playAndRecord` + `.voiceChat`**：这是一条边说边听的链路，
    /// 得同时开着输入和输出，`.playAndRecord` 是唯一选项。模式选 `.voiceChat`
    /// 是为了白送的 AEC/AGC —— 换成 `.default` 的话，扬声器外放时自己的
    /// TTS 会被自己的麦克风收回去，服务端那边 ASR 会把机器人说的话当成用户
    /// 说的（M1 在 Mac 上撞过一次，那边是靠「未按住不收音频」堵的，手机上
    /// 免提距离近得多，光靠那道闸不够）。代价是 `.voiceChat` 会把采样率
    /// 压到 16k/24k 一档，对我们这条 8k 链路完全无所谓。
    ///
    /// `.defaultToSpeaker` 免得声音只从听筒出（`.playAndRecord` 的默认行为，
    /// 用户会以为没声音）。
    ///
    /// **通话期间它整个是空转的**（第五轮）：`callKitOwnsSession` 为真时第一句
    /// 就 return，一行会话配置都不执行。理由见 `CallKitAudioPolicy.mayTouchSession`
    /// ——在一通活着的 CallKit 通话里 `setCategory` 会把路由拆掉重建，正在播的
    /// 东西当场没了。配置提前到了 `prepareForCallKitCall()`（报来电之前）。
    private func activateSession(reason: String) {
        guard !isIdle else { return }
        #if os(iOS)
        guard CallKitAudioPolicy.mayTouchSession(callKitOwnsSession: callKitOwnsSession) else {
            AppLog.info(
                "会话归 CallKit 管（待接听=\(callKitPending) 通话中=\(callKitActive)），"
                + "「\(reason)」这次一行会话配置都不做"
                + "（不 setCategory、不 setActive、不 override）；"
                + "就绪=\(sessionActive) 当时 \(sessionSnapshot())"
            )
            return
        }
        guard configureSessionCategory(reason: reason) else {
            sessionActive = false
            return
        }
        // setActive(true) 重复调是幂等的；**任何地方都不许 setActive(false)**，
        // 那一下会连带停掉引擎，而没人负责再把它拉起来。
        guard mutateSession("setActive(true)", reason: reason, {
            try AVAudioSession.sharedInstance().setActive(true)
        }) else {
            sessionActive = false
            return
        }
        if !sessionActive {
            sessionActive = true
            let session = AVAudioSession.sharedInstance()
            AppLog.info(
                "AVAudioSession 就绪（\(reason)）：\(appliedSessionProfile().rawValue)档，"
                + "硬件采样率 \(Int(session.sampleRate))Hz，输入通道 \(session.inputNumberOfChannels)"
            )
        }
        #else
        _ = reason
        // macOS 上没有 AVAudioSession，会话这个概念恒为就绪。写死成 true 是为了
        // 让 `EngineLifecyclePolicy.birth` 那道 `sessionActive` 闸在两个平台上
        // 是同一套判断，不用在策略里再分叉一次。
        sessionActive = true
        #endif
    }

    #if os(iOS)
    /// 播报默认走**扬声器外放**，不走听筒。
    ///
    /// **为什么**：这条链路的播报是「念给用户听」，不是打电话——用户十有八九
    /// 没把手机贴在耳朵上，从听筒出来的话音量小得像没声音。而
    /// `.playAndRecord` 在 CallKit 通话里默认就是听筒（`.defaultToSpeaker`
    /// 这个 option 在通话场景下不作数，系统会按「电话」来选路由）。
    ///
    /// **想改回听筒**：把这个常量改成 `false`，路由就交回系统默认
    /// （通话里 = 听筒，插耳机/连蓝牙时仍旧跟着走）。不要改成
    /// `overrideOutputAudioPort(.none)` 之外的别的值——`.none` 就是"别 override"
    /// 的意思，而这里我们连调都不调，语义更干净。
    private static let callKitPrefersSpeaker = true

    /// `didActivate` 之后把输出路由定下来，并把**实际生效**的路由打进日志。
    ///
    /// **必须在 didActivate 之后调**：会话还没被系统激活时 override 是无效的
    /// （不报错，就是不生效），而"设了但没生效"和"设了也没用"在日志上长得
    /// 一样。所以这里设完立刻把 `currentRoute.outputs` 读回来打出去——
    /// 那才是系统真正在用的那条路。
    ///
    /// **戴着耳机就不 override**（2026-10-06）：以前这里无条件
    /// `overrideOutputAudioPort(.speaker)`，`.playAndRecord` 下这一下连输出带麦克风
    /// 一起从蓝牙耳机拽回机身（真机 12:10:17：之前 `BluetoothHFP:Bose QC Headphones`、
    /// 之后 `Speaker:扬声器`）。现在有耳机就交给系统（CallKit 自己会走耳机），
    /// 没耳机才外放。规矩见 `AudioRoutePolicy`。
    private func applyCallKitOutputRoute() {
        callUserChoseOutput = false
        // 接通那一刻系统自己定路由，也可能带出 `.override` 通知——那不是用户手选。
        // 把这一刻也记成「我们的」，`ownOverrideWindow` 内来的 `.override` 一律不算用户的。
        lastOwnOverrideAt = ProcessInfo.processInfo.systemUptime
        let route = routeSnapshot()
        guard AudioRoutePolicy.forceSpeakerOnActivation(route: route, prefersSpeaker: Self.callKitPrefersSpeaker) else {
            AppLog.info(
                Self.callKitPrefersSpeaker
                    ? "有耳机连着（\(routeDiagnostics())），这通电话的播报和麦克风交给系统走耳机，不 override 到扬声器"
                    : "输出路由交给系统默认（callKitPrefersSpeaker=false）：\(outputDiagnostics())"
            )
            return
        }
        // **这是整通电话里唯一一次主动碰会话的地方**（耳机断开时把外放补回来那一下
        // 除外，见 `handleCallRouteChange`）：系统刚把会话交过来、路由正要定下来，
        // 这一下苹果是认的。
        overrideToSpeaker(reason: "didActivate 定路由（没耳机，外放）")
    }

    /// 降级之后自己把输出定到扬声器。
    ///
    /// 和 `applyCallKitOutputRoute()` 是同一个系统调用，但语境相反：那一次是
    /// 「CallKit 刚把会话交给我们」，这一次是「通话已经结束、会话回到我们手上」。
    /// 分成两个函数是为了让日志里的 `来路=` 分得清是哪一条路干的。戴着耳机时不动。
    private func forceOutputToSpeaker(reason: String) {
        guard AudioRoutePolicy.forceSpeakerOutsideCall(
            route: routeSnapshot(), prefersSpeaker: Self.callKitPrefersSpeaker
        ) else { return }
        overrideToSpeaker(reason: reason)
    }

    /// `overrideOutputAudioPort(.speaker)` 的唯一出口：记下「这是我们 override 的」，
    /// 好把随后那条 `.override` 路由通知和用户在系统界面里手选分开。
    private func overrideToSpeaker(reason: String) {
        lastOwnOverrideAt = ProcessInfo.processInfo.systemUptime
        mutateSession("overrideOutputAudioPort(.speaker)", reason: reason) {
            try AVAudioSession.sharedInstance().overrideOutputAudioPort(.speaker)
        }
    }

    /// 此刻的路由，翻成 `AudioRoutePolicy` 认的样子。
    private func routeSnapshot() -> AudioRouteSnapshot {
        let session = AVAudioSession.sharedInstance()
        func kinds(_ ports: [AVAudioSessionPortDescription]) -> [AudioPortKind] {
            ports.map { AudioPortKind(rawPortType: $0.portType.rawValue) }
        }
        return AudioRouteSnapshot(
            outputs: kinds(session.currentRoute.outputs),
            inputs: kinds(session.currentRoute.inputs),
            availableInputs: kinds(session.availableInputs ?? [])
        )
    }

    /// 输入输出一起，一行，给路由相关的日志用。
    private func routeDiagnostics() -> String {
        let session = AVAudioSession.sharedInstance()
        func names(_ ports: [AVAudioSessionPortDescription]) -> String {
            ports.isEmpty ? "空" : ports.map { "\($0.portType.rawValue):\($0.portName)" }.joined(separator: "+")
        }
        return "outputs=[\(names(session.currentRoute.outputs))] inputs=[\(names(session.currentRoute.inputs))]"
            + " availableInputs=[\(names(session.availableInputs ?? []))]"
    }

    /// 给界面看的当前输出：「🎧 Bose QC Headphones」「扬声器」「听筒」。任何线程都能调。
    var currentRouteLabel: String {
        let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
        return AudioRoutePolicy.label(outputs: outputs.map {
            (kind: AudioPortKind(rawPortType: $0.portType.rawValue), name: $0.portName)
        })
    }

    /// 会话选项。
    ///
    /// - `.defaultToSpeaker`：没耳机时别从听筒出（通话外）；有耳机时它不作数，照样走耳机。
    /// - `.allowBluetooth`：蓝牙 HFP——通话里麦克风和耳机都走蓝牙，靠的就是它。
    /// - `.allowBluetoothA2DP`（2026-10-06 加）：只有 A2DP 的蓝牙音箱 / 耳机也能出声；
    ///   两个都给时系统优先 HFP（要录音），不会因此把麦克风丢在机身上。
    static let sessionOptions: AVAudioSession.CategoryOptions = [
        .defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP,
    ]

    /// 账本此刻要的会话档（要麦克风 / 通话 = voice；只念一句 = speech；只有值班静音 = silent）。
    private func appliedSessionProfile() -> AudioSessionProfile {
        let now = ProcessInfo.processInfo.systemUptime
        return ownership.withLock { $0.profile(now: now) }
    }

    /// 每一档对应的 category / mode / options。
    ///
    /// **speech 档**：`.playback` 没有输入端（没有橙点）、蓝牙耳机留在 A2DP；`.duckOthers` 把
    /// 别人的音乐压低，`.interruptSpokenAudioAndMixWithOthers` 把播客 / 有声书暂停——放掉会话时
    /// 带 `notifyOthersOnDeactivation`，它们接着放。
    /// **silent 档**：`.mixWithOthers`，静音循环不该打断任何人。
    static func sessionConfig(
        for profile: AudioSessionProfile
    ) -> (category: AVAudioSession.Category, mode: AVAudioSession.Mode, options: AVAudioSession.CategoryOptions) {
        switch profile {
        case .voice:
            return (.playAndRecord, .voiceChat, sessionOptions)
        case .speech:
            return (.playback, .spokenAudio, [.duckOthers, .interruptSpokenAudioAndMixWithOthers])
        case .silent:
            return (.playback, .default, [.mixWithOthers])
        }
    }

    /// 把 category/mode 配成账本要的那一档。已经是对的就一个字都不打。
    @discardableResult
    private func configureSessionCategory(reason: String) -> Bool {
        let session = AVAudioSession.sharedInstance()
        let profile = appliedSessionProfile()
        let config = Self.sessionConfig(for: profile)
        // **options 也要比**（2026-10-06）：以前只比 category/mode，选项改了也不会生效。
        guard session.category != config.category || session.mode != config.mode
            || session.categoryOptions != config.options
        else { return true }
        return mutateSession(
            "setCategory(\(profile.rawValue)档：\(config.category.rawValue)/\(config.mode.rawValue)/\(config.options.rawValue))",
            reason: reason
        ) {
            try session.setCategory(config.category, mode: config.mode, options: config.options)
        }
    }

    /// **动 `AVAudioSession` 的唯一出口**，每一次都留账。
    ///
    /// 第五轮加的，为的是把一个猜了一整轮的问题变成日志里一眼可查的事实。
    /// 上一轮那行「会话归 CallKit 管…只配 category 不自己激活」是**无条件打
    /// 的**——不管上面 `setCategory` 那个 `if` 到底进没进去，它都照打一行。
    /// 于是「通话期间我们还在改 category 吗」翻遍整份真机日志也答不出来。
    ///
    /// 现在的规矩：谁（`来路=`）、动的哪一项、当时 pending/active 是什么、
    /// 动之前和之后会话长什么样，全写进一行；**没动就一个字都不打**。
    /// 下一轮日志里搜「动了音频会话」，通话期间要是一条都搜不到，这条假设
    /// 就算彻底排除了。
    @discardableResult
    private func mutateSession(
        _ what: String, reason: String, _ body: () throws -> Void
    ) -> Bool {
        let before = sessionSnapshot()
        do {
            try body()
        } catch {
            AppLog.error(
                "动音频会话失败：\(what)（来路=\(reason) 待接听=\(callKitPending) "
                + "通话中=\(callKitActive)）：\(error.localizedDescription)；当时 \(before)"
            )
            return false
        }
        AppLog.info(
            "动了音频会话：\(what)（来路=\(reason) 待接听=\(callKitPending) "
            + "通话中=\(callKitActive)）；之前 \(before)；之后 \(sessionSnapshot())"
        )
        return true
    }

    /// 会话此刻长什么样。`mutateSession` 前后各打一份，路由被谁拆了一眼看得出。
    private func sessionSnapshot() -> String {
        let session = AVAudioSession.sharedInstance()
        return "category=\(session.category.rawValue) mode=\(session.mode.rawValue) "
            + outputDiagnostics()
    }

    /// 输出侧的系统真值。**音量也要打**：`outputVolume` 是 0 的时候，
    /// 音频链路一切正常也照样一个字听不见，而这在日志上原来完全看不出来。
    private func outputDiagnostics() -> String {
        let session = AVAudioSession.sharedInstance()
        let outputs = session.currentRoute.outputs
        let described = outputs.isEmpty
            ? "空"
            : outputs.map { "\($0.portType.rawValue):\($0.portName)" }.joined(separator: "+")
        return "currentRoute.outputs=[\(described)]"
            + " 系统音量=\(String(format: "%.2f", session.outputVolume))"
            + " 会话采样率=\(Int(session.sampleRate))Hz"
    }
    #endif

    /// **会话级**的那几条通知：系统会在背后停掉引擎/收走会话，这是唯一的知情
    /// 渠道。`object: nil`，跟具体哪个引擎实例无关，所以整个进程只注册一次。
    ///
    /// **为什么和引擎级的拆开**：以前一个 `observing` 布尔管着两类通知。引擎
    /// 实例一换，按 object 注册的那条要重新注册，可布尔已经是 true 了——重配
    /// 通知从此再也收不到（那是重装 tap 的唯一时机）；反过来若为了新实例把布尔
    /// 清掉，会话级那三条就被重复注册，一条通知触发好几次 `repair`。账要分两笔
    /// 记，见 `AudioObserverLedger`。
    private func installSessionObserversIfNeeded() {
        guard observers.claimSessionObservers() else { return }
        #if os(iOS)
        let center = NotificationCenter.default
        center.addObserver(
            forName: AVAudioSession.interruptionNotification, object: nil, queue: nil
        ) { [weak self] note in
            self?.handleInterruption(note)
        }
        center.addObserver(
            forName: AVAudioSession.routeChangeNotification, object: nil, queue: nil
        ) { [weak self] note in
            self?.handleRouteChange(note)
        }
        // 媒体服务复位：整个音频栈被系统重启了，会话和引擎都得重来。
        center.addObserver(
            forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: nil
        ) { [weak self] _ in
            self?.handleMediaServicesReset()
        }
        #endif
    }

    /// **引擎级**的那一条：`AVAudioEngineConfigurationChange` 是按 object 注册的
    /// （`object: rig.engine`），换设备、换采样率之后引擎的图会被重建，
    /// **tap 会失效**（拿不到回调，也不报错），这条通知是重装 tap 的唯一时机。
    ///
    /// 实例一换就得重新注册，并且先把上一代摘掉——不摘既是观察者泄漏，也会让
    /// 一条通知被处理两次。
    private func installEngineObserver(for rig: Rig) {
        switch observers.claimEngineObservers(generation: rig.generation) {
        case .alreadyInstalled:
            return
        case .replace(let previous):
            AppLog.info("引擎换代（第 \(previous) 代 → 第 \(rig.generation) 代），重配通知跟着换注册")
            removeEngineObserverToken()
        case .install:
            break
        }
        engineObserverToken = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: rig.engine, queue: nil
        ) { [weak self] _ in
            self?.handleConfigurationChange()
        }
    }

    /// 丢掉当前实例时把它那条订阅一起摘了。
    private func removeEngineObserver() {
        removeEngineObserverToken()
        observers.forgetEngineObservers()
    }

    private func removeEngineObserverToken() {
        guard let token = engineObserverToken else { return }
        NotificationCenter.default.removeObserver(token)
        engineObserverToken = nil
    }

    private func handleConfigurationChange() {
        queue.async { [self] in
            // 通话期间只记账不动手（第五轮）：这条通知本身多半就是 CallKit
            // 换路由带出来的，跟着去重装 tap / 换实例就是自己把正在播的拆了。
            guard CallKitAudioPolicy.mayReshapeGraph(
                callKitActive: callKitActive, isDidActivate: false
            ) else {
                AppLog.info("引擎重配（在跑=\(isEngineRunning)），但通话中——只记一笔，不动音频图")
                return
            }
            // **先问路，再决定读不读格式**（第六轮改的顺序）：兜底那条不挂在
            // 引擎上，引擎怎么重配都跟它没关系。以前这里是无条件先
            // `currentInputFormat()` 再看 `captureRoute`——当前这台引擎一旦
            // 是纯播放引擎，那一句会被 `inputNodeIfAllowed` 拦下并留一行
            // error（DEBUG 下还会 assert），而这条重配通知在兜底模式下几乎
            // 每次路由抖动都会来一趟，天天触发这道保险毫无必要。
            //
            // **判据是「能不能碰引擎输入」，不只是 `captureRoute`**（2026-09-28）：
            // 兜底断流重起失败、或连着重起放弃之后，`captureRoute` 会停在
            // `.audioEngine`，手上却还是纯播放引擎——光看路由就又读进它的
            // `inputNode` 了。
            if !EngineInputAccessPolicy.mayTouchEngineInput(
                rigIsPure: rig?.neverTouchInput ?? false, captureRoute: captureRoute
            ) {
                // 碰它只会把一条正在好好收音的路拆掉（或者读一台纯播放引擎的 inputNode）。
                AppLog.info(
                    "引擎重配（在跑=\(isEngineRunning)），采集不在引擎上"
                    + "（路=\(captureRoute) 纯播放=\(rig?.neverTouchInput ?? false)），不读输入格式"
                )
            } else {
                let now = currentInputFormat()
                // 只在输入格式真的变了时才重装 tap。无条件重装的话，重装本身
                // （stop/start 引擎）又可能触发一条重配通知，转成死循环。
                if let old = installedInputFormat,
                   now.sampleRate > 0,
                   now.sampleRate != old.sampleRate || now.channelCount != old.channelCount {
                    AppLog.warn(
                        "引擎重配：输入格式 \(Int(old.sampleRate))Hz → \(Int(now.sampleRate))Hz，重装 tap"
                    )
                    dropInput()
                } else {
                    AppLog.info("引擎重配（在跑=\(isEngineRunning)），复查一遍")
                }
            }
            resetInputRetry()
            repair(reason: "引擎重配")
        }
    }

    #if os(iOS)
    private func handleInterruption(_ note: Notification) {
        guard let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw)
        else { return }
        switch type {
        case .began:
            AppLog.warn("音频会话被打断（来电/别的 App 抢了音频），引擎多半已经被系统停了")
            queue.async { [self] in sessionActive = false }
        case .ended:
            let raw = note.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            let shouldResume = AVAudioSession.InterruptionOptions(rawValue: raw).contains(.shouldResume)
            // **不管 shouldResume 是什么都要恢复**：那个标记说的是「系统觉得
            // 你该不该自动续播」，而我们要的是这条链路一直活着——不恢复的话
            // 从此再没有任何东西会把引擎拉起来。
            AppLog.info("打断结束（shouldResume=\(shouldResume)），重新激活会话并拉起引擎")
            queue.async { [self] in
                sessionActive = false
                resetInputRetry()
                repair(reason: "打断结束")
            }
        @unknown default:
            break
        }
    }

    private func handleRouteChange(_ note: Notification) {
        let raw = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt ?? 0
        let reason = AVAudioSession.RouteChangeReason(rawValue: raw) ?? .unknown
        queue.async { [self] in
            AppLog.info("音频路由变了（reason=\(raw)，引擎在跑=\(isEngineRunning)）：\(routeDiagnostics())")
            onRouteChanged?(currentRouteLabel)
            // 通话期间不动音频图、不动会话配置（第五轮）。CallKit 接听那一下必然带出
            // 一条路由变化，上一轮就是从这里进 `repair()` → 起了一个绑错 I/O 的引擎。
            // 只做不碰主 rig 的那几件事（2026-10-06，见 `handleCallRouteChange`）。
            guard CallKitAudioPolicy.mayReshapeGraph(
                callKitActive: callKitActive, isDidActivate: false
            ) else {
                handleCallRouteChange(rawReason: raw)
                return
            }
            // 插拔耳机/蓝牙这两种是真的换了输入设备，tap 得重装。
            // `.categoryChange` 和 `.routeConfigurationChange` 不碰 —— 我们
            // 自己 setCategory 就会触发它们，跟着重装会打转。
            if reason == .newDeviceAvailable || reason == .oldDeviceUnavailable {
                dropInput()
                // 换了设备就是新的希望：兜底采集上一轮停了手的话，这一轮从头再来。
                captureRestartsInARow = 0
                captureGaveUp = false
            }
            resetInputRetry()
            repair(reason: "路由变化")
        }
    }

    /// 通话中路由变了（连上 / 断开耳机、用户在系统通话界面里手选输出）。只在 `queue` 上调。
    ///
    /// 守着通话里的铁律：**不碰主 rig 的音频图、不 setCategory / setActive**。能做的只有：
    /// - 兜底采集拆了重起，接上新的输入设备（`AVCaptureSession` 不在音频图上，
    ///   `automaticallyConfiguresApplicationAudioSession = false`，跟着会话路由走）；
    /// - 通话专用播放引擎被系统停了就 start + play（不换实例、不重连节点）；
    /// - 耳机断开、掉回听筒时把外放补回来（用户手选过输出就不动）。
    private func handleCallRouteChange(rawReason: UInt) {
        let kind = AudioRouteChangeKind(rawReason: rawReason)
        let now = ProcessInfo.processInfo.systemUptime
        let ours = AudioRoutePolicy.overrideIsOurs(sinceOwnOverride: lastOwnOverrideAt.map { now - $0 })
        let reaction = AudioRoutePolicy.onCallRouteChange(
            kind: kind, route: routeSnapshot(), prefersSpeaker: Self.callKitPrefersSpeaker,
            userChoseOutput: callUserChoseOutput, overrideIsOurs: ours
        )
        AppLog.info(
            "通话中路由变了（\(kind)\(kind == .override ? (ours ? "，我们自己 override 的" : "，用户在系统界面里手选的") : "")）："
            + "重起采集=\(reaction.restartCapture) 补外放=\(reaction.reapplySpeaker)"
            + " 用户手选过=\(callUserChoseOutput || reaction.userChoseOutput)；不动主 rig、不动会话配置；\(sessionSnapshot())"
        )
        if reaction.userChoseOutput { callUserChoseOutput = true }
        if reaction.reapplySpeaker {
            overrideToSpeaker(reason: "通话中耳机断开，掉回了听筒——补回外放")
        }
        if reaction.restartCapture, captureRoute == .captureSession || engineInputHopeless {
            // 换设备是新的希望：上一轮的账清零，再给满两档。
            captureRestartsInARow = 0
            captureGaveUp = false
            reviveCaptureInCall(reason: "通话中换了音频设备，兜底采集接上新的输入")
        }
        if reaction.reviveCallPlayback { reviveCallPlaybackIfStopped(trigger: "通话中路由变化") }
    }

    /// 通话专用播放引擎被系统停了（换路由、配置变化）就拉起来。只在 `queue` 上调。
    private func reviveCallPlaybackIfStopped(trigger: String) {
        guard let engine = callRig, let result = engine.reviveIfStopped() else { return }
        AppLog.info("通话专用播放引擎被系统停了（\(trigger)），\(result)；\(engine.diagnostics())")
    }

    private func handleMediaServicesReset() {
        queue.async { [self] in
            AppLog.warn("媒体服务被系统复位，音频会话和引擎全部重来")
            sessionActive = false
            dropInput()
            // 整个音频栈刚被系统重启过，`inputNode` 那颗 0Hz 钉子有可能跟着
            // 没了。这是唯一值得推翻「引擎输入没救了」这个结论的时机，
            // 给正路再来一次机会（不行的话 5 秒后照样落回兜底）。
            engineInputHopeless = false
            // 旧实例是挂在已经死掉的音频栈上的，留着只会一直起不来。
            rebuildEngine(reason: "媒体服务复位")
            repair(reason: "媒体服务复位")
        }
    }

    /// 一秒静音，循环播。缓冲区全是 0，混进去听不见，但对系统来说这个 App
    /// 「正在播放音频」，于是不被挂起。
    private func scheduleSilence() {
        guard let rig else { return }
        let frames = AVAudioFrameCount(Self.sampleRate)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: frames) else { return }
        buffer.frameLength = frames
        if let channel = buffer.floatChannelData?[0] {
            channel.update(repeating: 0, count: Int(frames))
        }
        rig.keepAlivePlayer.scheduleBuffer(buffer, at: nil, options: .loops)
        rig.keepAlivePlayer.play()
    }
    #endif

    /// 引擎重启之后静音节点是停的，值班开着就得重新挂上 —— 否则「值班中」
    /// 是假的，退后台照样被回收。
    private func restoreKeepAlive() {
        #if os(iOS)
        // 上架包里没有值班（`setKeepAlive` 那道闸），这里也直接不走，静音那段代码就进不了上架包。
        guard DutyAvailability.isOffered(isStore: BuildFlavor.isStore),
              keepingAlive.withLock({ $0 }), let rig, rig.engine.isRunning,
              !rig.keepAlivePlayer.isPlaying
        else { return }
        scheduleSilence()
        AppLog.info("引擎重启后把值班静音重新挂上")
        #endif
    }

    // ── 麦克风 ──────────────────────────────────────────

    /// 只问授权，**不碰音频图**。真正装 tap 是 `startInput()` 的事。
    ///
    /// 拆开是因为这两件事的时机不同：授权弹窗越早越好（用户按住说话时才弹，
    /// 那一句必丢），而改音频图越晚越好（会打断正在播的音频）。
    private func requestMicrophoneAccess() {
        switch Self.microphoneAuthorization {
        case .authorized:
            break
        case .notDetermined:
            AppLog.info("麦克风未授权，弹窗询问中（用户点掉之前采集这半边不启动）")
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                AppLog.info("麦克风权限：\(granted ? "已授权" : "被拒绝")")
                guard granted, let self else { return }
                // 用户可能是在会话页里才点的「允许」，那就现在把 tap 补上。
                // 顺便复查引擎：弹窗期间会话经常被打断一次。
                self.queue.async { self.handleRecordPermissionGranted() }
            }
        default:
            AppLog.warn("麦克风被拒或受限，只做播放。到「设置 → 隐私与安全性 → 麦克风」里打开")
        }
    }

    /// 录音权限刚到手。**这一刻是首装那次能不能拿到真实输入格式的唯一分水岭。**
    ///
    /// 见 `EngineLifecyclePolicy.onRecordPermissionGranted`：
    ///
    /// - 引擎还没建 → 现在建，I/O 单元第一次就长在一个允许录音的会话上；
    /// - 引擎是「只播放」那种（权限还没下来时为了播问候语先建的）→ **整个换掉**，
    ///   它的输入侧已经被钉死了，怎么重读都是 0Hz；
    /// - 引擎本来就带权限 → 什么都不动。
    private func handleRecordPermissionGranted() {
        let existing = rig
        switch EngineLifecyclePolicy.onRecordPermissionGranted(
            engineExists: existing != nil,
            bornWithoutRecordPermission: existing?.bornWithoutRecordPermission ?? false
        ) {
        case .create:
            AppLog.info("录音权限到手，现在才第一次建引擎——I/O 单元这才有机会拿到真实的输入格式")
            ensureEngineRunning(reason: "麦克风刚授权", playbackWanted: true)
        case .rebuild:
            AppLog.warn("之前那个引擎是在没有录音权限时建的（只为播放），输入侧已经钉死，整个换掉")
            rebuildEngine(reason: "麦克风刚授权")
        case .keep:
            break
        }
        resetInputRetry()
        repair(reason: "麦克风刚授权")
    }

    /// 三个条件都满足才动音频图：有人要采集、还没装过、权限拿到了。
    /// 从 `startInput()`、授权回调、以及每次 `repair()` 进来。
    ///
    /// 一轮的形状（M7 第三轮改）：
    ///
    /// - 第 1、2 次：便宜地重读格式（「会话刚激活还没落定」那种等一下就好）；
    /// - 第 3、7 次：**整个换一个 `AVAudioEngine` 实例**再读——`reset()` 拆不掉
    ///   I/O 单元，换实例是唯一能让 `inputNode` 重新向系统要格式的办法；
    /// - 换两次还是 0Hz：**绕开 `AVAudioEngine` 采集**，改走 `AVCaptureSession`
    ///   （iOS）。上层完全无感。
    private func installInputIfPossible() {
        guard wantsInput.withLock({ $0 }), !hasInput.withLock({ $0 }) else { return }
        // 已经排了重试、或者这一轮已经试到底了，就别再进来烧机会。
        guard !inputRetryScheduled, !inputGaveUp else { return }
        #if DEBUG
        if let path = Self.fakeMicPath, !path.isEmpty {
            startFakeMic(path: path)
            return
        }
        #endif
        // **通话期间绝不装 tap**（第五轮）。装 tap 要 `stop()`+`start()` 引擎，
        // 0Hz 的机器上还会一路走到 `rebuildEngine()` 整个换掉实例——换掉那一瞬
        // 间，播放节点上排着的整句播报跟着旧实例一起消失，而账本上 `scheduled`
        // 早就记满了。「字节全排进队列却一声不响」的形状正是这个。麦克风等收
        // 线之后再装：这通电话是来听播报的，不是来说话的。
        #if os(iOS)
        // 纯播放引擎在役时采集只走 `AVCaptureSession`，它不在音频图上：通话中照样
        // 能起（2026-09-30 问题 4，以前这里一刀切，通话里采集死了就再没人起）。
        // 响铃中不起（麦克风归系统来电）。
        let installPlan = EngineInputAccessPolicy.plan(
            rigIsPure: rig?.neverTouchInput ?? false, engineInputHopeless: engineInputHopeless
        )
        guard CaptureRecoveryPolicy.mayInstallInput(plan: installPlan, phase: callCapturePhase) else {
            if callCapturePhase == .ringing {
                AppLog.info("响铃中，先不装麦克风——麦克风归系统来电，接通后再装")
            } else {
                AppLog.info("通话中（\(callKitActive)），先不装麦克风 tap——动音频图会把正在播的这一句拆掉")
            }
            return
        }
        #else
        guard CallKitAudioPolicy.mayReshapeGraph(
            callKitActive: callKitActive, isDidActivate: false
        ) else {
            AppLog.info("通话中（\(callKitActive)），先不装麦克风 tap——动音频图会把正在播的这一句拆掉")
            return
        }
        #endif
        guard Self.microphoneAuthorization == .authorized else {
            AppLog.warn("麦克风还没授权，这次进会话只能听不能说")
            return
        }
        // 取格式之前必须先确保会话活着：不活着时它给的是 0Hz。
        activateSession(reason: "装麦克风前")

        #if os(iOS)
        switch EngineInputAccessPolicy.plan(
            rigIsPure: rig?.neverTouchInput ?? false, engineInputHopeless: engineInputHopeless
        ) {
        case .captureSessionOnly:
            // **纯播放引擎在役：采集只剩兜底这一条路**（2026-09-28，真机 DEBUG
            // 撞上 `inputNodeIfAllowed` 那道 assert 定的案，见
            // `EngineInputAccessPolicy`）。以前这里和下面那个分支是同一段：兜底
            // 起不来就把 `engineInputHopeless` 清掉、掉进正路读
            // `currentInputFormat()`——手上是纯播放引擎，读的正是它的 `inputNode`。
            // 兜底断流重起失败 / 连着重起放弃之后，回前台、按住说话、任何一次
            // `repair()` 都会走到这儿。
            if captureGaveUp {
                // 断流连着重起 5 次都没用，已经停手了；只有用户按下/点「重试」
                // （`startInput()` 清掉这个标记）才再来。`repair()` 那几条路
                // 不许绕过这个限速。
                AppLog.info("兜底采集上一轮已停手，这次不自动重起（等按住说话或点「重试」）")
                return
            }
            if startCaptureSessionFallback(reason: "纯播放引擎在役，采集只走 AVCaptureSession") { return }
            inputGaveUp = true
            AppLog.warn(
                "兜底采集这次起不来，而播放是纯播放引擎（第 \(rigGeneration) 代）——"
                + "不回退引擎 tap、不读 inputNode；这一轮先只做播放，"
                + "按住说话 / 点「重试」/ 回前台 / 换路由会再试兜底。" + captureDiagnostics()
            )
            return
        case .captureSessionThenEngine:
            // 上一轮已经判过死刑了，别再从头烧 5 秒重试走同一条死路。
            if startCaptureSessionFallback(reason: "上一轮已认定引擎输入拿不到") { return }
            // 兜底也起不来（没有采集设备之类），而手上这台不是纯播放引擎，
            // 那就退回去正常走一遍重试。
            engineInputHopeless = false
        case .engine:
            break
        }
        #endif

        if InputFormatPolicy.shouldRebuildEngineInstance(beforeAttempt: inputAttempt) {
            rebuildsDone += 1
            rebuildEngine(
                reason: "输入格式钉在 0Hz，第 \(rebuildsDone)/\(CaptureRoutePolicy.rebuildsBeforeFallback) 次换实例"
            )
        } else {
            ensureEngineRunning(reason: "装麦克风前复查")
        }

        let format = currentInputFormat()
        switch InputFormatPolicy.check(
            sampleRate: format.sampleRate, channelCount: format.channelCount, attempt: inputAttempt
        ) {
        case .usable:
            inputAttempt = 0
            rebuildsDone = 0
            installInput(format: format)
        case .retry(let attempt):
            inputAttempt = attempt
            #if os(iOS)
            // 换过两次实例还是这个样子，就不是「再等等」能救的了。别把剩下的
            // 三次重试也烧完——用户多等 1.5 秒只是为了听同一个坏消息。
            if CaptureRoutePolicy.shouldFallBack(rebuildsDone: rebuildsDone, formatUsable: false) {
                AppLog.warn(
                    "换了 \(rebuildsDone) 次实例，输入格式还是 \(describe(format))，"
                    + "AVAudioEngine 这条路认输；" + inputDiagnostics()
                )
                if startCaptureSessionFallback(reason: "换实例两次仍是 0Hz") {
                    inputAttempt = 0
                    rebuildsDone = 0
                    return
                }
            }
            #endif
            inputRetryScheduled = true
            // **每一轮都把诊断值打出来**：没有它们，「格式 0Hz」这四个字
            // 在真机日志里说明不了任何事，上一轮就是这么卡住的。看法见
            // `inputDiagnostics()` 上的注释。
            AppLog.warn(
                "输入格式还是 \(describe(format))，0.5 秒后第 \(attempt)/\(InputFormatPolicy.maxAttempts) 次重试；"
                + inputDiagnostics()
            )
            queue.asyncAfter(deadline: .now() + 0.5) { [self] in
                // 不重置 `sessionActive`：`activateSession()` 本来每次都会
                // 再 `setActive(true)` 一遍，重置只会让「就绪」那行日志跟着
                // 重试刷五遍。
                inputRetryScheduled = false
                installInputIfPossible()
            }
        case .giveUp:
            inputAttempt = 0
            rebuildsDone = 0
            #if os(iOS)
            // 走到这里通常说明连兜底都没试过（比如格式一直是 0 通道）。
            // 放弃之前再给兜底一次机会——这条路不依赖 inputNode。
            if startCaptureSessionFallback(reason: "重试用尽") { return }
            #endif
            inputGaveUp = true
            AppLog.warn(
                "这一轮没能装上麦克风（格式 \(describe(format))），只做播放；"
                + "再按一次「按住说话」或点横幅上的「重试」会重开一轮。"
                + inputDiagnostics()
            )
        }
    }

    /// 当前的输入格式。拿不到就给一个 0Hz 的空格式，交给上面那套重试。
    ///
    /// **不能随便碰 `engine.inputNode`**：会话还不允许录音的时候，光是读这个
    /// 属性就会重配音频图，把刚起来的引擎又弄停（模拟器上实测，日志里是一串
    /// 「音频引擎已启动」刷屏）。所以先问会话的 category 答不答应。
    ///
    /// **这里刻意不再拿 `session.isInputAvailable` 当闸**：它为假时我们直接
    /// 返回一个自己造的 0Hz，连 `inputNode` 都不碰——于是日志里的「0Hz」到底
    /// 是引擎给的还是我们自己编的，事后分不出来，而这正是上一轮排查绕远路的
    /// 原因。现在它只作为诊断值打进日志（见 `inputDiagnostics()`）。
    ///
    /// **`inputFormat` 和 `outputFormat` 都要读**（M7 第三轮补的）：
    /// `inputNode` 这两个格式**可以不一致**——前者是硬件那一侧、后者是节点吐给
    /// 图的那一侧，实际存在「inputFormat 是 0Hz 而 outputFormat 正常」的机器。
    /// tap 装的其实是 bus 0 的输出，所以 outputFormat 可用时直接拿它装，
    /// 不必等重试。两个都打进日志，下次一眼看得出是哪一侧坏的。
    ///
    /// **换实例不在这里做**了。以前这里有个 `rebuildIfZero`，做的是
    /// `stop()` + `reset()`，第三轮日志证明那没用（对象地址纹丝不动）。现在
    /// 换实例由 `installInputIfPossible()` 按 `shouldRebuildEngineInstance`
    /// 调 `rebuildEngine()` 完成，这个函数回归成一个纯粹的「读」。
    private func currentInputFormat() -> AVAudioFormat {
        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        guard session.category == .playAndRecord || session.category == .record else {
            AppLog.warn("音频会话的 category 是 \(session.category.rawValue)，不允许录音，先不碰 inputNode")
            return zeroFormat
        }
        #endif
        guard let rig else {
            AppLog.info("引擎还没建出来，这次不读输入格式")
            return zeroFormat
        }
        // 正常情况下走不到这儿——`installInputIfPossible()` 一看见
        // `engineInputHopeless` 就直接绕去兜底，压根不会调这个函数。留着这道
        // 闸是给万一有新代码漏掉那道检查的兜底：纯播放引擎宁可给个假 0Hz，
        // 也不能真的去碰 `inputNode`。
        guard let input = rig.inputNodeIfAllowed(context: "currentInputFormat") else {
            return zeroFormat
        }
        let inFormat = input.inputFormat(forBus: 0)
        let outFormat = input.outputFormat(forBus: 0)
        AppLog.info(
            "读第 \(rig.generation) 代引擎的输入节点："
            + "inputFormat=\(describe(inFormat)) outputFormat=\(describe(outFormat))"
        )
        if inFormat.sampleRate > 0, inFormat.channelCount > 0 { return inFormat }
        if outFormat.sampleRate > 0, outFormat.channelCount > 0 {
            AppLog.info("inputFormat 是 0Hz 但 outputFormat 可用，直接拿 outputFormat 装 tap")
            return outFormat
        }
        return inFormat
    }

    /// 打格式时**必须带对象地址**。
    ///
    /// M7 第三轮就是靠它定的案：十次重试、两次「重建」，每一次回来的都是
    /// `0x10db78370` 这同一个对象——同一个地址等于连对象都没重新造过，
    /// 于是「reset() 拆不掉 I/O 单元」从猜测变成了事实。少了这一小段，
    /// 日志上十行 `2 ch, 0 Hz` 说明不了任何事。
    private func describe(_ format: AVAudioFormat) -> String {
        "\(format)@\(Unmanaged.passUnretained(format).toOpaque())"
    }

    /// 一个 0Hz 的空格式，代表「这次没读到」。
    private var zeroFormat: AVAudioFormat {
        AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: 0, channels: 2, interleaved: false
        ) ?? wireFormat
    }

    /// 输入侧的三个系统真值，每一轮重试和放弃时都打出来。
    ///
    /// **为什么是这三个**：0Hz 有三种完全不同的病因，而它们在日志上长得一样：
    ///
    /// - `isInputAvailable=false` → 系统层面此刻就没有输入（会话没激活、
    ///   或者 category 不让录）。
    /// - `availableInputs` 里有麦克风但 `currentRoute.inputs` 是空的 →
    ///   路由没选到输入。`.allowBluetooth` 连上一个不提供输入的蓝牙设备
    ///   （蓝牙音箱、部分车机）时就是这个形状。
    /// - 三个值都正常、格式却还是 0Hz → 那就是 I/O 单元被钉住了，
    ///   `shouldRebuildEngine` 那条路才是解药。
    ///
    /// 正常的 iPhone 应该是：`isInputAvailable=true`、`availableInputs` 里有
    /// `MicrophoneBuiltIn`、`currentRoute.inputs` 里也有一个（内建或耳机/AirPods）。
    private func inputDiagnostics() -> String {
        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        func describe(_ ports: [AVAudioSessionPortDescription]) -> String {
            ports.isEmpty ? "空" : ports.map { "\($0.portType.rawValue):\($0.portName)" }.joined(separator: "+")
        }
        return "isInputAvailable=\(session.isInputAvailable)"
            + " availableInputs=[\(describe(session.availableInputs ?? []))]"
            + " currentRoute.inputs=[\(describe(session.currentRoute.inputs))]"
            + " 输入通道=\(session.inputNumberOfChannels)"
            + " 会话采样率=\(Int(session.sampleRate))Hz"
            + " 引擎在跑=\(isEngineRunning) 引擎第 \(rigGeneration) 代"
            + " " + recordPermissionDiagnostics()
        #else
        return "引擎在跑=\(isEngineRunning) 引擎第 \(rigGeneration) 代 " + recordPermissionDiagnostics()
        #endif
    }

    /// 两套麦克风权限状态并排打出来。
    ///
    /// **为什么要两个**：`AVAudioApplication.recordPermission`（iOS 17+）是
    /// **音频栈**认的那份，`AVCaptureDevice.authorizationStatus(for: .audio)` 是
    /// **采集栈/TCC** 认的那份。正常情况下两者一致；**不一致本身就是线索**——
    /// 用户在系统设置里刚开的权限、或者 TCC 缓存没刷新时，会出现「TCC 说
    /// authorized 而音频栈还是 undetermined」，而 `AVAudioEngine` 的 I/O 单元
    /// 听的是后者。第三轮那条「权限已给但格式还是 0Hz」的判断，缺了这一对值
    /// 就只能靠猜。
    private func recordPermissionDiagnostics() -> String {
        #if os(iOS)
        let audioStack: String
        switch AVAudioApplication.shared.recordPermission {
        case .undetermined: audioStack = "undetermined"
        case .denied: audioStack = "denied"
        case .granted: audioStack = "granted"
        @unknown default: audioStack = "unknown"
        }
        return "AVAudioApplication.recordPermission=\(audioStack)"
            + " AVCaptureDevice=\(describe(Self.microphoneAuthorization))"
        #else
        return "AVCaptureDevice=\(describe(Self.microphoneAuthorization))"
        #endif
    }

    private func describe(_ status: AVAuthorizationStatus) -> String {
        switch status {
        case .notDetermined: return "notDetermined"
        case .restricted: return "restricted"
        case .denied: return "denied"
        case .authorized: return "authorized"
        @unknown default: return "unknown"
        }
    }

    /// 重新给输入一轮机会。回前台、换路由、重新授权、引擎重配、以及每次
    /// `startInput()`（进会话页 / 按住说话 / 点横幅上的「重试」）时调。
    ///
    /// **一轮正在跑就别去打断它**：`rebuildEngine()` 换实例时会发一条
    /// `AVAudioEngineConfigurationChange`，而那条通知的处理里也会调到这儿。
    /// 不挡住的话 `inputAttempt` 每轮都被自己清零，这一轮永远走不到 `giveUp`
    /// （也永远走不到兜底），引擎就每一秒多换一次实例——一个真的没有输入设备
    /// 的机器上会无限循环下去，还顺手把播放一起搅黄。
    private func resetInputRetry() {
        guard !inputRetryScheduled else { return }
        inputAttempt = 0
        rebuildsDone = 0
        inputGaveUp = false
        // **`engineInputHopeless` 刻意不清**：它记的是「这台机器上 inputNode
        // 拿不到格式」这个已经花 5 秒验证过的结论，清掉就等于每次路由变化都
        // 重新验一遍，用户每次都要多等 5 秒才有麦克风。只有媒体服务复位
        // （整个音频栈被系统重启了）才值得推翻它。
    }

    private func installInput(format: AVAudioFormat) {
        guard let rig else { return }
        guard ensureConverter(from: format) else { return }
        // 正常情况下这个函数只会被走 `.audioEngine` 路线的格式检查调到，纯
        // 播放引擎不会走到这儿——这道闸是防新代码写歪的最后一道保险。
        guard let input = rig.inputNodeIfAllowed(context: "installInput") else { return }
        // 幂等：重配之后可能还挂着一个收不到回调的死 tap，重装前先摘掉。
        input.removeTap(onBus: 0)
        // bufferSize 只是个请求值，系统会给它认为合适的（Mac 上常是 4800）。
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            self?.capture(buffer)
        }
        do {
            // 装 tap 改了图，引擎要重启一次才认。
            rig.engine.stop()
            rig.engine.prepare()
            try rig.engine.start()
        } catch {
            AppLog.error("装上麦克风后引擎重启失败：\(error.localizedDescription)")
            return
        }
        rig.player.play()
        captureRoute = .audioEngine
        setCaptureAlive(true)
        installedInputFormat = format
        restoreKeepAlive()
        flushStash()
        AppLog.info(
            "音频输入就绪，输入 \(Int(format.sampleRate))→\(Int(Self.sampleRate))，"
            + "\(format.channelCount) 声道，一帧 \(Self.frameBytes) 字节"
            + "（采集走 AVAudioEngine，第 \(rig.generation) 代实例）"
        )
    }

    /// 建/换上行转换器。两条采集路都用它——正路的输入格式来自 `inputNode`，
    /// 兜底那条来自 `CMSampleBuffer`，两边最后都要落到同一个 `wireFormat`。
    ///
    /// 格式没变就不重建：`AVAudioConverter` 内部有重采样状态，无谓地换一个
    /// 会在音频里留下一声轻微的咔哒。
    @discardableResult
    private func ensureConverter(from format: AVAudioFormat) -> Bool {
        if let existing = converter, existing.inputFormat == format { return true }
        guard let made = AVAudioConverter(from: format, to: wireFormat) else {
            AppLog.error("建不出 \(Int(format.sampleRate))→\(Int(Self.sampleRate)) 的转换器")
            return false
        }
        converter = made
        return true
    }

    private func dropInput() {
        if hasInput.withLock({ $0 }) {
            // **要按路走**：兜底那条根本没在 `inputNode` 上装 tap，去摘它等于
            // 白白碰一次 `inputNode`（那个属性本身就会重配音频图）。
            // 纯播放引擎上从来没装过 tap（它出生前采集就已经在兜底上了），
            // 哪怕 `captureRoute` 在重起空档里写着 `.audioEngine` 也不去摘。
            if let rig, EngineInputAccessPolicy.mayTouchEngineInput(
                rigIsPure: rig.neverTouchInput, captureRoute: captureRoute
            ) {
                rig.inputNodeIfAllowed(context: "dropInput")?.removeTap(onBus: 0)
            }
            setCaptureAlive(false)
        }
        #if os(iOS)
        stopCaptureSessionFallback()
        #endif
        converter = nil
        installedInputFormat = nil
        resetInputRetry()
    }

    /// 改采集状态的唯一入口：只在真的变了时通知一次。
    ///
    /// 只通知变化而不是每次都喊，是因为 `repair()` 从播放、路由、打断恢复
    /// 好几条路进来，无差别通知会让 UI 每秒收十几次同一个值。
    private func setCaptureAlive(_ alive: Bool) {
        let changed = hasInput.withLock { current -> Bool in
            guard current != alive else { return false }
            current = alive
            return true
        }
        guard changed else { return }
        if alive, let asked = micRequestedAt.withLock({ let v = $0; $0 = nil; return v }) {
            let ms = Int((ProcessInfo.processInfo.systemUptime - asked) * 1000)
            AppLog.info("麦克风就绪：从申请到采集活着 \(ms) 毫秒（会话激活 + 起引擎 + 装 tap / 起兜底采集）")
        }
        onCaptureAliveChanged?(alive)
    }

    // ── 兜底采集：AVCaptureSession（iOS）────────────────

    #if os(iOS)
    /// 兜底采集会话。`nil` = 没在用（正路好着，或者这台机器上根本起不来）。
    /// 只在 `queue` 上读写。
    ///
    /// 类型是 `CaptureSourceHandle` 而不是 `AVCaptureSession`：巡查/重起只要
    /// 「在不在跑、有没有被打断、停掉它」这三样，DEBUG 下的假采集源
    /// （`-fakeCaptureFile`）也能顶上，模拟器上才走得到「兜底 + 纯播放引擎」。
    private var captureSession: CaptureSourceHandle?

    /// 采集回调的落点。
    ///
    /// **单独一条队列**：`AVCaptureAudioDataOutput` 的回调是串行地往这条队列上
    /// 投的，不能用 `queue`——那条队列上有 `startRunning()`、`engine.start()`
    /// 这种能阻塞几百毫秒的活，音频回调堵在后面就是丢帧。
    private let captureCallbackQueue = DispatchQueue(label: "audio-io-capture")

    // ── 兜底采集还在不在流（2026-09-28）──────────────────
    //
    // 真机上一通 CallKit 通话挂断之后，系统连发两次 AVAudioSession 打断，
    // `AVCaptureSession` 从此一块音频都不给了，而 `captureAlive` 记的是「兜底
    // 起来过」，一直是 true——按住说话照亮、照按、每次「本次发出 0 帧」。
    // 现在按「音频块到没到」判它死活（`CaptureFlowPolicy`），断了就拆了重起。

    /// 采集回调线程上记、`queue` 上读。
    private let captureFlow = OSAllocatedUnfairLock(initialState: CaptureFlow())
    // 下面几个只在 `queue` 上读写。
    private var captureStartedAt: TimeInterval = 0
    private var lastCaptureRestartAt: TimeInterval?
    private var captureRestartsInARow = 0
    private var captureGaveUp = false
    /// 响铃中想重起兜底采集、被挡下了（麦克风归系统来电）：`didActivate` 那一刻当场起
    /// （2026-09-30，见 `CaptureRecoveryPolicy`）。
    private var captureDeferredToCall = false
    private var captureHealthTimer: DispatchSourceTimer?
    private var captureObservers: [NSObjectProtocol] = []
    /// 持续通话静音着（2026-10-15）：巡查冻住。只在 `queue` 上读写，`setUplinkMuted` 拨。
    private var captureWatchdogMuted = false

    /// `AVCaptureAudioDataOutput` 的 delegate 必须是个 `NSObject`，而 `AudioIO`
    /// 不是（也不想变成）。这个壳只把 sample buffer 原样转交回去。
    private final class CaptureBridge: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate {
        weak var owner: AudioIO?
        func captureOutput(
            _ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
            from connection: AVCaptureConnection
        ) {
            owner?.captureFromSampleBuffer(sampleBuffer)
        }
    }

    private lazy var captureBridge: CaptureBridge = {
        let bridge = CaptureBridge()
        bridge.owner = self
        return bridge
    }()

    /// 绕开 `AVAudioEngine.inputNode`，直接向采集栈要麦克风。
    ///
    /// **为什么这条路能通**：`AVCaptureSession` 走的是相机/麦克风那套采集栈，
    /// 跟 `AVAudioEngine` 的 I/O 单元（iOS 上是 VPIO）完全不是同一套代码，
    /// 是这类顽固 0Hz 公认的绕法。播放仍旧留在 `AVAudioEngine` 上，两者共存
    /// 在同一个 `AVAudioSession` 上。
    ///
    /// **`automaticallyConfiguresApplicationAudioSession = false` 不能省**：
    /// 默认为真时，采集会话会自作主张去改我们的 category / mode，而这个 App 里
    /// `AudioIO` 是 `AVAudioSession` 的唯一 owner（见文件头）。让它改的话，
    /// `.voiceChat` 的 AEC 会被换掉，`.defaultToSpeaker` 也可能丢——症状是
    /// 「能录了但声音只从听筒出、还带回声」。
    ///
    /// 返回「兜底此刻是不是在跑」。起不动时返回 false，调用方退回正常重试。
    @discardableResult
    private func startCaptureSessionFallback(reason: String) -> Bool {
        if let existing = captureSession, existing.isRunning {
            captureRoute = .captureSession
            setCaptureAlive(true)
            ensurePureRigIfNeeded(reason: reason)
            return true
        }
        #if DEBUG
        if let path = Self.fakeCapturePath, !path.isEmpty {
            return startFakeCaptureSource(path: path, reason: reason)
        }
        #endif
        guard let device = AVCaptureDevice.default(for: .audio) else {
            AppLog.error("兜底采集也起不来：AVCaptureDevice 那边一个音频设备都没有（\(reason)）")
            return false
        }
        let session = AVCaptureSession()
        session.automaticallyConfiguresApplicationAudioSession = false
        session.beginConfiguration()
        guard let input = try? AVCaptureDeviceInput(device: device), session.canAddInput(input) else {
            session.commitConfiguration()
            AppLog.error("兜底采集也起不来：麦克风加不进 AVCaptureSession（\(reason)）")
            return false
        }
        session.addInput(input)
        let output = AVCaptureAudioDataOutput()
        output.setSampleBufferDelegate(captureBridge, queue: captureCallbackQueue)
        guard session.canAddOutput(output) else {
            session.commitConfiguration()
            AppLog.error("兜底采集也起不来：AVCaptureAudioDataOutput 加不进去（\(reason)）")
            return false
        }
        session.addOutput(output)
        session.commitConfiguration()
        // 阻塞几十到几百毫秒。已经在 `queue` 上了，不占主线程。
        session.startRunning()
        guard session.isRunning else {
            AppLog.error("兜底采集也起不来：startRunning() 之后仍然没在跑（\(reason)）")
            return false
        }
        installCaptureObservers(for: session)
        adoptCaptureSource(session, deviceName: device.localizedName, reason: reason)
        return true
    }

    /// 一个已经在跑的兜底采集源到手之后的全部记账。真的 `AVCaptureSession`
    /// 和 DEBUG 的假采集源都从这里过，两条路的状态一模一样。
    private func adoptCaptureSource(_ source: CaptureSourceHandle, deviceName: String, reason: String) {
        captureSession = source
        captureRoute = .captureSession
        engineInputHopeless = true
        captureFlow.withLock { $0.reset() }
        captureStartedAt = ProcessInfo.processInfo.systemUptime
        startCaptureHealthTimer()
        // 转换器等第一个 sample buffer 到了再按真实格式建——采集栈给什么格式
        // 事先不好说（多半是 48kHz Int16，但耳机/蓝牙上会变）。
        converter = nil
        installedInputFormat = nil
        // 慢档里（快档 5 次都没救回来）先别说「活着」：等真有块来了，巡查的
        // `.healthy` 再翻回来。不然界面上「麦克风没接上」的提示会每 10 秒闪一下。
        if !CaptureFlowPolicy.inSlowPhase(restartsInARow: captureRestartsInARow) {
            setCaptureAlive(true)
        }
        // 「设备」那个名字永远是「iPhone麦克风」，不可信：`automaticallyConfigures…
        // = false` 时采集栈跟的是会话路由，戴着蓝牙耳机时它收的其实是 HFP（16k）。
        // 真正在用的输入看后半句的 `inputs=`。
        AppLog.info(
            "引擎输入拿不到，采集改走 AVCaptureSession（\(reason)，设备：\(deviceName)，"
            + "\(routeDiagnostics())）；播放仍旧走 AVAudioEngine，上层无感"
        )
        ensurePureRigIfNeeded(reason: reason)
    }

    private func stopCaptureSessionFallback() {
        guard let session = captureSession else { return }
        // 先摘通知再停：自己停的那一下不该被记成「系统把它停了」。
        removeCaptureObservers()
        captureHealthTimer?.cancel()
        captureHealthTimer = nil
        captureSession = nil
        captureRoute = .audioEngine
        session.stopRunning()
        AppLog.info("兜底采集已停")
    }

    /// 兜底采集此刻的实况，一行，给日志用。
    private func captureDiagnostics() -> String {
        let now = ProcessInfo.processInfo.systemUptime
        let flow = captureFlow.withLock { $0 }
        let age = flow.lastBufferAt.map { String(format: "%.1f 秒前", now - $0) } ?? "从没来过"
        let running = captureSession?.isRunning.description ?? "无会话"
        let interrupted = captureSession?.isInterrupted.description ?? "无会话"
        return "采集会话在跑=\(running) 被打断=\(interrupted) 上一块音频 \(age) 这一代共 \(flow.buffers) 块"
    }

    /// 查一次兜底采集还在不在流，断了就重起。**只在 `queue` 上调。**
    ///
    /// 三个入口：每秒一次的巡查、开始送麦克风那一刻（`urgent`，不等宽限）、
    /// 以及 `AVCaptureSession` 自己报的打断结束 / 运行时错误。
    ///
    /// **通话中也照做**：`CallKitAudioPolicy.mayReshapeGraph` 管的是
    /// `AVAudioEngine` 那张图（装 tap、换引擎、stop/start），而采集会话不在那张图
    /// 上——它设了 `automaticallyConfiguresApplicationAudioSession = false`，重起
    /// 不碰会话配置、不碰主 rig、不碰通话专用播放引擎。通话里采集断了还不重起，
    /// 这通电话就只能对着一部听不见的手机干说。
    private func checkCaptureFlow(trigger: String, urgent: Bool = false) {
        guard captureRoute == .captureSession, let session = captureSession else { return }
        guard wantsInput.withLock({ $0 }) else { return }
        let now = ProcessInfo.processInfo.systemUptime
        let flow = captureFlow.withLock { $0 }
        let action = CaptureFlowPolicy.decide(
            running: session.isRunning,
            interrupted: session.isInterrupted,
            sinceLastBuffer: flow.lastBufferAt.map { now - $0 },
            sinceStart: now - captureStartedAt,
            sinceLastRestart: lastCaptureRestartAt.map { now - $0 },
            restartsInARow: captureRestartsInARow,
            urgent: urgent,
            digitalSilence: flow.digitalSilence(now: now),
            muted: captureWatchdogMuted
        )
        switch action {
        case .healthy:
            // 块在来、但还在全 0（没到重起的门槛）：不算恢复，连着重起的次数
            // 别清零——不然「全 0 → 重起 → 又全 0」会每 3 秒转一圈转到天荒地老。
            if flow.digitalSilence(now: now) != nil { break }
            if captureRestartsInARow > 0 {
                AppLog.info("兜底采集恢复了：重起之后音频块又来了（\(trigger)）；\(captureDiagnostics())")
            }
            captureRestartsInARow = 0
            captureGaveUp = false
            // 慢档里为了让用户看见「麦克风没接上」把它标成过没活着，块真的来了就翻回来。
            setCaptureAlive(true)
        case .wait:
            break
        case .restart(let why):
            restartCaptureSession(reason: "\(why)（\(trigger)）")
        case .giveUp(let why):
            guard !captureGaveUp else { return }
            captureGaveUp = true
            AppLog.error(
                "兜底采集救不回来了：\(why)（快档 \(CaptureFlowPolicy.maxRestartsInARow) 次 + 慢档 "
                + "\(CaptureFlowPolicy.maxSlowRestarts) 次都试过了）。先停掉它、把采集标成没活着——"
                + "下一次开口（按住说话 / 按住打断 / 新通话）、点横幅「重试」、换耳机、回前台都会从头再起一轮"
            )
            stopCaptureSessionFallback()
            setCaptureAlive(false)
        }
    }

    /// 此刻和 CallKit 的关系（见 `CaptureRecoveryPolicy`）。只在 `queue` 上读。
    private var callCapturePhase: CallKitCapturePhase {
        CallKitCapturePhase(callKitPending: callKitPending, callKitActive: callKitActive)
    }

    /// 拆掉当前这一代采集会话，重起一个新的。
    private func restartCaptureSession(reason: String) {
        switch CaptureRecoveryPolicy.restart(
            phase: callCapturePhase, engineInputHopeless: engineInputHopeless,
            haveSession: captureSession != nil
        ) {
        case .notOurs:
            return
        case .afterActivation:
            // 响铃中：麦克风归系统来电，这时起必然失败（2026-09-30 13:36:57 真机）。
            // 记一笔，`didActivate` 那一刻当场起。
            if !captureDeferredToCall {
                AppLog.info("兜底采集要重起（\(reason)），但正在响铃——麦克风归系统来电，等接通（didActivate）再起；\(captureDiagnostics())")
            }
            captureDeferredToCall = true
            return
        case .now:
            break
        }
        captureRestartsInARow += 1
        lastCaptureRestartAt = ProcessInfo.processInfo.systemUptime
        AppLog.warn("兜底采集断流，拆了重起（连着第 \(captureRestartsInARow) 次）：\(reason)；\(captureDiagnostics())")
        noteSlowPhaseIfNeeded()
        // 会话可能刚被打断过、是不活跃的：先激活（通话中这一句自己会空转，
        // 会话归 CallKit，见 `activateSession`）。
        activateSession(reason: "兜底采集重起前")
        stopCaptureSessionFallback()
        if !startCaptureSessionFallback(reason: "断流重起") {
            AppLog.error("兜底采集重起失败，采集标成没活着")
            setCaptureAlive(false)
            scheduleCaptureRetryIfHopeless(reason: reason)
        }
    }

    /// 兜底重起失败之后：引擎输入没救的机器上兜底是唯一的采集路，别把它判给引擎
    /// tap 就不管了（`stopCaptureSessionFallback` 把路由翻回了 `.audioEngine`、巡查
    /// 计时器也撤了——2026-09-30 之前就停在这儿，整通电话一帧都没送出去）。
    /// 隔一会儿再试，次数受 `CaptureFlowPolicy.maxRestartsInARow` 管。
    private func scheduleCaptureRetryIfHopeless(reason: String) {
        guard CaptureRecoveryPolicy.keepTryingAfterFailure(engineInputHopeless: engineInputHopeless) else { return }
        let delay = CaptureFlowPolicy.restartInterval(afterRestarts: captureRestartsInARow)
        queue.asyncAfter(deadline: .now() + delay) { [self] in
            guard wantsInput.withLock({ $0 }), captureSession?.isRunning != true, !captureGaveUp else { return }
            if callCapturePhase == .ringing {
                captureDeferredToCall = true
                AppLog.info("兜底采集等重试时还在响铃，留到接通（didActivate）再起")
                return
            }
            guard captureRestartsInARow < CaptureFlowPolicy.maxTotalRestarts else {
                captureGaveUp = true
                AppLog.error(
                    "兜底采集连着 \(captureRestartsInARow) 次起不来，停手"
                    + "（下一次开口 / 点「重试」/ 换耳机 / 回前台会再来一轮）"
                )
                return
            }
            captureRestartsInARow += 1
            lastCaptureRestartAt = ProcessInfo.processInfo.systemUptime
            AppLog.warn("兜底采集上次没起来（\(reason)），再试一次（连着第 \(captureRestartsInARow) 次）")
            noteSlowPhaseIfNeeded()
            if !startCaptureSessionFallback(reason: "重起失败后再试") {
                scheduleCaptureRetryIfHopeless(reason: reason)
            }
        }
    }

    /// 通话中（`didActivate` 之后、回前台时、体检要求时）把没在跑的兜底采集起起来。
    /// 不碰会话、不碰主 rig、不碰通话专用播放引擎。只在 `queue` 上调。
    private func reviveCaptureInCall(reason: String) {
        if callCapturePhase == .ringing {
            captureDeferredToCall = true
            AppLog.info("要起兜底采集（\(reason)），但正在响铃——等接通（didActivate）再起")
            return
        }
        captureDeferredToCall = false
        captureGaveUp = false
        captureRestartsInARow = 0
        if captureSession != nil {
            restartCaptureSession(reason: reason)
            return
        }
        captureRestartsInARow = 1
        lastCaptureRestartAt = ProcessInfo.processInfo.systemUptime
        if !startCaptureSessionFallback(reason: reason) {
            AppLog.error("兜底采集起不来（\(reason)）")
            setCaptureAlive(false)
            scheduleCaptureRetryIfHopeless(reason: reason)
        }
    }

    /// 快档用完、进了慢档：把采集标成没活着，让界面挂出「麦克风没接上」的横幅
    /// （`TalkGate.showsCaptureDeadBanner`）——用户至少知道该挂断改用按住说话、
    /// 或者点「重试」。块真的来了巡查会翻回来。只在 `queue` 上调。
    private func noteSlowPhaseIfNeeded() {
        guard captureRestartsInARow == CaptureFlowPolicy.maxRestartsInARow else { return }
        AppLog.warn(
            "兜底采集已经连着重起 \(CaptureFlowPolicy.maxRestartsInARow) 次还没救回来，之后转慢档"
            + "（\(Int(CaptureFlowPolicy.slowRestartInterval)) 秒一次，最多再试 \(CaptureFlowPolicy.maxSlowRestarts) 次）；"
            + "先把采集标成没活着，界面上挂出提示"
        )
        setCaptureAlive(false)
    }

    /// 给上层用的「把采集重起一次」（持续通话里 5 秒体检发现送的全是静音时）。
    /// 顺带把帧账清零，下一次体检看的是重起之后的数。
    func restartCapture(reason: String) {
        queue.async { [self] in
            // 引擎输入没救的机器上，兜底就是采集——哪怕上一次重起失败、会话对象已经
            // 没了，也照样起（2026-09-30 之前这里看见「没有会话」就不动）。
            switch CaptureRecoveryPolicy.restart(
                phase: callCapturePhase, engineInputHopeless: engineInputHopeless,
                haveSession: captureSession != nil
            ) {
            case .notOurs:
                AppLog.info("要求重起采集（\(reason)），但采集走的不是 AVCaptureSession 兜底，不动")
                return
            case .afterActivation:
                captureDeferredToCall = true
                AppLog.info("要求重起采集（\(reason)），正在响铃，等接通再起")
                return
            case .now:
                break
            }
            tally.withLock { $0.reset() }
            if captureSession == nil {
                reviveCaptureInCall(reason: reason)
            } else {
                restartCaptureSession(reason: reason)
            }
        }
    }

    private func startCaptureHealthTimer() {
        captureHealthTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 1, repeating: 1, leeway: .milliseconds(200))
        timer.setEventHandler { [weak self] in self?.checkCaptureFlow(trigger: "每秒巡查") }
        timer.resume()
        captureHealthTimer = timer
    }

    /// 采集会话自己报的事全都记下来——以前一条都没接，它被系统打断了我们
    /// 一个字都不知道。
    private func installCaptureObservers(for session: AVCaptureSession) {
        removeCaptureObservers()
        let center = NotificationCenter.default
        captureObservers = [
            center.addObserver(
                forName: AVCaptureSession.wasInterruptedNotification, object: session, queue: nil
            ) { note in
                let raw = note.userInfo?[AVCaptureSessionInterruptionReasonKey] as? Int
                let label: String
                switch raw.flatMap(AVCaptureSession.InterruptionReason.init(rawValue:)) {
                case .audioDeviceInUseByAnotherClient: label = "麦克风被别的客户端占着"
                case .videoDeviceNotAvailableInBackground: label = "退到后台"
                case .some: label = "其他"
                case .none: label = "没给原因"
                }
                AppLog.warn("兜底采集被系统打断（reason=\(raw.map(String.init) ?? "无")，\(label)）")
            },
            center.addObserver(
                forName: AVCaptureSession.interruptionEndedNotification, object: session, queue: nil
            ) { [weak self] _ in
                AppLog.info("兜底采集的打断结束了")
                self?.queue.async { self?.checkCaptureFlow(trigger: "采集打断结束") }
            },
            center.addObserver(
                forName: AVCaptureSession.runtimeErrorNotification, object: session, queue: nil
            ) { [weak self] note in
                let error = note.userInfo?[AVCaptureSessionErrorKey] as? Error
                AppLog.error("兜底采集运行时出错：\(error?.localizedDescription ?? "没给错误")")
                self?.queue.async { self?.checkCaptureFlow(trigger: "采集运行时错误") }
            },
            center.addObserver(
                forName: AVCaptureSession.didStopRunningNotification, object: session, queue: nil
            ) { _ in
                AppLog.warn("兜底采集会话自己停了（不是我们停的）")
            },
        ]
    }

    private func removeCaptureObservers() {
        for token in captureObservers { NotificationCenter.default.removeObserver(token) }
        captureObservers = []
    }

    /// 采集栈给的一块音频。**在 `captureCallbackQueue` 上调**，别做重活。
    ///
    /// `CMSampleBuffer` → `AVAudioPCMBuffer` 之后就并回正路那条流水线
    /// （`converter` → `wireFormat` → `onFrame`），上层完全分不出来是哪条路
    /// 采的：`isCapturing` 照常为真、帧计数照常走。
    fileprivate func captureFromSampleBuffer(_ sampleBuffer: CMSampleBuffer) {
        // **在 isTalking 那道闸之前记账**：兜底采集不管按没按住都一直出块，
        // 「多久没来一块」就是它还活没活着的唯一可靠判据（见 `CaptureFlowPolicy`）。
        let now = ProcessInfo.processInfo.systemUptime
        captureFlow.withLock { $0.note(at: now) }
        guard isTalking else { return }
        guard let description = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description),
              let format = AVAudioFormat(streamDescription: asbd)
        else { return }
        let frames = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard frames > 0,
              let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)
        else { return }
        pcm.frameLength = frames
        // 用采集栈自己的 ASBD 造的 buffer，内存布局和 sample buffer 一致，
        // 拷进去就行，不用管交错/平面的差别。
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer, at: 0, frameCount: Int32(frames), into: pcm.mutableAudioBufferList
        )
        guard status == noErr else {
            AppLog.warn("兜底采集：sample buffer 拷不出 PCM（status=\(status)）")
            return
        }
        captureFallbackPCM(pcm)
    }

    /// 兜底采集源给的一块 PCM 并回上行流水线。**在 `captureCallbackQueue` 上调。**
    private func captureFallbackPCM(_ pcm: AVAudioPCMBuffer) {
        let format = pcm.format
        // 转换器按第一块（以及每次格式变化）现建。换耳机时格式会变，
        // 不跟着换的话重采样比例就错了，出来的是快放或慢放。
        if converter?.inputFormat != format {
            guard ensureConverter(from: format) else { return }
            AppLog.info(
                "兜底采集的输入格式：\(describe(format))，"
                + "转换 \(Int(format.sampleRate))→\(Int(Self.sampleRate))"
            )
            installedInputFormat = format
        }
        capture(pcm)
    }
    #endif

    // ── 联调后门：拿一段录音顶替麦克风（DEBUG）──────────────
    #if DEBUG
    /// `-fakeMicFile <wav 路径>`：不碰麦克风，把这段录音按实时节奏（20ms 一块）
    /// 循环喂进上行流水线（`converter` → 切帧 → `onFrame` → WS），和真麦克风
    /// 走同一条 `capture()`。
    ///
    /// **为什么要它**：模拟器没有能用的麦克风（0Hz、兜底也起不来），Mac 上
    /// 每重新编一次 ad-hoc 签名的 App 都要重新弹一次麦克风授权——于是「按住
    /// 说话到底送没送出真音频」这件事在 CLI 上一直没法验。配上 `-autoTalk`，
    /// 一条 `simctl launch` 就能看到两端的帧账对不对得上。Release 包里没有它。
    static let fakeMicPath = UserDefaults.standard.string(forKey: "fakeMicFile")
    private var fakeMicTimer: DispatchSourceTimer?

    private func startFakeMic(path: String) {
        guard fakeMicTimer == nil else { return }
        do {
            let file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
            let format = file.processingFormat
            guard let all = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(file.length)) else { return }
            try file.read(into: all)
            guard all.frameLength > 0, ensureConverter(from: format) else { return }
            let chunk = AVAudioFrameCount(format.sampleRate * 0.02)
            var cursor: AVAudioFrameCount = 0
            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(deadline: .now(), repeating: .milliseconds(20), leeway: .milliseconds(2))
            timer.setEventHandler { [weak self] in
                guard let self, self.isTalking else { return }
                let n = min(chunk, all.frameLength - cursor)
                guard let piece = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: n),
                      let src = all.floatChannelData, let dst = piece.floatChannelData else { return }
                piece.frameLength = n
                for ch in 0..<Int(format.channelCount) {
                    dst[ch].update(from: src[ch].advanced(by: Int(cursor)), count: Int(n))
                }
                cursor = (cursor + n) % all.frameLength
                self.capture(piece)
            }
            timer.resume()
            fakeMicTimer = timer
            setCaptureAlive(true)
            AppLog.warn("联调后门：麦克风换成录音文件 \(path)（\(describe(format))，\(all.frameLength) 帧，循环喂）")
        } catch {
            AppLog.error("联调后门：录音文件读不了（\(path)）：\(error.localizedDescription)")
        }
    }
    #endif

    // ── 联调后门：假的兜底采集源（DEBUG，iOS）─────────────────
    #if DEBUG && os(iOS)
    /// `-fakeCaptureFile <wav 路径>`：兜底采集那一步不开 `AVCaptureSession`，
    /// 换成一个按实时节奏（20ms 一块）循环喂这段录音的假采集源。
    ///
    /// **和 `-fakeMicFile` 的区别**：那个在 `installInputIfPossible()` 第一句
    /// 就短路了，走不到引擎、兜底、纯播放引擎那一整套；这个只替换「采集栈给
    /// 音频块」这一小段——前面照样读 0Hz、换两次实例、落兜底、换纯播放引擎，
    /// 后面照样每秒巡查、断流重起、放弃。模拟器上 `AVCaptureSession` 起不来
    /// （`startRunning()` 之后仍然没在跑），不靠它就永远到不了纯播放引擎那个状态。
    static let fakeCapturePath = UserDefaults.standard.string(forKey: "fakeCaptureFile")
    /// `-fakeCaptureStallAfter <秒>`：假采集源起来这么多秒后不再出块，但
    /// `isRunning` 仍然为真——真机上「通话挂断后 AVCaptureSession 在跑、却一块
    /// 音频都不给」的形状。0 = 不断流。
    static let fakeCaptureStallAfter = UserDefaults.standard.double(forKey: "fakeCaptureStallAfter")
    /// `-fakeCaptureRestartFails YES`：第一次之后再起兜底一律失败——真机上
    /// 「会话还被打断着，startRunning() 之后仍然没在跑」的形状。
    static let fakeCaptureRestartFails = UserDefaults.standard.bool(forKey: "fakeCaptureRestartFails")
    /// 起过几次假采集源。只在 `queue` 上读写。
    private var fakeCaptureStarts = 0

    private final class FakeCaptureSource: CaptureSourceHandle {
        private let timer: DispatchSourceTimer
        private let running = OSAllocatedUnfairLock(initialState: true)
        var isRunning: Bool { running.withLock { $0 } }
        var isInterrupted: Bool { false }

        init(
            buffer all: AVAudioPCMBuffer, stallAfter: TimeInterval, queue: DispatchQueue,
            deliver: @escaping (AVAudioPCMBuffer) -> Void
        ) {
            let format = all.format
            let chunk = AVAudioFrameCount(format.sampleRate * 0.02)
            let startedAt = ProcessInfo.processInfo.systemUptime
            var cursor: AVAudioFrameCount = 0
            var stallLogged = false
            timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(deadline: .now(), repeating: .milliseconds(20), leeway: .milliseconds(2))
            timer.setEventHandler {
                if stallAfter > 0, ProcessInfo.processInfo.systemUptime - startedAt > stallAfter {
                    if !stallLogged {
                        stallLogged = true
                        AppLog.warn("联调后门：假采集源起来 \(stallAfter) 秒了，从现在起不再出块（isRunning 仍为真）")
                    }
                    return
                }
                let n = min(chunk, all.frameLength - cursor)
                guard let piece = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: n),
                      let src = all.floatChannelData, let dst = piece.floatChannelData else { return }
                piece.frameLength = n
                for ch in 0..<Int(format.channelCount) {
                    dst[ch].update(from: src[ch].advanced(by: Int(cursor)), count: Int(n))
                }
                cursor = (cursor + n) % all.frameLength
                deliver(piece)
            }
            timer.resume()
        }

        func stopRunning() {
            guard running.withLock({ state -> Bool in
                defer { state = false }
                return state
            }) else { return }
            timer.cancel()
        }
    }

    /// 起一个假采集源顶替 `AVCaptureSession`。**只在 `queue` 上调。**
    private func startFakeCaptureSource(path: String, reason: String) -> Bool {
        fakeCaptureStarts += 1
        if Self.fakeCaptureRestartFails, fakeCaptureStarts > 1 {
            AppLog.error(
                "兜底采集也起不来：startRunning() 之后仍然没在跑（\(reason)）"
                + "——联调后门 -fakeCaptureRestartFails 模拟的，第 \(fakeCaptureStarts) 次起"
            )
            return false
        }
        do {
            let file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
            guard let all = AVAudioPCMBuffer(
                pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)
            ) else { return false }
            try file.read(into: all)
            guard all.frameLength > 0 else { return false }
            let source = FakeCaptureSource(
                buffer: all, stallAfter: Self.fakeCaptureStallAfter, queue: captureCallbackQueue
            ) { [weak self] piece in
                guard let self else { return }
                // 和真采集源一样：先记账（判死活用），再过 isTalking 那道闸。
                self.captureFlow.withLock { $0.note(at: ProcessInfo.processInfo.systemUptime) }
                guard self.isTalking else { return }
                self.captureFallbackPCM(piece)
            }
            AppLog.warn(
                "联调后门：兜底采集换成假采集源 \(path)（第 \(fakeCaptureStarts) 次起，"
                + "断流于 \(Self.fakeCaptureStallAfter) 秒后，之后重起失败=\(Self.fakeCaptureRestartFails)）"
            )
            adoptCaptureSource(source, deviceName: "联调假采集源", reason: reason)
            return true
        } catch {
            AppLog.error("联调后门：假采集源的录音文件读不了（\(path)）：\(error.localizedDescription)")
            return false
        }
    }
    #endif

    // ── 上行 ────────────────────────────────────────────

    private func capture(_ buffer: AVAudioPCMBuffer) {
        guard isTalking, let converter else { return }
        // 8k 目标下，输入多少采样就出多少 × (8000/inFs)，向上取整留一点余量。
        let ratio = Self.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: wireFormat, frameCapacity: capacity) else { return }

        var supplied = false
        var error: NSError?
        converter.convert(to: out, error: &error) { _, status in
            // 一次 convert 只喂这一个输入 buffer。再被要就说没有了，
            // 否则转换器会拿同一块数据重复转，出来的是结巴的音频。
            if supplied {
                status.pointee = .noDataNow
                return nil
            }
            supplied = true
            status.pointee = .haveData
            return buffer
        }
        if let error {
            AppLog.warn("重采样失败：\(error.localizedDescription)")
            return
        }
        guard out.frameLength > 0, let channel = out.int16ChannelData else { return }
        let bytes = Int(out.frameLength) * 2
        let chunk = Data(bytes: channel[0], count: bytes)
        // 这一块里最响的采样（2026-09-28）：帧数只能证明「送了」，证明不了
        // 「送的是声音」。8k 下 20ms 才 160 个采样，扫一遍不费事。
        var peak = 0
        for i in 0..<Int(out.frameLength) {
            peak = max(peak, abs(Int(channel[0][i])))
        }

        // 通话静音的闸（2026-10-15）：转换器照跑（重采样状态连续，取消静音那一刻
        // 不咔哒），帧不攒、不记账、不发、不量电平（巡查冻着）。
        guard uplinkMute.admit(frames: max(1, bytes / Self.frameBytes)) else {
            pending.withLock { $0.removeAll(keepingCapacity: true) }
            return
        }
        // 手机本机识别吃原样的 PCM（2026-10-20）：降到 8k 是给网关、给火山的，识别器要
        // 16k 以上才准。闸和上行同一道（上面那两个 guard），听不听由接的人自己再判。
        onCapturePCM?(buffer, peak)

        // 攒够 320 字节吐一帧。服务端其实也会自己攒（WsTransport._pcm），
        // 但按帧发能让「按住期间发了多少帧」在两边对得上，排查时省事。
        // 切帧在锁里做，回调在锁外调：`onFrame` 会一路走到 WS 发送，
        // 拿着锁做那件事就是在实时线程上等 I/O。
        let frames: [Data] = pending.withLock { buf in
            buf.append(chunk)
            var out: [Data] = []
            while buf.count >= Self.frameBytes {
                out.append(buf.prefix(Self.frameBytes))
                buf.removeFirst(Self.frameBytes)
            }
            return out
        }
        let now = ProcessInfo.processInfo.systemUptime
        if !frames.isEmpty { tally.withLock { $0.add(frames.count, peak: peak, at: now) } }
        // 兜底采集「块在来、却全是 0」也算断流（2026-09-28 真机：挂断后 4 秒
        // 再拨，`AVCaptureSession` 在跑、没被打断、块照来，内容全是 0）。
        // 只在送麦克风时量得到——那正是要紧的时候。
        #if os(iOS)
        captureFlow.withLock { $0.noteLevel(peak, at: now) }
        #endif
        for frame in frames { onFrame?(frame) }
    }

    // ── 下行 ────────────────────────────────────────────

    /// 这一句（`beginUtterance` 起）已经从硬件播完了（`PlaybackTally` 的收尾那一下打过了）。
    /// 手机本机播报封口之后问它：短句可能在封口之前就播空了，那时 `onPlaybackDrained` 不会再响。
    var utteranceDrained: Bool { playbackTally.withLock { $0.drainReported } }

    /// 收到一段下行 PCM（8k/16bit/mono）就排进播放队列。
    ///
    /// 引擎没在跑就先攒着并排一次修复 —— 以前这里是 `guard isReady`，
    /// 一个我们自己维护的 Bool，它说 true 的时候引擎其实早被系统停了，
    /// 音频就这么静悄悄地全丢了。
    ///
    /// **引擎可能压根还没建**（M7 第三轮起改成惰性创建）。那也走 stash 这条路：
    /// 先攒着并排一次 `repair()`，`repair()` 看到 stash 非空就会为播放先建一个
    /// 引擎——录音权限还没下来也建，只是标记成「只播放」，权限一到手再整个换。
    func play(_ pcm: Data) {
        guard pcm.count >= 2 else { return }
        // 挂断之后 / 重拨之前、下一句开念之前来的，都是旧通话的（2026-09-30 问题 2）。
        guard staleCallAudio.withLock({ $0.admit(bytes: pcm.count) }) else { return }
        playbackTally.withLock { $0.addReceived(pcm.count) }
        // **整段留一份副本**：通话内播放要是没出声，降级之后得从头重放。
        // 不留的话降级只能救下半句，用户听到的是一句拦腰砍断的播报。
        recording.withLock { $0.append(pcm) }
        armPlaybackWatchdogIfNeeded()
        #if os(iOS)
        // **通话中报告音频不走主 rig**（第九轮）：走 `didActivate` 之后 new
        // 出来的那台通话专用引擎，或者它哑了之后的兜底文件播放。
        //
        // 整条路排到 `queue` 上串行地跑：探针 B 那几步也是在一条串行队列上
        // 连着做完的，`start` / `scheduleBuffer` / `play` 中间不许插进别的线程。
        if callPlaybackOwnsAudio {
            queue.async { [self] in routeToCallPlayback(pcm) }
            return
        }
        #endif
        // 通话外要出声：租播放（空闲时它起来要几十~一百多毫秒，这一段先进 stash，租约起来就补播）。
        touchPlayback(reason: "收到下行音频")
        guard let rig, rig.engine.isRunning, rig.player.isPlaying else {
            // 抖动缓冲手里攒着的比这一段早，先挪进 stash，补播时先后才对（2026-10-19）。
            for held in mainPrimer.withLock({ $0.takePending() }) {
                stashForPlayback(held, alreadyCounted: true)
            }
            stashForPlayback(pcm)
            requestRepair(reason: "要播音频但引擎没在跑")
            return
        }
        scheduleThroughJitterBuffer(pcm, on: rig)
    }

    /// 主 rig：经过抖动缓冲再排（2026-10-19，规则见 `CallPlaybackPrimer`）。
    /// 只在 `downlinkLane` 上调。
    private func scheduleThroughJitterBuffer(_ pcm: Data, on rig: Rig) {
        let now = ProcessInfo.processInfo.systemUptime
        let queued = mainDepth.withLock { $0.bytes }
        let (prime, underrun, cycle) = mainPrimer.withLock {
            primer -> (CallPlaybackPrime, (count: Int, logDue: Bool)?, Int?) in
            let before = primer.underruns
            let prime = primer.accept(pcm, queuedBytes: queued, now: now)
            let underrun = primer.underruns > before
                ? (count: primer.underruns, logDue: primer.underrunLogDue(now: now)) : nil
            let cycle = prime == .hold ? primer.armRebufferDeadline() : nil
            return (prime, underrun, cycle)
        }
        if let underrun {
            noteDownlinkUnderrun(path: "主 rig", count: underrun.count, logDue: underrun.logDue)
        }
        switch prime {
        case .hold:
            // 攒着的记在「还压着」名下，放出来时按补播挪进「排进队列」。
            playbackTally.withLock { $0.addStashed(pcm.count) }
        case .stream(let data):
            schedule(data, on: rig)
        case .start(let data), .release(let data):
            schedule(data, on: rig, fromStash: true)
        }
        if let cycle {
            downlinkLane.asyncAfter(deadline: .now() + CallPlaybackPrimer.holdDeadlineSeconds) {
                [weak self] in self?.releaseMainRebuffer(cycle: cycle)
            }
        }
    }

    /// 主 rig 抖动缓冲那一轮的死线到了：网络慢得攒不够，也得把攒着的放出去
    /// （2026-10-19）。在 `downlinkLane` 上跑，和 `play()` 不抢先后。
    private func releaseMainRebuffer(cycle: Int) {
        guard case .release(let data) = mainPrimer.withLock({ $0.deadlinePassed(cycle: cycle) })
        else { return }
        releaseMainHeld(data)
    }

    /// 主 rig 抖动缓冲放出来的一段：引擎在跑就排，停了就退回 stash 等补播。
    private func releaseMainHeld(_ data: Data) {
        guard let rig, rig.engine.isRunning, rig.player.isPlaying else {
            stashForPlayback(data, alreadyCounted: true)
            requestRepair(reason: "抖动缓冲要放音频但引擎没在跑")
            return
        }
        schedule(data, on: rig, fromStash: true)
    }

    /// 引擎没在跑，这一段先压进 stash，账一起记上。
    /// `alreadyCounted`：抖动缓冲攒着时已经记过「还压着」了，别记两遍（2026-10-19）。
    private func stashForPlayback(_ pcm: Data, alreadyCounted: Bool = false) {
        // 挤掉的那一段**要单独记一笔**：它是永久丢失的声音，和"还压着"
        // 完全是两回事。以前这一下是静默的 `removeFirst()`。
        let dropped = stash.withLock { buf -> Int in
            var dropped = 0
            if buf.count >= Self.stashLimit { dropped = buf.removeFirst().count }
            buf.append(pcm)
            return dropped
        }
        playbackTally.withLock { tally in
            if !alreadyCounted { tally.addStashed(pcm.count) }
            if dropped > 0 { tally.addDropped(dropped) }
        }
    }

    /// 一句下行播报开始了（收到 `say_start`）。账清零。
    func beginUtterance(text: String) {
        let dropped = staleCallAudio.withLock { $0.open() }
        if dropped > 0 {
            AppLog.info("上一通电话剩下的 \(dropped) 字节下行音频没播（挂断 / 重拨之后到的），从这一句起照常播")
        }
        playbackTally.withLock { $0.begin(text: text) }
        // 一句开头就租播放（合成要几百毫秒，会话趁这段时间起来）；这一句收口前不还。
        touchPlayback(open: true, reason: "一句开念")
        // 新的一句：上一句的副本放掉（内存），看门狗重新上弦。
        recording.withLock { $0.reset() }
        watchdog.withLock { $0.reset() }
        // 抖动缓冲：这一句开头先攒一点余量再放（2026-10-19，`CallPlaybackPrimer`）。
        // 两条路都告诉一声，谁在接这一句的音频谁用得上；通话那边排到 `queue` 上，
        // 和随后的 `routeToCallPlayback` 同序。
        mainPrimer.withLock { $0.beginUtterance() }
        #if os(iOS)
        queue.async { [self] in callRig?.beginUtterance() }
        #endif
    }

    /// 一句念完了（收到 `say_end`）。返回那一行账，由 `AppModel` 打进日志。
    ///
    /// **返回字符串而不是自己打**：这一行要和「服务端那句的 `这句念完`」
    /// 并排读，打在 `AppModel` 里才和 transcript 那几行挨着，翻日志的人
    /// 不用在两个子系统之间来回跳。
    func utteranceSummary() -> String {
        // 这一句收口了：播报租约可以按「队列播空 + 安静一阵」还了（不在这里新租）。
        playbackActivity.withLock {
            $0.lastAt = ProcessInfo.processInfo.systemUptime
            $0.utteranceOpen = false
        }
        #if os(iOS)
        // 整句还不到 400 毫秒的短句，攒着的那点音频等不到死线就没人放它出来；
        // 抖动缓冲攒着的句尾也一样（2026-10-19）。
        queue.async { [self] in sealCallPlayback() }
        #endif
        // 主 rig 的抖动缓冲：句尾攒着的立刻放（2026-10-19）。要排在下面 `seal()` 之前，
        // 「排进队列」的账里才有它，不然整句播完那行会在句尾之前就打出来。
        if case .release(let data) = mainPrimer.withLock({ $0.seal() }) { releaseMainHeld(data) }
        // `say_end` = 这一句的音频不会再多了。封了口，「播出帧 ≥ 排进队列的帧」
        // 才真的等于整句播完（理由见 `PlaybackTally.sealed`）。
        let drainedAlready = playbackTally.withLock { $0.seal() }
        let line = playbackTally.withLock { $0.summary() } + "；" + playbackDiagnostics()
        // 短句会在 say_end 之前就把队列播空，那时收尾这行没有别的机会打。
        // 它会排在对账行**前面**一点（对账行由 `AppModel` 拿到返回值再打），
        // 顺序上略怪，但比彻底不打强。
        if drainedAlready { logDrainSummary() }
        return line
    }

    private func logDrainSummary() {
        let summary = playbackTally.withLock { $0.drainSummary() }
        AppLog.info(summary + "；" + playbackDiagnostics())
    }

    /// 小端 Int16 的下行 PCM → `AVAudioPCMBuffer`。
    ///
    /// **主 rig 和通话专用引擎共用同一份换算**：两条路放出来的必须是同一段
    /// 声音，各写一份迟早会差出一个字节序或者一个除数来。
    static func pcmBuffer(_ pcm: Data, format: AVAudioFormat) -> AVAudioPCMBuffer? {
        let samples = pcm.count / 2
        guard samples > 0,
              let buffer = AVAudioPCMBuffer(
                  pcmFormat: format, frameCapacity: AVAudioFrameCount(samples)
              ),
              let out = buffer.floatChannelData
        else { return nil }
        buffer.frameLength = AVAudioFrameCount(samples)
        pcm.withUnsafeBytes { raw in
            let ints = raw.bindMemory(to: Int16.self)
            for i in 0..<samples {
                // 小端 Int16 → [-1, 1]。服务端发的就是小端（Python 的
                // struct 默认、火山 TTS 的输出都是），Apple 平台也是小端，
                // 不用换字节序。
                out[0][i] = Float(ints[i]) / 32768.0
            }
        }
        return buffer
    }

    private func schedule(_ pcm: Data, on rig: Rig, fromStash: Bool = false) {
        guard let buffer = Self.pcmBuffer(pcm, format: playFormat) else { return }
        let samples = Int(buffer.frameLength)
        // 抖动缓冲的队列账（2026-10-19）：排之前先记上，回调可能比这行之后的代码先跑。
        let depthGeneration = mainDepth.withLock { $0.scheduled(samples * 2) }
        // **`.dataPlayedBack` 不是随手选的**：默认的 `.dataConsumed` 只说明
        // 播放节点把数据交出去了，而这次的 bug 恰恰是「交出去了、没人渲染」。
        // 只有 `.dataPlayedBack` 是硬件那一侧回来的，它一响就证明这块音频
        // 真的出了扬声器。读法见 `PlaybackTally.playedFrames`。
        rig.player.scheduleBuffer(
            buffer, at: nil, options: [], completionCallbackType: .dataPlayedBack
        ) { [weak self] _ in
            self?.mainDepth.withLock { $0.playedBack(samples * 2, generation: depthGeneration) }
            self?.notePlayedBack(frames: samples)
        }
        playbackTally.withLock { tally in
            if fromStash {
                tally.flushed(pcm.count)
            } else {
                tally.addScheduled(pcm.count)
            }
        }
    }

    /// 引擎修好之后，把停摆期间攒下的补播出去。
    private func flushStash() {
        #if os(iOS)
        // 通话中：响铃期间攒下的那几段归通话专用引擎。送进主 rig 的话，送的是
        // 一台在 CallKit 通话里已经被真机证明推不动一帧的引擎。
        if callPlaybackOwnsAudio {
            let chunks = drainStash()
            guard !chunks.isEmpty else { return }
            let bytes = chunks.reduce(0) { $0 + $1.count }
            AppLog.info(
                "补播响铃期间攒下的 \(chunks.count) 段音频（共 \(bytes) 字节）到通话专用播放引擎"
            )
            for chunk in chunks { routeToCallPlayback(chunk, fromStash: true) }
            return
        }
        #endif
        guard let rig, rig.engine.isRunning, rig.player.isPlaying else { return }
        let chunks = drainStash()
        guard !chunks.isEmpty else { return }
        let bytes = chunks.reduce(0) { $0 + $1.count }
        AppLog.info("补播引擎停摆期间攒下的 \(chunks.count) 段音频，共 \(bytes) 字节")
        for chunk in chunks { schedule(chunk, on: rig, fromStash: true) }
    }

    private func drainStash() -> [Data] {
        stash.withLock { buf -> [Data] in
            let all = buf
            buf.removeAll(keepingCapacity: true)
            return all
        }
    }

    /// 本地立刻停播。按下说话按钮时调 —— 服务端那边会打断 TTS，但已经在路上
    /// 和已经排进播放队列的那几百毫秒还会响，不清就是「我都开口了它还在说」。
    /// `inCall`（2026-09-28，「按住打断」）：CallKit 通话里只清通话这半边——通话专用
    /// 播放引擎排着的、兜底文件播放——**主 rig 一根手指都不动**（通话里它不归
    /// 我们播，`stop()/play()` 或者顺手 `requestRepair` 都可能去碰音频图）。
    func flushPlayback(inCall: Bool = false) {
        // 用户打断：这一句不会再有了，别让「句子还开着」把播报租约撑满 20 秒。
        playbackActivity.withLock {
            $0.lastAt = ProcessInfo.processInfo.systemUptime
            $0.utteranceOpen = false
        }
        // 用户开口了，这一句作废：副本放掉、看门狗撤掉。不撤的话 1.5 秒后那个
        // 检查还会醒过来，看见「排了 N 帧、播出 0 帧」就去降级——而这一句本来
        // 就是用户自己打断的，降级纯属添乱（还会白白挂掉一通电话）。
        recording.withLock { $0.reset() }
        watchdog.withLock { $0.reset() }
        #if os(iOS)
        // 通话这半边也要立刻闭嘴。引擎留着（电话还挂着，下一句照样用它），
        // 只把排着的清掉；兜底文件播放那条则整个撤掉。
        queue.async { [self] in
            callRig?.interrupt()
            let file = callFileLock.withLockUnchecked { slot -> CallFilePlayback? in
                let held = slot
                slot = nil
                return held
            }
            file?.stop()
        }
        #endif
        let dropped = stash.withLock { buf -> Int in
            let bytes = buf.reduce(0) { $0 + $1.count }
            buf.removeAll(keepingCapacity: true)
            return bytes
        }
        // 用户主动打断时扔掉的不算"丢失"——是他自己要的。但还是记一笔，
        // 免得日志上「排进队列的字节数对不上收到的」看起来像个 bug。
        if dropped > 0 {
            AppLog.info("打断播放：扔掉 stash 里还没播的 \(dropped) 字节（用户开口了）")
        }
        // 主 rig 抖动缓冲攒着还没放的也作废（2026-10-19）。通话里也清：那时它本该是空的，
        // 清一下不碰引擎。
        let held = mainPrimer.withLock { $0.discardPending() }
        if held > 0 { AppLog.info("打断播放：扔掉抖动缓冲里攒着没放的 \(held) 字节") }
        // 主 rig 不碰的前提是「会话在 CallKit 手里」。没有 CallKit 的 App 内通话（中国大陆店面，
        // 2026-12-03）里，回话就是主 rig 在放，打断 / 挂断时它也得当场闭嘴。
        if inCall, callKitOwnsMirror.withLock({ $0 }) { return }
        guard let rig, rig.engine.isRunning else {
            requestRepair(reason: "要打断播放但引擎停着")
            return
        }
        rig.player.stop()
        mainDepth.withLock { $0.reset() }
        rig.player.play()
    }

    // ── 挂断 / 重拨：旧通话的声音到此为止（2026-09-30 问题 2）──────

    /// 这通电话挂了：它的声音到此为止。stash 里压着的扔掉、通话这半边排着的清掉，
    /// 服务端下一句开念（`say_start`）之前来的下行音频一律不播。
    ///
    /// **要排在 `endCallKitCall` 前面调**（同一条串行队列，先来先做）：那边收线之后
    /// 的 `repair()` 会把 stash 补播到主 rig 上——真机 13:38 正是这样，旧通话的半句
    /// 回话在普通播放里响了起来，又被带进了紧跟着重拨的下一通电话。
    func endCallAudio(reason: String) {
        staleCallAudio.withLock { $0.close() }
        recording.withLock { $0.reset() }
        watchdog.withLock { $0.reset() }
        mainPrimer.withLock { _ = $0.discardPending() }
        queue.async { [self] in
            let dropped = drainStash().reduce(0) { $0 + $1.count }
            #if os(iOS)
            callRig?.interrupt()
            #endif
            AppLog.info(
                "通话结束（\(reason)）：旧通话的声音到此为止——stash 扔掉 \(dropped) 字节，"
                + "下一句开念之前来的下行音频一律不播"
            )
        }
    }

    /// 马上要打下一通电话：主 rig 上还排着的旧声音清掉、stash 清掉、下一句开念之前
    /// 不播。两路声音（主 rig 在放上一通的尾巴、新通话的专用引擎在起）不许同时占着。
    func prepareForNewCall() {
        staleCallAudio.withLock { $0.close() }
        recording.withLock { $0.reset() }
        watchdog.withLock { $0.reset() }
        mainPrimer.withLock { _ = $0.discardPending() }
        queue.async { [self] in
            let dropped = drainStash().reduce(0) { $0 + $1.count }
            var cleared = false
            if !callKitOwnsSession, let rig, rig.engine.isRunning, rig.player.isPlaying {
                rig.player.stop()
                mainDepth.withLock { $0.reset() }
                rig.player.play()
                cleared = true
            }
            AppLog.info(
                "要打下一通电话：主 rig 上排着的旧声音\(cleared ? "清掉了" : "没有")、"
                + "stash 扔掉 \(dropped) 字节——新通话从干净状态开始"
            )
        }
    }

    /// 上一通电话的音频还没收干净：我们这边还没收线、通话专用播放引擎 / 兜底文件播放
    /// 还在、或者系统还没把会话收回去（`didDeactivate`）。重拨看它（`CallRedialPolicy`）。
    var callAudioBusy: Bool {
        #if os(iOS)
        return callKitOwnsMirror.withLock { $0 } || callSessionHeld.withLock { $0 } || callPlaybackOwnsAudio
        #else
        return false
        #endif
    }

    // ── 通话内发声自检（第七轮）────────────────────────

    #if os(iOS)
    /// **自检探针 A**：拿 App 当前这台引擎和播放节点，播一段我们自己在内存里
    /// 算出来的正弦波。
    ///
    /// **它是对照组，所以刻意什么都不修**：不动会话、不换实例、不装 tap、
    /// 不碰 `inputNode`——要的就是把「现在失败的那条路」原样再跑一遍，好和
    /// B（新引擎）、C（绕开 AVAudioEngine）对照。唯一的例外是引擎/播放节点
    /// 没在跑时把它们拉起来：连跑都没跑的话这条探针什么也证明不了。
    ///
    /// 帧数用两套算法各读一遍，理由见 `CallSelfTestPlayback`。
    ///
    /// `activatedAt`：`didActivate` 到达的那一刻。**只用来算这台引擎是早于
    /// 还是晚于会话激活出生的**（第八轮，见 `CallSelfTestEngineIdentity`）。
    func runSelfTestProbeA(
        samples: [Float], waitSeconds: Double, activatedAt: Date,
        completion: @escaping (CallSelfTestPlayback) -> Void
    ) {
        queue.async { [self] in
            guard let rig else {
                completion(CallSelfTestPlayback(error: "引擎还没建出来"))
                return
            }
            // 这一轮 A 是唯一的被测对象，先把「被测的到底是谁」讲清楚。
            CallSelfTestRunner.log(engineIdentity(rig, activatedAt: activatedAt).logLine())
            CallSelfTestRunner.log(
                "探针 A 用的是第 \(rig.generation) 代引擎：" + playbackDiagnostics()
            )
            // **拉起来之前先读**：拉起来之后再读，读到的永远是 true，
            // 「本来就没在跑」和「本来就跑着」就分不出来了。
            let engineRunningBefore = rig.engine.isRunning
            let playerPlayingBefore = rig.player.isPlaying
            var startError: String?
            if !engineRunningBefore {
                do {
                    rig.engine.prepare()
                    try rig.engine.start()
                } catch {
                    startError = "engine.start() " + CallSelfTestFailure.describe(error)
                }
            }
            if !rig.player.isPlaying { rig.player.play() }
            guard let buffer = Self.selfTestBuffer(samples: samples, format: playFormat) else {
                completion(CallSelfTestPlayback(
                    error: [startError, "造不出 PCM buffer"]
                        .compactMap { $0 }.joined(separator: "；"),
                    engineRunningBefore: engineRunningBefore,
                    playerPlayingBefore: playerPlayingBefore
                ))
                return
            }
            let scheduled = Int(buffer.frameLength)
            let before = Self.selfTestPlayerSampleTime(rig.player)
            let played = OSAllocatedUnfairLock(initialState: 0)
            rig.player.scheduleBuffer(
                buffer, at: nil, options: [], completionCallbackType: .dataPlayedBack
            ) { _ in
                played.withLock { $0 += scheduled }
            }
            queue.asyncAfter(deadline: .now() + waitSeconds) {
                let after = Self.selfTestPlayerSampleTime(rig.player)
                completion(CallSelfTestPlayback(
                    scheduledFrames: scheduled,
                    playedFrames: played.withLock { $0 },
                    renderTimeFrames: CallSelfTestMath.playedFrames(
                        startSampleTime: before, endSampleTime: after
                    ),
                    error: startError,
                    engineRunningBefore: engineRunningBefore,
                    playerPlayingBefore: playerPlayingBefore,
                    engineRunningAfter: rig.engine.isRunning,
                    playerPlayingAfter: rig.player.isPlaying
                ))
            }
        }
    }

    /// 这台引擎的身份证（第八轮）。**只在 `queue` 上调**——`captureRoute`
    /// 是条裸字段，只在那条队列上读写。
    ///
    /// 每一项各自意味着什么，见 `CallSelfTestEngineIdentity` 的文档注释。
    private func engineIdentity(_ rig: Rig, activatedAt: Date) -> CallSelfTestEngineIdentity {
        CallSelfTestEngineIdentity(
            generation: rig.generation,
            objectID: String(UInt(bitPattern: ObjectIdentifier(rig.engine)), radix: 16),
            pure: rig.neverTouchInput,
            createdAt: CallSelfTest.stamp(rig.createdAt),
            secondsBeforeActivation: activatedAt.timeIntervalSince(rig.createdAt),
            captureRoute: captureRoute == .captureSession
                ? "AVCaptureSession 兜底（引擎那条 tap 已经放弃了）"
                : "AVAudioEngine 的 tap"
        )
    }

    /// `[Float]` → `AVAudioPCMBuffer`。探针 A、B 共用。
    static func selfTestBuffer(samples: [Float], format: AVAudioFormat) -> AVAudioPCMBuffer? {
        guard !samples.isEmpty,
              let buffer = AVAudioPCMBuffer(
                  pcmFormat: format, frameCapacity: AVAudioFrameCount(samples.count)
              ),
              let channel = buffer.floatChannelData
        else { return nil }
        buffer.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { source in
            guard let base = source.baseAddress else { return }
            channel[0].update(from: base, count: samples.count)
        }
        return buffer
    }

    /// 播放节点此刻渲染到第几个采样。节点还没开始渲染时是 `nil`，
    /// 换算规则见 `CallSelfTestMath.playedFrames(startSampleTime:endSampleTime:)`。
    static func selfTestPlayerSampleTime(_ player: AVAudioPlayerNode) -> Int64? {
        guard let nodeTime = player.lastRenderTime,
              let playerTime = player.playerTime(forNodeTime: nodeTime)
        else { return nil }
        return playerTime.sampleTime
    }
    #endif
}

/// 让 `AVAudioEngine` 能走 `EngineGuard`。协议是我们自己的，写在这里是因为
/// `AudioPolicy.swift` 刻意不 import AVFoundation（它要能在单测目标里编译）。
extension AVAudioEngine: RestartableAudioEngine {
    func prepareToStart() { prepare() }
    func startEngine() throws { try start() }
}

#if os(iOS)
/// 通话内发声自检的执行器（第七轮）。
///
/// **这一轮不修功能，只加诊断**。前六轮每一轮都是「基于一个未经验证的推测改
/// 一处 → 等用户拿 iPhone 试 → 通话里还是一个字都听不见」，第六轮那台「终身
/// 不碰 `inputNode` 的纯播放引擎」是最后一个这样的推测，真机上照样哑。所以
/// 这一轮把 ASR / 网关 / TTS / 报告流水线整个摘掉，在 CallKit 激活的会话里
/// 只播自己生成的正弦波，分三条互相独立的播放路径走一遍：
///
/// - **A**：App 现有的那台 `AVAudioEngine`（现在失败的那条路，对照组）；
/// - **B**：`didActivate` 之后才 new 出来的一台全新引擎；
/// - **C**：完全绕开 `AVAudioEngine`，WAV 文件 + `AVAudioPlayer`。
///
/// 三条组合起来能一次定案，判读表在 `CallSelfTestConclusion`（它那一行也会
/// 被直接打进日志，不用读日志的人自己推）。
///
/// **第八轮多了一个「只测探针 A」模式**（设置里那个从属开关，默认关）。上一
/// 轮真机跑完，用户的原话是「只响了两声，我感觉 A 并没有响啊」——三段音连着
/// 响，他没法排除自己错过了第一声，那次往返只换回一个"感觉"。开着这个模式时
/// 序列变成：D 照旧 → A 拉长到 3 秒 → 停 0.5 秒 → 用 C 那条**已被真机证明能
/// 出声**的路补一声 0.4 秒的收尾标记音，不跑 B。听感只剩两种：「长鸣→滴」=
/// A 是好的；只有「滴」= A 真的一帧都没出去。判据见
/// `CallSelfTestConclusion.readAOnly`，它同样会被打进日志。
///
/// **纯逻辑都不在这里**：波形、WAV 头、状态机、帧数换算、判读全在
/// `AudioPolicy.swift`（那个文件不 import AVFoundation，能被单测钉住）。
/// 这个类只负责把它们翻译成对音频框架的调用，以及把现场打进日志。
final class CallSelfTestRunner: @unchecked Sendable {
    /// 三条探针串行地跑在这条队列上。**不能用 `AudioIO` 那条**：探针 A 会在
    /// 那上面排 1.5 秒的延迟检查，共用的话 B、C 会被它顶到后面去。
    private let queue = DispatchQueue(label: "call-self-test")
    private var plan = CallSelfTestPlan()
    private var sounded: [CallSelfTestProbe: Bool] = [:]
    private var running = false
    /// `didActivate` 到达的那一刻。**只用来算探针 A 那台引擎是早于还是晚于
    /// 会话激活出生的**（第八轮，见 `CallSelfTestEngineIdentity`）。
    private var activatedAt = Date()
    /// 探针 B 那台一次性引擎。跑完立刻停掉并放掉——留着它就等于在这台机器上
    /// 又多了一个「输出端亮着」的引擎，会污染下一次自检。
    private var probeBEngine: AVAudioEngine?
    private var probeBPlayer: AVAudioPlayerNode?
    /// 探针 C 那个播放器。**必须留住引用**：不留的话它会在函数返回时被释放，
    /// 表现是「play() 返回 true 然后一声不响」。
    private var probeCPlayer: AVAudioPlayer?

    static func log(_ message: String) {
        AppLog.info("\(CallSelfTest.logPrefix) \(message)")
    }

    static func warn(_ message: String) {
        AppLog.warn("\(CallSelfTest.logPrefix) \(message)")
    }

    /// 会话此刻的全部现场。`didActivate` 那一刻、以及每个探针开始前各打一次。
    ///
    /// **这十项缺一不可**：category / mode / options 决定系统怎么给路由；
    /// 采样率和 `ioBufferDuration` 是硬件那一侧的实况；系统音量是 0 的话
    /// 一切正常也照样听不见；`isOtherAudioPlaying` 和
    /// `secondaryAudioShouldBeSilencedHint` 说明是不是别人占着这条路；
    /// `currentRoute` 的 outputs / inputs 才是声音真正会从哪儿出来。
    static func sessionSnapshot(_ when: String) -> String {
        let session = AVAudioSession.sharedInstance()
        func ports(_ list: [AVAudioSessionPortDescription]) -> String {
            list.isEmpty
                ? "空"
                : list.map { "\($0.portType.rawValue):\($0.portName)" }.joined(separator: "+")
        }
        return "\(when) 会话现场："
            + "category=\(session.category.rawValue)"
            + " mode=\(session.mode.rawValue)"
            + " options=\(session.categoryOptions.rawValue)"
            + " 采样率=\(Int(session.sampleRate))Hz"
            + " ioBufferDuration=\(String(format: "%.4f", session.ioBufferDuration))s"
            + " 系统音量=\(String(format: "%.2f", session.outputVolume))"
            + " 别人在放音频=\(session.isOtherAudioPlaying)"
            + " 该让路提示=\(session.secondaryAudioShouldBeSilencedHint)"
            + " outputs=[\(ports(session.currentRoute.outputs))]"
            + " inputs=[\(ports(session.currentRoute.inputs))]"
    }

    /// `didActivate` 到达之后开跑。**只从 `AppModel` 那一处调**，而且挡在
    /// `CallSelfTest.isOn` 后面。
    func run(using audio: AudioIO) {
        // **在这儿取时间，不是在队列里取**：这个方法就是从 `didActivate` 的
        // 回调上调进来的，跳一次队列已经差出几毫秒，而「引擎比会话激活早
        // 还是晚」这个判断有时就差在这几毫秒上。
        let arrived = Date()
        queue.async { [self] in
            guard !running else {
                Self.warn("上一轮自检还没跑完，这次忽略")
                return
            }
            running = true
            activatedAt = arrived
            let aOnly = CallSelfTest.isAOnly
            plan = CallSelfTestPlan(aOnly: aOnly)
            sounded = [:]
            if aOnly {
                Self.log(
                    "自检开始（\(CallSelfTest.stamp(arrived))，只测探针 A 模式）："
                    + "先用现有播放引擎播一声 \(CallSelfTestPlan.aOnlyProbeSeconds) 秒的 440Hz 长鸣，"
                    + "停 \(CallSelfTestPlan.aOnlyGapSeconds) 秒，再用 WAV + AVAudioPlayer 那条"
                    + "上一轮真机已证明能出声的路补一声 \(CallSelfTestPlan.markSeconds) 秒的 880Hz "
                    + "收尾标记音；不跑 B、不跑常规的 C。"
                    + "听到「长鸣→滴」= A 是好的；只听到「滴」= A 一帧都没出去"
                )
            } else {
                Self.log(
                    "自检开始（\(CallSelfTest.stamp(arrived))）：三条发声探针各 "
                    + "\(CallSelfTestPlan.probeSeconds) 秒，中间隔 \(CallSelfTestPlan.gapSeconds) 秒；"
                    + "全程只播自己生成的正弦波，不碰网关 / TTS / 已排队的报告音频"
                )
            }
            Self.log(Self.sessionSnapshot("didActivate 那一刻"))
            step(audio)
        }
    }

    private func step(_ audio: AudioIO) {
        guard let next = plan.advance() else {
            running = false
            if plan.aOnly {
                // 二选一的判据，和用户耳朵听到的两种听感一一对应。
                Self.log("只测探针 A 跑完。" + CallSelfTestConclusion.readAOnly(
                    a: sounded[.a] ?? false, mark: sounded[.mark] ?? false
                ))
            } else {
                Self.log("三条探针跑完。" + CallSelfTestConclusion.read(
                    a: sounded[.a] ?? false, b: sounded[.b] ?? false, c: sounded[.c] ?? false
                ))
            }
            Self.log("通话保持不动（自检不挂电话、也不播报告），听完自己按红键挂断即可")
            return
        }
        queue.asyncAfter(deadline: .now() + next.delay) { [self] in
            let started = CallSelfTest.stamp()
            Self.log(Self.sessionSnapshot("\(next.probe.label) 开始前（\(started)）"))
            let samples = CallSelfTestTone.float32(
                frequency: next.probe.frequency ?? 0,
                sampleRate: CallSelfTestPlan.sampleRate,
                seconds: next.seconds
            )
            switch next.probe {
            case .a:
                audio.runSelfTestProbeA(
                    samples: samples, waitSeconds: next.seconds, activatedAt: activatedAt
                ) { [self] playback in
                    // 回调落在 `AudioIO` 自己的队列上，先跳回我们这条。
                    queue.async { finish(next.probe, started, playback, audio) }
                }
            case .b:
                runProbeB(samples: samples) { [self] playback in
                    finish(next.probe, started, playback, audio)
                }
            case .c, .mark:
                // 同一条路（WAV + `AVAudioPlayer`）：C 是探针，收尾标记音是
                // 「这场自检确实跑完了」的凭据，只差频率和时长。
                runFilePlayback(probe: next.probe, seconds: next.seconds) { [self] playback in
                    finish(next.probe, started, playback, audio)
                }
            case .d:
                // 走不到：D 跑在接听那一刻（`CallProvider`），不在这个状态机里
                // （见 `CallSelfTestPlan.order`）。留着只为 switch 穷尽。
                finish(next.probe, started, CallSelfTestPlayback(), audio)
            }
        }
    }

    private func finish(
        _ probe: CallSelfTestProbe, _ startedAt: String,
        _ playback: CallSelfTestPlayback, _ audio: AudioIO
    ) {
        let result = CallSelfTestResult(probe: probe, startedAt: startedAt, playback: playback)
        sounded[probe] = result.soundedOut
        Self.log(result.logLine())
        // A 是第八轮唯一的被测对象：它跑完再照一次现场，和「开始前」那张并排
        // 读，路由 / 音量 / 谁在占着这条路有没有在播的过程中被动过，一眼可查。
        if probe == .a { Self.log(Self.sessionSnapshot("探针 A 结束后")) }
        step(audio)
    }

    // ── 探针 B：didActivate 之后才新建的引擎 ──────────────

    /// **整台引擎都是 `didActivate` 之后才 new 出来的**，而且从生到死没有
    /// 任何一行代码读过它的 `inputNode`——这正是要验的那个假设。
    private func runProbeB(
        samples: [Float], completion: @escaping (CallSelfTestPlayback) -> Void
    ) {
        guard let format = AVAudioFormat(
            standardFormatWithSampleRate: CallSelfTestPlan.sampleRate, channels: 1
        ) else {
            completion(CallSelfTestPlayback(error: "造不出 8k 单声道格式"))
            return
        }
        let engine = AVAudioEngine()
        let player = AVAudioPlayerNode()
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: format)
        probeBEngine = engine
        probeBPlayer = player
        do {
            engine.prepare()
            try engine.start()
        } catch {
            completion(CallSelfTestPlayback(
                error: "engine.start() " + CallSelfTestFailure.describe(error)
            ))
            releaseProbeB()
            return
        }
        guard let buffer = AudioIO.selfTestBuffer(samples: samples, format: format) else {
            completion(CallSelfTestPlayback(error: "造不出 PCM buffer"))
            releaseProbeB()
            return
        }
        Self.log(
            "探针 B 的新引擎已启动："
            + "outputNode=\(engine.outputNode.outputFormat(forBus: 0)) "
            + "mainMixer=\(engine.mainMixerNode.outputFormat(forBus: 0))"
        )
        let scheduled = Int(buffer.frameLength)
        let played = OSAllocatedUnfairLock(initialState: 0)
        player.scheduleBuffer(
            buffer, at: nil, options: [], completionCallbackType: .dataPlayedBack
        ) { _ in
            played.withLock { $0 += scheduled }
        }
        player.play()
        let before = AudioIO.selfTestPlayerSampleTime(player)
        queue.asyncAfter(deadline: .now() + CallSelfTestPlan.probeSeconds) { [self] in
            let after = AudioIO.selfTestPlayerSampleTime(player)
            completion(CallSelfTestPlayback(
                scheduledFrames: scheduled,
                playedFrames: played.withLock { $0 },
                renderTimeFrames: CallSelfTestMath.playedFrames(
                    startSampleTime: before, endSampleTime: after
                )
            ))
            releaseProbeB()
        }
    }

    private func releaseProbeB() {
        probeBPlayer?.stop()
        probeBEngine?.stop()
        probeBPlayer = nil
        probeBEngine = nil
    }

    // ── 探针 C / 收尾标记音：绕开 AVAudioEngine ──────────

    /// 写一个 WAV 到临时目录，用 `AVAudioPlayer` 播。
    ///
    /// **这条路和 `AVAudioEngine` 的 I/O 单元没有任何关系**，所以它是整个
    /// 自检里信息量最大的一条：C 出声而 A/B 不出声，结论就是「通话内播放别用
    /// `AVAudioEngine`」，后续直接改成文件 + `AVAudioPlayer` 播报。
    ///
    /// **第八轮起它有两个身份**：探针 C（三选一模式，880Hz / 1.5 秒），以及
    /// 「只测 A」模式末尾那声收尾标记音（880Hz / 0.4 秒）。用同一份代码是
    /// 故意的——标记音的全部价值就在于它走的是**上一轮真机已经证明能出声的
    /// 那条路**，换一份实现就不算同一条路了。
    private func runFilePlayback(
        probe: CallSelfTestProbe, seconds: Double,
        completion: @escaping (CallSelfTestPlayback) -> Void
    ) {
        let frequency = probe.frequency ?? 880
        let samples = CallSelfTestTone.int16(
            frequency: frequency,
            sampleRate: CallSelfTestPlan.sampleRate,
            seconds: seconds
        )
        let bytes = CallSelfTestWav.data(samples: samples, sampleRate: CallSelfTestPlan.sampleRate)
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("call-self-test-\(probe.rawValue)-\(Int(frequency)).wav")
        let player: AVAudioPlayer
        do {
            try bytes.write(to: url, options: .atomic)
            player = try AVAudioPlayer(contentsOf: url)
        } catch {
            completion(CallSelfTestPlayback(
                error: "写/开 WAV 失败 " + CallSelfTestFailure.describe(error)
            ))
            return
        }
        probeCPlayer = player
        player.volume = 1
        player.prepareToPlay()
        let accepted = player.play()
        Self.log(
            "\(probe.label)：\(bytes.count) 字节 WAV 落到 \(url.lastPathComponent)，"
            + "play() 返回 \(accepted)，文件时长 \(String(format: "%.2f", player.duration)) 秒"
        )
        let midway = OSAllocatedUnfairLock<Bool?>(initialState: nil)
        // **`currentTime` 要取两次的最大值**：播完之后它会归零，只在结束那一刻
        // 读的话，一段播得好好的音频会被读成 0 帧——那正好是这一轮最不能读错的数。
        let peak = OSAllocatedUnfairLock(initialState: 0.0)
        queue.asyncAfter(deadline: .now() + seconds / 2) {
            midway.withLock { $0 = player.isPlaying }
            peak.withLock { $0 = max($0, player.currentTime) }
        }
        queue.asyncAfter(deadline: .now() + seconds) { [self] in
            let seconds = peak.withLock { value -> Double in
                value = max(value, player.currentTime)
                return value
            }
            completion(CallSelfTestPlayback(
                scheduledFrames: samples.count,
                playedFrames: CallSelfTestMath.playedFrames(
                    currentTime: seconds, sampleRate: CallSelfTestPlan.sampleRate
                ),
                isPlayingMidway: midway.withLock { $0 },
                error: accepted ? nil : "AVAudioPlayer.play() 返回 false"
            ))
            player.stop()
            probeCPlayer = nil
        }
    }
}

// ── 通话内播报这条路（第九轮）────────────────────────────

/// **通话专用播放引擎。**
///
/// 前八轮在 CallKit 通话里一个字都没播出来。第八轮那场自检在 iPhone 15 上
/// 换回了唯一一条确定的情报：
///
/// - **探针 A**（App 那台现有引擎，440Hz）——一帧都没推出去；
/// - **探针 B**（`didActivate` **之后**才 new 出来的一台全新引擎，660Hz）——出声了；
/// - **探针 C**（WAV + `AVAudioPlayer`，880Hz）——出声了。
///
/// 我们**至今不知道** A 为什么是死的（0Hz 的 `inputNode`、实例年龄、重绑失效
/// ……查了六轮都没有定论），而「对旧实例 stop→start 重新协商 I/O」那条也已经
/// 被真机否掉了。所以这个类不解释，只照抄 B：
///
/// 1. `didActivate` 之后才 `AVAudioEngine()`；
/// 2. attach 一个全新的 `AVAudioPlayerNode`，`connect` 到 `mainMixerNode`；
/// 3. `prepare()` → `start()` → `scheduleBuffer(一整段)` → `player.play()`，
///    **这四步连着做完**（所以开播要等攒够一小段，见 `CallPlaybackPrimer`）；
/// 4. 通话结束 `stop()` 并整个放掉。
///
/// **刻意不做的每一件事，都是为了少一处和 B 的差异**：不采集、不装 tap、不挂
/// 值班保活那个静音节点、不参与 `repair()` / `rebuildEngine()` / 路由变化那套
/// 自愈，也**从生到死没有一行代码读过它的 `inputNode`**——读那个属性本身就会
/// 把 I/O 单元的输入端点亮（见文件头第六轮那段）。
///
/// **调用方全在 `AudioIO.queue` 上**，所以这里面没有锁：B 那几步同样是在一条
/// 串行队列上连着跑完的。
final class CallPlaybackEngine: @unchecked Sendable {
    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    private let format: AVAudioFormat
    /// 攒帧策略。只在 `AudioIO.queue` 上读写。开播之后还管抖动缓冲（2026-10-19）。
    private var primer = CallPlaybackPrimer()
    /// 播放节点里排着、硬件还没播完的字节（2026-10-19，抖动缓冲判断供用）。
    /// `.dataPlayedBack` 回调在引擎自己的线程上来，所以单独一把锁——这个类里
    /// 唯一的锁，锁里只有加减。
    private let depth = OSAllocatedUnfairLock(initialState: PlaybackQueueDepth())

    /// `sampleRate` 就是 `AudioIO.sampleRate`（8k）——和探针 B 用的一模一样。
    init?(sampleRate: Double) {
        guard let format = AVAudioFormat(
            standardFormatWithSampleRate: sampleRate, channels: 1
        ) else { return nil }
        self.format = format
        // 照抄 B，就这两句：attach 一个新节点，连到 mainMixer。
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: format)
    }

    func diagnostics() -> String {
        "通话专用引擎在跑=\(engine.isRunning) 播放节点在播=\(player.isPlaying)"
            + " 已开播=\(primer.started)"
            + " outputNode=\(engine.outputNode.outputFormat(forBus: 0))"
            + " mainMixer=\(engine.mainMixerNode.outputFormat(forBus: 0))"
    }

    /// 一段下行 PCM 进来。`now` 是抖动缓冲的死线时钟（`systemUptime`）。
    func accept(
        _ pcm: Data, now: TimeInterval, onPlayed: @escaping (Int) -> Void
    ) -> CallPlaybackSubmission {
        let queued = depth.withLock { $0.bytes }
        return submit(primer.accept(pcm, queuedBytes: queued, now: now), onPlayed: onPlayed)
    }

    /// 这一句播放队列被网络饿空了几次（2026-10-19）。
    var underruns: Int { primer.underruns }
    func underrunLogDue(now: TimeInterval) -> Bool { primer.underrunLogDue(now: now) }

    /// `say_start`：开播过的话，这一句开头先攒一点余量（2026-10-19）。
    func beginUtterance() { primer.beginUtterance() }

    /// `say_end`：攒着的立刻放（没开播的话就是开播），这一句不再攒（2026-10-19）。
    func seal(onPlayed: @escaping (Int) -> Void) -> CallPlaybackSubmission {
        submit(primer.seal(), onPlayed: onPlayed)
    }

    /// 抖动缓冲那一轮的死线：返回这一轮的编号，没在攒 / 排过了就 nil（2026-10-19）。
    func armRebufferDeadline() -> Int? { primer.armRebufferDeadline() }

    /// 抖动缓冲那一轮的死线到了（2026-10-19）。
    func rebufferDeadlinePassed(
        cycle: Int, onPlayed: @escaping (Int) -> Void
    ) -> CallPlaybackSubmission {
        submit(primer.deadlinePassed(cycle: cycle), onPlayed: onPlayed)
    }

    /// 别再等攒够了，现在就开播。
    func flushPrime(onPlayed: @escaping (Int) -> Void) -> CallPlaybackSubmission {
        submit(primer.flush(), onPlayed: onPlayed)
    }

    /// 该不该去排那条「攒不够也要开播」的死线。一台引擎只排一次。
    func armPrimeDeadline() -> Bool { primer.armDeadline() }

    /// 用户开口打断 / 服务端作废这一句：把排着的清掉。引擎和电话都还在，下一句
    /// 照样用它。还没开播、攒在 primer 里的那一段也扔掉（见 `discardPending`）。
    func interrupt() {
        primer.discardPending()
        guard primer.started else { return }
        player.stop()
        depth.withLock { $0.reset() }
        player.play()
    }

    func stop() {
        if let token = configObserver {
            NotificationCenter.default.removeObserver(token)
            configObserver = nil
        }
        player.stop()
        depth.withLock { $0.reset() }
        engine.stop()
    }

    /// 系统换路由（连上 / 断开耳机、用户手选输出）时会发 `AVAudioEngineConfigurationChange`
    /// 并把这台引擎停掉。`handler` 在任意线程上调，调用方自己排回 `AudioIO.queue`。
    private var configObserver: NSObjectProtocol?

    func observeConfigurationChange(_ handler: @escaping @Sendable () -> Void) {
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil
        ) { _ in handler() }
    }

    /// 已经开过播、却被系统停了：`prepare` → `start` → `play`，**不换实例、不重连节点**
    /// （2026-10-06，通话中连上 / 断开耳机）。没开过播（还在攒第一段）或者还在跑就什么
    /// 都不做、返回 nil——第一段到了自然会按新路由起。返回值写进日志。
    func reviveIfStopped() -> String? {
        guard primer.started, !engine.isRunning else { return nil }
        do {
            engine.prepare()
            try engine.start()
        } catch {
            return "想重新拉起，engine.start() " + CallSelfTestFailure.describe(error)
        }
        player.play()
        return "已重新 start + play（不换实例）"
    }

    private func submit(
        _ prime: CallPlaybackPrime, onPlayed: @escaping (Int) -> Void
    ) -> CallPlaybackSubmission {
        switch prime {
        case .hold:
            return .held
        case .start(let pcm):
            // **这四步连着做完，中间一个字都别插**——真机上出过声的就是这个形状。
            do {
                engine.prepare()
                try engine.start()
            } catch {
                return .engineDead("engine.start() " + CallSelfTestFailure.describe(error))
            }
            guard let bytes = schedule(pcm, onPlayed: onPlayed) else {
                return .engineDead("造不出 PCM buffer（\(pcm.count) 字节）")
            }
            player.play()
            AppLog.info(
                "通话专用播放引擎开播：prepare→start→scheduleBuffer(\(bytes) 字节)→play() "
                + "一步不差地照探针 B 走完了；\(diagnostics())"
            )
            return .scheduled(bytes)
        case .stream(let pcm), .release(let pcm):
            // `.release`：抖动缓冲攒着的合成一段（2026-10-19）。引擎早就在渲染了，
            // 和流式追加一样排进去就行。
            guard let bytes = schedule(pcm, onPlayed: onPlayed) else { return .held }
            return .scheduled(bytes)
        }
    }

    private func schedule(_ pcm: Data, onPlayed: @escaping (Int) -> Void) -> Int? {
        guard let buffer = AudioIO.pcmBuffer(pcm, format: format) else { return nil }
        let frames = Int(buffer.frameLength)
        let bytes = frames * 2
        // 排之前先记上（2026-10-19）：回调可能比这行之后的代码先跑。
        let generation = depth.withLock { $0.scheduled(bytes) }
        // `.dataPlayedBack` 是唯一能问到硬件那一侧的回调，看门狗判的就是它。
        player.scheduleBuffer(
            buffer, at: nil, options: [], completionCallbackType: .dataPlayedBack
        ) { [depth] _ in
            depth.withLock { $0.playedBack(bytes, generation: generation) }
            onPlayed(frames)
        }
        return pcm.count
    }
}

/// **通话内那条兜底出声路**：把报告音频写成 WAV，用 `AVAudioPlayer` 播。
///
/// **为什么它排在「结束通话重播」前面**：真机上探针 C 走的就是这条，出过声。
/// 而结束通话要用户先听着电话被挂掉、再等整句从头来一遍。能在通话里救就别
/// 挂电话——最坏也只是起播晚一点，人还在这通电话里。
///
/// **一段接一段地续播**：`AVAudioPlayer` 吃的是整个文件，没法往里追加，而报告
/// 音频还在流式往下来。所以当前这段播完了就把这期间攒下的写成下一段接着播。
/// 段与段之间有一点点缝，但比听不到强得多。
///
/// **`playedFrames` 是给看门狗第二级用的**：这条路不回调 `.dataPlayedBack`，
/// 硬件到底走了多少只能问 `AVAudioPlayer.currentTime`，所以自己按 `tickSeconds`
/// 采样着记。**要取最大值**——一段播完之后 `currentTime` 会归零，只在结束那
/// 一刻读的话，一段放得好好的音频会被读成 0 帧。
final class CallFilePlayback: @unchecked Sendable {
    /// 多久看一眼当前这段播完了没、走到哪了。
    private static let tickSeconds: Double = 0.2

    private let queue = DispatchQueue(label: "call-file-playback")
    private let progress = OSAllocatedUnfairLock(initialState: Progress())

    private struct Progress: Equatable {
        /// 之前那些段加起来播出的帧。
        var doneFrames = 0
        /// 正在播的这一段走到第几帧。
        var currentFrames = 0
        var segments = 0
        var total: Int { doneFrames + currentFrames }
    }

    // 下面这几个只在自己那条 `queue` 上读写。
    private var pending = Data()
    private var player: AVAudioPlayer?
    private var stopped = false
    private var written = 0

    /// 硬件那一侧到此为止走了多少帧（含正在播的这一段）。
    var playedFrames: Int { progress.withLock { $0.total } }
    var segmentsPlayed: Int { progress.withLock { $0.segments } }

    /// 交一段 PCM 进来。当前没在播就立刻起一段，在播就攒着等它播完。
    func append(_ pcm: Data) {
        queue.async { [self] in
            guard !stopped else { return }
            pending.append(pcm)
            pump()
        }
    }

    func stop() {
        queue.async { [self] in
            stopped = true
            player?.stop()
            player = nil
            pending.removeAll()
        }
    }

    private func pump() {
        guard !stopped, player == nil, !pending.isEmpty else { return }
        let pcm = pending
        pending.removeAll(keepingCapacity: true)
        written += 1
        let bytes = CallSelfTestWav.data(pcm: pcm, sampleRate: AudioIO.sampleRate)
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("call-report-\(written).wav")
        let next: AVAudioPlayer
        do {
            try bytes.write(to: url, options: .atomic)
            next = try AVAudioPlayer(contentsOf: url)
        } catch {
            AppLog.error(
                "通话内兜底文件播放：第 \(written) 段写/开 WAV 失败 "
                + CallSelfTestFailure.describe(error)
            )
            return
        }
        next.volume = 1
        next.prepareToPlay()
        let accepted = next.play()
        AppLog.info(
            "通话内兜底文件播放：第 \(written) 段 \(pcm.count) 字节"
            + "（≈\(String(format: "%.2f", next.duration)) 秒）落到 \(url.lastPathComponent)，"
            + "play() 返回 \(accepted)"
        )
        guard accepted else { return }
        player = next
        queue.asyncAfter(deadline: .now() + Self.tickSeconds) { [self] in tick() }
    }

    private func tick() {
        guard !stopped, let current = player else { return }
        let frames = CallSelfTestMath.playedFrames(
            currentTime: current.currentTime, sampleRate: AudioIO.sampleRate
        )
        // 取最大值，理由见类型上的注释。
        progress.withLock { $0.currentFrames = max($0.currentFrames, frames) }
        guard !current.isPlaying else {
            queue.asyncAfter(deadline: .now() + Self.tickSeconds) { [self] in tick() }
            return
        }
        // 这一段播完了：帧数结转，接着放下一段（攒着的话）。
        progress.withLock {
            $0.doneFrames += $0.currentFrames
            $0.currentFrames = 0
            $0.segments += 1
        }
        player = nil
        pump()
    }
}
#endif

#if os(iOS)
/// 兜底采集源在 `AudioIO` 眼里的样子：巡查/重起只要这三样。
///
/// 真的是 `AVCaptureSession`（它本来就有这三个成员，扩展一行就对上）；
/// DEBUG 下 `-fakeCaptureFile` 换成 `AudioIO.FakeCaptureSource`，模拟器上才
/// 走得到「兜底 + 纯播放引擎」那整套状态。
protocol CaptureSourceHandle: AnyObject {
    var isRunning: Bool { get }
    var isInterrupted: Bool { get }
    func stopRunning()
}

extension AVCaptureSession: CaptureSourceHandle {}
#endif

/// 服务端 `say_abort`（这句作废）时由 `SayAbort.apply` 调（2026-09-29）。
/// 通话里走 `flushPlayback(inCall: true)`：只清通话播放那一侧，主 rig 不动。
extension AudioIO: PlaybackFlushing {}
