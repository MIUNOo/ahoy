// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// 音频层的几条纯判断。
///
/// **为什么要单独拎出来**：这些都是「真机上偶发、事后只剩一行日志」的那种
/// 逻辑——iPhone 15 首次验收翻车（整个音频不工作）就是它们同时错：引擎被系统
/// 停了没人拉、输入格式 0Hz 一次就放弃、scenePhase 抖一下就当前后台切换；
/// 第二次翻车（按住说话一帧都没发出去）又添了两条：0Hz 靠原地重试永远读的是
/// 同一个缓存、以及采集没活着时那道闸压根没拦；第三次翻车（0Hz 一个字都没变）
/// 再添三条：引擎实例本身就是那个缓存、引擎在拿到录音权限之前就被建了出来、
/// 以及这条路走死之后没有任何兜底。
/// 摆在 AVAudioEngine 里没法在 CI 上验，抽成不碰任何硬件的函数就能被单测钉住
/// （见 `ProtocolTests.swift` 里的 AudioPolicyTests）。
///
/// 这个文件里**不许 import AVFoundation**：它要能在不接麦克风、不起引擎的
/// 单测目标里编译。真正碰硬件的那层在 `AudioIO.swift`。

// ── 值班保活 ────────────────────────────────────────────

/// 退后台保活该怎么动。
enum DutyIntent: Equatable {
    /// 挂静音节点，让进程别被挂起（引擎和音频会话本来就活着，不动它们）。
    case hold
    /// 收掉静音节点。**只收静音节点**——不停引擎、不 setActive(false)。
    case release
    /// 什么也别做。
    case ignore
}

enum ScenePhasePolicy {
    /// **`.inactive` 必须忽略**：权限弹窗、来电横幅、下拉通知中心、多任务
    /// 切换器都会把 scenePhase 抖到 `.inactive` 再抖回来。把它当成「进后台/
    /// 回前台」的话，App 刚启动那几秒（麦克风、通知、本地网络三个弹窗连着
    /// 弹）会反复开关保活——真机日志里那串「值班保活已开启/已关闭」就是它。
    static func dutyIntent(for phase: ScenePhase, onDutyEnabled: Bool) -> DutyIntent {
        switch phase {
        case .background:
            return onDutyEnabled ? .hold : .release
        case .active:
            // 前台不用保活：真正在用的时候系统本来也不会杀它。
            return .release
        default:
            return .ignore
        }
    }
}

// ── 引擎自愈 ────────────────────────────────────────────

/// 能被「外部」停掉、需要时再拉起来的引擎。`AVAudioEngine` 的那点接口。
///
/// 抽成协议只为一件事：单测里塞一个假引擎，验证「被停掉之后，下一次要播音频
/// 时会自己起来」。
protocol RestartableAudioEngine: AnyObject {
    var isRunning: Bool { get }
    func prepareToStart()
    func startEngine() throws
}

enum EngineRestart: Equatable {
    case alreadyRunning
    case restarted
    case failed(String)
}

enum EngineGuard {
    /// 要用引擎之前先过这一道。
    ///
    /// **为什么不能只在启动时 start() 一次**：iOS 上引擎会被系统停掉而不告诉
    /// 你——来电、别的 App 抢音频、换路由、媒体服务复位，之后所有
    /// `scheduleBuffer` 都变成控制台上那行
    /// `Engine is not running ... Cannot play yet!`，App 这边一声不吭。
    /// 真机首次验收的问候语就是这么没的。
    @discardableResult
    static func ensureRunning(_ engine: RestartableAudioEngine) -> EngineRestart {
        if engine.isRunning { return .alreadyRunning }
        do {
            engine.prepareToStart()
            try engine.startEngine()
        } catch {
            return .failed(error.localizedDescription)
        }
        // start() 不抛不等于跑起来了（会话没激活时就会这样）。
        return engine.isRunning ? .restarted : .failed("start() 没抛错，但引擎还是没在跑")
    }
}

// ── 输入格式 ────────────────────────────────────────────

/// `inputNode.inputFormat(forBus:0)` 这次给的格式能不能用。
enum InputFormatCheck: Equatable {
    case usable
    /// 再等等重试，`attempt` 是这次之后已经试过的次数。
    case retry(attempt: Int)
    case giveUp
}

enum InputFormatPolicy {
    /// 重试 10 次 × 0.5 秒 = 5 秒。
    ///
    /// **为什么从 6 次放宽到 10 次**：真机上 0Hz 不只来自「会话刚激活还没落定」
    /// 这一种。换引擎实例（见 `shouldRebuildEngineInstance`）本身要占掉一两次
    /// 机会，蓝牙设备切换、TCC 弹窗挡着又各占几次——3 秒的窗口烧完就永久放弃，
    /// iPhone 15 上的表现就是「按住说话一帧都没发出去」。放弃本身也不再是永久的：
    /// 每次按住说话、每次进会话页都重开一轮（见 `AudioIO.startInput()`）。
    static let maxAttempts = 10

    /// 这一次读格式之前，要不要**整个换一个新的 `AVAudioEngine` 实例**。
    ///
    /// **第三轮真机日志把上一版的假设证伪了**：上一版在这两次做的是
    /// `engine.stop()` + `engine.reset()`，指望把 I/O 单元拆掉重建。iPhone 15
    /// 上打出来的是——十次重试、两次「重建」，每一次读回的
    /// `AVAudioFormat` 都是**同一个对象地址** `0x10db78370`，`2 ch, 0 Hz`。
    /// 同一个地址意味着连对象都没有重新造过：`reset()` 只是把图上的节点复位，
    /// 并不拆 I/O 单元，输入格式在这个 `AVAudioEngine` 实例里是被永久钉死的。
    ///
    /// 所以现在这两次做的是「丢掉整个实例，`AVAudioEngine()` 重新 new 一个」。
    /// 换实例是唯一能让 `inputNode` 重新向系统要格式的办法。
    ///
    /// **为什么不是每次都换**：换实例比停引擎更贵——排队的下行音频全丢、
    /// 观察者要重新注册、播放要重新挂。所以前两次先便宜地重读（「会话刚激活
    /// 还没落定」那种确实等一下就好），第 3 次才动刀，第 7 次再来一遍，覆盖
    /// 「换实例那一下正好撞上路由切换」。两次之后还不行，就不是重试能救的了，
    /// 走 `CaptureRoutePolicy` 那条兜底。
    static func shouldRebuildEngineInstance(beforeAttempt attempt: Int) -> Bool {
        attempt == 2 || attempt == 6
    }

    /// **0Hz 不是「没有麦克风」**：`AVAudioSession` 没激活（或刚被打断）时，
    /// iOS 给的就是 `2 ch, 0 Hz, Float32` 这个形状。真机首次验收那行
    /// 「没有可用的音频输入设备」就是这么来的——手机当然有麦克风，是会话
    /// 那会儿没活着。所以这里不能一次就放弃，得先重新激活会话再取一次。
    static func check(
        sampleRate: Double, channelCount: UInt32, attempt: Int, maxAttempts: Int = maxAttempts
    ) -> InputFormatCheck {
        if sampleRate > 0 && channelCount > 0 { return .usable }
        let next = attempt + 1
        return next >= maxAttempts ? .giveUp : .retry(attempt: next)
    }
}

// ── 采集走哪条路 ────────────────────────────────────────

/// 麦克风的音频到底从哪来。
enum CaptureRoute: Equatable {
    /// 正路：`AVAudioEngine.inputNode` 上装 tap。
    case audioEngine
    /// 兜底：`AVCaptureSession` + `AVCaptureAudioDataOutput`，完全不碰
    /// `inputNode`。只有 iOS 有。
    case captureSession
}

/// 什么时候放弃 `AVAudioEngine`、改用 `AVCaptureSession` 采集。
///
/// **为什么需要这条兜底**：iPhone 15 上 `inputNode` 的输入格式被钉死在
/// `2 ch, 0 Hz`，而会话侧一切正常（内建麦克风在路由里、1 通道、48kHz）。
/// 换整个引擎实例是治这个的标准招，但它不保证一定管用——真机往返一次要几十
/// 分钟，所以第二条路和第一条路同一轮一起做，别等下一次验收。
///
/// `AVCaptureSession` 走的是相机/麦克风那套采集栈，跟 `AVAudioEngine` 的 I/O
/// 单元完全无关，是这类顽固 0Hz 公认的绕法。播放仍旧走 `AVAudioEngine`，
/// 两者共存在同一个 `AVAudioSession` 上（记得关掉
/// `automaticallyConfiguresApplicationAudioSession`，否则采集栈会去改我们的
/// category —— 这个 App 里 `AudioIO` 是会话的唯一 owner）。
enum CaptureRoutePolicy {
    /// 换过几次引擎实例还不行就认输。两次：`shouldRebuildEngineInstance` 安排
    /// 在第 3 次和第 7 次，所以第二刀落下之后就该有答案了；再往后拖只是让
    /// 用户多等 1.5 秒听同一个坏消息。
    static let rebuildsBeforeFallback = 2

    /// 这一刻该走哪条路。
    ///
    /// `formatUsable` 为真时永远是 `.audioEngine`——兜底比正路贵（多一个采集
    /// 会话、多一次格式转换），能走正路就走正路。
    static func route(rebuildsDone: Int, formatUsable: Bool) -> CaptureRoute {
        if formatUsable { return .audioEngine }
        return rebuildsDone >= rebuildsBeforeFallback ? .captureSession : .audioEngine
    }

    /// `route(...) == .captureSession` 的说法，读起来顺一点。
    static func shouldFallBack(rebuildsDone: Int, formatUsable: Bool) -> Bool {
        route(rebuildsDone: rebuildsDone, formatUsable: formatUsable) == .captureSession
    }
}

// ── 纯播放引擎（第六轮）──────────────────────────────────

/// 现在这一刻，该不该把当前引擎换成一台**终身不碰 `inputNode`** 的纯播放引擎。
///
/// **为什么要有这么一台**：第五轮真机日志证实通话内播放硬件一帧都没渲染，
/// 而通话期间我们**只在 `didActivate` 那一次** override 过路由——会话管理
/// 那条假设已经排除了。剩下的假设是引擎本身：这台 iPhone 15 上
/// `AVAudioEngine.inputNode` 被钉死在 `2 ch, 0 Hz`（`AURemoteIO.cpp:1135` 那行
/// `enable 2` 说明输入输出两端都被启用了），而代码为了诊断/重试反复读过
/// `inputNode`——**读这个属性本身就会重配 I/O 单元、把输入端点亮**。自己
/// `setActive(true)` 时系统还能容忍这具「输入端亮着但没人接、输出端也亮着」
/// 的怪引擎；CallKit 激活的会话下，系统大概率认定这条 IO 路径不干净，`.
/// dataPlayedBack` 于是恒为 0。
///
/// 解法：采集一旦真的落到 `AVCaptureSession` 兜底（麦克风这条路已经死了，
/// 不会再有任何理由去碰 `inputNode`），播放就换一台从出生起就没读过
/// `inputNode` 的干净引擎——`enable` 就只剩输出这一端。
///
/// **触发条件是「或」不是「与」**：`engineInputHopeless` 记的是「这台机器上
/// `inputNode` 反复读过、已经认定拿不到格式」这个结论本身；
/// `captureRoute == .captureSession` 记的是「采集这一刻实际就在走兜底」。
/// 正常情况下两者同时为真（`startCaptureSessionFallback()` 成功那一刻两个都
/// 会被置上），但媒体服务复位那条路会先把 `engineInputHopeless` 清成 false
/// 再给正路一次机会，这时候 `captureRoute` 可能还没来得及切回
/// `.audioEngine`——只看一个会漏判，所以用「或」。
enum PurePlaybackEnginePolicy {
    static func shouldSwitchToPure(
        currentRigIsPure: Bool, engineInputHopeless: Bool, captureRoute: CaptureRoute
    ) -> Bool {
        !currentRigIsPure && (engineInputHopeless || captureRoute == .captureSession)
    }
}

// ── 纯播放引擎在役时，采集只许走 AVCaptureSession（2026-09-28）──────────

/// 纯播放引擎在役时，谁都不许碰 `inputNode`——包括「兜底采集死了，回头试试
/// 引擎 tap」这种回退。
///
/// **为什么要单独立规矩**（iPhone 15 真机 DEBUG 撞上
/// `Rig.inputNodeIfAllowed` 那道 `assertionFailure`）：`08143d3` 给兜底采集
/// 加了「断流就拆了重起」。重起要先 `stopCaptureSessionFallback()`，那一下会把
/// `captureRoute` 翻回 `.audioEngine`；新的 `AVCaptureSession` 起不来（通话
/// 刚挂、会话还在被打断）就停在这个状态：路由写着「引擎」、手上却是一台
/// 纯播放引擎、采集没活着。接下来任何一次 `repair()` / 回前台 / 按住说话 /
/// 引擎重配都会走进老代码——`installInputIfPossible()` 先试兜底、再失败、
/// 把 `engineInputHopeless` 清成 false、掉进正路读 `currentInputFormat()`；
/// 或者 `handleConfigurationChange` 看见 `.audioEngine` 直接读格式。两条都
/// 落在纯播放引擎的 `inputNode` 上。
///
/// 规矩：**判据是「手上这台是不是纯播放引擎」，不是 `captureRoute`**——
/// 后者在重起的空档里会撒谎。纯播放引擎在役 = 采集只剩 `AVCaptureSession`
/// 这一条路；兜底起不来就老实报「没采集」，等下一轮再试兜底。唯一能推翻这个
/// 结论的是媒体服务复位（它会先把引擎整个换成一台普通的）。
enum EngineInputAccessPolicy {
    /// 这一刻可不可以读/摘当前引擎 `inputNode` 上的东西（读输入格式、摘 tap）。
    static func mayTouchEngineInput(rigIsPure: Bool, captureRoute: CaptureRoute) -> Bool {
        !rigIsPure && captureRoute == .audioEngine
    }

    /// 要装麦克风时走哪条路。
    enum Plan: Equatable {
        /// 纯播放引擎在役：只试 `AVCaptureSession`，起不来就放弃这一轮，
        /// **绝不回退引擎 tap**。
        case captureSessionOnly
        /// 普通引擎，但上一轮已经判过引擎输入没救：先试兜底，兜底起不来
        /// 才退回正路重试（这台引擎没被封，读 `inputNode` 是允许的）。
        case captureSessionThenEngine
        /// 正路：引擎 tap（读格式 → 重试/换实例 → 必要时落兜底）。
        case engine
    }

    static func plan(rigIsPure: Bool, engineInputHopeless: Bool) -> Plan {
        if rigIsPure { return .captureSessionOnly }
        return engineInputHopeless ? .captureSessionThenEngine : .engine
    }
}

// ── 系统电话前后，兜底采集怎么救（2026-09-30）───────────────

/// 此刻和 CallKit 的关系：没有通话 / 响铃中（报了来电、还没接或还没 didActivate）/ 通话中。
enum CallKitCapturePhase: Equatable {
    case none
    case ringing
    case active

    init(callKitPending: Bool, callKitActive: Bool) {
        if callKitActive {
            self = .active
        } else if callKitPending {
            self = .ringing
        } else {
            self = .none
        }
    }
}

/// 兜底采集（`AVCaptureSession`）碰上系统电话时的救法。
///
/// **真机 2026-09-30 13:36（问题 4「锁屏接听后解锁回 App 要重来」）的形状**：
///
/// ```
/// 13:36:53.743 CallKit 已报来电（回拨汇报）                 ← App 在后台、手机锁屏
/// 13:36:54.736 WARN 兜底采集被系统打断（reason=2，麦克风被别的客户端占着）
/// 13:36:55.540 WARN 兜底采集断流，拆了重起：采集会话停了   ← 响铃中就去重起
/// 13:36:57.388 ERROR 兜底采集也起不来：startRunning() 之后仍然没在跑
/// 13:36:57.394 ERROR 兜底采集重起失败，采集标成没活着       ← 路由被翻回 audioEngine
/// 13:36:57.596 持续通话开始（didActivate）                   ← 麦克风其实回来了，没人再试
/// 13:37:02.649 要求重起采集…但采集走的不是 AVCaptureSession 兜底，不动
/// 13:37:14.551 回到前台：通话中，先不装麦克风 tap          ← 解锁回 App 也救不回来
/// 13:37:39.583 持续通话 43 秒，已送出 0 帧                   ← 只好挂断重拨
/// ```
///
/// 三处错：①响铃期间麦克风归系统来电，这时去重起必然失败；②重起失败把
/// `captureRoute` 翻回 `.audioEngine`、巡查计时器也撤了，之后「5 秒体检要求重起」
/// 「回前台」「didActivate」全都以为采集不归兜底管；③通话中 `installInputIfPossible`
/// 一律不动，连不碰音频图的 `AVCaptureSession` 也不起。
///
/// 规矩：纯播放引擎在役（引擎输入没救）时，采集**永远**归兜底；响铃中不重起、
/// 记一笔等 `didActivate`；`didActivate` 那一刻采集没在跑就当场起；通话中起
/// `AVCaptureSession` 是允许的（它不在 `AVAudioEngine` 那张图上，设了
/// `automaticallyConfiguresApplicationAudioSession = false`，不碰会话配置）。
enum CaptureRecoveryPolicy {
    enum Restart: Equatable {
        /// 现在就拆了重起。
        case now
        /// 响铃中：麦克风归系统来电，等 `didActivate` 再起。
        case afterActivation
        /// 采集不走兜底（引擎 tap 那条路），这里不管。
        case notOurs
    }

    /// 要把兜底采集重起一次（断流、体检要求、打断结束）时该怎么办。
    static func restart(phase: CallKitCapturePhase, engineInputHopeless: Bool, haveSession: Bool) -> Restart {
        guard engineInputHopeless || haveSession else { return .notOurs }
        return phase == .ringing ? .afterActivation : .now
    }

