// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import AVFoundation
import Foundation

/// 推送接听后的两段提示音（真推送 2026-12-05，设计 §3.4）：「在连 Mac」和「连不上」。
///
/// 波形是 `CueTone` 现生成的 WAV（没有字，不用本地化），用 `AVAudioPlayer` 放在 CallKit 已经激活的
/// 那个音频会话上。**不碰会话**（不设 category、不 setActive——那是 `AudioIO` 和 CallKit 的事），
/// 也不进 `AudioIO` 的播放队列（那条队列的账本、整句副本是给播报用的）。放在自己的串行队列上，
/// 主线程不等音频服务。
final class CuePlayer: @unchecked Sendable {
    enum Cue {
        case connecting
        case unreachable
    }

    private let queue = DispatchQueue(label: "ahoy.cue")
    private var player: AVAudioPlayer?
    private lazy var connecting = CueTone.wav(CueTone.connecting)
    private lazy var unreachable = CueTone.wav(CueTone.unreachable)

    func play(_ cue: Cue) {
        queue.async { [self] in
            let data = cue == .connecting ? connecting : unreachable
            do {
                let next = try AVAudioPlayer(data: data)
                next.volume = cue == .connecting ? 0.5 : 0.8
                player?.stop()
                player = next
                next.play()
            } catch {
                AppLog.warn("提示音放不出来：\(error.localizedDescription)")
            }
        }
    }

    func stop() {
        queue.async { [self] in
            player?.stop()
            player = nil
        }
    }
}
#endif
