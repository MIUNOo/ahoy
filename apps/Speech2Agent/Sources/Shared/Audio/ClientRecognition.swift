// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import Foundation

/// 手机本机识别的调度（2026-10-20）：采集 → 识别器 → 一句话的状态机 → 交给 `AppModel` 发帧。
///
/// 三根线：
///
/// - **音频**：`AudioIO.onCapturePCM` 在采集线程上把**原样**的 PCM（不是发给网关的 8k）
///   交给 `feed`。只有「该听」的时候才往识别器里喂（`feedTarget`）：持续通话里网关说「在听」、
///   或者按着按钮。agent 在说、回声保护期、干活、等你、静音、接通中都不喂——
///   半双工在手机这头就关住了，识别器根本听不到 agent 自己的声音。
///   这条线只碰采集出来的 buffer，**不碰音频图和会话**（通话里的音频铁律）。
/// - **识别器**：`SpeechRecognizerProvider` 的结果排到 `queue` 上喂给 `ClientUtteranceTracker`。
/// - **出口**：tracker 吐的 `Output` 回主线程交给 `onOutput`（`endpoint` 自己处理：叫识别器定稿）。
///
/// 状态都在 `queue` 上改；`feedTarget` 是音频线程要读的，单独一把锁。
final class ClientRecognition: @unchecked Sendable {
    /// 主线程上调。
    var onOutput: ((ClientUtteranceTracker.Output) -> Void)?
    /// 准备过程的状态（检查 / 下载进度 / 就绪 / 不可用）。主线程上调。
    var onStatus: ((OnDeviceASRStatus) -> Void)?
    /// 识别器跑着跑着坏了：主线程上调，`AppModel` 据此退回火山。
    var onFailure: ((String) -> Void)?

    private let queue = DispatchQueue(label: "client-asr", qos: .userInitiated)
    private var tracker = ClientUtteranceTracker()
    private var provider: SpeechRecognizerProvider?
    private var preparing = false
    /// 网关回了 `asr_mode client`：这条连接在用本机识别。
    private var enabled = false
    private var pttOpen = false
    private var callListening = false
    /// 此刻该往哪个识别器喂（不该听时是 nil）。音频线程读，`queue` 上写——不能让实时
    /// 线程去 `queue.sync` 排队。
    private let feedTarget = FeedTarget()
    private var timer: DispatchSourceTimer?
    private var failed = false

    private var now: Double { ProcessInfo.processInfo.systemUptime }
    private var audioNow: Double { provider?.audioSeconds ?? 0 }

    // ── 准备 ────────────────────────────────────────────

    /// 查支持、装模型、起识别器。幂等：正在准备 / 已经就绪就不再来一遍。
    /// `using`：指定 provider（本机联调脚本在 Mac 上直接塞 `AppleSpeechProvider`）；
    /// 平时 nil = 按平台挑（`SpeechRecognizerFactory`）。
    /// `language`（2026-11-28）：识别哪门语言。换语言 = `shutdown` 再 `prepare`（`AppModel.voiceLanguageChanged`）。
    func prepare(using override: SpeechRecognizerProvider? = nil, language: AppLanguage = .zh) {
        queue.async { [self] in
            guard !preparing, provider == nil else { return }
            preparing = true
            failed = false
            switch override.map({ .success($0) }) ?? SpeechRecognizerFactory.make(language: language) {
            case .failure(let why):
                preparing = false
                report(status: .unavailable(why))
            case .success(let made):
                Task {
                    let status = await made.prepare { [weak self] status in self?.report(status: status) }
                    self.queue.async { [self] in
                        preparing = false
                        if status.isReady {
                            made.onEvent = { [weak self] event in self?.received(event) }
                            provider = made
                            AppLog.info("本机识别：\(made.name) 准备好了")
                        } else {
                            AppLog.warn("本机识别用不了：\(status.fallback?.reason ?? "未知")")
                        }
                        report(status: status)
                    }
                }
            }
        }
    }

    /// 关掉（设置改成火山 / 出错之后 / 要重试之前）。
    func shutdown(reason: String) {
        queue.async { [self] in
            let old = provider
            provider = nil
            enabled = false
            pttOpen = false
            callListening = false
            feedTarget.set(nil)
            stopTimer()
            dispatch(tracker.drop(reason: reason, audioNow: 0))
            tracker = ClientUtteranceTracker()
            if let old {
                AppLog.info("本机识别收摊：\(reason)")
                Task { await old.shutdown() }
            }
        }
    }

    // ── 开关 ────────────────────────────────────────────