    /// 兜底重起失败之后，还要不要接着试（而不是把采集判给引擎 tap）。
    /// 引擎输入没救的机器上，兜底是唯一的采集路——放弃它等于整通电话听不见。
    static func keepTryingAfterFailure(engineInputHopeless: Bool) -> Bool { engineInputHopeless }

    /// 用户开口（`isTalking = true`：按住说话、按住打断、持续通话开始送麦克风）那一刻，
    /// 要不要把兜底采集从头再来一轮（2026-10-06）。
    ///
    /// 以前兜底一旦停了手，只有进会话页 / 点「重试」才会再起——持续通话里两样都
    /// 没人做，用户只能挂断、退出会话再进。现在：引擎输入没救（兜底是唯一的采集路）、
    /// 而它停了手或者压根没在跑，开口就重来；在跑的交给巡查（`CaptureFlowPolicy`
    /// 的 `urgent`），不在这一刻去拆它。
    static func newRoundOnTalk(engineInputHopeless: Bool, gaveUp: Bool, captureRunning: Bool) -> Bool {
        guard engineInputHopeless else { return false }
        return gaveUp || !captureRunning
    }

    /// `didActivate` 那一刻要不要当场起兜底采集。采集在跑（哪怕还在送全 0）就交给
    /// 断流巡查（`CaptureFlowPolicy`），不在这一刻去拆它。
    ///
    /// `callWantsMic` / `captureAlive`（2026-12-06）：这通电话要麦克风（`.call` 租约带麦），而手上
    /// 一路采集都没有活着的——**不管引擎输入有没有被判过死刑**也当场起兜底。真机：App 被杀掉之后
    /// 推送叫醒、接听回拨、汇报念完转持续通话，用户说话没人收，挂断重打才好。冷启动的进程里从没
    /// 碰过麦克风，`engineInputHopeless` 还是初始的 `false`（它要试过引擎输入、失败了才翻成真），
    /// 于是这里不起兜底；通话里又不许装引擎 tap（`mayInstallInput`）；5 秒体检要求重起时
    /// `restart` 说 `.notOurs`——整通电话一帧都送不出去。进程里用过一次麦克风（同一台 iPhone 先
    /// 按过按住说话）的就碰巧没事，所以「挂断再打」能好。兜底采集不在音频图上，通话里起是允许的。
    static func startOnActivation(
        engineInputHopeless: Bool, captureRunning: Bool, deferred: Bool,
        callWantsMic: Bool = false, captureAlive: Bool = false
    ) -> Bool {
        if callWantsMic, !captureAlive, !captureRunning { return true }
        guard engineInputHopeless else { return false }
        return deferred || !captureRunning
    }

    /// 通话中途才说「这通电话要麦克风了」（接听回拨、汇报还没念完就决定转持续通话，2026-12-06）：
    /// 已经接通（`didActivate` 来过）、手上没有活着的采集，就当场起兜底；还在等接通的话交给
    /// `startOnActivation`。
    static func startForCallMic(phase: CallKitCapturePhase, captureAlive: Bool, captureRunning: Bool) -> Bool {
        phase == .active && !captureAlive && !captureRunning
    }

    /// 通话中能不能为了采集去起 `AVCaptureSession`：纯播放引擎在役时只有这条路、
    /// 而它不动音频图——允许；别的装法（引擎 tap）通话中一律不许（`mayReshapeGraph`）。
    /// 响铃中不许（麦克风归系统来电）。
    static func mayInstallInput(plan: EngineInputAccessPolicy.Plan, phase: CallKitCapturePhase) -> Bool {
        switch phase {
        case .none: return true
        case .ringing: return false
        case .active: return plan == .captureSessionOnly
        }
    }

    /// 回到前台时做什么。
    enum Foreground: Equatable {
        /// 平常：会话、引擎、stash、保活、麦克风整条复查（全是幂等的）。
        case fullRepair
        /// 通话中（问题 4）：**只接上界面**，不碰会话、不起主引擎、不装 tap；
        /// 兜底采集确实没在跑才按既有规矩当场起一次。
        case captureOnly(restartCapture: Bool)
        /// 响铃中：什么都不动，等 `didActivate`。
        case nothing
    }

    static func onForeground(
        phase: CallKitCapturePhase, engineInputHopeless: Bool, captureRunning: Bool
    ) -> Foreground {
        switch phase {
        case .none: return .fullRepair
        case .ringing: return .nothing
        case .active: return .captureOnly(restartCapture: engineInputHopeless && !captureRunning)
        }
    }
}

// ── 挂断之后、重拨之前：旧通话的声音到此为止（2026-09-30 问题 2）──────

/// 下行音频的一道闸：一通电话挂断（或者马上要拨下一通）之后，到服务端下一句
/// `say_start` 之前来的音频一律不播。
///
/// **真机 2026-09-30 13:38**：用户说完一句随即挂断，网关挂断之后才派活、把「收到，
/// 我这就去办……」推下来；手机在普通播放里响起这句，还没播完用户就重拨了——这句
/// 剩下的 7 段被当成「响铃期间攒下的音频」补进了新通话，和新通话的「在呢，你说。」
/// 叠在一起，通话专用播放引擎随后 1.5 秒一帧都没播出。网关那头已经改成挂断即撤回，
/// 这里是 App 这头的保险：路上还在飞的、stash 里压着的，属于旧通话的一律不要。
struct StaleCallAudioGate: Equatable {
    private(set) var dropping = false
    /// 这一段扔了多少字节（打日志用）。
    private(set) var droppedBytes = 0

    /// 通话挂了 / 马上要拨下一通：从现在起到下一句开念，来的都是旧的。
    mutating func close() {
        dropping = true
        droppedBytes = 0
    }

    /// 服务端开念新的一句（`say_start`）：之后来的是这一句的。返回刚才扔了多少字节。
    @discardableResult
    mutating func open() -> Int {
        let dropped = droppedBytes
        dropping = false
        droppedBytes = 0
        return dropped
    }

    /// 这一段下行音频放不放行。
    mutating func admit(bytes: Int) -> Bool {
        guard dropping else { return true }
        droppedBytes += bytes
        return false
    }
}

/// 挂断之后立刻重拨：等旧通话的音频彻底收干净（我们这边收了线、通话专用播放
/// 引擎放掉了、系统也把会话收回去了）才打下一通；最多等 `maxWait`，系统迟迟不给
/// `didDeactivate` 也照打（外呼 5 秒等不到 didActivate 有自己的闹钟兜着）。
enum CallRedialPolicy {
    static let maxWait: TimeInterval = 2.0
    static let pollInterval: TimeInterval = 0.1

    enum Decision: Equatable {
        case dialNow
        case wait
        /// 等满了：照打，日志里记一笔。
        case dialAnyway
    }

    static func decide(previousCallAudioBusy: Bool, waited: TimeInterval) -> Decision {
        if !previousCallAudioBusy { return .dialNow }
        return waited >= maxWait ? .dialAnyway : .wait
    }
}

// ── 引擎实例的生死 ──────────────────────────────────────

/// 此刻该不该造引擎，造出来的是哪一种。
enum EngineBirth: Equatable {
    /// 造一个完整的：会话就绪、录音权限也到手了，I/O 单元这才有机会拿到
    /// 真实的输入格式。
    case createFull
    /// 只为播放造一个：录音权限还没下来，但下行音频已经在等了。
    /// **它一定是坏的采集**（输入侧会被钉成 0Hz），所以要挂个标记，
    /// 权限一到手第一件事就是整个换掉。
    case createPlaybackOnly
    /// 现在别造。
    case wait
}

/// 录音权限刚到手的那一刻，对现有引擎该做什么。
enum EngineAction: Equatable {
    case create
    case rebuild
    case keep
}

/// 引擎实例的出生时机。
///
/// **这是第三轮真机日志推出来的第二条结论**：`start()` 以前的顺序是
/// 「激活会话 → 起引擎 → 申请麦克风权限」。首次安装那一次，引擎必然是在
/// 「录音权限还没拿到」时把 I/O 单元建出来的，输入侧当场被钉成 `2 ch, 0 Hz`，
/// 而这个钉子在实例内是拆不掉的（`reset()` 无效，见
/// `InputFormatPolicy.shouldRebuildEngineInstance`）。
///
/// 所以改成惰性：会话激活 **且** 录音权限已授予之后，才第一次创建引擎。
///
/// **播放不能因此变慢**：服务端可能在用户还没点过任何权限弹窗时就推下行音频
/// （问候语、M6 的播报），那几秒的声音不能丢。所以播放请求先到时允许先造一个
/// 「只播放」的引擎——但要记住它是在无录音权限下造的（`createPlaybackOnly`），
/// 等权限到手立刻 `rebuild`。
enum EngineLifecyclePolicy {
    /// 现在要不要造引擎。`playbackWanted` 是「此刻有下行音频等着播」。
    static func birth(
        sessionActive: Bool, recordGranted: Bool, playbackWanted: Bool
    ) -> EngineBirth {
        // 会话都没就绪就造引擎，等于把 I/O 单元建在一个不允许录音的会话上，
        // 钉死是必然的。macOS 上没有 AVAudioSession，那边这个值恒为真。
        guard sessionActive else { return .wait }
        if recordGranted { return .createFull }
        return playbackWanted ? .createPlaybackOnly : .wait
    }

    /// 录音权限刚被用户点「允许」。
    static func onRecordPermissionGranted(
        engineExists: Bool, bornWithoutRecordPermission: Bool
    ) -> EngineAction {
        guard engineExists else { return .create }
        // 在没有权限时造出来的那个，输入格式已经被钉死了，重读一百次也没用。
        return bornWithoutRecordPermission ? .rebuild : .keep
    }
}

// ── CallKit 通话期间的引擎闸 ────────────────────────────

/// CallKit 通话这条路上，引擎什么时候能起、通话期间还能碰什么。
///
/// **这是第四轮真机日志定的案**（「接听后音频全排进播放队列，但一点声音都
/// 听不到」）。日志里的形状是这样的：
///
/// ```
/// INFO 音频路由变了（reason=3，引擎在跑=false）
/// INFO 会话归 CallKit 管（待接听=true 通话中=false），只配 category 不自己激活
/// INFO 音频引擎已启动（路由变化，第 3 代实例，播放 8000Hz）   ← 还没 didActivate
/// INFO CallKit 交出音频会话（引擎在跑=true …），复查并补播      ← 于是什么都没做
/// INFO 这句「…」：收到 136960 字节，排进播放队列 136960，还压着 0，丢弃 0
/// ```
///
/// 账面上完美：136960 字节一个不少地排进了播放队列。但用户一点声音都没听到。
///
/// 病根是**引擎在 `didActivate` 之前就被「路由变化 → repair」那条路启动了**。
/// 那一刻会话还归 `callservicesd` 管（`待接听=true`、我们自己的
/// `就绪=false`），引擎绑上的是 CallKit 激活**之前**的那套 I/O 配置；等系统
/// 真把会话交过来，`ensureEngineRunning` 看见「已经在跑」（`.alreadyRunning`）
/// 就直接返回，引擎再没重新绑定过。于是 `scheduleBuffer` 照收、缓冲区照排，
/// 声音全播进了一个已经作废的通道。
///
/// **为什么以前的闸没拦住**：`EngineLifecyclePolicy.birth` 那道
/// `sessionActive` 闸管的是「造不造引擎」，而这一次引擎（第 3 代）**早就
/// 造好了**——`ensureRig` 第一句就是 `if let existing = rig { return existing }`，
/// 直接跳过整个 birth 判断，`EngineGuard.ensureRunning` 于是把它启动了。
/// 拦「创建」拦不住「启动」，这两件事得分开管。
///
/// 苹果的规矩本来就是「`didActivate` 之前不要启动音频，`didActivate` 里才
/// 启动」。所以现在是两条硬规矩，写在这里让单测钉住。
enum CallKitAudioPolicy {
    /// 现在能不能启动引擎。
    ///
    /// **响铃期间（报了来电、还没接）一律不许启动**。那几秒里系统会拒绝
    /// （日志里的 `AUIOClient_StartIO failed 2003329396` 和
    /// `561017449`（'!pri'，优先级不够）就是它在说「不是你的音频」），
    /// 侥幸起来了也是绑在作废的配置上——正是这次这个 bug。
    /// 音频照旧进 stash，等接听后补播，一个字都不会丢。
    static func mayStartEngine(callKitPending: Bool) -> Bool { !callKitPending }

    /// 响铃期间那几条启动失败该记成什么级别。
    ///
    /// **系统不让启动是预期行为，不是故障**。上一轮日志里三行血红的
    /// `ERROR 音频引擎启动失败` 全是这个，既吓人又把注意力从真正的病根
    /// （引擎绑错了配置）上引开了。
    static func startFailureIsExpected(callKitOwnsSession: Bool) -> Bool { callKitOwnsSession }

    // **「`didActivate` 里把主 rig 重新绑一遍」那条规矩第九轮删掉了**，连同
    // `EngineRebind` 和 `AudioIO.rebindEngineForCallKit()`。iPhone 15 上验过：
    // 对旧实例 stop→start 重新协商 I/O 照样一帧都不出，白搭上一次主引擎的停顿。
    // 通话内播报改走一台 `didActivate` 之后才 new 出来的通话专用引擎
    // （`CallPlaybackEngine`），主 rig 整通电话保持现状。

    /// **通话期间能不能碰 `AVAudioSession`**（第五轮加的，这是「完全放手」原则）。
    ///
    /// 苹果的规矩是：**报来电之前**把会话配好，通话期间**一行都别动**。
    /// 在一通活着的 CallKit 通话里 `setCategory` 会把音频路由拆掉重建，
    /// 而重建的那一下正在播的东西就没了——症状恰恰是「字节全排进队列却一声
    /// 不响」。所以 pending 或 active 任一为真时，`setCategory`、`setActive`、
    /// `overrideOutputAudioPort` 一律不许执行。
    ///
    /// **唯一的例外**是 `didActivate` 那一刻的输出 override（系统刚把会话交给
    /// 我们、路由正要定下来），它由 `AudioIO.applyCallKitOutputRoute()` 单独走，
    /// 只做一次，不经过这道闸。**戴着耳机时这一次也不做**（2026-10-06，见
    /// `AudioRoutePolicy`）。另有一处同类例外：通话中耳机断开、系统掉回听筒时把外放
    /// 补回来（用户在系统界面里手选过输出就不补）——同样只是 override 输出口，
    /// 不 setCategory、不 setActive。
    static func mayTouchSession(callKitOwnsSession: Bool) -> Bool { !callKitOwnsSession }

    /// **通话期间能不能动音频图**（stop/start、换实例、装 tap）。
    ///
    /// 和上面那条是一对。第四轮把「响铃期间别启动引擎」堵上了，但通话**中**
    /// 还有好几条路会去动图：`repair()` → `installInputIfPossible()` 会为了
    /// 装麦克风 tap 而 `stop()`+`start()` 引擎，0Hz 的机器上还会
    /// `rebuildEngine()` **整个换掉实例**——换掉的那一瞬间，播放节点上排着的
    /// 整句播报跟着旧实例一起消失，而 `PlaybackTally.scheduled` 早就记满了。
    /// 账面完美、一声不响，和上一轮真机日志的形状一模一样。
    ///
    /// **第九轮起通话中一概不许**：`didActivate` 那次「强制重绑主 rig」的
    /// 例外已经删掉了（见上面 `CallKitAudioPolicy` 中段那段说明）——主 rig
    /// 整通电话保持现状，`isDidActivate` 这个入参现在恒为 `false`。留着这个
    /// 参数没有删，是因为这道闸本身描述的是一条通用规矩（「通话中不许换实例
    /// /装tap/stop-start」），不是专门为 `didActivate` 那个已经没了的分支写的；
    /// 单测里 `isDidActivate: true` 那一条也留着，钉住这道闸本该有的形状，
    /// 免得日后谁想重新加一个「某个时机例外」又踩回原来的坑。
    static func mayReshapeGraph(callKitActive: Bool, isDidActivate: Bool) -> Bool {
        !callKitActive || isDidActivate
    }
}

// ── 通话内播放的看门狗与降级 ────────────────────────────

/// 看门狗这一下的判决。
enum PlaybackFallbackVerdict: Equatable {
    /// 还在等，或者已经出声了——什么都别做。
    case keepWaiting
    /// 通话内播放判定失败：走下一级兜底（哪一级见 `CallPlaybackRescuePolicy`）。
    case degrade
    /// 兜底已经走到头了，别再降。
    case alreadyDegraded
}

/// 通话内播放哑了之后，下一级兜底走哪条（第九轮）。
///
/// **顺序是真机结论定的，不是拍脑袋排的**：探针 C（WAV + `AVAudioPlayer`）
/// 在 iPhone 15 上实打实出过声，而「结束通话 + 普通会话重播」要用户先听着
/// 电话被挂掉、再等整句从头来一遍。所以能在通话里救就别挂电话——最坏也
/// 只是起播晚一点，人还在这通电话里。
enum CallPlaybackRescue: Equatable {
    /// 第一级：**不挂电话**，通话内改用 WAV + `AVAudioPlayer` 把已收到的整段放出来。
    case filePlayerInCall
    /// 第二级（最后一手）：连文件播放都哑了——结束通话、收回会话、用普通播放重放。
    case endCallAndReplay
    /// 没什么可救的：这一句一个字节都没收到过，挂电话重放是拿空音频糊弄用户。
    case nothing
}

enum CallPlaybackRescuePolicy {
    /// `level` 是看门狗刚认下的第几级（`CallPlaybackWatchdog.rescueLevel`）。
    static func next(level: Int, haveAudio: Bool) -> CallPlaybackRescue {
        guard haveAudio else { return .nothing }
        switch level {
        case 1: return .filePlayerInCall
        case 2: return .endCallAndReplay
        default: return .nothing
        }
    }
}

