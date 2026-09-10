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
/// 出问题就 `repair()`；全文件只有两处 `engine.stop()`，也不再有
/// `setActive(false)`：
///
/// 1. `installInput()` 里装 tap 之后那一次——改了音频图，引擎必须重启才认；
/// 2. `currentInputFormat(rebuildIfZero:)` 里读到 0Hz 那一次——I/O 单元把
///    输入格式钉住了，不拆掉重建就永远读回同一个 0Hz（M7 第二次真机翻车，
///    「按住说话一帧都没发出去」的根子）。
///
/// 这两处停完都立刻拉起来、补播 stash、重挂值班静音，别再加第三处。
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

    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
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
    private let keepAlivePlayer = AVAudioPlayerNode()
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
    /// 引擎的起停全在这条队列上。理由见 `start()`。
    private let queue = DispatchQueue(label: "audio-io")

    // 下面这几个只在 `queue` 上读写，所以是裸的。
    private var graphBuilt = false
    private var observing = false
    private var sessionActive = false
    private var inputAttempt = 0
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
    var isEngineRunning: Bool { engine.isRunning }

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
    func start() {
        queue.async { [self] in
            installObserversIfNeeded()
            activateSession()
            ensureEngineRunning(reason: "启动")
            requestMicrophoneAccess()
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

    /// CallKit 把音频会话交给我们了（iOS，M6）。
    ///
    /// **不在这里 start()**：引擎在 App 启动时就该跑着了（不在通话里的普通
    /// 使用根本等不到这个回调——首次真机验收怀疑过是这条 gate 卡住的）。
    /// 这里只做一件事：CallKit 刚换过路由，复查一遍。已经在跑就什么都不做。
    func handleCallKitActivation() {
        queue.async { [self] in
            AppLog.info("CallKit 交出音频会话，复查引擎（在跑=\(engine.isRunning)）")
            repair(reason: "CallKit 交出会话")
        }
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
                guard ensureEngineRunning(reason: "值班保活") else {
                    AppLog.warn("值班保活挂不上：引擎起不来，退后台后进程随时会被回收")
                    return
                }
                scheduleSilence()
                AppLog.info("值班保活已开启（静音音频会话挂着）")
            } else {
                keepAlivePlayer.stop()
                AppLog.info("值班保活已关闭")
            }
        }
        #else
        _ = on
        #endif
    }

    // ── 引擎自愈 ────────────────────────────────────────

    /// 要用引擎之前先过这一道。返回引擎此刻在不在跑。
    @discardableResult
    private func ensureEngineRunning(reason: String) -> Bool {
        buildGraphIfNeeded()
        switch EngineGuard.ensureRunning(engine) {
        case .alreadyRunning:
            break
        case .restarted:
            AppLog.info(
                "音频引擎已启动（\(reason)，播放 \(Int(Self.sampleRate))Hz，一帧 \(Self.frameBytes) 字节）"
            )
        case .failed(let message):
            AppLog.error("音频引擎启动失败（\(reason)）：\(message)")
            return false
        }
        if !player.isPlaying { player.play() }
        return true
    }

    /// 一次把会话、引擎、攒下的音频、保活静音、tap 全复查一遍。全都幂等。
    ///
    /// **顺序有讲究**：先补播、最后才碰输入。装 tap（以及 `inputNode` 这个
    /// 属性本身）会动音频图，模拟器上实测能把刚起来的引擎又弄停 —— 把
    /// `flushStash()` 排在它后面的话，攒下的问候语正好卡在那一下里，永远补
    /// 不出去。用户等的是声音，先给声音。
    private func repair(reason: String) {
        activateSession()
        guard ensureEngineRunning(reason: reason) else { return }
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

    /// 播放这半边的图。只搭一次 —— 重复 attach 同一个节点是未定义行为。
    private func buildGraphIfNeeded() {
        guard !graphBuilt else { return }
        graphBuilt = true
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        #if os(iOS)
        engine.attach(keepAlivePlayer)
        engine.connect(keepAlivePlayer, to: engine.mainMixerNode, format: playFormat)
        #endif
        engine.prepare()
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
        #endif
    }

    /// 系统会在背后停掉引擎/收走会话，这几条通知是唯一的知情渠道。
    private func installObserversIfNeeded() {
        guard !observing else { return }
        observing = true
        let center = NotificationCenter.default
        // 换设备、换采样率之后引擎的图会被重建，**tap 会失效**（拿不到回调，
        // 也不报错）。这条通知是重装 tap 的唯一时机。
        center.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil
        ) { [weak self] _ in
            self?.handleConfigurationChange()
        }
        #if os(iOS)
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

    private func handleConfigurationChange() {
        queue.async { [self] in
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
                AppLog.info("引擎重配（在跑=\(engine.isRunning)），复查一遍")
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
            AppLog.info("音频路由变了（reason=\(raw)，引擎在跑=\(engine.isRunning)）")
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
            repair(reason: "媒体服务复位")
        }
    }

    /// 一秒静音，循环播。缓冲区全是 0，混进去听不见，但对系统来说这个 App
    /// 「正在播放音频」，于是不被挂起。
    private func scheduleSilence() {
        let frames = AVAudioFrameCount(Self.sampleRate)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: frames) else { return }
        buffer.frameLength = frames
        if let channel = buffer.floatChannelData?[0] {
            channel.update(repeating: 0, count: Int(frames))
        }
        keepAlivePlayer.scheduleBuffer(buffer, at: nil, options: .loops)
        keepAlivePlayer.play()
    }
    #endif

    /// 引擎重启之后静音节点是停的，值班开着就得重新挂上 —— 否则「值班中」
    /// 是假的，退后台照样被回收。
    private func restoreKeepAlive() {
        #if os(iOS)
        guard keepingAlive.withLock({ $0 }), engine.isRunning, !keepAlivePlayer.isPlaying else { return }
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
                self.queue.async {
                    self.resetInputRetry()
                    self.repair(reason: "麦克风刚授权")
                }
            }
        default:
            AppLog.warn("麦克风被拒或受限，只做播放。到「设置 → 隐私与安全性 → 麦克风」里打开")
        }
    }

    /// 三个条件都满足才动音频图：有人要采集、还没装过、权限拿到了。
    /// 从 `startInput()`、授权回调、以及每次 `repair()` 进来。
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
        // 第 3 次、第 7 次读之前把引擎停一次逼 I/O 单元重建。理由长得放不下，
        // 见 `InputFormatPolicy.shouldRebuildEngine` —— 一句话：0Hz 是被钉住的
        // 缓存，原地重读一百次也还是 0Hz。
        let rebuild = InputFormatPolicy.shouldRebuildEngine(beforeAttempt: inputAttempt)
        let format = currentInputFormat(rebuildIfZero: rebuild)
        switch InputFormatPolicy.check(
            sampleRate: format.sampleRate, channelCount: format.channelCount, attempt: inputAttempt
        ) {
        case .usable:
            inputAttempt = 0
            installInput(format: format)
        case .retry(let attempt):
            inputAttempt = attempt
            inputRetryScheduled = true
            // **每一轮都把三个诊断值打出来**：没有它们，「格式 0Hz」这四个字
            // 在真机日志里说明不了任何事，上一轮就是这么卡住的。看法见
            // `inputDiagnostics()` 上的注释。
            AppLog.warn(
                "输入格式还是 \(format)，0.5 秒后第 \(attempt)/\(InputFormatPolicy.maxAttempts) 次重试；"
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
            inputGaveUp = true
            AppLog.warn(
                "这一轮没能装上麦克风（格式 \(format)），只做播放；"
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
    /// `rebuildIfZero` 为真时，读到 0Hz 会把引擎停掉重建一次再读——那是唯一
    /// 能让被钉住的输入格式松开的办法。代价是排队中的下行音频会丢，所以只在
    /// `InputFormatPolicy.shouldRebuildEngine` 说该动手的那两次才传真。
    private func currentInputFormat(rebuildIfZero: Bool = false) -> AVAudioFormat {
        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        guard session.category == .playAndRecord || session.category == .record else {
            AppLog.warn("音频会话的 category 是 \(session.category.rawValue)，不允许录音，先不碰 inputNode")
            return zeroFormat
        }
        #endif
        var format = engine.inputNode.inputFormat(forBus: 0)
        guard format.sampleRate == 0 || format.channelCount == 0, rebuildIfZero else { return format }

        AppLog.warn("输入格式仍是 0Hz，停一次引擎把 I/O 单元拆了重建再读；" + inputDiagnostics())
        // stop() + reset()：只有把 I/O 单元真的拆掉，下一次读 inputNode 才会
        // 重新向系统要格式。`reset()` 会清掉播放节点上排队的缓冲，所以下面
        // 立刻 `ensureEngineRunning()` 把引擎和 player 拉回来，再 `flushStash()`
        // 把攒着的下行音频补出去 —— 走到这一步说明采集本来就是坏的，
        // 丢掉正在播的那几百毫秒换回一条能说话的链路，这笔账划得来。
        engine.stop()
        engine.reset()
        activateSession()
        format = engine.inputNode.inputFormat(forBus: 0)
        ensureEngineRunning(reason: "重建 I/O 单元")
        flushStash()
        restoreKeepAlive()
        AppLog.info("重建后再读输入格式：\(format)")
        return format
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
            + " 引擎在跑=\(engine.isRunning)"
        #else
        return "引擎在跑=\(engine.isRunning)"
        #endif
    }

    /// 重新给输入一轮机会。回前台、换路由、重新授权、引擎重配、以及每次
    /// `startInput()`（进会话页 / 按住说话 / 点横幅上的「重试」）时调。
    ///
    /// **一轮正在跑就别去打断它**：`currentInputFormat(rebuildIfZero:)` 停
    /// 引擎重建 I/O 单元时会发一条 `AVAudioEngineConfigurationChange`，而那条
    /// 通知的处理里也会调到这儿。不挡住的话 `inputAttempt` 每轮都被自己清零，
    /// 这一轮永远走不到 `giveUp`，引擎就每一秒多停一次——一个真的没有输入
    /// 设备的机器上会无限循环下去，还顺手把播放一起搅黄。
    private func resetInputRetry() {
        guard !inputRetryScheduled else { return }
        inputAttempt = 0
        inputGaveUp = false
    }

    private func installInput(format: AVAudioFormat) {
        guard let converter = AVAudioConverter(from: format, to: wireFormat) else {
            AppLog.error("建不出 \(Int(format.sampleRate))→\(Int(Self.sampleRate)) 的转换器")
            return
        }
        self.converter = converter
        let input = engine.inputNode
        // 幂等：重配之后可能还挂着一个收不到回调的死 tap，重装前先摘掉。
        input.removeTap(onBus: 0)
        // bufferSize 只是个请求值，系统会给它认为合适的（Mac 上常是 4800）。
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            self?.capture(buffer)
        }
        do {
            // 装 tap 改了图，引擎要重启一次才认。**全文件唯一一处 stop()。**
            engine.stop()
            engine.prepare()
            try engine.start()
        } catch {
            AppLog.error("装上麦克风后引擎重启失败：\(error.localizedDescription)")
            return
        }
        player.play()
        setCaptureAlive(true)
        installedInputFormat = format
        restoreKeepAlive()
        flushStash()
        AppLog.info(
            "音频输入就绪，输入 \(Int(format.sampleRate))→\(Int(Self.sampleRate))，"
            + "\(format.channelCount) 声道，一帧 \(Self.frameBytes) 字节"
        )
    }

    private func dropInput() {
        if hasInput.withLock({ $0 }) {
            engine.inputNode.removeTap(onBus: 0)
            setCaptureAlive(false)
        }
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
    func play(_ pcm: Data) {
        guard pcm.count >= 2 else { return }
        guard engine.isRunning, player.isPlaying else {
            stash.withLock { buf in
                if buf.count >= Self.stashLimit { buf.removeFirst() }
                buf.append(pcm)
            }
            requestRepair(reason: "要播音频但引擎停着")
            return
        }
        schedule(pcm)
    }

    private func schedule(_ pcm: Data) {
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
        player.scheduleBuffer(buffer, completionHandler: nil)
    }

    /// 引擎修好之后，把停摆期间攒下的补播出去。
    private func flushStash() {
        guard engine.isRunning, player.isPlaying else { return }
        let chunks = stash.withLock { buf -> [Data] in
            let all = buf
            buf.removeAll(keepingCapacity: true)
            return all
        }
        guard !chunks.isEmpty else { return }
        AppLog.info("补播引擎停摆期间攒下的 \(chunks.count) 段音频")
        for chunk in chunks { schedule(chunk) }
    }

    /// 本地立刻停播。按下说话按钮时调 —— 服务端那边会打断 TTS，但已经在路上
    /// 和已经排进播放队列的那几百毫秒还会响，不清就是「我都开口了它还在说」。
    func flushPlayback() {
        stash.withLock { $0.removeAll(keepingCapacity: true) }
        guard engine.isRunning else {
            requestRepair(reason: "要打断播放但引擎停着")
            return
        }
        player.stop()
        player.play()
    }
}

/// 让 `AVAudioEngine` 能走 `EngineGuard`。协议是我们自己的，写在这里是因为
/// `AudioPolicy.swift` 刻意不 import AVFoundation（它要能在单测目标里编译）。
extension AVAudioEngine: RestartableAudioEngine {
    func prepareToStart() { prepare() }
    func startEngine() throws { try start() }
}
