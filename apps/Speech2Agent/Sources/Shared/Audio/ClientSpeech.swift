// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import os

/// 手机本机播报的调度（2026-10-21，`docs/2026-10-21-手机本机播报.md`）：
/// 网关的 `say` → 合成器 → 切块 → `AudioIO.play()`（和网关推下来的音频同一条播放路）→
/// 硬件播完 → `say_ack done`。
///
/// 四根线：
///
/// - **合成**：选哪个合成器（`SpeechProviderPlanner`：系统 / 火山直连，没 key、到了上限就系统），
///   火山首包超时 / 出错 → **这一句**当场改用系统语音（`ClientSpeechQueue.fellBack`），已经
///   念出去的那一截不收回（和网关「重连后重念这一段」同一个取舍：宁可接缝处重复几个字）。
/// - **播放**：合成出来的 PCM 按 `PCMChunker` 切块，排到 `AudioIO` 的下行队列上 `play()`——
///   CallKit 通话里自动走 didActivate 之后新建的 `CallPlaybackEngine`（哑了有 WAV 兜底），
///   通话外走主 rig。**这里一行都不碰会话、引擎、`inputNode`**。
/// - **停**：`abort` **同步**换掉「允许出声的这一句」（`live`），排在下行队列上还没轮到的块
///   轮到时一看不是这一句就扔掉；调用方随后照旧清播放缓冲（`say_abort` / 按住说话那几条路）。
///   所以停下来最多晚一个块（≤200 毫秒），不是晚一整句。
/// - **念完**：合成完了先「封口」（`AudioIO.utteranceSummary()`，`PlaybackTally.seal`），之后
///   `PlaybackTally` 判「硬件播完了」那一下（`AudioIO.onPlaybackDrained`）就是 `done`。兜底文件
///   播放那条路没有播完回调：按时长估，到点也算播完。
///
/// 状态都在 `queue` 上改（`ClientSpeechQueue` 是纯状态机，单测钉着）。回调 `onAck` /
/// `onActiveChanged` 也在 `queue` 上调，`AppModel` 自己跳主线程。
final class ClientSpeech: @unchecked Sendable {
    let system = SystemSpeechProvider()
    let volcano = VolcanoSpeechProvider()

    /// 回给网关的回执。`queue` 上调。
    var onAck: ((SayAckFrame) -> Void)?
    /// 正在念 / 念完了（本机识别的半双工看它）。`queue` 上调。
    var onActiveChanged: ((Bool) -> Void)?
    /// 火山直连这一句真的交了字（记每日上限的账）。`queue` 上调。
    var onCloudChars: ((Int) -> Void)?
    /// 这一句没用上火山直连、改用系统语音的原因（设置页那一行）。`queue` 上调。
    var onFallback: ((SpeechFallback) -> Void)?
    /// 一块 PCM 交给播放引擎。调用方保证排在下行队列上（和 `say_start` / `say_abort` 同序）。
    var play: ((Data, _ stillLive: @escaping () -> Bool) -> Void)?
    /// 合成完了：封口这一句（`AudioIO.utteranceSummary()`），回调「这一刻是不是已经播完了」。
    var seal: ((_ stillLive: @escaping () -> Bool, _ done: @escaping (Bool) -> Void) -> Void)?

    private let queue = DispatchQueue(label: "client-speech", qos: .userInitiated)
    private var state = ClientSpeechQueue()
    private var chunker = PCMChunker()
    private var handle: SynthesisHandle?
    private var request: SayRequest?
    private var rate: Double = 1
    /// 这一句的第几次合成（火山失败改用系统语音 = 第二次）：晚到的上一次合成的回调不认。
    private var attempt = 0
    private var usingCloud = false
    /// 这一句分成了几段、合成到第几段（系统语音才分，`SpeechSegmenter`，2026-12-06）。
    private var segmentPlan = SpeechSegmentPlan(text: "", segmented: false)
    private var provider: SpeechSynthesizerProvider?
    /// 此刻允许出声的那一句的代号。**任何线程同步读写**：`abort` 一改，下行队列上排着的旧块
    /// 轮到时就不播了。
    private let live = OSAllocatedUnfairLock(initialState: Live())
    private var generation = 0