/// 「通话内到底有没有真的出声」的看门狗（第五轮）。
///
/// **为什么必须有它**：CallKit 通话内播放这条路已经烧掉四轮真机往返，每一轮
/// 都是「改一处 → 等用户拿 iPhone 试 → 还是没声音」。这个 App 的用户要的是
/// 「播报能听见」，不是「CallKit 通话内播放能跑通」——所以需要一条不依赖它
/// 也成立的保障。
///
/// 判据用的是 `PlaybackTally.playedFrames`，也就是 `.dataPlayedBack` 回调
/// 累加出来的**硬件真正播出去的帧数**。它是唯一能问到硬件那一侧的数：
/// 排进队列的字节数再漂亮，这个数是 0 就等于用户什么都没听到。
///
/// 1.5 秒是这么定的：下行音频 20ms 一帧流式推过来，正常链路上第一个
/// `.dataPlayedBack` 在几十毫秒内就回来了；1.5 秒还是 0，就不是「还没轮到」
/// 而是「这条通道是死的」。再长的话用户已经在纳闷了。
///
/// **第九轮起兜底有两级**（见 `CallPlaybackRescue`）：第一级不挂电话，通话内
/// 改用 WAV + `AVAudioPlayer`；那条也哑了才轮到第二级「结束通话 + 普通会话
/// 重播」。所以这本账记的不再是一个「降过没有」的布尔，而是「救到第几级了」。
///
/// **它现在应该一次都不该触发**：通话内播报已经改走一台逐字复刻探针 B 的
/// 通话专用引擎，而 B 在真机上是出过声的。它要是还响，日志里那句说的就是
/// 「新引擎也哑了」——那是一条全新的情报，不是又一次旧病复发。
struct CallPlaybackWatchdog: Equatable {
    /// 上弦之后等多久看一次。
    static let silenceSeconds: Double = 1.5
    /// 兜底一共两级，见 `CallPlaybackRescue`。救到第二级还不出声就没招了。
    static let maxRescueLevel = 2

    /// 已经排了一个 1.5 秒后的检查。一句里只排一个。
    private(set) var armed = false
    /// 这一句已经救到第几级：0 = 还没救过，1 = 通话内文件播放，2 = 结束通话重播。
    private(set) var rescueLevel = 0

    /// 已经降过级了（任意一级）。`AudioIO.handleCallKitDeactivation()` 靠它
    /// 判断「会话被收回时要不要自己抢着激活一次」。
    var degraded: Bool { rescueLevel > 0 }
    /// 两级兜底都用完了。
    var exhausted: Bool { rescueLevel >= Self.maxRescueLevel }

    /// 这一句的第一段音频排进队列时调。返回「要不要真的排那个延迟检查」。
    ///
    /// 不在通话里就不上弦：普通播放本来就不走 CallKit，没有可降的级。
    /// 救过之后也不许再从这条路上弦——那之后只有 `rearm()` 能重新上，
    /// 不然兜底自己排进去的音频会把弦一次次顶起来，降了又降。
    mutating func arm(callActive: Bool) -> Bool {
        guard callActive, !armed, rescueLevel == 0 else { return false }
        armed = true
        return true
    }

    /// 上一级兜底刚上马，再给它一个 1.5 秒的死线。返回「要不要真的排那个检查」。
    mutating func rearm() -> Bool {
        guard rescueLevel > 0, !exhausted, !armed else { return false }
        armed = true
        return true
    }

    /// 不等死线，当场认输走下一级（通话专用引擎连 `start()` 都失败时用）。
    /// 返回这次该走第几级，0 = 已经走到头了。
    mutating func claimRescue() -> Int {
        guard !exhausted else { return 0 }
        armed = false
        rescueLevel += 1
        return rescueLevel
    }

    /// 1.5 秒到了，看硬件那一侧的账。
    ///
    /// **通话已经不在了就撤**（用户自己挂了、服务端收线了）：那时候降级毫无
    /// 意义，会话本来就已经回到我们手上。
    mutating func verdict(
        playedFrames: Int, scheduledFrames: Int, callActive: Bool
    ) -> PlaybackFallbackVerdict {
        // **「救过了」要压在 `armed` 前面**：降级时会把弦卸掉（`armed = false`），
        // 所以事后任何一次迟到的检查看到的都是「没上弦」。先问 armed 的话，
        // 那些迟到的检查会答「还在等」——听起来像什么都没发生过，而事实是这一句
        // 已经降过级、正在兜底。救过就答 `alreadyDegraded`，别让日志说反话。
        //
        // 例外是 `rearm()` 之后：那时弦是我们自己重新上的，正等着看下一级
        // 兜底出没出声，得让它照常判下去。
        if exhausted { return .alreadyDegraded }
        if rescueLevel > 0, !armed { return .alreadyDegraded }
        guard armed else { return .keepWaiting }
        // 这一次的弦用掉了。**判不出结果时刻意不留着**：下一段音频进来会重新
        // 上弦、重新排一次检查（见 `arm`）。响铃期间音频还全压在 stash 里，
        // 一帧都没排进播放队列，这时候判不了；要是把弦一直占着，接听之后
        // 真的开始播了却再也没人来看一眼，这一句就永远没人管了。
        armed = false
        guard callActive else { return .keepWaiting }
        // 一帧都没排进去说明这一句根本没有音频（服务端没合成），不是播放
        // 通道的错——这时候挂电话重放是拿一段空音频糊弄用户。
        guard scheduledFrames > 0 else { return .keepWaiting }
        guard playedFrames == 0 else { return .keepWaiting }
        rescueLevel += 1
        return .degrade
    }

    /// 新的一句 / 用户开口打断 / 通话结束：这本账作废。
    mutating func reset() { self = CallPlaybackWatchdog() }
}

/// 这一句播报的整段音频副本，降级之后要拿它从头重放。
///
/// **为什么不能复用 `AudioIO` 的 stash**：那个是「引擎没跑时才攒」的，引擎
/// 一活过来就被 `flushStash()` 清空了。而降级要重放的恰恰是**已经排进队列、
/// 账面上一切正常、就是没出声**的那一段——stash 那时候是空的。所以播报期间
/// 整段单独留一份。
///
/// **上限不是可选的**：一句播报理论上可以很长，无上限地攒就是一条内存泄漏。
/// 2MB ≈ 125 秒（8k/16bit/mono 一秒 16000 字节），比任何一条播报都长得多；
/// 真超了就只留前面那段并记一笔 `truncated`，重放时在日志里说明尾部被截了，
/// 总比整段都没有强。
struct UtteranceRecording: Equatable {
    /// ≈125 秒。
    static let byteLimit = 2_000_000

    private(set) var chunks: [Data] = []
    private(set) var bytes = 0
    /// 到过上限，尾部被丢了。重放时要在日志里说明。
    private(set) var truncated = false

    mutating func append(_ pcm: Data) {
        guard bytes + pcm.count <= Self.byteLimit else {
            truncated = true
            return
        }
        chunks.append(pcm)
        bytes += pcm.count
    }

    /// 这一句念完 / 换了一句 / 用户打断：把内存放掉。
    mutating func reset() { self = UtteranceRecording() }
}

// ── 通话专用播放引擎的排帧策略（第九轮）──────────────────

/// 一段下行 PCM 交给通话专用播放引擎之后，该怎么处置它。
enum CallPlaybackPrime: Equatable {
    /// 还没攒够，先压着——一帧都别排，`player.play()` 更不能提前调。
    case hold
    /// 攒够了：把这一整段**一次**排进去，然后才 `play()`。
    ///
    /// **合成一段不是省事，是照抄**：真机上出过声的探针 B，
    /// `engine.start()` → `scheduleBuffer(一整段)` → `player.play()`
    /// 是连着做完的三步。开播那一下差异越小，这次成的概率越大。
    case start(Data)
    /// 已经开播过了，后面的照常流式追加。
    case stream(Data)
    /// 开播之后又攒过一阵（一句开头、或者播放队列被网络饿空了），现在攒够 /
    /// 到点 / 封口了：把攒着的**合成一段**排进去（2026-10-19，抖动缓冲）。
    ///
    /// 和 `.stream` 分开是给账本用的：这一段里有之前记在「还压着」名下的字节，
    /// 调用方要按补播（`PlaybackTally.flushed`）记，而不是当成新排进去的。
    case release(Data)
}

/// 通话专用播放引擎「先攒一小段再开播」的策略（第九轮）。
///
/// **为什么不直接逐帧流式排**：报告音频是 20ms 一帧推过来的，而真机上唯一
/// 出过声的那条构造（探针 B）是「一次排完一整段 buffer，紧接着 `play()`」。
/// 开播那一瞬间的形状是这一轮唯一有真机证据的东西，不该拿它去赌。攒够
/// \(primeMilliseconds) 毫秒再开播，第一下就和 B 一模一样；之后引擎已经在
/// 渲染了，再逐段追加就只是普通的排队，风险小得多。
///
/// **代价是起播晚 400 毫秒**，用户听不出来（电话接通本来就有这个量级的静默），
/// 而看门狗那 1.5 秒的死线还留着 1.1 秒的余量，不会被这一下顶掉。
///
/// **攒不够也得开播**：短句可能整句还不到 400 毫秒。调用方在收到第一段时给
/// `armDeadline()` 上弦、到点调 `flush()`，`say_end` 也调一次。
///
/// ## 开播之后：抖动缓冲（2026-10-19）
///
/// 离开局域网走 Tailscale DERP 中继时（RTT 330ms～1.3s、抖得厉害），播报会在
/// 字中间卡一下。病根：网关按**实时**节奏往下推（`Player.play_stream` 20ms 一帧，
/// 它要拿自己的发送进度做回声闸 / 打断，不能提前发），手机这边来一段排一段，
/// 队列里**零余量**——网络晚到一下，播放节点就饿空了，耳朵里就是一个缝；
/// 晚到的那几帧随后一股脑涌来，接着念。局域网上抖动小，听不出来。
///
/// 所以开播之后这个类也管「攒一点余量再放」，**两条播放路共用**（主 rig 用
/// `streaming()` 造一个开播过的，跳过探针 B 那一下）：
///
/// - **什么时候攒**：每句开头（`beginUtterance()`），和一句中间播放队列被饿空
///   的时候（`accept` 时调用方报的 `queuedBytes` 为 0——断供，记一次 `underruns`）。
/// - **攒到什么时候**：队列里排着的 + 手里攒着的够 `cushionMilliseconds`；或者
///   离第一段被压住已经过了 `holdDeadlineMilliseconds`（网络慢得赶不上实时，
///   也得让它念，不然就成了一直不出声）；或者这一句封口了（`seal()`，`say_end`
///   ——短句、句尾不许卡在手里）。
/// - **放的时候**：攒着的合成一段一次排进去（`.release`），之后照常来一段排一段。
///
/// **代价**：每句开头多等 ≤ 200 毫秒；每次断供之后多等 ≤ 200 毫秒——本来就是
/// 一个缝，把它拉长一点换后面不再一卡一卡。
///
/// **「队列里排着多少」由调用方报**（`PlaybackQueueDepth`，按 `.dataPlayedBack`
/// 回调减）：这个类在调用方的串行队列上跑，回调在引擎自己的线程上来，账得单独
/// 加锁记。调用方报不出来（nil）就当不知道，不判断供——退回以前的逐段直排。
struct CallPlaybackPrimer: Equatable {
    /// 8k / 16bit / mono：一毫秒 16 字节。和 `PlaybackTally.bytesPerMillisecond` 同源。
    static let bytesPerMillisecond = 16
    /// 攒够多少毫秒才开播。
    static let primeMilliseconds = 400
    static var primeBytes: Int { primeMilliseconds * bytesPerMillisecond }
    /// 同一个数，给 `asyncAfter` 用的秒。
    static var primeSeconds: Double { Double(primeMilliseconds) / 1000 }

    /// 开播之后，每句开头 / 断供之后要攒出多少余量才放（2026-10-19）。
    ///
    /// 200 毫秒：DERP 上一次「晚到」通常是一两百毫秒的量级；再大的抖动（1 秒以上）
    /// 靠这点余量也盖不住，而每句开头多等的就是这个数，再加就能听出「慢半拍」了。
    static let cushionMilliseconds = 200
    static var cushionBytes: Int { cushionMilliseconds * bytesPerMillisecond }
    /// 从第一段被压住起，最多攒多久就得放（2026-10-19）。网络慢于实时、怎么也攒
    /// 不够 200 毫秒的时候，靠它保证慢慢来的音频照样一段一段念出来。
    static let holdDeadlineMilliseconds = 300
    static var holdDeadlineSeconds: Double { Double(holdDeadlineMilliseconds) / 1000 }

    /// `player.play()` 已经调过了。**这是引擎级的状态，不是一句一清的**：
    /// 一通电话里的第二句不用再攒一次，那台引擎早就在渲染了。
    private(set) var started = false
    private(set) var pending: [Data] = []
    private(set) var pendingBytes = 0
    /// 那条「攒不够也要开播」的死线已经排过了。一台引擎只排一次。
    private(set) var deadlineArmed = false

    // ── 开播之后的抖动缓冲（2026-10-19）──
    /// 开播之后又在攒（一句开头 / 断供之后）。
    private(set) var rebuffering = false
    /// 这一轮第一段被压住的时刻（调用方的时钟，`systemUptime`）。
    private(set) var rebufferSince: TimeInterval?
    /// 第几轮攒。死线闹钟按它认人：上一轮的闹钟晚到了，不许把这一轮提前放掉。
    private(set) var rebufferCycle = 0
    /// 这一轮的死线闹钟排过了。
    private(set) var rebufferDeadlineArmed = false
    /// 这一句封口了（`say_end`）：后面不会再有音频，不攒、不判断供。
    private(set) var sealed = false
    /// 这一句已经有音频放出去过了。断供只在这之后才算——一句开头那次攒是计划内的。
    private(set) var streamedThisUtterance = false
    /// 这一句播放队列被网络饿空了几次。
    private(set) var underruns = 0
    /// 上一次打「断供」日志的时刻（节流用）。
    private var lastUnderrunLog: TimeInterval?
    /// 「断供」日志最多多久打一次。
    static let underrunLogIntervalSeconds: Double = 5

    /// 主 rig 用的：不走探针 B 那一下开播形状，一上来就是「开播过」的状态，
    /// 只用抖动缓冲那一半。
    static func streaming() -> CallPlaybackPrimer {
        var primer = CallPlaybackPrimer()
        primer.started = true
        return primer
    }

    /// `queuedBytes`：此刻播放节点里排着、硬件还没播完的字节数（`PlaybackQueueDepth`），
    /// nil = 不知道。`now`：调用方的单调时钟，死线用。两个都只在开播之后有用。
    mutating func accept(
        _ pcm: Data, queuedBytes: Int? = nil, now: TimeInterval = 0
    ) -> CallPlaybackPrime {
        guard started else {
            pending.append(pcm)
            pendingBytes += pcm.count
            guard pendingBytes >= Self.primeBytes else { return .hold }
            return startNow()
        }
        if !rebuffering {
            // 一句念到一半，队列空了：网络没跟上，硬件已经在出空白了。
            guard !sealed, streamedThisUtterance, let queuedBytes, queuedBytes <= 0 else {
                streamedThisUtterance = true
                return .stream(pcm)
            }
            underruns += 1
            beginRebuffer()
        }
        pending.append(pcm)
        pendingBytes += pcm.count
        if rebufferSince == nil { rebufferSince = now }
        return releaseIfReady(queuedBytes: queuedBytes ?? 0, now: now)
    }

    /// 死线到了 / `say_end` 了 / 通话要结束了：攒着的立刻开播，别再等。
    /// 没攒到东西或者早开播过了就 `.hold`（调用方什么都不用做）。
    ///
    /// 开播之后再调（2026-10-19）：抖动缓冲攒着的也立刻放（`.release`）。
    mutating func flush() -> CallPlaybackPrime {
        guard !pending.isEmpty else { return .hold }
        guard started else { return startNow() }
        return releaseNow()
    }

    /// 新的一句开念（`say_start`）。开播过的话先攒一点余量再放（2026-10-19）。
    /// 还没开播（通话专用引擎第一段）不动——那边本来就在攒 400 毫秒。
    mutating func beginUtterance() {
        sealed = false
        streamedThisUtterance = false
        underruns = 0
        guard started, !rebuffering else { return }
        beginRebuffer()
    }

    /// 这一句封口了（`say_end`）：攒着的立刻放，后面不攒（2026-10-19）。
    /// 还没开播的话和 `flush()` 一样，直接开播。
    mutating func seal() -> CallPlaybackPrime {
        sealed = true
        return flush()
    }

    /// 这一轮的死线该不该排。返回这一轮的编号，到点了拿它来调 `deadlinePassed`；
    /// 不在攒 / 这一轮已经排过就 nil（2026-10-19）。
    mutating func armRebufferDeadline() -> Int? {
        guard rebuffering, !rebufferDeadlineArmed else { return nil }
        rebufferDeadlineArmed = true
        return rebufferCycle
    }

    /// 死线闹钟响了。还是同一轮、还在攒、手里有东西才放（2026-10-19）。
    mutating func deadlinePassed(cycle: Int) -> CallPlaybackPrime {
        guard rebuffering, cycle == rebufferCycle, !pending.isEmpty else { return .hold }
        return releaseNow()
    }

    /// 这一次断供该不该打日志（节流，2026-10-19）。
    mutating func underrunLogDue(now: TimeInterval) -> Bool {
        if let last = lastUnderrunLog, now - last < Self.underrunLogIntervalSeconds { return false }
        lastUnderrunLog = now
        return true
    }

    /// 攒着的这些交出去，不播（引擎停了，调用方要把它们挪去 stash；2026-10-19）。
    mutating func takePending() -> [Data] {
        let held = pending
        pending = []
        pendingBytes = 0
        rebufferSince = nil
        return held
    }

