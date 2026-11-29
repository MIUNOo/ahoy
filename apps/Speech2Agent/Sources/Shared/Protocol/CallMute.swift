// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 持续通话里的临时静音（2026-10-13，2026-10-15 第二轮）。决策记录见
// `docs/2026-09-28-持续通话与花费门控.md`「实施记录：通话里临时静音」一节。
//
// 两个平台都编：macOS 上跑单测。界面只在 iOS 上有（持续通话只有 iOS 有，Mac 上
// `inCall` 永远是 false，静音球不出现）。

/// 静音这件事的全部规则，脱离 CallKit / 音频单测。
///
/// - 静音时手机**一帧麦克风音频都不送**（零 ASR 花费）；agent 照常说话。
/// - **静音时按住说话 / 按住打断按不动**（2026-10-15，用户改的规则，推翻 10-13 的
///   「静音时按住照送」）：右边按钮灰掉写「已静音」；想说话就先取消静音。
/// - 正按着「按住打断」时被静音（系统通话界面上的静音键）：这一句按「没说完」丢掉
///   （`TalkRelease.muted` → `talk_end {reason: forced}`），再静音——和「静音那一刻
///   门还开着的半句丢掉」同一条规矩。
/// - 挂断、新的一通电话都回到不静音。
///
/// **唯一的真相在这里**。App 里点静音球是**乐观的**：当场落地（闸关上、界面变红），
/// 同时请 CallKit `CXSetMutedCallAction` 让系统通话界面跟着变；CallKit 回来的那一下
/// 是我们自己请求的回声，不再落一遍（`MuteEchoFilter`）。系统通话界面 / 锁屏上按的
/// 静音键不是回声，照常落地。
struct CallMuteState: Equatable, Sendable {
    /// 用户要的静音（App 静音球 / 系统通话界面的静音键）。
    private(set) var muted = false

    /// 此刻麦克风的音频送不送网关。
    var sendsAudio: Bool { !muted }

    /// 改静音。返回真 = 真的变了（没变就什么都不用做，也不用发帧）。
    @discardableResult
    mutating func setMuted(_ on: Bool) -> Bool {
        guard muted != on else { return false }
        muted = on
        return true
    }

    /// 挂断 / 新的一通电话。
    mutating func reset() { self = CallMuteState() }

    // ── 界面上的字（视图和单测读同一份）──────────────────

    /// 静音时状态栏那一行的字（只是提示，主控件是静音球）。
    static let statusText = String(localized: "已静音")

    /// 静音时右边那个大按钮上的字（灰、按不动）。
    static let talkLabel = String(localized: "已静音")

    /// 静音时音量那行小字：不显示 dB——静音时那个数是麦克风还在采的音量，
    /// 写出来像是「还在送」。
    static let meterText = String(localized: "麦克风已静音 · 不送音频")

    /// 「● 已静音 · 03:12」
    static func barText(elapsedSeconds: Int) -> String {
        "● \(statusText) · \(CallBar.clock(seconds: elapsedSeconds))"
    }

    /// 音量那行小字此刻写什么。
    func meter(live: String) -> String {
        sendsAudio ? live : Self.meterText
    }

    var iconName: String { muted ? "mic.slash.fill" : "mic.fill" }

    /// 静音球的无障碍标签：说的是「按下去会怎样」。
    var accessibilityLabel: String { muted ? String(localized: "取消静音") : String(localized: "静音") }
    var accessibilityValue: String { muted ? String(localized: "已静音，麦克风不送音频") : String(localized: "麦克风开着") }
}

/// 我们自己请求的 `CXSetMutedCallAction` 回来时认出它是回声（2026-10-15）。
///
/// **为什么要它**：App 里点静音球是乐观落地的（不等 CallKit 绕一圈）。连着快点两下
/// （静音→取消）时，第一下的回声「静音」会在第二下已经落地之后才回来——不认回声的话
/// 它会把界面和闸又拨回静音，再被第二下的回声拨回来，闪一下、多发两帧 `mute`。
/// 回声一律不落地；系统通话界面 / 锁屏上按的不是我们请求的，照常落地。
struct MuteEchoFilter: Equatable, Sendable {
    private var pending: Set<UUID> = []

    /// 发出了一个请求。
    mutating func requested(_ id: UUID) { pending.insert(id) }

    /// CallKit 执行了一个静音 action：是我们请求的回声就返回真（并且记账销掉）。
    mutating func isEcho(_ id: UUID) -> Bool { pending.remove(id) != nil }

    /// 请求被系统拒了：销账（不会再有回声）。
    mutating func failed(_ id: UUID) { pending.remove(id) }

    var isEmpty: Bool { pending.isEmpty }
}

/// 上行音频的静音闸：**音频线程读、主线程写**，所以是一把锁加一个布尔。
///
/// 闸在 `AudioIO.capture()` 里、切帧之后：静音时帧不记账、不进 `onFrame`、半帧缓冲
/// 清空。**不动 `AudioIO.isTalking`**：那个开关一翻就清帧账、触发采集体检和重起，
/// 而静音只是「这些帧不发出去」——音频图、会话、采集都原样跑着
/// （`CallKitAudioPolicy.mayTouchSession` 那条铁律：通话里不碰会话）。所以取消静音
/// 就是把闸拨开：下一块音频（≤ 20ms）就送出去，不用重建任何东西。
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
    func admit() -> Bool { admit(frames: 1) }

    /// 一次放行 / 扔掉一批帧（`capture()` 一块音频切出来的那几帧）。
    func admit(frames: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if !sending { dropped += frames }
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

/// 静音期间挂上的、跟上行有关的横幅，取消静音时要不要撤（2026-10-15）。
///
/// 静音时手机不送音频（iOS 17 起系统还会把 CallKit 通话的麦克风输入直接压成全 0），
/// 「通话里收不到你的声音」这一类横幅在静音期间挂上的都是误报；`serverError` 又没有
/// 别的地方会清，不撤就一直挂着。只撤**我们记下来的那一条**——别的横幅（配额没了之类）
/// 不归静音管。
enum MuteAlarm {
    static func clearsOnUnmute(serverError: String?, raised: String?) -> Bool {
        guard let serverError, let raised else { return false }
        return serverError == raised
    }
}