    private struct Live {
        var generation = 0
        var speechID: String?
    }
    private let activeFlag = LockedFlag(false)

    private var now: TimeInterval { ProcessInfo.processInfo.systemUptime }

    /// 正在念（合成中或播放中）。任何线程可读。
    var isActive: Bool { activeFlag.isOn }

    /// 开 App 时热身系统语音（冷启动首块 250–330 毫秒，不让它落在第一句话上）。
    func prewarm() {
        system.prewarm()
    }

    /// 网关的 `say`。`plan`：这一句用哪个合成器（`SpeechProviderPlanner` 在主线程上按设置算好）。
    func say(_ request: SayRequest, plan: SpeechProviderPlan, rate: Double) {
        let generation = live.withLock { value -> Int in
            value.generation += 1
            value.speechID = request.speechID
            return value.generation
        }
        queue.async { [self] in
            begin(request, plan: plan, rate: rate, generation: generation)
        }
    }

    /// 停下这一句（`say_abort` 带的编号；`nil` = 不管哪句：按住说话、挂断、切回网关合成）。
    /// **先同步掐断出声**，再到队列上收尾、回 `aborted`。
    func abort(id: String?, reason: String) {
        live.withLock { value in
            guard id == nil || id == value.speechID else { return }
            value.generation += 1
            value.speechID = nil
        }
        queue.async { [self] in
            let acks = state.abort(id, reason: reason, now: now)
            guard !acks.isEmpty else { return }
            stopSynthesis()
            AppLog.info("本机播报：停下 \(acks[0].speechID)（\(reason)）")
            emit(acks)
        }
    }

    /// `PlaybackTally` 说这一句从硬件播完了（`AudioIO.onPlaybackDrained`，播放回调线程上来）。
    func playbackDrained() {
        queue.async { [self] in
            emit(state.drained(now: now))
        }
    }

    // ── 队列上 ──────────────────────────────────────────

    private func begin(_ request: SayRequest, plan: SpeechProviderPlan, rate: Double, generation: Int) {
        let acks = state.receive(request, now: now)
        if !acks.isEmpty {
            AppLog.warn("本机播报：上一句 \(acks[0].speechID) 还没念完，下一句 \(request.speechID) 就到了——上一句作废")
        }
        stopSynthesis()
        self.request = request
        self.rate = rate
        self.generation = generation
        chunker = PCMChunker()
        activeFlag.set(true)
        onActiveChanged?(true)
        switch plan {
        case .cloud:
            state.plan(request.speechID, provider: .volcano, fallback: nil)
            startProvider(volcano, cloud: true)
        case .system(let fallback):
            state.plan(request.speechID, provider: .system, fallback: fallback?.reason)
            if let fallback { onFallback?(fallback) }
            startProvider(system, cloud: false)
        }
        emit(acks)
    }

    private func startProvider(_ provider: SpeechSynthesizerProvider, cloud: Bool) {
        guard let request else { return }
        usingCloud = cloud
        self.provider = provider
        // 系统语音：长稿切段一段一段合成（真机上一整段几百字会被截掉结尾，见 `SpeechSegmenter`）。
        // 火山直连是流式的，整句交出去。
        segmentPlan = SpeechSegmentPlan(text: request.text, segmented: !cloud)
        if segmentPlan.count > 1 {
            AppLog.info("本机播报：\(request.speechID) 共 \(request.text.count) 字，分 \(segmentPlan.count) 段交给系统语音")
        }
        startSegment()
    }

    /// 合成 `segmentPlan` 的当前这一段。
    private func startSegment() {
        guard let request, let provider, let text = segmentPlan.current else { return }
        attempt += 1
        let attempt = attempt
        // 固定句缓存只认整句（切了段的就不是那句固定句了）。
        let synthesis = SynthesisRequest(id: request.speechID, text: text, fixed: request.fixed && segmentPlan.count == 1, rate: rate)
        handle = provider.start(synthesis) { [weak self] event in
            self?.queue.async { self?.handle(event, attempt: attempt) }
        }
    }