    private mutating func beginRebuffer() {
        rebuffering = true
        rebufferSince = nil
        rebufferCycle += 1
        rebufferDeadlineArmed = false
    }

    private mutating func releaseIfReady(queuedBytes: Int, now: TimeInterval) -> CallPlaybackPrime {
        let buffered = max(0, queuedBytes) + pendingBytes
        let waited = now - (rebufferSince ?? now)
        guard sealed || buffered >= Self.cushionBytes || waited >= Self.holdDeadlineSeconds
        else { return .hold }
        return releaseNow()
    }

    private mutating func releaseNow() -> CallPlaybackPrime {
        rebuffering = false
        rebufferSince = nil
        streamedThisUtterance = true
        var joined = Data()
        joined.reserveCapacity(pendingBytes)
        for chunk in pending { joined.append(chunk) }
        pending = []
        pendingBytes = 0
        return .release(joined)
    }

    /// 这一句作废了（用户按住打断、服务端 `say_abort`）：还攒着没开播的那一段
    /// 直接扔掉（2026-09-29）。
    ///
    /// **不扔的后果**：一通电话里第一句还没攒够 400 毫秒就被作废，`interrupt()`
    /// 看见「还没开播」什么都不做；紧跟着的 `say_end` 一 `flush()`，作废的那段
    /// 反倒被当成开头播出去了——正是「网关停了、手机还在念」。
    /// 返回扔掉了多少字节（日志用）。`started` 不动：开没开播是引擎级的事。
    @discardableResult
    mutating func discardPending() -> Int {
        let dropped = pendingBytes
        pending = []
        pendingBytes = 0
        // 抖动缓冲那一轮也作废：攒着的没了，下一句开头会重新攒（2026-10-19）。
        rebuffering = false
        rebufferSince = nil
        return dropped
    }

    /// 该不该真的去排那条死线。返回真的那一次才排，一台引擎只排一次。
    mutating func armDeadline() -> Bool {
        guard !started, !deadlineArmed else { return false }
        deadlineArmed = true
        return true
    }

    private mutating func startNow() -> CallPlaybackPrime {
        started = true
        streamedThisUtterance = true
        var joined = Data()
        joined.reserveCapacity(pendingBytes)
        for chunk in pending { joined.append(chunk) }
        pending = []
        pendingBytes = 0
        return .start(joined)
    }
}

/// 播放节点里排着、硬件还没播完的字节数（2026-10-19，抖动缓冲用）。
///
/// **为什么不直接拿 `PlaybackTally` 的「排进 − 播出」**：那本账是**一句一清**的
/// （`say_start` 就清零），而上一句的尾巴这时候常常还在播，它的 `.dataPlayedBack`
/// 回调会记到新一句头上——减出来的数是错的，会把「还排着上一句的尾巴」误读成
/// 「队列空了」。这里不按句清，只在调用方真的把播放节点清空（`player.stop()`、
/// 换引擎）时 `reset()`；`stop()` 会把没播的 buffer 的回调立刻打回来，那些回调
/// 带着上一代的编号，认出来扔掉，不会把新一代的账减成负数。
///
/// 回调在引擎自己的线程上来，调用方用锁包着它；锁里只有加减，不碰任何引擎 API
/// （`notePlayedBack` 那段 AB-BA 死锁的教训）。
struct PlaybackQueueDepth: Equatable {
    private(set) var generation = 0
    private(set) var bytes = 0

    /// 排进去了一块。返回这一块的代号，回调时原样交回来。
    mutating func scheduled(_ count: Int) -> Int {
        bytes += count
        return generation
    }

    /// 硬件播完了一块（`.dataPlayedBack`）。上一代的回调不算。
    mutating func playedBack(_ count: Int, generation: Int) {
        guard generation == self.generation else { return }
        bytes = max(0, bytes - count)
    }

    /// 播放节点被清空了（`player.stop()` / 换引擎）：从零记，之前排的那些的回调一律不认。
    mutating func reset() {
        generation += 1
        bytes = 0
    }
}

/// 一段 PCM 交给通话专用播放引擎之后的结果。
enum CallPlaybackSubmission: Equatable {
    /// 还在攒着等开播，一个字节都没排进去。
    case held
    /// 排进去了这么多字节。
    case scheduled(Int)
    /// **这台引擎废了**（`start()` 抛了、或者造不出 buffer）。
    ///
    /// 单独一种是因为它不能靠看门狗来兜：一帧都没排进去的话
    /// `PlaybackTally.scheduledFrames` 恒为 0，而看门狗看见 0 会判
    /// 「这一句根本没有音频」然后撤岗——这条路上没人来救。所以引擎一死
    /// 就当场认输走下一级，不等那 1.5 秒。
    case engineDead(String)
}

// ── 通知观察者的账本 ────────────────────────────────────

/// 引擎级观察者这次该怎么装。
enum EngineObserverIntent: Equatable {
    /// 头一回，直接装。
    case install
    /// 换实例了：先把上一代的摘掉再装新的。
    case replace(previous: Int)
    /// 同一代，别重复装。
    case alreadyInstalled
}

/// 谁注册过什么通知的账本。
///
/// **为什么不能再用一个 `observing` 布尔挡着**：`AVAudioEngineConfigurationChange`
/// 是**按 object 注册**的（`object: engine`）。引擎实例一换，旧那条订阅就指着
/// 一个没人用的对象，新实例的重配通知则一条都收不到——而那条通知正是重装 tap
/// 的唯一时机。一个布尔管两类通知的话，要么会话级的被重复注册（每条通知触发
/// 好几次 `repair`），要么引擎级的换实例后彻底失联。
///
/// 所以拆成两笔账：会话级（打断、路由、媒体服务复位，`object: nil`）只记一次，
/// 引擎级按「第几代实例」记。
struct AudioObserverLedger: Equatable {
    private(set) var sessionObserversInstalled = false
    /// 当前装着的是第几代引擎的观察者。`nil` = 一个都没装。
    private(set) var engineGeneration: Int?

    /// 会话级通知该不该装。只有第一次返回真。
    mutating func claimSessionObservers() -> Bool {
        if sessionObserversInstalled { return false }
        sessionObserversInstalled = true
        return true
    }

    /// 第 `generation` 代引擎的通知该怎么装。
    mutating func claimEngineObservers(generation: Int) -> EngineObserverIntent {
        defer { engineGeneration = generation }
        guard let current = engineGeneration else { return .install }
        return current == generation ? .alreadyInstalled : .replace(previous: current)
    }

    /// 实例被丢掉了（还没有新的顶上）。
    mutating func forgetEngineObservers() { engineGeneration = nil }
}

// ── 能不能说话 ──────────────────────────────────────────

/// 「按住说话」这道闸，以及它对应的横幅。
///
/// **为什么要单独一条**：M7 之前这道闸只看系统授权
/// （`micAuthStatus == .authorized`），不看麦克风 tap 是不是真的装上了。
/// 于是 tap 装不上时，按钮能按、日志照打「按住说话」、`talk_start` 照发，
/// 音频一帧没有，界面上零迹象——iPhone 15 上「派活收不到输入」就是这个。
/// 失败必须是响的：这里的 `captureAlive` 就是 `AudioIO.hasInput` 那个真值。
enum TalkGate {
    /// 授权拿到了、采集也真的活着，才允许发 `talk_start`。
    static func canTalk(authorized: Bool, captureAlive: Bool) -> Bool {
        authorized && captureAlive
    }

    /// 「麦克风没能启动」那条横幅要不要挂。
    ///
    /// 授权都没给的时候不挂——那种情况归 `MicPermissionBanner` 管，两条一起
    /// 挂着是在同一个问题上说两遍，还互相矛盾（一条说去系统设置，一条说点重试）。
    static func showsCaptureDeadBanner(authorized: Bool, captureAlive: Bool) -> Bool {
        authorized && !captureAlive
    }

    /// 服务端那条「这条路彻底不通了」的横幅要不要挂（`ServerErrorBanner`）。
    ///
    /// **为什么这条判断在这儿而不在视图里**：`StatusBanners.swift` 没进单测
    /// 目标（只有 app 那两个 target 编它），规则写在视图里就等于没人钉。
    /// `TalkGate` 三个 target 都编，所以横幅的显隐规矩一律放这儿。
    ///
    /// 空串算没有：服务端偶尔会送一帧 message 为空的 error，挂一条空白的
    /// 红杠只会让人莫名其妙。全是空白也一样。
    static func showsServerErrorBanner(_ message: String?) -> Bool {
        guard let message else { return false }
        // 不用 Foundation 的 trimmingCharacters —— 这个文件不该为一句判空
        // 背上 Foundation。
        return message.contains(where: { !$0.isWhitespace })
    }
}

// ── 按住说话怎么收尾 ────────────────────────────────────

/// 「松开」这件事，除了手指抬起来还有哪几条路。
///
/// **为什么非要有这么一组规则**：会话页上的按钮是一个
/// `DragGesture(minimumDistance: 0)`，按下走 `onChanged`、松开走 `onEnded`。
/// 而 SwiftUI 的手势**没有「被取消」这一相**——没有 `onCancelled`，
/// `onEnded` 只在手势正常结束时来。系统手势（底部 Home 条上滑退出、控制
/// 中心下拉）把这次触摸抢走时，我们这条手势是被**取消**掉的，于是：
///
/// - `stopTalking()` 永远不会被调到；
/// - `isTalking` 卡在 true，`audio.isTalking` 也卡在 true，麦克风继续发帧；
/// - `talk_end` 那一帧永远不发，服务端的 `_ptt_active` 也跟着卡住。
///
/// 而 iOS 这个 target 开着 `audio` 后台模式（M6 为了回拨保活，见 project.yml），
/// 「退到后台」不等于「停下来」：进程不死、音频会话还活着、WS 也没断。
/// 用户以为自己退出了 App，手机其实还在录、还在往网关送音频。
///
/// 所以收尾不能只挂在手势上。这里的两条规则各堵一个口子，都摆成纯判断
/// 好让单测钉住（真机上这两条一个都复现不了）。
enum PttSafety {
    /// 一次按住最多按这么久，超了就当作松开。
    ///
    /// **90 秒是照着「人能一口气说多长」定的**：一句派活的指令撑死三四十秒，
    /// 90 秒已经远在任何真实说话之外，却又短到不会把一次啰嗦的长指令拦腰
    /// 截断。比服务端那道 `MAX_PTT_SECONDS`（120 秒）短，是故意的——客户端
    /// 先自己收拾干净，服务端那道留给「客户端已经彻底失联」的情形。
    static let maxHoldSeconds: TimeInterval = 90

    /// 说话按钮底下要额外留出的空。
    ///
    /// **这不是审美，是躲开系统手势**：iPhone 底部那条 Home 条是上滑退出
    /// / 切换 App 的手势区，而按钮原本紧贴着安全区底边（安全区 34pt + 内边距
    /// 12pt，离屏幕物理底边只有 46pt），正好落在用户上滑时手指起落的那一带。
    /// 真机日志里那行 `Gesture: System gesture gate timed out.` 就是两边在
    /// 抢同一次触摸——抢输了的那一次，我们的手势被取消，`onEnded` 不来，
    /// 于是「退出 App 之后它还在录」。
    ///
    /// 再抬高 28pt（总计离底边约 74pt），手指从屏幕底边上滑时压根碰不到
    /// 按钮。代价是少 28pt 的终端高度，这是这轮能做的最小调整——面板真正
    /// 的重构是后面的事。
    static let bottomGuard: CGFloat = 28

    /// 这个 `scenePhase` 该不该把正按着的「按住说话」强行松开？要松开就
    /// 返回一句写进日志的原因，不用松开就是 nil。
    ///
    /// **和 `ScenePhasePolicy` 相反，`.inactive` 这里必须管**。那边刻意忽略
    /// `.inactive`，因为权限弹窗、通知中心都会让它抖一下，为此反复开关保活
    /// 是噪音。但对麦克风来说两者的代价完全不对称：
    ///
    /// - 误放（本该按着的被松开）= 用户再按一次，一次小麻烦；
    /// - 漏放（该松的没松）= 退出 App 之后还在录音、还在上传，这是本轮要修的 bug。
    ///
    /// 而且 `.inactive` 正是上滑退出路上的**第一站**（先 inactive 再
    /// background），要在最早的那一刻就把麦克风关掉，就只能认它。
    static func releaseReason(on phase: ScenePhase) -> String? {
        switch phase {
        case .active:
            return nil
        case .inactive:
            // 上滑退出、来电横幅、下拉通知中心都先经过这里。
            return "App 不再是前台（inactive）"
        case .background:
            return "App 退到后台"
        @unknown default:
            // 不认识的相一律当作「不在前台」。这道闸宁可误放一次。
            return "App 进入了未知的场景状态"
        }
    }

    /// 按住这么久还没松开，算不算已经失控。
    ///
    /// 手势被系统吞掉时不会有任何回调告诉我们，只有时间能拆穿它。
    static func heldTooLong(_ heldSeconds: TimeInterval) -> Bool {
        heldSeconds >= maxHoldSeconds
    }
}

/// 「按住说话 / 按住打断」是怎么松开的，决定这句话派不派（2026-10-01）。
///
/// 用户定的规则：**没松手 = 没说完，丢掉**。网关以前分不清「用户主动松手」和
/// 「切后台被我们强制松开」——两条路发的都是普通 `talk_end`，被截断的半句照样
/// 派活。现在强制松开发 `talk_end {reason: "forced"}`，网关丢掉这一句。
enum TalkRelease: Equatable {
    /// 手指抬起来了：说完了，照常派。
    case user
    /// 按住 `PttSafety.maxHoldSeconds` 还没松：多半是手势被系统吞了、用户其实早
    /// 松了手，当作松开照常派（和网关那道 `MAX_PTT_SECONDS` 同一个取舍：扔掉等于
    /// 让他白说一遍，而他不知道发生过什么）。
    case watchdog
    /// App 离开前台（切后台 / 上滑退出 / inactive）时替他松的：没松手 = 没说完，丢。
    case leftForeground
    /// 通话里按着「按住打断」时被静音（系统通话界面上的静音键，2026-10-15）：没松手 =
    /// 没说完，和「静音那一刻门还开着的半句」一样丢掉，然后再静音。
    case muted

    /// 这一句要不要丢。
    var discards: Bool { self == .leftForeground || self == .muted }

    /// 发给网关的那一帧。
    var frame: ClientFrame { discards ? .talkEndForced : .talkEnd }
}

/// 一次按住说话发了多少帧的账本。
///
/// **为什么要数**：「一帧都没发出去」和「发了但服务端没识别」在日志上长得
/// 一模一样，上一轮就是靠猜。按下清零、松开报数之后，N=0 就是采集这条路
/// 断了的铁证，不用再猜第二次。
///
/// 摆在这个文件（而不是 `AudioIO` 里一个裸 Int）是为了能被单测钉住：
/// 音频那半边在 CI 上跑不起来。
struct TalkTally: Equatable {
    private(set) var frames = 0
    /// 送出去的帧里最响的一个采样（16bit 绝对值，0–32768）。2026-09-28 加的：
    /// 持续通话里 App 送出了 254 帧、服务端却一句人声都没听见——光有帧数分不出
    /// 「帧是真声音」还是「帧是填充的静音」，峰值一眼就分得开。
    ///
    /// **这是整段的最大值，只进日志**。会话页那行小字看的是 `livePeak(now:)`：
    /// 以前界面也显示它，大声说过一句就卡在 -2x dBFS 下不来，用户看着「说话
    /// 只差 1 dB」以为麦克风坏了（2026-09-28 真机）。
    private(set) var peak = 0

    /// 最近几块音频各自的峰值，按到达时刻排好。只留 `liveWindow` 这么长。
    private var recent: [LiveSample] = []

    struct LiveSample: Equatable {
        var at: TimeInterval
        var peak: Int
    }

    /// 「此刻音量」看多长一段。
    ///
    /// **300ms 的峰值**，不是 RMS：一个音节 150–250ms，窗口比它略长，说话时
    /// 每个字都能把数顶起来、字与字之间不至于掉回底噪；而界面 0.25 秒刷一次，
    /// 窗口再长就会拖尾。用峰值是为了和日志、网关（`这一句收尾 峰值=…`）是
    /// 同一把尺子：静音 -60 多、正常说话 -30 到 -20，两边的数能直接对。
    static let liveWindow: TimeInterval = 0.3

    /// 峰值不超过这个数就当「数字静音」：真麦克风在安静房间里也有几十个 LSB 的
    /// 底噪，全 0 或只差一两个 LSB 说明采集那头送的是填充出来的空帧。
    /// 和网关 `uplink.DIGITAL_SILENCE_PEAK` 同一个数。
    static let digitalSilencePeak = 2

    /// 按下说话时清零。
    mutating func reset() { frames = 0; peak = 0; recent = [] }

    /// 实时线程上每吐一批帧记一次。`peak` 是这一批里最响的采样；`now`
    /// （`systemUptime`）给了才进「此刻音量」的窗口。
    mutating func add(_ count: Int, peak batchPeak: Int = 0, at now: TimeInterval? = nil) {
        frames += count
        peak = max(peak, batchPeak)
        guard let now else { return }
        recent.append(LiveSample(at: now, peak: batchPeak))
        let cutoff = now - Self.liveWindow
        if let keep = recent.firstIndex(where: { $0.at > cutoff }), keep > 0 {
            recent.removeFirst(keep)
        }
    }

    /// 最近 `liveWindow` 里最响的采样。nil = 这段时间一块音频都没来。
    func livePeak(now: TimeInterval) -> Int? {
        let cutoff = now - Self.liveWindow
        let window = recent.filter { $0.at > cutoff && $0.at <= now + 0.05 }
        return window.map(\.peak).max()
    }

    /// 帧发了，但全是（接近）零——麦克风没在真收音。
    var isDigitalSilence: Bool { frames > 0 && peak <= Self.digitalSilencePeak }

