import SwiftUI

/// 音频层的三条纯判断。
///
/// **为什么要单独拎出来**：这三条都是「真机上偶发、事后只剩一行日志」的那种
/// 逻辑——iPhone 15 首次验收翻车（整个音频不工作）就是它们同时错：引擎被系统
/// 停了没人拉、输入格式 0Hz 一次就放弃、scenePhase 抖一下就当前后台切换。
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
    /// 默认重试 6 次 × 0.5 秒 = 3 秒。够覆盖「弹窗挡着 / 会话刚激活还没落定」，
    /// 又不至于在真的没有输入设备的 Mac 上刷屏。
    static let maxAttempts = 6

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
