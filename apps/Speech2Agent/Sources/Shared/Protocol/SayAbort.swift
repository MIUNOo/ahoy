// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 服务端说「这句作废」（`say_abort`，2026-09-29）时，App 这边清掉什么。
///
/// **为什么要这一帧**：网关那头停止合成、停止下发，只管得住「还没发出去的」；
/// 已经到了手机、排在播放队列里的那几百毫秒要 App 自己清——不然就是「网关停了、
/// 手机还把缓冲的念完」。典型场景：「要你批准」念到一半你在屏幕上点了批准，
/// 那句立刻停，紧接着念「好，批准了，继续干活。」。
///
/// **清哪一边**（音频铁律）：
/// - 通话里（CallKit）：只清通话播放那一侧——`didActivate` 之后新建的
///   `CallPlaybackEngine` 排着的、兜底文件播放。**主 rig 一根手指都不动**。
/// - 不在通话里：按住说话那套普通播放，和「按下说话时先清本地播放」是同一个动作。
///
/// 这一帧总在同一句的 `say_end` 之前、下一句的 `say_start` 之前到（同一条 WS、
/// 同一个读循环，`play()` 和 `flushPlayback` 又排在同一条串行队列上），所以
/// 不会误清下一句的开头。
protocol PlaybackFlushing: AnyObject {
    func flushPlayback(inCall: Bool)
}

// `AudioIO` 的那一句 conformance 写在 AudioIO.swift 末尾：本文件要编进单测 bundle，
// 而单测不带音频层。

enum SayAbort {
    /// 收到 `say_abort`：把播放缓冲清掉。返回一行日志。
    @discardableResult
    static func apply(reason: String, inCall: Bool, to player: PlaybackFlushing) -> String {
        player.flushPlayback(inCall: inCall)
        let side = inCall ? "通话播放那一侧（主 rig 不动）" : "本地播放"
        return "服务端作废正在念的这句（\(reason)）：清掉\(side)已经缓冲的音频"
    }
}
