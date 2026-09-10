import SwiftUI

/// 音频层的几条纯判断。
///
/// **为什么要单独拎出来**：这些都是「真机上偶发、事后只剩一行日志」的那种
/// 逻辑——iPhone 15 首次验收翻车（整个音频不工作）就是它们同时错：引擎被系统
/// 停了没人拉、输入格式 0Hz 一次就放弃、scenePhase 抖一下就当前后台切换；
/// 第二次翻车（按住说话一帧都没发出去）又添了两条：0Hz 靠原地重试永远读的是
/// 同一个缓存、以及采集没活着时那道闸压根没拦。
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
    /// 这一种。停引擎重建 I/O 单元（见 `shouldRebuildEngine`）本身要占掉一两次
    /// 机会，蓝牙设备切换、TCC 弹窗挡着又各占几次——3 秒的窗口烧完就永久放弃，
    /// iPhone 15 上的表现就是「按住说话一帧都没发出去」。放弃本身也不再是永久的：
    /// 每次按住说话、每次进会话页都重开一轮（见 `AudioIO.startInput()`）。
    static let maxAttempts = 10

    /// 这一次读格式之前，要不要先把引擎停掉逼它重建 I/O 单元。
    ///
    /// **这才是 0Hz 真正的钉子**：`AVAudioEngine` 的 I/O 单元（iOS 上是
    /// VPIO）在图第一次搭起来那一刻就把输入格式钉住了。App 启动时
    /// `start()` 里的顺序是「激活会话 → 起引擎 → 才问麦克风权限」，于是
    /// 引擎极可能是在「还没录音权限 / 弹窗正挡着会话」的时候建的图，输入
    /// 侧被钉成 `2 ch, 0 Hz`。之后再怎么 `setActive(true)` 重读都还是 0Hz ——
    /// 光靠原地重试是**读同一个缓存**，试一百次也一样。要让它松开，必须
    /// `engine.stop()`（连带 `reset()`）把 I/O 单元拆掉再读。
    ///
    /// **为什么不是每次都停**：停引擎会把已经排进播放队列的下行音频丢掉
    /// （问候语被拦腰截断就是这么来的）。所以前两次先便宜地重读——「会话
    /// 刚激活还没落定」那种确实等一下就好；等到第 3 次还是 0Hz，才认定是
    /// 被钉住了，动刀。第 7 次再来一遍，覆盖「重建那一下正好撞上路由切换」。
    static func shouldRebuildEngine(beforeAttempt attempt: Int) -> Bool {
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

    /// 按下说话时清零。
    mutating func reset() { frames = 0 }

    /// 实时线程上每吐一批帧记一次。
    mutating func add(_ count: Int) { frames += count }

    /// 松开时打的那一行。
    ///
    /// 带上「该有约多少帧」是为了让读日志的人不用心算：一帧 20ms，按住
    /// 一秒就该有 50 帧。数字对不上（发了但远少于预期）说明是丢帧，
    /// 一个都没有说明是 tap 根本没装上——两种病因、两条修法。
    func summary(milliseconds: Int) -> String {
        let expected = milliseconds / 20
        let line = "松开，本次发出 \(frames) 帧 / \(milliseconds) 毫秒（20ms 一帧，该有约 \(expected) 帧）"
        return frames == 0 ? line + "——一帧都没发出去，采集这条路是断的" : line
    }
}