    private func stopSynthesis() {
        handle?.cancel()
        handle = nil
        attempt += 1
    }

    private func isLive(_ generation: Int) -> () -> Bool {
        { [live] in live.withLock { $0.generation } == generation }
    }

    private func handle(_ event: SynthesisEvent, attempt: Int) {
        guard attempt == self.attempt, let request, state.currentID == request.speechID else { return }
        let id = request.speechID
        switch event {
        case .audio(let pcm):
            for chunk in chunker.append(pcm) { deliver(chunk, id: id) }
        case .billed(let chars):
            state.plan(id, provider: .volcano, fallback: nil, cloudChars: chars)
            onCloudChars?(chars)
        case .finished:
            if !usingCloud, segmentPlan.advance() != nil {
                // 还有下一段：接着合成，PCM 接着往同一个切块器里攒，不封口。
                startSegment()
                return
            }
            if let tail = chunker.flush() { deliver(tail, id: id) }
            if usingCloud, (state.current?.audioMs ?? 0) == 0 {
                // 云端说合成完了、却一块音频都没给：这一句改用系统语音再来一遍（先别封口）。
                fallBack(.cloudFailed(String(localized: "合成出来是空的")))
                return
            }
            let (acks, deadline) = state.sealed(id, now: now)
            if !acks.isEmpty {
                // 系统语音也一块都没出来：失败（emit 里收尾）。
                handle = nil
                emit(acks)
                return
            }
            handle = nil
            let live = isLive(generation)
            seal?(live) { [weak self] drainedAlready in
                guard drainedAlready else { return }
                self?.playbackDrained()
            }
            if let deadline {
                let wait = max(0, deadline - now)
                queue.asyncAfter(deadline: .now() + wait) { [weak self] in
                    guard let self else { return }
                    let acks = state.deadlinePassed(id, now: now)
                    if !acks.isEmpty {
                        AppLog.info("本机播报：\(id) 没等到硬件的播完回调，按时长（\(acks[0].playedMs ?? 0) 毫秒）算播完了")
                    }
                    emit(acks)
                }
            }
        case .failed(let why, let timeout):
            if usingCloud {
                fallBack(timeout ? .cloudTimeout : .cloudFailed(why))
                return
            }
            if segmentPlan.advance() != nil {
                // 分段念的中间一段合成不出来：跳过这一段接着念后面的（结束语在最后一段，别跟着丢）。
                AppLog.warn("本机播报：\(id) 第 \(segmentPlan.index) 段系统语音合成不出来（\(why)），跳过接着念下一段")
                startSegment()
                return
            }
            AppLog.warn("本机播报：系统语音也合成不出来（\(why)）")
            handle = nil
            emit(state.failed(id, reason: why, now: now))
        }
    }

    /// 火山直连没念成：这一句改用系统语音（已经交出去的那一截不收回）。
    private func fallBack(_ why: SpeechFallback) {
        guard let request else { return }
        AppLog.warn("本机播报：\(request.speechID) 火山直连没用上（\(why.reason)），这一句改用系统语音")
        handle?.cancel()
        state.fellBack(request.speechID, reason: why.reason)
        onFallback?(why)
        startProvider(system, cloud: false)
    }

    private func deliver(_ chunk: Data, id: String) {
        let acks = state.audio(id, milliseconds: PCMChunker.milliseconds(of: chunk), now: now)
        play?(chunk, isLive(generation))
        emit(acks)
    }

    private func finishActive() {
        guard state.currentID == nil, activeFlag.isOn else { return }
        activeFlag.set(false)
        onActiveChanged?(false)
    }

    private func emit(_ acks: [SayAckFrame]) {
        guard !acks.isEmpty else { return }
        for ack in acks { onAck?(ack) }
        if acks.contains(where: { $0.event != .started }) {
            if state.currentID == nil { request = nil }
            finishActive()
        }
    }
}
