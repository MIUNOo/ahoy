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
final class AudioIO: @unchecked Sendable {
    static let sampleRate: Double = 8000
    static let frameSamples = 160
    static let frameBytes = frameSamples * 2

    /// 攒够一帧就调一次。**在音频实时线程上调**，里面别做重活。
    var onFrame: ((Data) -> Void)?

    /// 采集这半边活没活过来/死掉了。**在 `queue` 上调**，不是主线程。
    ///
    /// **为什么必须有这条回调**：M7 之前 UI 只知道「系统授权给了没有」，
    /// 不知道 tap 到底装上没有。授权给了但 tap 没装上时（真机上 0Hz 那条路），
    /// 按钮照亮、`talk_start` 照发、音频一帧没有，界面上零迹象——这条回调
    /// 就是把那个真值捅到界面上去，让失败是响的。
    var onCaptureAliveChanged: ((Bool) -> Void)?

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
    /// 引擎的起停全在这条队列上。理由见 `start()`。
    private let queue = DispatchQueue(label: "audio-io")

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
    func start() {
        queue.async { [self] in
            installSessionObserversIfNeeded()
            activateSession()
            requestMicrophoneAccess()
            ensureEngineRunning(reason: "启动")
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
            activateSession()
            // 上一轮放弃过就再给一次机会：用户很可能正是去系统设置里把麦克风
            // 打开了才切回来的。
            resetInputRetry()
            repair(reason: "回到前台")
        }
    }

    /// 进会话页时调：装麦克风 tap。
    ///
    /// **为什么不和播放一起起**：装 tap 会改音频图，引擎必须停一次再起
    /// （见 `installInput()`），而那一停会把已经排进播放队列的音频丢掉。
    /// 放在进会话这一刻，它先于问候语的 TTS 首包发生（合成要几百毫秒），
    /// 不会把「你好，我在」拦腰截断。
    ///
    /// 幂等：进出会话页会反复调，装过就不再动音频图。
    ///
    /// **每调一次就重开一轮重试**（`resetInputRetry()` 把上一轮的放弃清掉）。
    /// 所以 `AppModel` 在两个地方调它：进会话页，以及**每一次按住说话时发现
    /// 采集没活着**。用户按下按钮就是最强的「我现在就要说话」信号，那一刻
    /// 值得把 5 秒的重试窗口整个再花一遍——上一轮的坑正是「烧完 3 秒就永久
    /// 放弃，之后再按一百次都没人再试」。
    func startInput() {
        wantsInput.withLock { $0 = true }
        queue.async { [self] in
            resetInputRetry()
            installInputIfPossible()
        }
    }