    /// 峰值换成 dBFS 的文字（满幅 = 0 dBFS）。全 0 写「全是 0」，负无穷没人看得懂。
    static func dbfsText(_ peak: Int) -> String {
        guard peak > 0 else { return String(localized: "全是 0") }
        // 取整成 Int 再打：`%.0f` 会把 -0.4 打成「-0」。
        let db = Int((20 * log10(Double(min(peak, 32767)) / 32767)).rounded())
        return "\(db) dBFS"
    }

    /// 日志用：「已送出 123 帧 · 峰值 -31 dBFS」，峰值是整段的最大值。
    var meterText: String {
        frames == 0 ? "已送出 0 帧" : "已送出 \(frames) 帧 · 峰值 \(Self.dbfsText(peak))"
    }

    /// 会话页上那行小字（设置里开了「诊断信息」才显示）：「麦克风：已送出 2.4 秒音频 · 音量 -62 dB」。
    /// 静音时回落到底噪，说话时跳起来；这 300ms 一块都没来就直说。
    ///
    /// 2026-11-29 改成人话（开源前）：帧数换成秒（一帧 20ms），dBFS 写成 dB、全 0 写「无声」。
    /// 日志那边照旧是帧数和 dBFS（`meterText` / `summary`），和网关日志同一把尺子。
    func liveMeterText(now: TimeInterval) -> String {
        guard frames > 0 else { return String(localized: "麦克风：还没送出音频") }
        let sent = Self.secondsText(frames: frames)
        guard let live = livePeak(now: now) else { return String(localized: "麦克风：已送出 \(sent) 秒音频 · 这会儿没有声音进来") }
        return String(localized: "麦克风：已送出 \(sent) 秒音频 · 音量 \(Self.levelText(live))")
    }

    /// 帧数换成秒，一位小数（一帧 20ms = 50 帧一秒）。手拼，不走数字格式化：不出千分位、小数点不随地区变。
    static func secondsText(frames: Int) -> String {
        "\(String(frames / 50)).\(String(frames % 50 / 5))"
    }

    /// 界面上的音量：「-31 dB」，全 0 写「无声」。
    static func levelText(_ peak: Int) -> String {
        guard peak > 0 else { return String(localized: "无声") }
        let db = Int((20 * log10(Double(min(peak, 32767)) / 32767)).rounded())
        return "\(String(db)) dB"
    }

    /// 松开时打的那一行。
    ///
    /// 带上「该有约多少帧」是为了让读日志的人不用心算：一帧 20ms，按住
    /// 一秒就该有 50 帧。数字对不上（发了但远少于预期）说明是丢帧，
    /// 一个都没有说明是 tap 根本没装上——两种病因、两条修法。
    func summary(milliseconds: Int) -> String {
        let expected = milliseconds / 20
        let line = "松开，本次发出 \(frames) 帧 / \(milliseconds) 毫秒（20ms 一帧，该有约 \(expected) 帧）"
        if frames == 0 { return line + "——一帧都没发出去，采集这条路是断的" }
        if isDigitalSilence { return line + "，峰值 \(Self.dbfsText(peak))——帧是发了，但全是静音，麦克风没在真收音" }
        return line + "，峰值 \(Self.dbfsText(peak))"
    }
}

// ── 采集还在不在流（2026-09-28）──────────────────────────

/// `AVCaptureSession` 兜底采集的健康判定：此刻该不该把它拆了重起。
///
/// **为什么要它**：iPhone 15 真机上，一通 CallKit 通话挂断之后系统连发了两次
/// `AVAudioSession` 打断（began，没有 ended）。我们自己把会话重新激活、把播放
/// 引擎拉起来了，可 `AVCaptureSession` 从此一块音频都不再给——而
/// `captureAlive` 记的是「兜底起来过」，一直是 true。于是「按住说话」按钮照亮、
/// `talk_start` 照发、松开时日志写着「本次发出 0 帧」，连按两次都一样。
///
/// 判据不靠通知（打断结束那条通知可能根本不来），靠**音频块到没到**：兜底
/// 采集不管按没按住都一直在出块（大约 20ms 一块），超过 `stallSeconds` 一块都
/// 没来就是断了。纯函数，单测直接数。
enum CaptureFlowPolicy {
    /// 多久没来一块音频算断流。正常 20ms 一块，1 秒已经是 50 倍余量。
    static let stallSeconds: TimeInterval = 1.0
    /// 刚起来（或刚重启）的宽限期：startRunning 返回到第一块到达要几十到几百毫秒。
    static let startupGraceSeconds: TimeInterval = 1.5
    /// 两次重启至少隔这么久——系统真在打断（来了一通真电话）时别原地打转。
    static let minRestartInterval: TimeInterval = 3.0
    /// 快档：连着这么多次是按 `minRestartInterval`（3 秒）一次地试。
    ///
    /// **以前这里是「试满 5 次就永久停手」**（2026-10-06 改）：停手之后只有用户
    /// 按下「按住说话」/ 点「重试」/ 进会话页才会再来一轮。而持续通话里没人按
    /// 按钮——采集一旦在通话里停了手，整通电话就再也没人去救，只能挂断、退出
    /// 会话再进（进会话页那一下 `startInput()` 才把它重开）。真机 19:53:56、
    /// 01:20:56、01:44:43 都停在这儿：通话刚挂断、系统还攥着麦克风那十几秒里
    /// 快档 5 次全撞上「运行时出错」，之后哪怕麦克风早就回来了也没人再试。
    /// 现在快档用完转慢档（`slowRestartInterval` 一次，再试 `maxSlowRestarts` 次），
    /// 两档都用完才停手；停手之后用户一开口（`isTalking = true`）、换路由、
    /// 接通、回前台都会从头再来一轮。
    static let maxRestartsInARow = 5
    /// 慢档：快档用完之后隔多久再试一次。
    static let slowRestartInterval: TimeInterval = 10
    /// 慢档最多再试几次（10 秒一次，约 3 分钟）。
    static let maxSlowRestarts = 18
    /// 两档加起来最多自动试几次，到了才停手。
    static var maxTotalRestarts: Int { maxRestartsInARow + maxSlowRestarts }

    /// 已经连着重起了 `restartsInARow` 次，下一次至少要隔多久。
    static func restartInterval(afterRestarts restartsInARow: Int) -> TimeInterval {
        restartsInARow < maxRestartsInARow ? minRestartInterval : slowRestartInterval
    }

    /// 快档用完了没有：用完了就该让用户看见「麦克风没接上、还在重试」。
    static func inSlowPhase(restartsInARow: Int) -> Bool { restartsInARow >= maxRestartsInARow }
    /// 块照来、内容却连着全 0 这么久，就当断流重起。真麦克风的底噪不会是 0。
    static let zeroSilenceSeconds: TimeInterval = 1.5

    enum Action: Equatable {
        case healthy
        /// 还在宽限期 / 离上次重启太近，先等等。
        case wait
        /// 拆了重起。参数是写进日志的原因。
        case restart(String)
        /// 连着试了好几次都不行，别再自动试了。
        case giveUp(String)
    }

    /// - Parameters:
    ///   - running: `AVCaptureSession.isRunning`
    ///   - interrupted: `AVCaptureSession.isInterrupted`
    ///   - sinceLastBuffer: 离上一块音频多少秒；nil = 这一代会话一块都没来过
    ///   - sinceStart: 这一代会话起来了多少秒
    ///   - sinceLastRestart: 离上一次我们自己重启多少秒；nil = 没重启过
    ///   - restartsInARow: 连着重启了几次（来过一块就清零）
    ///   - urgent: 用户此刻正按下说话——不等宽限，也不管「离上次重启太近」
    ///   - muted: 持续通话静音着（2026-10-15）——巡查**冻住**，一律 `.wait`。
    ///     iOS 17 起 CallKit 通话静音时系统把 App 的麦克风输入压成全 0，块照来、
    ///     内容全是 0；不冻的话「全 0 1.5 秒」就开始每 3 秒拆一次采集，5 次之后转慢档、
    ///     把采集标成没活着——横幅「麦克风没接上」挂出来、按钮灰掉。取消静音时
    ///     `CaptureFlow.resumeAfterMute` 把基线拨回来，巡查从干净状态接着看。
    static func decide(
        running: Bool, interrupted: Bool,
        sinceLastBuffer: TimeInterval?, sinceStart: TimeInterval,
        sinceLastRestart: TimeInterval?, restartsInARow: Int,
        urgent: Bool = false,
        digitalSilence: TimeInterval? = nil,
        muted: Bool = false
    ) -> Action {
        if muted { return .wait }
        let fresh = sinceLastBuffer.map { $0 <= stallSeconds } ?? false
        if running && !interrupted && fresh {
            // 块在来，但内容全是 0：系统把麦克风交还给我们之后，采集会话没接上
            // 真的输入（2026-09-28 真机：CallKit 挂断 4 秒后再拨，`AVCaptureSession`
            // 在跑、没被打断，送来的块全是 0，网关提示「麦克风被占着」）。
            // 拆了重起一次就好——那天 5 秒体检重起之后 1 秒就恢复到 -29 dBFS。
            guard let zero = digitalSilence, zero >= zeroSilenceSeconds else { return .healthy }
            // 安静房间里也有几十个 LSB 的底噪，不会连着 1.5 秒全 0；但万一某台
            // 机器的降噪真把静音压成了 0，重起几次没用就别再折腾，更不能判死
            // （判死会把「按住说话」置灰）。
            if restartsInARow >= maxTotalRestarts { return .wait }
            if let since = sinceLastRestart, since < restartInterval(afterRestarts: restartsInARow) { return .wait }
            return .restart(String(format: "音频块在来，但连着 %.1f 秒全是 0（系统电话刚切换过，麦克风没接回来）", zero))
        }
        // 刚起来还没出第一块：给它一点时间。
        if running && !interrupted && sinceStart < startupGraceSeconds && !urgent { return .wait }
        let why: String
        if !running {
            why = "采集会话停了（isRunning=false）"
        } else if interrupted {
            why = "采集会话被系统打断后一直没恢复"
        } else if let age = sinceLastBuffer {
            why = String(format: "采集会话在跑，但 %.1f 秒没来过一块音频", age)
        } else {
            why = String(format: "采集会话起来 %.1f 秒了，一块音频都没来过", sinceStart)
        }
        if restartsInARow >= maxTotalRestarts && !urgent {
            return .giveUp(why + "；已经连着重启 \(restartsInARow) 次都没用")
        }
        if let since = sinceLastRestart, since < restartInterval(afterRestarts: restartsInARow), !urgent {
            return .wait
        }
        return .restart(why)
    }
}

/// 持续通话开始 5 秒后那次体检的结论（`AppModel.armCallCaptureCheck`）。
enum CallUplinkVerdict: Equatable {
    case ok
    /// 一帧都没送出去：采集断了。
    case noFrames
    /// 帧在送，但全是（接近）零：采集在出空块，麦克风没在真收音。
    case digitalSilence
    /// 静音着（2026-10-15）：不判。静音时一帧都不送、系统还可能把输入压成全 0，
    /// 判出来的「一帧都没送 / 全是静音」都是误报。取消静音时从头再数 5 秒。
    case muted

    static func judge(_ tally: TalkTally, muted: Bool = false) -> CallUplinkVerdict {
        if muted { return .muted }
        if tally.frames == 0 { return .noFrames }
        if tally.isDigitalSilence { return .digitalSilence }
        return .ok
    }
}

// ── 一句话播出去多少 ────────────────────────────────────

/// 一句下行播报的账本：收到多少字节、排进播放队列多少、丢了多少。
///
/// **为什么要它**：用户反馈「经常只有文字、没有声音」——`say_start` 的文字
/// 到了、终端上有那一行，但耳朵里什么都没有。这个症状有三种完全不同的病因，
/// 而在它之前三种在日志上长得一模一样：
///
/// 1. 服务端压根没合成（火山 TTS 超时/报错）→ **这边收到 0 字节**；
/// 2. 合成了但没传过来（连接断了、帧被吞了）→ 同样 0 字节，但服务端那边
///    的 `这句念完` 会写着「发出帧 > 0」——两份账一对就分家了；
/// 3. 传过来了但没播出去（引擎停着、被 stash 吞了、补播没触发）→
///    **收到 > 0 而排进队列 = 0**，或者「丢弃 > 0」。
///
/// 所以这一行必须包含四个数，缺一个就又要靠猜。服务端那半份账在
/// `CallSession._log_say_tally`。
///
/// 摆在这个文件里（而不是 `AudioIO` 里几个裸 Int）是为了能被单测钉住：
/// 音频那半边在 CI 上跑不起来。
struct PlaybackTally: Equatable {
    /// 8k / 16bit / mono：一毫秒 16 字节。把字节数翻成毫秒，读日志的人
    /// 不用心算「这到底是半秒还是十秒」。
    static let bytesPerMillisecond = 16

    private(set) var text = ""
    /// 这一句一共收到多少下行字节（`AudioIO.play` 的入口）。
    private(set) var received = 0
    /// 真的排进 `AVAudioPlayerNode` 的队列了多少。
    private(set) var scheduled = 0
    /// 此刻还压在 stash 里没播出去的。补播成功会从这里挪到 `scheduled`。
    private(set) var stashed = 0
    /// 被 stash 上限挤掉的。**这部分是永久丢失的声音**，必须单独记一笔。
    private(set) var dropped = 0
    /// **硬件真正播出去了多少采样帧**（`.dataPlayedBack` 回调累加）。
    ///
    /// **为什么非有它不可**（第四轮真机日志定的案）：上面那四个数全是
    /// 「我们这边做了什么」，没有一个是「声音有没有真的出来」。上一轮的账
    /// 是「收到 136960 字节，排进播放队列 136960，还压着 0，丢弃 0」——
    /// 账面完美，而用户一点声音都没听到。`scheduleBuffer` 收下缓冲区从来
    /// 不代表它会被渲染：引擎绑在一个作废的 I/O 上时，排进去的音频就是
    /// 静静地烂在队列里，App 这边零迹象。
    ///
    /// `.dataPlayedBack` 是唯一能问到硬件那一侧的回调，它一响就说明这块
    /// 数据**真的从扬声器出去了**。有了这个数，「没声音」当场分成两件事：
    /// N≈M → 音频出去了，剩下的是路由/音量的事；N=0 → 引擎压根没在渲染。
    private(set) var playedFrames = 0
    /// 整句播完那行日志只打一次的闸。
    private(set) var drainReported = false
    /// `say_end` 到了没 —— 这一句的音频不会再多了。
    ///
    /// **少了这个闸，"整句播完"会在第一帧就打出来**（模拟器上当场撞见）：
    /// 下行音频是 20ms 一帧流式推过来的，`scheduled` 是边收边涨的。第一帧
    /// 排进去 160 帧、播完 160 帧，`played >= scheduled` 当场成立，于是
    /// 「实际播出 160 帧 / 应播 160 帧」在整句才念了 20 毫秒时就打了出来，
    /// 而真正的 16000 帧还在后头。只有 `say_end` 之后这个比较才有意义。
    private(set) var sealed = false
    /// 这一句念到一半播放队列被网络饿空了几次（2026-10-19，抖动缓冲那边报上来的）。
    /// 每一次都是耳朵里一个缝；不为 0 就去看那段时间的网络（DERP 中继、RTT）。
    private(set) var underruns = 0

    /// 排进队列的采样帧数。8k/16bit/mono：两字节一帧。
    var scheduledFrames: Int { scheduled / 2 }

    /// 收到 `say_start`：新的一句，账清零。
    mutating func begin(text: String) {
        self = PlaybackTally()
        self.text = text
    }

    /// 降级重放：播放这半边的账从头再记一遍。
    ///
    /// **`received` 和 `text` 刻意不动**：字节还是服务端发的那些字节，只是又
    /// 排了一遍队。清掉的是「我们排了多少 / 硬件播出多少 / 收尾报没报过」这
    /// 三项——不清的话 `scheduled` 会翻倍，`drainSummary()` 里「实际播出 N 帧
    /// / 应播 M 帧」永远对不上，而那一行正是判读「有没有声音」的正主。
    mutating func beginReplay() {
        scheduled = 0
        stashed = 0
        playedFrames = 0
        drainReported = false
    }

    mutating func noteUnderrun() { underruns += 1 }
    mutating func addReceived(_ bytes: Int) { received += bytes }
    mutating func addScheduled(_ bytes: Int) { scheduled += bytes }
    mutating func addStashed(_ bytes: Int) { stashed += bytes }
    mutating func addDropped(_ bytes: Int) {
        dropped += bytes
        stashed = max(0, stashed - bytes)
    }

    /// 补播：压着的挪进播放队列。
    mutating func flushed(_ bytes: Int) {
        let moved = min(bytes, stashed)
        stashed -= moved
        scheduled += bytes
    }

    /// 硬件播完了一块。返回「这一块是否正好把整句播完」——为真时调用方打那行
    /// 收尾日志，**只会为真一次**。
    ///
    /// **为什么收尾要单独一行**：`say_end` 那一刻音频才刚开始播（上一轮日志里
    /// 一次就排了 8.5 秒的量进队列），那时读 `playedFrames` 必然接近 0，
    /// 拿它判「没播出去」是冤枉的。真正能一锤定音的是队列排空这一刻。
    ///
    /// **一个已知的脏数据源**：`AVAudioPlayerNode.stop()` 会把还没播的 buffer
    /// 的 completion 立刻回调掉（`flushPlayback()`，也就是用户开口打断那条路）。
    /// 那时 N 会虚高。可以接受——打断是用户自己要的，而每句 `say_start` 都会
    /// 把这本账清零。
    mutating func playedBack(frames: Int) -> Bool {
        playedFrames += frames
        return claimDrain()
    }