    /// 网关回了 `asr_mode`：这条连接在不在用本机识别。关掉时正在进行的那句丢掉。
    func setEnabled(_ on: Bool) {
        queue.async { [self] in
            guard enabled != on else { return }
            enabled = on
            if on {
                startTimer()
            } else {
                pttOpen = false
                callListening = false
                updateFeeding()
                stopTimer()
                dispatch(tracker.drop(reason: "不再用本机识别", audioNow: audioNow))
                _ = tracker.setListening(false, audioNow: audioNow, now: now)
            }
        }
    }

    /// 按下（按住说话 / 按住打断）。这一句的 `begin` 随后从 `onOutput` 出来。
    func press() {
        queue.async { [self] in
            guard enabled, provider != nil else { return }
            pttOpen = true
            updateFeeding()
            dispatch(tracker.press(audioNow: audioNow, now: now))
        }
    }

    /// 松手：这一句收尾、定稿。
    func release() {
        queue.async { [self] in
            guard pttOpen else { return }
            pttOpen = false
            updateFeeding()
            dispatch(tracker.release(audioNow: audioNow, now: now))
        }
    }

    /// 持续通话里网关说的「在听」（`AppModel.updateRecognitionGate` 算好的）。
    func setCallListening(_ on: Bool) {
        queue.async { [self] in
            guard enabled, callListening != on else { return }
            callListening = on
            updateFeeding()
            dispatch(tracker.setListening(on, audioNow: audioNow, now: now))
        }
    }

    /// 作废（静音、挂断、强制松手、网关不认）。`id` 为 nil = 正在进行的不管哪一句。
    func drop(id: String? = nil, reason: String) {
        queue.async { [self] in
            if id == nil {
                pttOpen = false
                updateFeeding()
            }
            dispatch(tracker.drop(id: id, reason: reason, audioNow: audioNow))
        }
    }

    // ── 音频 ────────────────────────────────────────────

    /// 采集线程上调（实时线程 / 兜底采集的回调队列）。不该听的时候直接返回。
    func feed(_ buffer: AVAudioPCMBuffer, peak: Int) {
        guard let provider = feedTarget.get() else { return }
        guard let audioEnd = provider.feed(buffer) else { return }
        let at = now
        queue.async { [self] in
            guard feedTarget.get() != nil else { return }
            dispatch(tracker.voice(peak: peak, audioEnd: audioEnd, now: at))
        }
    }

    // ── 内部 ────────────────────────────────────────────

    private func updateFeeding() {
        feedTarget.set(enabled && (pttOpen || callListening) ? provider : nil)
    }

    private func received(_ event: RecognizerEvent) {
        queue.async { [self] in
            if case .failed(let why) = event {
                guard !failed else { return }
                failed = true
                AppLog.warn("本机识别出错：\(why)")
                let onFailure = self.onFailure
                DispatchQueue.main.async { onFailure?(why) }
                return
            }
            dispatch(tracker.recognizer(event, now: now, audioNow: audioNow))
        }
    }

    /// tracker 吐的东西：`endpoint` 自己办（叫识别器定稿），别的回主线程。
    private func dispatch(_ outputs: [ClientUtteranceTracker.Output]) {
        for output in outputs {
            if case .endpoint(let id, let through) = output {
                guard let provider else {
                    dispatch(tracker.finalized(id: id, now: now))
                    continue
                }
                Task {
                    await provider.finalize(throughAudio: through)
                    self.queue.async { [self] in
                        dispatch(tracker.finalized(id: id, now: now))
                    }
                }
                continue
            }
            let onOutput = self.onOutput
            DispatchQueue.main.async { onOutput?(output) }
        }
    }

    private func report(status: OnDeviceASRStatus) {
        let onStatus = self.onStatus
        DispatchQueue.main.async { onStatus?(status) }
    }

    /// 0.1 秒一跳：采集断了 / 不喂了的时候，停顿和定稿超时也得有人数。
    private func startTimer() {
        guard timer == nil else { return }
        let made = DispatchSource.makeTimerSource(queue: queue)
        made.schedule(deadline: .now() + 0.1, repeating: 0.1)
        made.setEventHandler { [weak self] in
            guard let self else { return }
            self.dispatch(self.tracker.tick(now: self.now, audioNow: self.audioNow))
        }
        made.resume()
        timer = made
    }

    private func stopTimer() {
        timer?.cancel()
        timer = nil
    }
}

/// 「此刻往哪个识别器喂」：一把锁加一个引用（音频线程读）。
private final class FeedTarget: @unchecked Sendable {
    private let lock = NSLock()
    private var provider: SpeechRecognizerProvider?

    func get() -> SpeechRecognizerProvider? {
        lock.lock()
        defer { lock.unlock() }
        return provider
    }

    func set(_ provider: SpeechRecognizerProvider?) {
        lock.lock()
        self.provider = provider
        lock.unlock()
    }
}