    /// 马上要报一通来电了（iOS，M7）。**在 `reportNewIncomingCall` 之前调。**
    ///
    /// 苹果对 CallKit 的要求是「报来电前把 category 配好，接听后等
    /// `didActivate` 再动音频」。这里做前半句：把 `.playAndRecord/.voiceChat`
    /// 配上，但**不再自己 `setActive(true)`** —— 从这一刻起会话的归属交给
    /// 系统，理由见 `callKitPending` 上的注释。
    func prepareForCallKitCall() {
        #if os(iOS)
        queue.async { [self] in
            callKitPending = true
            AppLog.info("要报来电了：先配好音频 category，会话激活交给 CallKit")
            activateSession()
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
        queue.async { [self] in
            callKitActive = true
            callKitPending = false
            // 系统已经激活了，我们的"就绪"标记要跟上——否则
            // `EngineLifecyclePolicy.birth` 那道 `sessionActive` 闸会一直
            // 拦着不让建引擎，接听之后引擎压根不存在。
            sessionActive = true
            AppLog.info(
                "CallKit 交出音频会话（引擎在跑=\(isEngineRunning)，"
                + "stash 里压着 \(stash.withLock { $0.count }) 段），重新绑定引擎并补播"
            )
            #if os(iOS)
            // 先定路由再重绑引擎：引擎 start 的那一刻会按当时的输出路由去协商
            // 格式，反过来的话得多绑一次。
            applyCallKitOutputRoute()
            #endif
            rebindEngineForCallKit()
            repair(reason: "CallKit 交出会话")
        }
    }

    /// `didActivate` 里**无条件**把引擎重新绑一遍。这是第四轮修复的核心。
    ///
    /// **为什么不能沿用 `ensureEngineRunning`**：它走 `EngineGuard.ensureRunning`，
    /// 看见引擎在跑就返回 `.alreadyRunning` 什么都不做——而这次的病根恰恰是
    /// 「在跑的那个引擎绑错了 I/O」。上一轮日志里那两行挨着的：
    ///
    /// ```
    /// INFO 音频引擎已启动（路由变化，第 3 代实例…）   ← 还没 didActivate 就起来了
    /// INFO CallKit 交出音频会话（引擎在跑=true …）    ← 于是这里什么都没做
    /// ```
    ///
    /// 所以这里按 `CallKitAudioPolicy.rebind` 走：在跑就 stop 再 start。
    ///
    /// **顺带治了采样率对不上那件事**：`playFormat` 是 8k，而 CallKit 会话的
    /// 硬件是 48k。`player → mainMixerNode` 那条连接是在 `makeRig()` 里按 8k
    /// 定死的（这没问题，混音器负责升采样），但 `mainMixerNode → outputNode`
    /// 那条是引擎在 **start 的时候**按当前硬件格式协商的。激活前 start 过的
    /// 引擎，协商用的是激活前那套输出格式；stop 再 start 会把它重新协商一遍。
    /// 真实的输出格式打在 `playbackDiagnostics()` 里（`outputNode=…`），
    /// 采样率是 0 或者和会话对不上都是线索。
    private func rebindEngineForCallKit() {
        guard let rig = ensureRig(reason: "CallKit 交出会话", playbackWanted: true) else {
            AppLog.warn("didActivate 了却建不出引擎（会话或权限没就绪），这通电话多半是哑的")
            return
        }
        switch CallKitAudioPolicy.rebind(engineRunning: rig.engine.isRunning) {
        case .stopThenStart:
            AppLog.info(
                "didActivate：引擎（第 \(rig.generation) 代）已经在跑，但它绑的是 CallKit "
                + "激活之前那套 I/O——stop 再 start 强制重新绑定"
            )
            // 播放节点也要停：它排的 buffer 挂在旧的渲染链路上，引擎一停就作废。
            // stash 那边还压着原始 PCM，下面 `flushStash()` 会重新排一遍。
            rig.player.stop()
            rig.engine.stop()
        case .start:
            AppLog.info("didActivate：引擎（第 \(rig.generation) 代）没在跑，直接启动")
        }
        do {
            rig.engine.prepare()
            try rig.engine.start()
        } catch {
            AppLog.error(
                "didActivate 重新绑定引擎失败：\(error.localizedDescription)——整个换实例再来一次"
            )
            rebuildEngine(reason: "didActivate 重新绑定失败")
            return
        }
        rig.player.play()
        restoreKeepAlive()
        flushStash()
        AppLog.info("didActivate 重新绑定完成：\(playbackDiagnostics())")
    }

    /// CallKit 收回音频会话（通话结束、或被别的通话抢走）。
    ///
    /// **绝不 `setActive(false)`**（全文件的铁律，见文件头）：那一下会连带停掉
    /// 引擎，而没人负责再把它拉起来。这里只把"会话就绪"的账改回去，让下一次
    /// `activateSession()` 真的去激活一次。
    func handleCallKitDeactivation() {
        #if os(iOS)
        queue.async { [self] in
            callKitActive = false
            sessionActive = false
            AppLog.info("CallKit 收回音频会话（引擎在跑=\(isEngineRunning)），等下一次激活")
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
            guard callKitOwnsSession else { return }
            callKitPending = false
            callKitActive = false
            AppLog.info("CallKit 通话结束（\(reason)），音频会话的归属交回给我们")
            // 通话期间会话是系统激活的，收回之后要自己激活一次，否则值班保活
            // 的静音会停在那儿，进程随时被回收。
            sessionActive = false
            repair(reason: "CallKit 通话结束")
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
    func setKeepAlive(_ on: Bool) {
        #if os(iOS)
        queue.async { [self] in
            let already = keepingAlive.withLock { $0 }
            guard already != on else { return }
            keepingAlive.withLock { $0 = on }
            if on {
                // `playbackWanted: true`：保活本来就是「一直播一段静音」，
                // 它就是个播放需求。不给这个的话，麦克风权限被拒的机器上
                // 引擎永远不会被建出来，值班开关点了等于没点。
                guard ensureEngineRunning(reason: "值班保活", playbackWanted: true) else {
                    AppLog.warn("值班保活挂不上：引擎起不来，退后台后进程随时会被回收")
                    return
                }
                scheduleSilence()
                AppLog.info("值班保活已开启（静音音频会话挂着）")
            } else {
                rig?.keepAlivePlayer.stop()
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
    @discardableResult
    private func ensureRig(reason: String, playbackWanted: Bool) -> Rig? {
        if let existing = rig { return existing }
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
            return makeRig(bornWithoutRecordPermission: false, reason: reason)
        case .createPlaybackOnly:
            AppLog.warn(
                "录音权限还没到手，但有音频要播——先建一个只播放的引擎（\(reason)）；"
                + "它的输入侧注定是 0Hz，权限一到手第一件事就是整个换掉"
            )
            return makeRig(bornWithoutRecordPermission: true, reason: reason)
        }
    }

    /// 造一代新的：新引擎 + 新播放节点，接好线、prepare、装上引擎级观察者。
    /// 只在 `queue` 上调。
    private func makeRig(bornWithoutRecordPermission: Bool, reason: String) -> Rig {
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
            bornWithoutRecordPermission: bornWithoutRecordPermission, generation: rigGeneration
        )
        #else
        let fresh = Rig(
            engine: engine, player: player,
            bornWithoutRecordPermission: bornWithoutRecordPermission, generation: rigGeneration
        )
        #endif
        engine.prepare()
        rigLock.withLockUnchecked { $0 = fresh }
        installEngineObserver(for: fresh)
        AppLog.info(
            "新建 AVAudioEngine 实例（第 \(rigGeneration) 代，\(reason)，"
            + "带录音权限=\(!bornWithoutRecordPermission)）"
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
    @discardableResult
    private func rebuildEngine(reason: String) -> Rig? {
        AppLog.warn("整个重建 AVAudioEngine 实例（\(reason)）——reset() 拆不掉 I/O 单元，换实例才是唯一出路")
        if let old = rig {
            // 先摘 tap 再停：反过来的话 tap 回调可能正踩在一个正在拆的图上。
            if captureRoute == .audioEngine, hasInput.withLock({ $0 }) {
                old.engine.inputNode.removeTap(onBus: 0)
            }
            old.player.stop()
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
        activateSession()
        // 换实例之后的第一件事是把播放拉回来：stash 里可能正压着问候语。
        guard let fresh = ensureRig(reason: reason, playbackWanted: true) else {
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

    /// 引擎起不来这件事该记多重。
    ///
    /// **CallKit 手上那几次不算故障**：响铃/通话期间会话归 `callservicesd`，
    /// 系统拒绝我们 start 是它在说「现在不是你的音频」（真机日志里的
    /// `AUIOClient_StartIO failed (2003329396)` 和 `561017449`——后者是
    /// `'!pri'`，优先级不够）。上一轮那三行血红的 `ERROR 音频引擎启动失败`
    /// 全是这个，既吓人又把注意力从真正的病根上引开。等 `didActivate` 一到
    /// `rebindEngineForCallKit()` 会把引擎正经绑一遍，那时候起不来才是真的坏。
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
    /// 四个真值缺一不可：引擎在不在跑、播放节点在不在播（两者都为真、声音
    /// 却没出来，那就是绑错了 I/O）、`outputNode` 协商出来的输出格式
    /// （采样率 0 或者和会话对不上都是线索，见 `rebindEngineForCallKit`）、
    /// 以及输出路由和音量。
    private func playbackDiagnostics() -> String {
        guard let rig else { return "引擎还没建出来" }
        var line = "引擎在跑=\(rig.engine.isRunning)"
            + " 播放节点在播=\(rig.player.isPlaying)"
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
    private func notePlayedBack(frames: Int) {
        guard playbackTally.withLock({ $0.playedBack(frames: frames) }) else { return }
        logDrainSummary()
    }

    /// 一次把会话、引擎、攒下的音频、保活静音、tap 全复查一遍。全都幂等。
    ///
    /// **顺序有讲究**：先补播、最后才碰输入。装 tap（以及 `inputNode` 这个
    /// 属性本身）会动音频图，模拟器上实测能把刚起来的引擎又弄停 —— 把
    /// `flushStash()` 排在它后面的话，攒下的问候语正好卡在那一下里，永远补
    /// 不出去。用户等的是声音，先给声音。
    private func repair(reason: String) {
        activateSession()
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
    private func activateSession() {
        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        do {
            if session.category != .playAndRecord || session.mode != .voiceChat {
                try session.setCategory(
                    .playAndRecord, mode: .voiceChat,
                    options: [.defaultToSpeaker, .allowBluetooth]
                )
            }
            // **CallKit 通话期间不许自己激活**：那一刻会话归 `callservicesd` 管，
            // 我们再 setActive 一次就是在抢，抢输了只留下一行 error，而表现是
            // 「接听了却没声音」——M7 真机上那条路的第二颗钉子。系统会在接听时
            // 替我们激活并回调 `didActivate`（→ `handleCallKitActivation`）。
            if callKitOwnsSession {
                AppLog.info(
                    "会话归 CallKit 管（待接听=\(callKitPending) 通话中=\(callKitActive)），"
                    + "只配 category 不自己激活；就绪=\(sessionActive)"
                )
                return
            }
            // setActive(true) 重复调是幂等的；**任何地方都不许 setActive(false)**，
            // 那一下会连带停掉引擎，而没人负责再把它拉起来。
            try session.setActive(true)
            if !sessionActive {
                sessionActive = true
                AppLog.info(
                    "AVAudioSession 就绪：playAndRecord / voiceChat，"
                    + "硬件采样率 \(Int(session.sampleRate))Hz，输入通道 \(session.inputNumberOfChannels)"
                )
            }
        } catch {
            sessionActive = false
            AppLog.error("AVAudioSession 激活失败：\(error.localizedDescription)")
        }
        #else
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
    private func applyCallKitOutputRoute() {
        let session = AVAudioSession.sharedInstance()
        guard Self.callKitPrefersSpeaker else {
            AppLog.info("输出路由交给系统默认（callKitPrefersSpeaker=false）：\(outputDiagnostics())")
            return
        }
        do {
            try session.overrideOutputAudioPort(.speaker)
        } catch {
            AppLog.warn("切扬声器外放失败：\(error.localizedDescription)，只能听系统给的路由")
        }
        AppLog.info("已要求扬声器外放，实际生效的输出路由：\(outputDiagnostics())")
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
            let now = currentInputFormat()
            // 只在输入格式真的变了时才重装 tap。无条件重装的话，重装本身
            // （stop/start 引擎）又可能触发一条重配通知，转成死循环。
            if captureRoute == .captureSession {
                // 兜底那条不挂在引擎上，引擎怎么重配都跟它没关系。碰它只会
                // 把一条正在好好收音的路拆掉。
                AppLog.info("引擎重配（在跑=\(isEngineRunning)），采集走的是 AVCaptureSession，不动它")
            } else if let old = installedInputFormat,
               now.sampleRate > 0,
               now.sampleRate != old.sampleRate || now.channelCount != old.channelCount {
                AppLog.warn(
                    "引擎重配：输入格式 \(Int(old.sampleRate))Hz → \(Int(now.sampleRate))Hz，重装 tap"
                )
                dropInput()
            } else {
                AppLog.info("引擎重配（在跑=\(isEngineRunning)），复查一遍")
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
            AppLog.info("音频路由变了（reason=\(raw)，引擎在跑=\(isEngineRunning)）")
            // 插拔耳机/蓝牙这两种是真的换了输入设备，tap 得重装。
            // `.categoryChange` 和 `.routeConfigurationChange` 不碰 —— 我们
            // 自己 setCategory 就会触发它们，跟着重装会打转。
            if reason == .newDeviceAvailable || reason == .oldDeviceUnavailable {
                dropInput()
            }
            resetInputRetry()
            repair(reason: "路由变化")
        }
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
        guard keepingAlive.withLock({ $0 }), let rig, rig.engine.isRunning,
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
        guard Self.microphoneAuthorization == .authorized else {
            AppLog.warn("麦克风还没授权，这次进会话只能听不能说")
            return
        }
        // 取格式之前必须先确保会话活着：不活着时它给的是 0Hz。
        activateSession()

        #if os(iOS)
        // 上一轮已经判过死刑了，别再从头烧 5 秒重试走同一条死路。
        if engineInputHopeless {
            if startCaptureSessionFallback(reason: "上一轮已认定引擎输入拿不到") { return }
            // 兜底也起不来（没有采集设备之类），那就退回去正常走一遍重试。
            engineInputHopeless = false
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
        let input = rig.engine.inputNode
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
        let input = rig.engine.inputNode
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
            if captureRoute == .audioEngine {
                rig?.engine.inputNode.removeTap(onBus: 0)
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
        onCaptureAliveChanged?(alive)
    }

    // ── 兜底采集：AVCaptureSession（iOS）────────────────

    #if os(iOS)
    /// 兜底采集会话。`nil` = 没在用（正路好着，或者这台机器上根本起不来）。
    /// 只在 `queue` 上读写。
    private var captureSession: AVCaptureSession?

    /// 采集回调的落点。
    ///
    /// **单独一条队列**：`AVCaptureAudioDataOutput` 的回调是串行地往这条队列上
    /// 投的，不能用 `queue`——那条队列上有 `startRunning()`、`engine.start()`
    /// 这种能阻塞几百毫秒的活，音频回调堵在后面就是丢帧。
    private let captureCallbackQueue = DispatchQueue(label: "audio-io-capture")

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
            return true
        }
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
        captureSession = session
        captureRoute = .captureSession
        engineInputHopeless = true
        // 转换器等第一个 sample buffer 到了再按真实格式建——采集栈给什么格式
        // 事先不好说（多半是 48kHz Int16，但耳机/蓝牙上会变）。
        converter = nil
        installedInputFormat = nil
        setCaptureAlive(true)
        AppLog.info(
            "引擎输入拿不到，采集改走 AVCaptureSession（\(reason)，设备：\(device.localizedName)）；"
            + "播放仍旧走 AVAudioEngine，上层无感"
        )
        return true
    }

    private func stopCaptureSessionFallback() {
        guard let session = captureSession else { return }
        captureSession = nil
        captureRoute = .audioEngine
        session.stopRunning()
        AppLog.info("兜底采集已停")
    }

    /// 采集栈给的一块音频。**在 `captureCallbackQueue` 上调**，别做重活。
    ///
    /// `CMSampleBuffer` → `AVAudioPCMBuffer` 之后就并回正路那条流水线
    /// （`converter` → `wireFormat` → `onFrame`），上层完全分不出来是哪条路
    /// 采的：`isCapturing` 照常为真、帧计数照常走。
    fileprivate func captureFromSampleBuffer(_ sampleBuffer: CMSampleBuffer) {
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
        if !frames.isEmpty { tally.withLock { $0.add(frames.count) } }
        for frame in frames { onFrame?(frame) }
    }

    // ── 下行 ────────────────────────────────────────────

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
        playbackTally.withLock { $0.addReceived(pcm.count) }
        guard let rig, rig.engine.isRunning, rig.player.isPlaying else {
            // 挤掉的那一段**要单独记一笔**：它是永久丢失的声音，和"还压着"
            // 完全是两回事。以前这一下是静默的 `removeFirst()`。
            let dropped = stash.withLock { buf -> Int in
                var dropped = 0
                if buf.count >= Self.stashLimit { dropped = buf.removeFirst().count }
                buf.append(pcm)
                return dropped
            }
            playbackTally.withLock { tally in
                tally.addStashed(pcm.count)
                if dropped > 0 { tally.addDropped(dropped) }
            }
            requestRepair(reason: "要播音频但引擎没在跑")
            return
        }
        schedule(pcm, on: rig)
    }

    /// 一句下行播报开始了（收到 `say_start`）。账清零。
    func beginUtterance(text: String) {
        playbackTally.withLock { $0.begin(text: text) }
    }

    /// 一句念完了（收到 `say_end`）。返回那一行账，由 `AppModel` 打进日志。
    ///
    /// **返回字符串而不是自己打**：这一行要和「服务端那句的 `这句念完`」
    /// 并排读，打在 `AppModel` 里才和 transcript 那几行挨着，翻日志的人
    /// 不用在两个子系统之间来回跳。
    func utteranceSummary() -> String {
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

    private func schedule(_ pcm: Data, on rig: Rig, fromStash: Bool = false) {
        let samples = pcm.count / 2
        guard samples > 0,
              let buffer = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: AVAudioFrameCount(samples)),
              let out = buffer.floatChannelData
        else { return }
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
        // **`.dataPlayedBack` 不是随手选的**：默认的 `.dataConsumed` 只说明
        // 播放节点把数据交出去了，而这次的 bug 恰恰是「交出去了、没人渲染」。
        // 只有 `.dataPlayedBack` 是硬件那一侧回来的，它一响就证明这块音频
        // 真的出了扬声器。读法见 `PlaybackTally.playedFrames`。
        rig.player.scheduleBuffer(
            buffer, at: nil, options: [], completionCallbackType: .dataPlayedBack
        ) { [weak self] _ in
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
        guard let rig, rig.engine.isRunning, rig.player.isPlaying else { return }
        let chunks = stash.withLock { buf -> [Data] in
            let all = buf
            buf.removeAll(keepingCapacity: true)
            return all
        }
        guard !chunks.isEmpty else { return }
        let bytes = chunks.reduce(0) { $0 + $1.count }
        AppLog.info("补播引擎停摆期间攒下的 \(chunks.count) 段音频，共 \(bytes) 字节")
        for chunk in chunks { schedule(chunk, on: rig, fromStash: true) }
    }

    /// 本地立刻停播。按下说话按钮时调 —— 服务端那边会打断 TTS，但已经在路上
    /// 和已经排进播放队列的那几百毫秒还会响，不清就是「我都开口了它还在说」。
    func flushPlayback() {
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
        guard let rig, rig.engine.isRunning else {
            requestRepair(reason: "要打断播放但引擎停着")
            return
        }
        rig.player.stop()
        rig.player.play()
    }
}

/// 让 `AVAudioEngine` 能走 `EngineGuard`。协议是我们自己的，写在这里是因为
/// `AudioPolicy.swift` 刻意不 import AVFoundation（它要能在单测目标里编译）。
extension AVAudioEngine: RestartableAudioEngine {
    func prepareToStart() { prepare() }
    func startEngine() throws { try start() }
}