    /// `say_end`：这一句的音频到此为止，`scheduled` 不会再涨了。
    /// 返回「此刻是不是已经全部播完」——短句会在 `say_end` 之前就播空队列，
    /// 那时收尾这行得由这里打，不然永远等不到下一个 `.dataPlayedBack` 回调。
    mutating func seal() -> Bool {
        sealed = true
        return claimDrain()
    }

    /// 收尾那行该不该由这一下来打。**只会为真一次**。
    private mutating func claimDrain() -> Bool {
        guard sealed, !drainReported, scheduledFrames > 0,
              playedFrames >= scheduledFrames
        else { return false }
        drainReported = true
        return true
    }

    /// 整句的音频从硬件播完那一刻打的那行。**这是判读「有没有声音」的正主。**
    func drainSummary() -> String {
        "这句「\(LogPrivacy.content(text, limit: 20))」的音频硬件播完了："
            + "实际播出 \(playedFrames) 帧 / 应播 \(scheduledFrames) 帧"
            + "（≈\(Self.ms(scheduled)) 毫秒）" + underrunNote
    }

    /// 断供那一小句。没断过就是空串，不往日志里塞噪音。
    private var underrunNote: String {
        underruns > 0 ? "，中途网络断供 \(underruns) 次（每次重新攒了一点余量再放）" : ""
    }

    private static func ms(_ bytes: Int) -> Int { bytes / bytesPerMillisecond }

    /// `say_end` 时打的那一行。
    ///
    /// **诊断是累加的，不是三选一**：既没排进队列、又被挤掉了几段，是完全
    /// 可能同时发生的（引擎停着 → 全进 stash → stash 满了往外挤）。写成
    /// `if/else` 的话后面那条永远打不出来，而它正是"声音永久丢了"的那一条。
    func summary() -> String {
        let head = "这句「\(LogPrivacy.content(text, limit: 20))」："
            + "收到 \(received) 字节（≈\(Self.ms(received)) 毫秒），"
            + "排进播放队列 \(scheduled)，还压着 \(stashed)，丢弃 \(dropped)，"
            // **这一项才是「有没有声音」的真值**，前面四个都只是「我们做了什么」。
            // 带「此刻」两个字是因为 say_end 时音频通常才刚开始播，这个数偏小是
            // 正常的；定案看队列排空时那行 `drainSummary()`。
            + "硬件实际播出 \(playedFrames) 帧 / 应播 \(scheduledFrames) 帧（此刻）"
            + underrunNote
        if received == 0 {
            return head + "——一个下行音频帧都没收到，声音断在服务端或连接上"
                + "（去网关日志看那一句的「这句念完 合成字节/发出帧」）"
        }
        var notes: [String] = []
        if scheduled == 0 {
            notes.append("收到了却一帧都没排进播放队列，播放引擎这半边是断的")
        }
        if dropped > 0 {
            notes.append("有 \(dropped) 字节被 stash 挤掉了，这段声音永久丢失")
        }
        guard !notes.isEmpty else { return head }
        return head + "——" + notes.joined(separator: "；")
    }
}

// 日志里截那一小段文字（2026-11-30 起）：`LogPrivacy.content`——Release 只记长度，Debug 才有原文。

// ── 本地「出声」按钮 ────────────────────────────────────

/// 本地朗读该不该用一条跟 App 自己的 `AVAudioSession` 完全独立的会话。
///
/// **真机实测推翻了 `LocalSpeech.swift` 原来的假设**：那边以前认为
/// `AVSpeechSynthesizer.usesApplicationAudioSession` 默认的 `true`（跟着 App
/// 现有会话走）正是我们要的。iPhone 15 上的表现是点了就停、一个字没读出来：
/// ```
/// IPCAUClient.cpp:139 IPCAUClient: can't connect to server (-66748)
/// AVAudioBuffer.mm:281 mBuffers[0].mDataByteSize (0) should be non-zero
/// ```
/// 病根：那条会话（`.playAndRecord`/`.voiceChat`）上正挂着一个真的在收/在播
/// 的 `AVAudioEngine`。`AVSpeechSynthesizer` 想在同一条会话上再插一路渲染，
/// 系统不给——`.voiceChat` 这类语音处理模式的 IO 路径是独占的，容不下第二个
/// 客户端。改成独立会话（`usesApplicationAudioSession = false`）之后，本地
/// 朗读走系统自己那条默认的 ambient/playback 会话，跟正在播的报告、正在收的
/// 麦克风不共享同一个 IO 单元，自然就不冲突了——这也是苹果对「App 已经在用
/// `AVAudioEngine`、还想同时用 `AVSpeechSynthesizer`」这个场景给的官方解法。
///
/// **不会破坏播报播放**：独立会话只是「不跟我们共享 IO」，不会去停、也不会
/// 去激活/停用 `AudioIO` 的那条会话——`AudioIO` 依旧是会话的唯一 owner。
///
/// macOS 没有 `AVAudioSession` 这个概念，这条判断在那边不作数
/// （`LocalSpeech` 只在 iOS 上设这个属性）。
enum LocalSpeechSessionPolicy {
    static let usesIndependentAudioSession = true
}

/// 点一下本地合成该干什么。
enum LocalSpeechIntent: Equatable {
    /// 开念这一条（如果之前有别的在念，调用方要先把它停掉）。
    case speak(id: String)
    /// 停。
    case stop
    /// 什么也别做（本来就没在念）。
    case nothing
}

/// 终端里每条文字右边那个小喇叭的状态机（M7，用户明确要的功能）。
///
/// **为什么是「一次只有一条在念」**：两条一起念出来是灾难——两个声音叠在
/// 同一个扬声器上，两句都听不清。所以点第二条 = 停掉第一条再念第二条，
/// 点正在念的那条 = 停。
///
/// **为什么 `didFinish` 要认 id**：合成器的回调是异步的。用户点 A、立刻点 B，
/// A 的 `didFinish` 会在 B 已经开念之后才回来——不认 id 的话它会把 B 的
/// 高亮状态顺手清掉，界面上那条正在念的就没了标记。
struct LocalSpeechState: Equatable {
    private(set) var speakingID: String?

    func isSpeaking(_ id: String) -> Bool { speakingID == id }

    mutating func toggle(id: String) -> LocalSpeechIntent {
        if speakingID == id {
            speakingID = nil
            return .stop
        }
        speakingID = id
        return .speak(id: id)
    }

    /// 外部要求闭嘴：服务端开始播报、用户按住说话，都得先让本地合成让路。
    mutating func stop() -> LocalSpeechIntent {
        guard speakingID != nil else { return .nothing }
        speakingID = nil
        return .stop
    }

    /// 合成器说这一条念完了。**不是当前这条就不动**，理由见类型注释。
    mutating func didFinish(id: String) {
        guard speakingID == id else { return }
        speakingID = nil
    }
}

// ── 通话内发声自检（第七轮）──────────────────────────────
//
// **这一段不修任何功能，只加诊断。** 前六轮每一轮都是「基于一个未经验证的
// 推测改一处 → 等用户拿 iPhone 试 → 通话里还是一个字都听不见」。第六轮那台
// 「终身不碰 inputNode 的纯播放引擎」是最后一个这样的推测，真机上照样哑，
// 所以这一轮换个做法：**把 ASR、网关、TTS、报告流水线整个摘掉**，在通话里
// 只播我们自己在内存里按 sin 算出来的正弦波，分三条互相独立的播放路径走一遍，
// 看哪一条能在 CallKit 激活的会话里真的把帧推到硬件上。
//
// 这个文件里的都是**不碰 AVFoundation 的纯逻辑**（波形生成、WAV 头、状态机、
// 帧数换算、判读），所以能被单测钉住；真正碰音频框架的执行器在
// `AudioIO.swift` 末尾的 `CallSelfTestRunner`。

/// 「通话内发声自检」这个调试开关，以及和它绑在一起的几个常量。
///
/// **默认关**，关着的时候整条链路的行为和以前逐字一样——自检的每一处
/// 分支都挡在 `CallSelfTest.isOn` 后面。
enum CallSelfTest {
    /// `UserDefaults` 的键。**只在这里出现一次**：视图那边用
    /// `@AppStorage(CallSelfTest.key)`，非视图代码（`CallProvider`、`AppModel`）
    /// 用下面的 `isOn`，两边是同一个键、同一份 `UserDefaults`，不会各说各话。
    static let key = "callSelfTest"

    /// **只测探针 A**（第八轮）。同样默认关，而且是上面那个开关的**从属开关**
    /// ——总开关关着时它一行代码都影响不到。
    ///
    /// **为什么要有它**：上一轮三条探针（A 440 / B 660 / C 880）连着响，用户
    /// 听完的原话是「只响了两声，我感觉 A 并没有响啊」。"感觉"两个字说明这次
    /// 真机往返没换回一个确定的答案：他没法排除自己错过了第一声。于是这一轮
    /// 把被测对象砍到只剩 A，拉长到 3 秒，末尾再用**已经被真机证明能出声**的
    /// 那条路（WAV + `AVAudioPlayer`）补一声短促的收尾标记音——听感只剩两种，
    /// 没有第三种。判据见 `CallSelfTestConclusion.readAOnly`。
    static let aOnlyKey = "callSelfTestAOnly"

    /// 日志前缀。真机日志里搜这四个字就能把这一轮的所有诊断捞出来。
    static let logPrefix = "[通话自检]"

    /// 自检来电的 `task_id` 前缀。带上它的那条「播报」不走网关、不发任何帧、
    /// 不上超时闹钟、不触发降级挂断——见 `AppModel.acceptReport`。
    static let taskPrefix = "selftest-"

    /// 非视图代码读开关。正式包（非 DEBUG）里恒为关（2026-11-28）：设置页里这个开关只在
    /// DEBUG 包里有，正式包里关不掉它，就不能让一个以前存下的 `true` 悄悄生效。
    static var isOn: Bool {
        #if DEBUG
        UserDefaults.standard.bool(forKey: key)
        #else
        false
        #endif
    }

    /// 非视图代码读「只测 A」这个从属开关。**读它之前先读 `isOn`**：总开关
    /// 关着的时候整场自检压根不跑，这一位是什么都无所谓。
    static var isAOnly: Bool { UserDefaults.standard.bool(forKey: aOnlyKey) }

    static func isSelfTestTask(_ taskID: String) -> Bool { taskID.hasPrefix(taskPrefix) }

    /// 带毫秒的时间戳。**四个锚点全靠它**：answer action 收到、会话配置完成、
    /// `fulfill()` 完成、`didActivate` 到达——这四件事的真实先后是这一轮要
    /// 回答的问题之一，秒级精度看不出来。
    static func stamp(_ date: Date = Date()) -> String { stamper.string(from: date) }

    private static let stamper: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss.SSS"
        return f
    }()
}

/// 自检的四个探针。
enum CallSelfTestProbe: String, CaseIterable, Equatable {
    /// **D**：接听那一刻、`action.fulfill()` **之前**，同步地把 `AVAudioSession`
    /// 配成通话该用的样子。它自己不发声，改的是 A/B/C 的前置条件，所以排在
    /// 最前面，也不归 `CallSelfTestPlan` 推（它跑在 `CXAnswerCallAction` 的
    /// handler 里，比 `didActivate` 早）。
    case d
    /// **A**：App 当前那台 `AVAudioEngine` / `AVAudioPlayerNode`，也就是现在
    /// 失败的那条路。**对照组**。
    case a
    /// **B**：`didActivate` **之后**才 new 出来的一台全新引擎。验的是
    /// 「引擎必须在会话激活后才创建」这个假设。
    case b
    /// **C**：完全绕开 `AVAudioEngine`——写个 WAV 到临时目录，用
    /// `AVAudioPlayer` 播。这条路和 `AVAudioEngine` 的 I/O 单元没有任何关系，
    /// 是整个自检里信息量最大的一条。
    case c
    /// **收尾标记音**（第八轮，只在「只测探针 A」模式里出现）。
    ///
    /// **它不是探针**，是「这场自检确实跑完了、你的耳朵和音量都没问题」的
    /// 凭据：走的是探针 C 那条**已经被真机证明能出声**的路（WAV +
    /// `AVAudioPlayer`）。所以它哑了只说明整场自检没跑起来，说明不了 A 的
    /// 好坏；它响了、A 没响，才是「A 真的一帧都没推出去」。
    case mark

    var letter: String { rawValue.uppercased() }

    /// 日志和判读里怎么称呼它。`mark` 不是探针，不能被叫成「探针 MARK」。
    var label: String { self == .mark ? "收尾标记音" : "探针 \(letter)" }

    /// 播多少赫兹。三条发声探针各给一个能一耳朵分得开的频率，用户听到第几声
    /// 就知道走到哪条路了；D 不发声。收尾标记音和 C 同频（880），因为它走的
    /// 本来就是 C 那条路——同一条路就该是同一个音。
    var frequency: Double? {
        switch self {
        case .d: return nil
        case .a: return 440
        case .b: return 660
        case .c, .mark: return 880
        }
    }

    var what: String {
        switch self {
        case .d: return "fulfill 之前同步配好会话"
        case .a: return "现有播放引擎，对照组"
        case .b: return "didActivate 之后新建的引擎"
        case .c: return "绕开 AVAudioEngine，WAV + AVAudioPlayer"
        case .mark: return "WAV + AVAudioPlayer，真机已证明能出声的那条路"
        }
    }
}

/// 发声探针的推进顺序。**纯状态机**，好在单测里把顺序、时长和间隔钉死——
/// 真机上跑歪了（比如两条探针叠在一起播）会让读数完全没法判读。
///
/// 两种模式：
/// - **默认（三选一）**：A → B → C，各 1.5 秒，中间隔 0.3 秒。第七轮那一版。
/// - **只测 A**（第八轮）：A 一条、拉长到 3 秒，停 0.5 秒，再补一声 0.4 秒的
///   收尾标记音。**不跑 B、不跑常规的 C**。理由见 `CallSelfTest.aOnlyKey`。
struct CallSelfTestPlan: Equatable {
    /// 一条探针播多久。1.5 秒和 `CallPlaybackWatchdog.silenceSeconds` 对齐：
    /// 那是这个项目里已经验过的「正常链路上早该出声了」的时长。
    static let probeSeconds: Double = 1.5
    /// 两条探针之间空多久。留一小段静默，用户听得出这是三段而不是一段。
    static let gapSeconds: Double = 0.3
    /// 正弦波用 8k —— 和 `AudioIO.playFormat` 一致。探针 A 因此是真的
    /// 「照现在这条路原样跑一遍」，不额外引入一次重采样。
    static let sampleRate: Double = 8000
    /// D 不在这里，理由见 `CallSelfTestProbe.d`。
    static let order: [CallSelfTestProbe] = [.a, .b, .c]

    /// 「只测 A」模式下 A 播多久。**3 秒，不是 1.5 秒**：上一轮真机之后用户的
    /// 原话是「只响了两声，我感觉 A 并没有响啊」——"感觉"两个字说明 1.5 秒
    /// 短到他没法确定自己是不是错过了第一声。一声足够长的连续音，漏不掉。
    static let aOnlyProbeSeconds: Double = 3
    /// A 播完到收尾标记音之间的静默。断得干净，两声才不会连成一声。
    static let aOnlyGapSeconds: Double = 0.5
    /// 收尾标记音多长。**短促是故意的**：它要和 A 那声长鸣在听感上完全两样，
    /// 用户不用记频率也分得清自己听到的是哪一声。
    static let markSeconds: Double = 0.4
    /// 只测 A：一条 A，然后一声收尾标记音。**没有 B，也没有常规的 C**。
    static let aOnlyOrder: [CallSelfTestProbe] = [.a, .mark]

    /// 这一场是不是「只测 A」。**不可变**：跑到一半换模式，读数就没法判读了。
    let aOnly: Bool
    private(set) var done = 0

    init(aOnly: Bool = false) { self.aOnly = aOnly }

    /// 这一场要依次走哪几步。
    var steps: [CallSelfTestProbe] { aOnly ? Self.aOnlyOrder : Self.order }

    /// 这一步该播多久。
    static func seconds(for probe: CallSelfTestProbe, aOnly: Bool) -> Double {
        guard aOnly else { return probeSeconds }
        return probe == .mark ? markSeconds : aOnlyProbeSeconds
    }

    /// 下一步：播什么、开始前等多久、播多久。跑完了给 `nil`。
    /// 第一条不等（`didActivate` 刚到，就是该立刻开播）。
    mutating func advance() -> (probe: CallSelfTestProbe, delay: Double, seconds: Double)? {
        let steps = self.steps
        guard done < steps.count else { return nil }
        let probe = steps[done]
        let delay = done == 0 ? 0 : (aOnly ? Self.aOnlyGapSeconds : Self.gapSeconds)
        done += 1
        return (probe, delay, Self.seconds(for: probe, aOnly: aOnly))
    }

    var isFinished: Bool { done >= steps.count }
}

/// 自检用的正弦波。
///
/// **为什么必须自己算**：不依赖网络、不依赖 TTS、不依赖任何已排队的报告音频，
/// 也不读任何资源文件——这样「没声音」就只可能是播放路径本身的问题，
/// 排除掉了前六轮一直混在里面的那些变量。
enum CallSelfTestTone {
    /// 幅度留一截余量。满幅在混音器 8k → 48k 升采样之后容易削顶，
    /// 削顶的失真会给「到底有没有出声」这个判断多加一层噪音。
    static let amplitude: Double = 0.6

    static func frameCount(sampleRate: Double, seconds: Double) -> Int {
        guard sampleRate > 0, seconds > 0 else { return 0 }
        return Int((sampleRate * seconds).rounded())
    }

    /// `AVAudioPlayerNode` 吃的那种 [-1, 1] 的 Float（探针 A、B 用）。
    static func float32(frequency: Double, sampleRate: Double, seconds: Double) -> [Float] {
        let count = frameCount(sampleRate: sampleRate, seconds: seconds)
        guard count > 0, frequency > 0 else { return [] }
        let step = 2 * Double.pi * frequency / sampleRate
        return (0..<count).map { Float(sin(step * Double($0)) * amplitude) }
    }

