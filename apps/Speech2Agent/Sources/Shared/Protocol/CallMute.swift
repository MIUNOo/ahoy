import Foundation

// 持续通话里的临时静音（2026-10-13）。决策记录见 `docs/2026-09-28-持续通话与花费门控.md`
// 「临时静音」一节。
//
// 两个平台都编：macOS 上跑单测。界面只在 iOS 上有（持续通话只有 iOS 有，Mac 上
// `inCall` 永远是 false，按钮不出现）。

/// 静音这件事的全部规则，脱离 CallKit / 音频单测。
///
/// - 静音时手机**一帧麦克风音频都不送**（零 ASR 花费）；agent 照常说话。
/// - 静音期间按住「按住说话」/「按住打断」照样送——按住是明确的意图；松手回到静音。
/// - 挂断、新的一通电话都回到不静音。
///
/// **唯一的真相在这里**，两条路汇到同一个入口：App 里的圆按钮请求 CallKit
/// `CXSetMutedCallAction`，系统通话界面 / 锁屏上的静音键也是这个 action，二者都在
/// `CallProvider` 的 delegate 里落地、调 `AppModel.applyCallMute`。
struct CallMuteState: Equatable, Sendable {
    /// 用户要的静音（App 圆按钮 / 系统通话界面的静音键）。
    private(set) var muted = false
    /// 正按着按住说话 / 按住打断。静音时它让这一句照送。
    private(set) var holdingTalk = false

    /// 此刻麦克风的音频送不送网关。
    var sendsAudio: Bool { !muted || holdingTalk }

    /// 改静音。返回真 = 真的变了（没变就什么都不用做，也不用发帧）。
    @discardableResult
    mutating func setMuted(_ on: Bool) -> Bool {
        guard muted != on else { return false }
        muted = on
        return true
    }

    mutating func talkPressed() { holdingTalk = true }
    mutating func talkReleased() { holdingTalk = false }

    /// 挂断 / 新的一通电话。
    mutating func reset() { self = CallMuteState() }

    // ── 界面上的字（视图和单测读同一份）──────────────────

    /// 静音时状态栏那一行。点它也能恢复。
    static let statusText = "已静音 · 点击恢复"

    /// 静音时音量那行小字：不显示 dB——静音时那个数是麦克风还在采的音量，
    /// 写出来像是「还在送」。
    static let meterText = "麦克风已静音 · 不送音频"

    /// 「● 已静音 · 点击恢复 · 03:12」
    static func barText(elapsedSeconds: Int) -> String {
        "● \(statusText) · \(CallBar.clock(seconds: elapsedSeconds))"
    }

    /// 音量那行小字此刻写什么。按住说话时照常显示实时音量（那时真在送）。
    func meter(live: String) -> String {
        sendsAudio ? live : Self.meterText
    }

    var iconName: String { muted ? "mic.slash.fill" : "mic.fill" }

    /// 圆按钮的无障碍标签：说的是「按下去会怎样」。
    var accessibilityLabel: String { muted ? "取消静音" : "静音" }
    var accessibilityValue: String { muted ? "已静音，麦克风不送音频" : "麦克风开着" }
}

/// 上行音频的静音闸：**音频线程读、主线程写**，所以是一把锁加一个布尔。
///
/// 闸放在 `AudioIO.onFrame` 和 WS 发送之间，**不动 `AudioIO.isTalking`**：
/// 那个开关一翻就清帧账、触发采集体检和重起（见 `AudioIO.isTalking` 的 setter），
/// 而静音只是「这些帧不发出去」——音频图、会话、采集都原样跑着
/// （`CallKitAudioPolicy.mayTouchSession` 那条铁律：通话里不碰会话）。
/// 帧账（`talkTally`）照常记，通话的采集体检不会把静音误判成「麦克风断了」。
final class UplinkMuteGate: @unchecked Sendable {
    private let lock = NSLock()
    private var sending = true
    private var dropped = 0

    func set(sending: Bool) {
        lock.lock()
        self.sending = sending
        lock.unlock()
    }

    var isSending: Bool {
        lock.lock()
        defer { lock.unlock() }
        return sending
    }

    /// 音频线程每帧调一次。假 = 这一帧扔掉、不发。
    func admit() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if !sending { dropped += 1 }
        return sending
    }

    /// 静音期间扔掉了多少帧（读完清零，打日志用）。
    func takeDropped() -> Int {
        lock.lock()
        defer { lock.unlock() }
        let n = dropped
        dropped = 0
        return n
    }
}

/// 网关在通话中的 `call_state.capabilities` 里报它认哪些通话能力（2026-10-13）。
enum GatewayCallCapabilities {
    static let mute = "mute"

    /// 要不要给网关发 `mute` 帧。还没听网关说过（nil）就发——老网关只会记一行
    /// 「未知的 WS 文本帧」；明确说过、里面没有 `mute` 的就是老网关，不发。
    /// **不管发不发，手机都停发音频**。
    static func sendsMuteFrame(_ capabilities: Set<String>?) -> Bool {
        guard let capabilities else { return true }
        return capabilities.contains(mute)
    }
}
