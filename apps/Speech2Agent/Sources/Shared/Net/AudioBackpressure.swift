// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 上行音频的背压闸（2026-10-19，远程连接不稳）。
///
/// **为什么要它**：`GatewayClient.sendAudio` 每 20ms 往
/// `URLSessionWebSocketTask` 里塞一帧，从来不看前面的发完没有。局域网里
/// 发得比塞得快，无所谓；走 Tailscale DERP 中继时（RTT 330ms–1.3s，
/// TCP 套 TCP）链路一慢，发送缓冲就无限长下去——延迟越积越大，心跳 ping
/// 和网关的 keepalive pong 排在几秒的音频后面出不去，两头的心跳先后超时，
/// 持续通话每 ~42 秒断一次。实时语音晚到几秒和没到一样，所以积压超过
/// ~0.5 秒（25 帧）就**丢帧不排队**：丢的是本来就已经过时的声音，换回来的
/// 是控制帧和心跳不被堵死。
///
/// 只放纯计数，不碰 URLSession，好写单测；锁也只护几个整数——它是在
/// AVAudioEngine 的实时线程上被调的，不能做任何重活，也不能跳 MainActor。
final class AudioBackpressure: @unchecked Sendable {
    /// 在途（交给 socket、完成回调还没回来）的帧数上限。20ms 一帧，25 帧 ≈ 0.5 秒。
    static let maxInFlight = 25
    /// 丢帧告警最多隔多久记一次：慢链路上每秒要丢几十帧，逐帧记日志会刷爆。
    static let warnInterval: TimeInterval = 5

    enum Admission: Equatable {
        /// 发。完成回调里要带着这个 `generation` 回来调 `completed`。
        case send(generation: Int)
        /// 丢。`report` 非 nil 时该记一条告警，值是距上次告警累计丢了几帧。
        case drop(report: Int?)
    }

    private let lock = NSLock()
    private let limit: Int
    private let interval: TimeInterval
    /// 计数属于哪一条 socket。换了 socket（重连）就从 0 数起——旧连接上
    /// 那些永远不会回来（或回来时连接早已作废）的完成回调不能拖累新连接。
    private var generation = 0
    private var inFlight = 0
    private var dropped = 0
    private var lastWarn: TimeInterval?

    init(limit: Int = AudioBackpressure.maxInFlight, warnInterval: TimeInterval = AudioBackpressure.warnInterval) {
        self.limit = limit
        self.interval = warnInterval
    }

    /// 换了一条 socket（含置空）：计数清零，旧连接迟到的完成回调一律不算。
    func reset() {
        lock.lock(); defer { lock.unlock() }
        generation += 1
        inFlight = 0
        dropped = 0
        lastWarn = nil
    }

    /// 要发一帧之前问一句。放行就先把在途数加上（在 send 之前加，免得
    /// 完成回调抢在前面减成负数）。
    func admit(now: TimeInterval = ProcessInfo.processInfo.systemUptime) -> Admission {
        lock.lock(); defer { lock.unlock() }
        if inFlight < limit {
            inFlight += 1
            return .send(generation: generation)
        }
        dropped += 1
        if let last = lastWarn, now - last < interval {
            return .drop(report: nil)
        }
        lastWarn = now
        let count = dropped
        dropped = 0
        return .drop(report: count)
    }

    /// 一帧的完成回调（成功失败都算）。不是当前这条 socket 的就不管。
    func completed(generation: Int) {
        lock.lock(); defer { lock.unlock() }
        guard generation == self.generation, inFlight > 0 else { return }
        inFlight -= 1
    }

    /// 测试用：当前在途帧数。
    var inFlightCount: Int {
        lock.lock(); defer { lock.unlock() }
        return inFlight
    }
}