    /// 同一段波形的 16 位版本（探针 C 写 WAV 用）。
    static func int16(frequency: Double, sampleRate: Double, seconds: Double) -> [Int16] {
        float32(frequency: frequency, sampleRate: sampleRate, seconds: seconds).map {
            Int16(($0 * 32_767).rounded())
        }
    }
}

/// 最小的 canonical WAV：44 字节头 + 小端 PCM。
///
/// **为什么自己拼头而不用 `AVAudioFile`**：探针 C 的全部意义是「这条路和
/// `AVAudioEngine` 的 I/O 单元没有任何关系」。用 `AVAudioFile` 写文件等于
/// 又把 AVFoundation 的音频栈拉回来，也就验不到我们想验的那件事了。
/// 44 字节照 RIFF 规范手写，每个字段都能被单测钉住。
enum CallSelfTestWav {
    static let headerBytes = 44
    static let bitsPerSample = 16

    static func data(samples: [Int16], sampleRate: Double, channels: Int = 1) -> Data {
        var out = header(sampleCount: samples.count, sampleRate: sampleRate, channels: channels)
        out.reserveCapacity(headerBytes + samples.count * 2)
        for sample in samples {
            let bits = UInt16(bitPattern: sample)
            out.append(UInt8(bits & 0xFF))
            out.append(UInt8(bits >> 8))
        }
        return out
    }

    /// 报告音频本来就是**小端 Int16 的字节流**（服务端发的就是这个），
    /// 不用先解成 `[Int16]` 再一个个写回去——直接接在头后面。
    ///
    /// **它不只给自检用了**（第九轮）：通话内那条兜底出声路
    /// （`AudioIO.CallFilePlayback`）写 WAV 走的就是这个函数。类型名还带着
    /// `SelfTest` 是故意没改的——兜底的全部底气就在于「走的是真机上探针 C
    /// 已经证明能出声的那条路」，换一份实现就不算同一条路了。
    static func data(pcm: Data, sampleRate: Double, channels: Int = 1) -> Data {
        let bytesPerFrame = channels * bitsPerSample / 8
        var out = header(
            sampleCount: bytesPerFrame > 0 ? pcm.count / bytesPerFrame : 0,
            sampleRate: sampleRate, channels: channels
        )
        out.append(pcm)
        return out
    }

    static func header(sampleCount: Int, sampleRate: Double, channels: Int = 1) -> Data {
        let blockAlign = channels * bitsPerSample / 8
        let dataBytes = sampleCount * blockAlign
        var out = Data()
        func ascii(_ text: String) { out.append(contentsOf: Array(text.utf8)) }
        func u32(_ value: Int) {
            let v = UInt32(truncatingIfNeeded: value)
            out.append(contentsOf: [
                UInt8(v & 0xFF), UInt8((v >> 8) & 0xFF),
                UInt8((v >> 16) & 0xFF), UInt8((v >> 24) & 0xFF),
            ])
        }
        func u16(_ value: Int) {
            let v = UInt16(truncatingIfNeeded: value)
            out.append(contentsOf: [UInt8(v & 0xFF), UInt8(v >> 8)])
        }
        ascii("RIFF"); u32(36 + dataBytes); ascii("WAVE")
        ascii("fmt "); u32(16); u16(1); u16(channels)
        u32(Int(sampleRate)); u32(Int(sampleRate) * blockAlign)
        u16(blockAlign); u16(bitsPerSample)
        ascii("data"); u32(dataBytes)
        return out
    }
}

/// 帧数换算。**「硬件实际播出多少帧」是这整轮唯一算数的那个数**，
/// 所以怎么算出来的必须能被单测钉住。
enum CallSelfTestMath {
    /// A/B：`player.lastRenderTime` → `player.playerTime(forNodeTime:)` 的
    /// `sampleTime` 差值。
    ///
    /// **拿不到起点按 0 算**：`play()` 之后播放节点自己的时间线就是从 0 开始
    /// 数的，而在渲染出第一块之前 `playerTime(forNodeTime:)` 会给 `nil`——
    /// 那时候起点本来就是 0。**拿不到终点才是真的一帧都没走**。
    static func playedFrames(startSampleTime: Int64?, endSampleTime: Int64?) -> Int {
        guard let end = endSampleTime else { return 0 }
        let start = startSampleTime ?? 0
        return end > start ? Int(end - start) : 0
    }

    /// C：`AVAudioPlayer.currentTime`（秒）→ 播出帧数。
    static func playedFrames(currentTime: Double, sampleRate: Double) -> Int {
        guard currentTime > 0, sampleRate > 0 else { return 0 }
        return Int((currentTime * sampleRate).rounded())
    }
}

/// `NSError` 的三样一起打。
///
/// **只打 `localizedDescription` 等于什么都没说**：CoreAudio 那类
/// `OSStatus` 错误的 description 全是一句「The operation couldn't be
/// completed.」，真正认得出病因的是 domain 和 code（比如 `561017449`
/// = `'!pri'`，优先级不够）。
enum CallSelfTestFailure {
    static func describe(_ error: Error) -> String {
        let ns = error as NSError
        return "domain=\(ns.domain) code=\(ns.code)「\(ns.localizedDescription)」"
    }
}

/// 一条播放路径跑完之后的读数。
struct CallSelfTestPlayback: Equatable {
    /// 排进去多少帧。
    var scheduledFrames = 0
    /// **硬件实际播出多少帧**。A/B 来自 `.dataPlayedBack` 回调（项目里现有的
    /// 算法，见 `PlaybackTally.playedFrames` 上的注释——那是唯一能问到硬件
    /// 那一侧的回调），C 来自 `AVAudioPlayer.currentTime` 换算。
    var playedFrames = 0
    /// A/B 专有的第二个读数：`playerTime` 的 `sampleTime` 差值。
    ///
    /// **两套算法各读一遍是故意的**：`.dataPlayedBack` 只在整块播完时才回调
    /// 一次，1.5 秒的窗口正好卡在边界上时会读成 0；`sampleTime` 差值则是
    /// 边播边涨的。两个都是 0，才叫真的一帧都没出去。
    var renderTimeFrames = 0
    /// C 专有：播到一半时 `isPlaying` 是什么。`play()` 返回 `true` 之后当场
    /// 就停掉是真会发生的，只看返回值看不出来。
    var isPlayingMidway: Bool?
    var error: String?
    /// 播放**之前**引擎和播放节点各自在不在跑（第八轮，A 专有）。
    ///
    /// **为什么两头都要读**：「`engine.isRunning=true` 而
    /// `player.isPlaying=false`」和「两个都为真却一帧没出去」是两种完全不同
    /// 的病——前者是我们自己没把节点开起来，后者才轮得到怀疑 I/O 那一侧。
    /// 播完再读一次，还能看出引擎是不是在播的过程中被谁停掉了。
    var engineRunningBefore: Bool?
    var playerPlayingBefore: Bool?
    var engineRunningAfter: Bool?
    var playerPlayingAfter: Bool?

    var soundedOut: Bool { playedFrames > 0 || renderTimeFrames > 0 }
}

/// 一条探针跑完之后写进日志的那一行。
struct CallSelfTestResult: Equatable {
    var probe: CallSelfTestProbe
    /// 开始时间，`HH:mm:ss.SSS`。
    var startedAt: String
    var playback: CallSelfTestPlayback

    var soundedOut: Bool { playback.soundedOut }

    /// **四样缺一不可**：开始时间、有没有抛错、排进去多少帧、硬件实际播出
    /// 多少帧。少任何一样，这一行在真机日志里就又说明不了任何事——前六轮
    /// 反复栽在这上面。
    func logLine() -> String {
        var line = "\(probe.label)（\(probe.what)）\(startedAt) 起："
            + "排进 \(playback.scheduledFrames) 帧，硬件实际播出 \(playback.playedFrames) 帧"
        // C 和收尾标记音走的是 `AVAudioPlayer`，没有 `AVAudioPlayerNode`
        // 那套 `playerTime`，打出来只会是一个恒为 0 的假读数。
        if probe != .c, probe != .mark {
            line += "（playerTime 差值 \(playback.renderTimeFrames) 帧）"
        }
        if let playing = playback.isPlayingMidway {
            line += "，中途 isPlaying=\(playing)"
        }
        if let running = playback.engineRunningBefore {
            let playing = playback.playerPlayingBefore.map { "\($0)" } ?? "?"
            line += "；播放前 engine.isRunning=\(running) player.isPlaying=\(playing)"
        }
        if let running = playback.engineRunningAfter {
            let playing = playback.playerPlayingAfter.map { "\($0)" } ?? "?"
            line += "；播放后 engine.isRunning=\(running) player.isPlaying=\(playing)"
        }
        if let error = playback.error {
            line += "；抛错 \(error)"
        }
        return line + (playback.soundedOut ? "——出声了" : "——一帧都没出去")
    }
}

/// 三条路的出声组合各说明什么。
///
/// **这一行直接写进日志**：下一次真机往返回来只要搜到它，就不用再自己推
/// 一遍——前六轮每次都是拿一堆散落的数字重新推，推错过不止一次。
enum CallSelfTestConclusion {
    static func read(a: Bool, b: Bool, c: Bool) -> String {
        switch (a, b, c) {
        case (true, _, _):
            return "A 出声了 → 现有引擎在 CallKit 通话里本来就能播。"
                + "那么之前那次哑掉的不是播放路径本身，回去查播报音频为什么没走到这台引擎上"
                + "（看门狗、降级、stash 那几本账）"
        case (false, true, _):
            return "A 哑、B 出声 → 引擎必须在 didActivate 之后才创建。"
                + "把通话内播报改成「接听后现建一台引擎、播完就扔」"
        case (false, false, true):
            return "A/B 都哑、只有 C 出声 → 通话内播放别再用 AVAudioEngine，"
                + "改成落成文件用 AVAudioPlayer 播报"
        case (false, false, false):
            return "三条全哑 → 问题不在播放框架的选择上。"
                + "回头看这几行里的 系统音量 / outputs / 别人在放音频 / 该让路提示，"
                + "以及探针 D 那两行会话现场（配置到底生没生效）"
        }
    }

    /// 「只测 A」模式的**二选一**判据（第八轮）。
    ///
    /// **只有两种情况，没有第三种**——这正是这一轮把探针砍到只剩 A 的目的。
    /// 上一轮三条探针连着响，用户听完的反馈是「我*感觉* A 并没有响」：他没法
    /// 确定自己是不是错过了第一声，于是那次真机往返只换回来一个"感觉"。这次
    /// 用户耳朵能给的答案和日志能给的答案必须是同一个：
    ///
    /// - 听到「低沉长鸣 → 短促滴」= A 是好的；
    /// - 只听到「短促滴」= A 确实一帧都没推出去。
    static func readAOnly(a: Bool, mark: Bool) -> String {
        switch (a, mark) {
        case (true, true):
            return "A 的长鸣和收尾标记音都出声了 → 现有引擎在 CallKit 通话里本来就能播。"
                + "那么哑掉的不是播放路径本身，回去查播报音频为什么没走到这台引擎上"
                + "（看门狗、降级、stash 那几本账）"
        case (false, true):
            return "只有收尾标记音出声、A 一帧都没推出去 → cb52311 那轮的推断成立："
                + "引擎必须在 didActivate 之后才创建。"
                + "把通话内播报改成「接听后现建一台引擎、播完就扔」"
        case (true, false):
            return "A 出声了、反倒是收尾标记音哑了 → 和上一轮真机结果矛盾"
                + "（那次 WAV + AVAudioPlayer 这条路是响的）。先别据此改代码，"
                + "核对这两行的帧数和上面那几张会话现场"
        case (false, false):
            return "A 和收尾标记音都哑 → 整场自检大概根本没跑起来，**不能据此判 A**。"
                + "先看 系统音量 / outputs / 别人在放音频 / 该让路提示，"
                + "以及探针 D 那两行会话现场（配置到底生没生效）"
        }
    }
}

/// 「探针 A 用的到底是哪台引擎」——第八轮把这几项单独打成一行。
///
/// **这几项直接决定下一步怎么修**：
/// - `generation` / `objectID`：这一代实例是谁。两次自检读到同一个
///   `ObjectIdentifier`，说明中间那次「换引擎」压根没换成。
/// - `pure`：是不是第六轮那台终身不碰 `inputNode` 的纯播放引擎
///   （见 `PurePlaybackEnginePolicy`）。
/// - `createdAt` 和它相对 `didActivate` 的先后：**这就是 A 和 B 唯一的差别**。
///   B 是 `didActivate` 之后才 new 的；A 要是早于 `didActivate` 出生，
///   「引擎必须在会话激活之后才创建」这条推断才站得住。
/// - `captureRoute`：采集此刻走的是 `AVAudioEngine` 的 tap，还是已经落到了
///   `AVCaptureSession` 兜底。落到兜底，说明这台播放引擎是第六轮那条
///   「换成纯播放引擎」的路换出来的。
struct CallSelfTestEngineIdentity: Equatable {
    var generation: Int
    /// `ObjectIdentifier` 的十六进制。**认的是实例，不是代数**。
    var objectID: String
    var pure: Bool
    /// 创建时刻，`HH:mm:ss.SSS`。
    var createdAt: String
    /// 引擎创建早于 `didActivate` 多少秒。**负数 = 晚于**。
    var secondsBeforeActivation: Double
    var captureRoute: String

    var bornBeforeActivation: Bool { secondsBeforeActivation > 0 }

    func logLine() -> String {
        let gap = String(format: "%.3f", abs(secondsBeforeActivation))
        return "这台引擎的身份：第 \(generation) 代实例（AVAudioEngine 0x\(objectID)），"
            + "纯播放引擎=\(pure)，创建于 \(createdAt)（didActivate "
            + (bornBeforeActivation ? "之前 \(gap) 秒" : "之后 \(gap) 秒")
            + "），采集此刻走 \(captureRoute)"
    }
}

/// 兜底采集的流水账：上一块音频什么时候到的、这一代会话一共来了几块。
/// 采集回调线程上 `note`，`AudioIO` 的队列上读。时间用 `systemUptime`（单调）。
struct CaptureFlow: Equatable {
    private(set) var lastBufferAt: TimeInterval?
    private(set) var buffers = 0
    /// 从什么时候起送出去的每一块都是数字静音（峰值 ≤ `TalkTally.digitalSilencePeak`）。
    /// nil = 最近一块有声音，或者还没量过。
    private(set) var silentSince: TimeInterval?
    /// 上一次量到电平的时刻。只有送麦克风（`isTalking`）时才量得到。
    private(set) var lastLevelAt: TimeInterval?

    mutating func note(at time: TimeInterval) {
        lastBufferAt = time
        buffers += 1
    }

    /// 上行流水线出了一块，记下它响不响。
    mutating func noteLevel(_ peak: Int, at time: TimeInterval) {
        lastLevelAt = time
        if peak > TalkTally.digitalSilencePeak {
            silentSince = nil
        } else if silentSince == nil {
            silentSince = time
        }
    }

    /// 此刻已经连着送了多少秒全 0 的块。没在量（没送麦克风）或者最近有声音 → nil。
    func digitalSilence(now: TimeInterval) -> TimeInterval? {
        guard let lastLevelAt, now - lastLevelAt <= 0.5, let silentSince else { return nil }
        return now - silentSince
    }

    /// 持续通话取消静音（2026-10-15）：巡查的基线拨回「此刻」。
    ///
    /// - 「从什么时候起全 0」清掉：静音期间（系统压成全 0）那一段不算，取消静音后
    ///   系统放开输入要几十到一百毫秒，这一小段全 0 从零数起，到不了 1.5 秒的门槛；
    /// - 「上一块什么时候到」至少算成此刻：静音期间巡查冻着，回来那一下别把冻住的
    ///   那段时间当成断流——真断了的话 1 秒（`stallSeconds`）之后照样认出来。
    ///   一块都没来过（nil）就留着 nil，走「刚起来」的宽限。
    mutating func resumeAfterMute(at now: TimeInterval) {
        silentSince = nil
        lastLevelAt = nil
        if let last = lastBufferAt { lastBufferAt = max(last, now) }
    }

    /// 新起一代采集会话时清零。
    mutating func reset() {
        lastBufferAt = nil
        buffers = 0
        silentSince = nil
        lastLevelAt = nil
    }
}

// ── 耳机 / 蓝牙路由（2026-10-06）────────────────────────

/// 一个音频端口是什么。从 `AVAudioSession.Port.rawValue` 翻过来——这个文件不许
/// import AVFoundation，所以按字符串认（`AudioIO.routeSnapshot()` 负责喂）。
enum AudioPortKind: Equatable {
    case speaker
    case receiver
    case builtInMic
    case bluetoothHFP
    case bluetoothA2DP
    case bluetoothLE
    case wiredHeadphones
    case wiredHeadsetMic
    case carAudio
    case usbAudio
    case other(String)

    init(rawPortType raw: String) {
        switch raw {
        case "Speaker": self = .speaker
        case "Receiver": self = .receiver
        case "MicrophoneBuiltIn": self = .builtInMic
        case "BluetoothHFP": self = .bluetoothHFP
        case "BluetoothA2DPOutput": self = .bluetoothA2DP
        case "BluetoothLE": self = .bluetoothLE
        case "Headphones": self = .wiredHeadphones
        case "MicrophoneWired": self = .wiredHeadsetMic
        case "CarAudio": self = .carAudio
        case "USBAudio": self = .usbAudio
        default: self = .other(raw)
        }
    }

    /// 戴在身上 / 插着的那类设备：蓝牙耳机、有线耳机、车载、USB 声卡。
    /// 有它在，播报和麦克风就该走它，不许我们强行改成外放。
    var isHeadset: Bool {
        switch self {
        case .bluetoothHFP, .bluetoothA2DP, .bluetoothLE, .wiredHeadphones, .wiredHeadsetMic,
             .carAudio, .usbAudio:
            return true
        case .speaker, .receiver, .builtInMic, .other:
            return false
        }
    }
}

/// 此刻的路由：系统真在用的输出、输入，以及能选的输入（蓝牙耳机连着但还没被
/// 选上时只出现在这里）。
struct AudioRouteSnapshot: Equatable {
    var outputs: [AudioPortKind]
    var inputs: [AudioPortKind]
    var availableInputs: [AudioPortKind]

    init(outputs: [AudioPortKind], inputs: [AudioPortKind] = [], availableInputs: [AudioPortKind] = []) {
        self.outputs = outputs
        self.inputs = inputs
        self.availableInputs = availableInputs
    }

    /// 有没有耳机（蓝牙 / 有线）连着：正在用的输出里有，或者能选的输入里有。
    ///
    /// **两边都要看**：`overrideOutputAudioPort(.speaker)` 生效之后 `outputs` 就只剩
    /// 扬声器了，耳机只在 `availableInputs` 里还看得见（真机 2026-10-06 12:10:17，
    /// 之前 `BluetoothHFP:Bose QC Headphones`、之后 `Speaker:扬声器`）。
    var headsetConnected: Bool {
        outputs.contains(where: \.isHeadset) || inputs.contains(where: \.isHeadset)
            || availableInputs.contains(where: \.isHeadset)
    }

    /// 输出此刻在耳机上。
    var outputOnHeadset: Bool { outputs.contains(where: \.isHeadset) }
}

/// 路由变化的原因（`AVAudioSession.RouteChangeReason` 里我们关心的那几种）。
enum AudioRouteChangeKind: Equatable {
    /// 新设备插上 / 连上（耳机、蓝牙）。
    case newDevice
    /// 设备拔了 / 断开。
    case oldDeviceGone
    /// 有人 override 了输出——我们自己，或者用户在系统通话界面里点了扬声器 / 听筒 / AirPods。
    case override
    /// 其他（category 变化、配置变化、唤醒……）。
    case other

    /// `AVAudioSession.RouteChangeReason.rawValue`：1 新设备、2 旧设备不可用、4 override。
    init(rawReason: UInt) {
        switch rawReason {
        case 1: self = .newDevice
        case 2: self = .oldDeviceGone
        case 4: self = .override
        default: self = .other
        }
    }
}

/// 播报和麦克风走哪条路（2026-10-06，用户：「我用蓝牙耳机通话，播报和麦克风还是走
/// 手机扬声器」）。
///
/// **病根**：`didActivate` 那一刻无条件 `overrideOutputAudioPort(.speaker)`。真机
/// 12:10:17 日志：override 之前 `currentRoute.outputs=[BluetoothHFP:Bose QC
/// Headphones]`、之后 `[Speaker:扬声器]`，兜底采集的输入格式也从 16k（HFP）变成
/// 48k（机身麦克风）——`.playAndRecord` 下 override 到扬声器是连麦克风一起换成机身的。
///
/// **外放这个意图保留**：没戴耳机时通话默认是听筒，而用户十有八九没把手机贴在
/// 耳朵上，听筒出来的声音小得像没声音——所以没耳机时照旧外放。但它不许压过耳机。
///
/// **用户在系统通话界面里手选的输出要尊重**：选过之后（一次不是我们发起的
/// `.override`），这通电话里我们就再也不碰输出路由。
enum AudioRoutePolicy {
    /// `didActivate` 那一刻要不要把输出 override 到扬声器。
    static func forceSpeakerOnActivation(route: AudioRouteSnapshot, prefersSpeaker: Bool) -> Bool {
        prefersSpeaker && !route.headsetConnected
    }

    /// 通话外（降级后自己激活会话那一下）要不要 override 到扬声器：同一条规矩。
    static func forceSpeakerOutsideCall(route: AudioRouteSnapshot, prefersSpeaker: Bool) -> Bool {
        prefersSpeaker && !route.headsetConnected
    }

    /// 一次 `.override` 通知是不是我们自己 override 带出来的：我们 override 之后
    /// `ownOverrideWindow` 秒内来的算我们的，其余的就是用户在系统界面里点的。
    static let ownOverrideWindow: TimeInterval = 1.5

    static func overrideIsOurs(sinceOwnOverride: TimeInterval?) -> Bool {
        guard let since = sinceOwnOverride else { return false }
        return since >= 0 && since <= ownOverrideWindow
    }

    /// 通话中路由变了，我们怎么跟。
    struct CallReaction: Equatable {
        /// 用户在系统界面里手选了输出：记下，这通电话剩下的时间不再碰输出路由。
        var userChoseOutput = false
        /// 把输出重新 override 到扬声器（耳机断开、掉回听筒时）。
        var reapplySpeaker = false
        /// 输入设备多半换了：兜底采集拆了重起一次，让它接上新设备（不碰音频图）。
        var restartCapture = false
        /// 通话专用播放引擎被系统停了的话拉起来（换路由必然带一次引擎重配）。
        var reviveCallPlayback = false
    }

    /// - Parameters:
    ///   - kind: 这次变化的原因
    ///   - route: 变化之后的路由
    ///   - prefersSpeaker: 没耳机时要不要外放（`AudioIO.callKitPrefersSpeaker`）
    ///   - userChoseOutput: 这通电话里用户已经手选过输出
    ///   - overrideIsOurs: 这条 `.override` 是我们自己 override 带出来的
    static func onCallRouteChange(
        kind: AudioRouteChangeKind, route: AudioRouteSnapshot,
        prefersSpeaker: Bool, userChoseOutput: Bool, overrideIsOurs: Bool
    ) -> CallReaction {
        var reaction = CallReaction()
        switch kind {
        case .newDevice:
            // 连上耳机：`overrideOutputAudioPort(.speaker)` 本来就只管到「下一次路由
            // 变化」为止，系统自己会切到耳机——输出我们什么都不用做。输入跟着换了，
            // 兜底采集重起一次接上耳机麦克风。
            reaction.restartCapture = true
            reaction.reviveCallPlayback = true
        case .oldDeviceGone:
            // 耳机断开：通话里系统会掉回听筒。没耳机就外放是我们的默认，用户没手选过
            // 就把它 override 回扬声器。
            reaction.restartCapture = true
            reaction.reviveCallPlayback = true
            reaction.reapplySpeaker = prefersSpeaker && !userChoseOutput && !route.headsetConnected
                && !route.outputs.contains(.speaker)
        case .override:
            reaction.reviveCallPlayback = true
            if !overrideIsOurs {
                // 用户在系统通话界面里点了扬声器 / 听筒 / AirPods。选了耳机的话
                // 麦克风也跟着换，兜底采集重起一次。
                reaction.userChoseOutput = true
                reaction.restartCapture = true
            }
        case .other:
            reaction.reviveCallPlayback = true
        }
        return reaction
    }

    /// 给界面看的一句话：「🎧 Bose QC Headphones」「扬声器」「听筒」。
    static func label(outputs: [(kind: AudioPortKind, name: String)]) -> String {
        guard let first = outputs.first else { return "没有输出" }
        if first.kind.isHeadset { return "🎧 " + first.name }
        switch first.kind {
        case .speaker: return "扬声器"
        case .receiver: return "听筒"
        default: return first.name
        }
    }
}

// ── 空闲不占音频：谁在占、占多久（2026-11-28）────────────────────────

/// 用户原话：「应用在没有通话的时候不应该占用扬声器和麦克风」。
///
/// 以前的规矩是「只加不减」（见 `AudioIO` 文件头）：App 一启动就激活会话、起引擎，进会话页就装
/// 麦克风 tap，之后**一直挂着**——iPhone 上是橙点常亮、别的 App 的音乐被抢走/压低、蓝牙耳机切到
/// 通话档；Mac 上是菜单栏麦克风图标常亮、AirPods 掉到低音质。
///
/// 现在每一种「要用音频」的理由是一张**租约**（lease），谁租谁还；全部还清（外加一小段缓冲）才真的
/// 把会话、引擎、麦克风放掉。这个结构是纯值、不碰硬件，单测能把每一条规矩钉住。
enum AudioLease: String, CaseIterable, Equatable, Sendable {
    /// 按住说话：要麦克风（说完的回复另算，见 `.playback`）。
    case talk
    /// 播一句话 / 一段播报 / 提示音（通话外）：只要输出，不要麦克风。
    case playback
    /// 通话（CallKit）：会话归系统，整通电话占着；持续通话要麦克风，念播报的来电只要输出。
    case call
    /// 值班保活（用户显式打开的设置，默认关）：退后台时循环播静音，让进程不被挂起。
    case duty

    /// 租约放掉之后，还要再占多久才真的释放（防止连着几句 / 连按两次时反复拆装）。
    ///
    /// - 播报的缓冲不在这里算：它由 `PlaybackLingerPolicy` 按「队列空了多久」决定什么时候还租约，
    ///   所以这里是 0，免得叠两次。
    /// - 麦克风只留 0.3 秒：够吃掉「松开又立刻按」的抖动，橙点多亮 0.3 秒可以接受。
    /// - 通话不留：收线时会话已经在被系统收走，没有「立刻再来」的抖动，留着只会和 CallKit 抢。
    var releaseDelay: TimeInterval {
        switch self {
        case .talk: return 0.3
        case .playback, .duty, .call: return 0
        }
    }
}

/// 此刻真正需要的硬件：麦克风、输出。两个都不要 = 空闲。
struct AudioPlan: Equatable, Sendable {
    var mic: Bool
    var output: Bool

    static let none = AudioPlan(mic: false, output: false)
    var isEmpty: Bool { !mic && !output }

    func union(_ other: AudioPlan) -> AudioPlan {
        AudioPlan(mic: mic || other.mic, output: output || other.output)
    }
}

/// 给人看（日志、测试）的相位。优先级：通话 > 按住说话 > 播报 > 值班保活 > 空闲。
enum AudioPhase: String, Equatable, Sendable {
    case idle, duty, playback, talk, call
}

/// 音频会话该配成哪一档（iOS）。
enum AudioSessionProfile: String, Equatable, Sendable {
    /// `.playAndRecord` + `.voiceChat`：要麦克风 / 通话。AEC、蓝牙 HFP 都在这一档（旧行为）。
    case voice
    /// `.playback` + `.spokenAudio` + `.interruptSpokenAudioAndMixWithOthers`：只念一句话。
    /// 没有输入 = 没有橙点、蓝牙耳机留在 A2DP（高音质）；别人的音乐被压低、播客被暂停，
    /// 放掉会话时带 `notifyOthersOnDeactivation`，它们接着放。
    case speech
    /// `.playback` + `.mixWithOthers`：只有值班保活在用，静音循环不该打断任何人。
    case silent
}

/// 租约账本。**只在持有它的锁里改**（`AudioIO.ownership`）；全部是纯函数式的小改动。
struct AudioOwnership: Equatable, Sendable {
    /// 放掉的租约还要占一小会儿。
    struct Holdover: Equatable, Sendable {
        var plan: AudioPlan
        var profile: AudioSessionProfile
        var until: TimeInterval
    }

    /// 租约 → 这张租约要不要麦克风。
    private(set) var leases: [AudioLease: Bool] = [:]
    private(set) var holdover: Holdover?

    /// 租。重复租是幂等的；「要麦克风」只升不降（持续通话先租了带麦的，别被后来的报告来电冲掉）。
    mutating func acquire(_ lease: AudioLease, mic: Bool? = nil) {
        let wantsMic = mic ?? (lease == .talk)
        leases[lease] = (leases[lease] ?? false) || wantsMic
    }

    /// 还。没租过的还是空操作。
    ///
    /// 还完之后，如果这一下让需求变小了，就把「还之前的需求」按这张租约的 `releaseDelay` 再占一会儿。
    mutating func release(_ lease: AudioLease, now: TimeInterval) {
        guard leases[lease] != nil else { return }
        let before = plan
        let beforeProfile = profile(now: now, includingHoldover: false)
        leases[lease] = nil
        let delay = lease.releaseDelay
        guard delay > 0, plan != before else { return }
        let until = now + delay
        if let old = holdover, old.until > now {
            holdover = Holdover(
                plan: old.plan.union(before), profile: Self.stronger(old.profile, beforeProfile),
                until: max(old.until, until)
            )
        } else {
            holdover = Holdover(plan: before, profile: beforeProfile, until: until)
        }
    }

    func isHeld(_ lease: AudioLease) -> Bool { leases[lease] != nil }

    /// 租约本身要的（不含缓冲）。
    var plan: AudioPlan {
        var result = AudioPlan.none
        for (lease, mic) in leases {
            switch lease {
            case .talk: result = result.union(AudioPlan(mic: true, output: true))
            case .playback, .duty: result = result.union(AudioPlan(mic: false, output: true))
            case .call: result = result.union(AudioPlan(mic: mic, output: true))
            }
        }
        return result
    }

    /// 此刻**实际该有**的：租约 + 还没到期的缓冲。AudioIO 照这个把硬件摆成对应的样子。
    func effectivePlan(now: TimeInterval) -> AudioPlan {
        guard let hold = holdover, hold.until > now else { return plan }
        return plan.union(hold.plan)
    }

    func isIdle(now: TimeInterval) -> Bool { effectivePlan(now: now).isEmpty }

    /// 缓冲什么时候到期（要不要再叫醒一次）。没有缓冲 = nil。
    func nextWake(now: TimeInterval) -> TimeInterval? {
        guard let hold = holdover, hold.until > now else { return nil }
        return hold.until
    }

    var phase: AudioPhase {
        if leases[.call] != nil { return .call }
        if leases[.talk] != nil { return .talk }
        if leases[.playback] != nil { return .playback }
        if leases[.duty] != nil { return .duty }
        return .idle
    }

    /// 会话该配成哪一档。要麦克风 / 通话 → `.voice`；否则有播报 → `.speech`；只有值班 → `.silent`。
    func profile(now: TimeInterval, includingHoldover: Bool = true) -> AudioSessionProfile {
        var result: AudioSessionProfile?
        if leases[.call] != nil || leases[.talk] != nil {
            result = .voice
        } else if leases[.playback] != nil {
            result = .speech
        } else if leases[.duty] != nil {
            result = .silent
        }
        if includingHoldover, let hold = holdover, hold.until > now {
            result = result.map { Self.stronger($0, hold.profile) } ?? hold.profile
        }
        return result ?? .silent
    }

    private static func stronger(_ a: AudioSessionProfile, _ b: AudioSessionProfile) -> AudioSessionProfile {
        func rank(_ p: AudioSessionProfile) -> Int {
            switch p { case .voice: return 2; case .speech: return 1; case .silent: return 0 }
        }
        return rank(a) >= rank(b) ? a : b
    }
}

/// 把「已经摆好的」硬件和「该有的」对比，得出要做什么。纯函数，`AudioIO.reconcile` 照它动手。
enum AudioReconcile: Equatable, Sendable {
    /// 一样，不用动（顶多补一次幂等的修复）。
    case keep
    /// 全放掉：停引擎、拆 tap、停兜底采集、会话 `setActive(false, notifyOthers)`。
    case teardown
    /// 麦克风不要了、输出还要：引擎换成不碰 `inputNode` 的纯播放实例。
    case dropMicKeepOutput
    /// 要麦克风了：之前若是纯播放实例，换成能装 tap 的。
    case acquireMic
    /// 只是要起来（空 → 有）。
    case acquire

    static func decide(applied: AudioPlan, wanted: AudioPlan) -> AudioReconcile {
        if wanted.isEmpty { return applied.isEmpty ? .keep : .teardown }
        if applied.isEmpty { return .acquire }
        if applied.mic && !wanted.mic { return .dropMicKeepOutput }
        if !applied.mic && wanted.mic { return .acquireMic }
        return .keep
    }
}

/// 播报租约什么时候还：**队列播空 + 这一句收了口 + 安静了一阵**。
///
/// 一句话里服务端合成的块之间会有空档（网络、合成慢），所以「这一句还开着」期间不还，
/// 但开着太久没有任何动静（`say_end` 丢了、掉线）也不能一直占着，`utteranceCap` 兜底。
enum PlaybackLingerPolicy {
    /// 播空之后再占多久：连着两句之间不拆装（一次拆装 ≈ 一百多毫秒 + 会话切换的杂音）。
    static let linger: TimeInterval = 0.8
    /// 句子开着、但这么久没有任何下行音频 / 播出动静，当它丢了。
    static let utteranceCap: TimeInterval = 20

    static func mayRelease(
        utteranceOpen: Bool, queuedBytes: Int, stashEmpty: Bool, sinceActivity: TimeInterval
    ) -> Bool {
        guard queuedBytes <= 0, stashEmpty else { return false }
        if utteranceOpen { return sinceActivity >= utteranceCap }
        return sinceActivity >= linger
    }
}

/// 按住说话要不要等麦克风、等多久、界面怎么写。
enum MicAcquirePolicy {
    /// 申请麦克风最多等这么久（会话激活 + 起引擎 + 装 tap；0Hz 那台机器还要走兜底采集，最长约 5 秒）。
    static let timeout: TimeInterval = 6

    /// 此刻麦克风「可用」：已经在采，或者没人要它（空闲——按下去会现申请）而且没失败过。
    ///
    /// 空闲时 `captureAlive` 恒为假，旧的 `TalkGate.canTalk(captureAlive:)` 会把按钮永远置灰，
    /// 所以按钮和通话入口改看这个。失败（申请超时）要继续是响的：`failed` 为真就不可用，
    /// 横幅挂着，点「重试」才清掉。
    static func usable(captureAlive: Bool, micWanted: Bool, failed: Bool) -> Bool {
        captureAlive || (!micWanted && !failed)
    }

    /// 「麦克风没启动」横幅要看的那个值：申请进行中不算没启动（否则一按下去横幅闪一下）。
    static func bannerAlive(usable: Bool, preparing: Bool) -> Bool { usable || preparing }
}
