// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import Foundation
import os

// 手机本机播报的合成器（2026-10-21，`docs/2026-10-21-手机本机播报.md`）。
//
// 一个合成器只管一件事：**把一句字变成 8k / 16bit / mono 的 PCM**，一块一块地交出来。
// 它不出声、不碰 `AVAudioSession`、不碰播放引擎——出声走 `AudioIO.play()`，和网关推下来的
// 音频是同一条路（CallKit 通话里是 didActivate 之后新建的 `CallPlaybackEngine` 和它的 WAV
// 兜底，通话外是主 rig）。这样 CallKit 那几条铁律（`CallKitAudioPolicy`、
// `EngineInputAccessPolicy`、蓝牙路由不强制外放）一条都不受影响。
//
// 以后加阿里云、腾讯云……照着 `VolcanoSpeechProvider` 写一个就行：一句话的状态机、首包超时
// 退回系统语音、每日上限、ack、延迟打点都在 `ClientSpeech` 里，不在合成器里。

/// 合成器交出来的东西。回调在合成器自己的线程 / 队列上来，调用方自己跳队列。
enum SynthesisEvent: Sendable {
    /// 一块 8k / 16bit / mono / 小端 PCM。
    case audio(Data)
    /// 真的向云端交了字（花钱了）。缓存命中时不会有这一下。
    case billed(chars: Int)
    /// 整句合成完了。
    case finished
    /// 合成不下去了。`timeout` = 首包超时（设置页写「首包超时」而不是一句报错原文）。
    case failed(String, timeout: Bool)
}

struct SynthesisRequest: Sendable {
    let id: String
    let text: String
    /// 网关说这是固定句（`say.fixed`）：云端合成的音频可以缓存。
    let fixed: Bool
    /// 语速倍数（`SpeechRateMapping`）。
    let rate: Double
}

/// 正在进行的那一次合成。`cancel()` 之后不会再有任何回调（晚到的一律扔掉）。
protocol SynthesisHandle: AnyObject {
    func cancel()
}

protocol SpeechSynthesizerProvider: AnyObject {
    var kind: SpeechProviderKind { get }
    func start(_ request: SynthesisRequest, onEvent: @escaping @Sendable (SynthesisEvent) -> Void) -> SynthesisHandle
}

/// 8k / 16bit / mono：和网关、`AudioIO` 同一个格式（`AudioIO.sampleRate`）。
enum SpeechPCM {
    static let sampleRate: Double = 8000
    static let format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: sampleRate, channels: 1, interleaved: true)!

    static func data(from buffer: AVAudioPCMBuffer) -> Data {
        guard let channel = buffer.int16ChannelData, buffer.frameLength > 0 else { return Data() }
        return Data(bytes: channel[0], count: Int(buffer.frameLength) * 2)
    }
}

// ── 系统语音 ─────────────────────────────────────────

/// iOS 系统语音：`AVSpeechSynthesizer.write(_:toBufferCallback:)`，**不用 `speak()`**。
///
/// 核实过的行为（macOS 26.6 上的同一个框架，`docs/2026-10-21-手机本机播报.md`「核实过的 API」）：
///
/// - 回调里是 `AVAudioPCMBuffer`，**Float32 单声道**，采样率随语音变：Tingting（compact）22050 Hz，
///   eloquence 那一族 16000 Hz；每块约 256 帧；最后有一两块 `frameLength == 0`，紧跟着代理的 `didFinish`（Mac 上实测如此；
///   iPhone 上长句的顺序没核实过，所以收尾不押在这上面，见 `SystemSynthesisTail`）。
/// - **回调在主线程上来**（从别的队列调 `write` 也一样）。所以回调里只拷数据、立刻跳走，
///   换采样率在自己的串行队列上做；主线程被卡住时合成也跟着停（App 里主线程不该被卡住，B1）。
/// - 合成比实时快几十倍：整句几十毫秒就合成完；冷启动（第一次用某个语音）首块约 250–330 毫秒，
///   之后几毫秒。所以开 App 时先空合成一句热身（`prewarm`）。
/// - `stopSpeaking(at: .immediate)` 管不住已经合成完、正在排队交付的块——停不停全靠我们自己
///   不认（每次合成一个代号，取消之后的回调一律扔掉）。
///
/// 会话：`usesApplicationAudioSession = true`（iOS）。`write()` 不出声，用 App 自己那条会话就不会
/// 冒出第二条会话去和 CallKit 抢（`LocalSpeech` 那个喇叭按钮用的是独立会话，因为它真的要出声）。
final class SystemSpeechProvider: NSObject, SpeechSynthesizerProvider, @unchecked Sendable {
    let kind: SpeechProviderKind = .system
    private let synthesizer = AVSpeechSynthesizer()
    private let queue = DispatchQueue(label: "system-speech", qos: .userInitiated)
    /// 用户选的语音（`AVSpeechSynthesisVoice.identifier`，nil = 自动挑最好的）。主线程设、合成队列读。
    private let preferredVoice = OSAllocatedUnfairLock<String?>(initialState: nil)

    /// 挑好的那个语音的 identifier（缓存）：`AVSpeechSynthesisVoice.speechVoices()` 一次要
    /// 55–80 毫秒（Mac 实测，180 个语音），每句都列一遍就白白加在首包上。设置一改就清。
    private let resolvedVoice = OSAllocatedUnfairLock<String?>(initialState: nil)
    /// 念哪门语言（2026-11-28）：挑语音按它（zh-CN / en-US）。主线程设、合成队列读。
    private let language = OSAllocatedUnfairLock<AppLanguage>(initialState: .zh)

    /// 换语言：同时换用户在这门语言里选过的语音。
    func setLanguage(_ lang: AppLanguage, preferredVoice id: String?) {
        language.withLock { $0 = lang }
        setPreferredVoice(id)
    }

    func setPreferredVoice(_ id: String?) {
        preferredVoice.withLock { $0 = (id?.isEmpty ?? true) ? nil : id }
        resolvedVoice.withLock { $0 = nil }
    }

    /// 系统里刚下载 / 删掉了语音（设置页「刷新语音列表」）：下一句重新挑。
    func invalidateVoiceCache() {
        resolvedVoice.withLock { $0 = nil }
    }

    private func voiceForNextUtterance() -> AVSpeechSynthesisVoice? {
        if let id = resolvedVoice.withLock({ $0 }), let voice = AVSpeechSynthesisVoice(identifier: id) {
            return voice
        }
        let voice = Self.resolveVoice(preferred: preferredVoice.withLock { $0 }, language: language.withLock { $0 })
        resolvedVoice.withLock { $0 = voice?.identifier }
        return voice
    }

    /// utterance → 那一次合成（代理回调只给 utterance）。
    private let jobs = OSAllocatedUnfairLock<[ObjectIdentifier: Job]>(initialState: [:])

    override init() {
        super.init()
        synthesizer.delegate = self
        #if os(iOS)
        synthesizer.usesApplicationAudioSession = true
        synthesizer.mixToTelephonyUplink = false
        #endif
    }

    /// 装着的中文（zh-CN）语音，设置页列表和自动挑选都用它。
    static func installedVoices() -> [SystemVoiceInfo] {
        AVSpeechSynthesisVoice.speechVoices().map { voice in
            let quality: SystemVoiceInfo.Quality
            switch voice.quality {
            case .premium: quality = .premium
            case .enhanced: quality = .enhanced
            default: quality = .standard
            }
            return SystemVoiceInfo(id: voice.identifier, name: voice.name, language: voice.language, quality: quality)
        }
    }

    static func resolveVoice(preferred: String?, language: AppLanguage = .zh) -> AVSpeechSynthesisVoice? {
        if let picked = SystemVoicePicker.pick(installedVoices(), preferred: preferred, language: language),
           let voice = AVSpeechSynthesisVoice(identifier: picked.id) {
            return voice
        }
        return AVSpeechSynthesisVoice(language: language.speechLocaleID)
    }

    /// 空合成一句，把语音模型先加载起来（冷启动那 300 毫秒不落在第一句话上）。
    func prewarm() {
        // 热身那一句只是把语音模型加载起来，念不出声（`write` 不出声）；按语言挑一个最短的。
        let text = language.withLock { $0 } == .en ? "Hm." : "嗯。"
        let request = SynthesisRequest(id: "prewarm", text: text, fixed: false, rate: 1)
        let handle = start(request) { _ in }
        queue.asyncAfter(deadline: .now() + 3) { handle.cancel() }
    }

    func start(_ request: SynthesisRequest, onEvent: @escaping @Sendable (SynthesisEvent) -> Void) -> SynthesisHandle {
        let job = Job(queue: queue, chars: request.text.count, onEvent: onEvent)
        let utterance = AVSpeechUtterance(string: request.text)
        utterance.voice = voiceForNextUtterance()
        utterance.rate = SpeechRateMapping.systemRate(request.rate)
        job.utterance = utterance
        guard utterance.voice != nil else {
            queue.async { job.fail("系统里没有这门语言的语音") }
            return job
        }
        job.synthesizer = synthesizer
        jobs.withLock { $0[ObjectIdentifier(utterance)] = job }
        queue.async { [synthesizer] in
            synthesizer.write(utterance) { [weak job] buffer in
                // 主线程上：只拷数据，马上跳走（理由见类注释）。
                guard let job, let pcm = buffer as? AVAudioPCMBuffer else { return }
                job.receive(pcm)
            }
        }
        return job
    }

    fileprivate func finished(_ utterance: AVSpeechUtterance, cancelled: Bool) {
        let job = jobs.withLock { $0.removeValue(forKey: ObjectIdentifier(utterance)) }
        job?.delegateFinished(cancelled: cancelled)
    }

    /// 一次合成：换采样率、交块、认不认晚到的回调、什么时候算完（`SystemSynthesisTail`）。
    private final class Job: SynthesisHandle, @unchecked Sendable {
        let queue: DispatchQueue
        let onEvent: @Sendable (SynthesisEvent) -> Void
        weak var synthesizer: AVSpeechSynthesizer?
        var utterance: AVSpeechUtterance?
        private let cancelled = OSAllocatedUnfairLock(initialState: false)
        private var converter: AVAudioConverter?
        private var inputFormat: AVAudioFormat?
        /// 下面这些只在 `queue` 上碰。
        private var tail = SystemSynthesisTail()
        private var failed = false
        private var pcmBytes = 0
        private let chars: Int
        private let startedAt = ProcessInfo.processInfo.systemUptime

        init(queue: DispatchQueue, chars: Int, onEvent: @escaping @Sendable (SynthesisEvent) -> Void) {
            self.queue = queue
            self.chars = chars
            self.onEvent = onEvent
        }

        /// **不调 `stopSpeaking`**：它停的是整个合成器（含已经排在后面的下一句），而合成本来就
        /// 比实时快几十倍、停不停都已经合成完了——这一句的块不认就是停（见类注释）。
        func cancel() {
            cancelled.withLock { $0 = true }
        }

        /// 代理说这句合成完了（`didFinish`）/ 被系统掐了（`didCancel`）。**先绕一圈主线程**再上
        /// 合成队列：音频块的回调也在主线程上来，这样已经排在主线程上的块一定先进队列，不会被
        /// 收尾抢在前面（2026-12-06）。之后再等 `SystemSynthesisTail.delegateSettle`，晚到的块照收。
        func delegateFinished(cancelled: Bool) {
            guard !isCancelled else { return }
            DispatchQueue.main.async { [self] in
                queue.async { [self] in
                    guard !isCancelled, let wait = tail.delegate(cancelled: cancelled) else { return }
                    arm(after: wait)
                }
            }
        }

        private var isCancelled: Bool { cancelled.withLock { $0 } }

        func fail(_ why: String) {
            guard !isCancelled, !tail.ended, !failed else { return }
            failed = true
            onEvent(.failed(why, timeout: false))
        }

        /// 主线程上调：拷一份，跳到合成队列上处理。空块（`frameLength == 0`）也送过去——它不再
        /// 直接算「完了」，只是一个弱信号（`SystemSynthesisTail`）。
        func receive(_ buffer: AVAudioPCMBuffer) {
            guard !isCancelled else { return }
            guard buffer.frameLength > 0 else {
                queue.async { [self] in
                    guard !isCancelled, !failed, let wait = tail.empty() else { return }
                    arm(after: wait)
                }
                return
            }
            let copy = Self.copy(buffer)
            queue.async { [self] in process(copy) }
        }

        private func process(_ buffer: AVAudioPCMBuffer?) {
            guard !isCancelled, !failed, let buffer else { return }
            guard tail.audio() else {
                if tail.droppedAfterEnd == 1 {
                    AppLog.warn("系统语音：这一段已经收尾了，又来了音频块（扔掉；收尾信号比音频先到）")
                }
                return
            }
            if let pcm = convert(buffer), !pcm.isEmpty {
                pcmBytes += pcm.count
                onEvent(.audio(pcm))
            }
        }

        /// 过 `seconds` 秒看一眼：这期间没再来块就收尾，来了就接着等。只在 `queue` 上调。
        private func arm(after seconds: TimeInterval) {
            let armedAt = tail.audioBlocks
            queue.asyncAfter(deadline: .now() + seconds) { [self] in
                guard !isCancelled, !failed else { return }
                switch tail.check(armedAt: armedAt) {
                case .nothing:
                    return
                case .wait(let more):
                    arm(after: more)
                case .end(let signal):
                    // 换采样率器里剩的倒干净，合成完了。
                    if let rest = convert(nil), !rest.isEmpty {
                        pcmBytes += rest.count
                        onEvent(.audio(rest))
                    }
                    // 内容无关的一行账（2026-12-06）：字数对音频毫秒，一眼看出是不是截了；收尾信号、
                    // 空块、收尾信号之后又来的块，分得清是哪种截法。
                    let ms = pcmBytes / PCMChunker.bytesPerMillisecond
                    let took = Int((ProcessInfo.processInfo.systemUptime - startedAt) * 1000)
                    let line = "系统语音一段合成完：\(chars) 字 → \(ms) 毫秒音频（\(audioRate(ms)) 毫秒/字），收尾=\(signal.rawValue)，"
                        + "空块 \(tail.emptyBlocks)，收尾信号之后又来 \(tail.blocksAfterSignal) 块，合成用时 \(took) 毫秒"
                    if signal == .finished { AppLog.info(line) } else { AppLog.warn(line) }
                    onEvent(.finished)
                }
            }
        }

        private func audioRate(_ ms: Int) -> Int { chars > 0 ? ms / chars : 0 }

        /// Float32（22050 / 16000 Hz）→ Int16 8000 Hz。`nil` = 流结束，把尾巴倒出来。
        private func convert(_ buffer: AVAudioPCMBuffer?) -> Data? {
            if let buffer, converter == nil || inputFormat != buffer.format {
                converter = AVAudioConverter(from: buffer.format, to: SpeechPCM.format)
                inputFormat = buffer.format
            }
            guard let converter, let inputFormat else { return nil }
            let inFrames = Double(buffer?.frameLength ?? 512)
            let capacity = AVAudioFrameCount((inFrames * SpeechPCM.sampleRate / inputFormat.sampleRate).rounded(.up) + 64)
            guard let out = AVAudioPCMBuffer(pcmFormat: SpeechPCM.format, frameCapacity: capacity) else { return nil }
            var given = false
            var error: NSError?
            let status = converter.convert(to: out, error: &error) { _, inputStatus in
                guard let buffer else {
                    inputStatus.pointee = .endOfStream
                    return nil
                }
                if given {
                    inputStatus.pointee = .noDataNow
                    return nil
                }
                given = true
                inputStatus.pointee = .haveData
                return buffer
            }
            if status == .error {
                AppLog.warn("系统语音换采样率失败：\(error?.localizedDescription ?? "未知")")
                return nil
            }
            return SpeechPCM.data(from: out)
        }

        static func copy(_ buffer: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
            guard buffer.frameLength > 0,
                  let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: buffer.frameLength)
            else { return nil }
            copy.frameLength = buffer.frameLength
            let frames = Int(buffer.frameLength)
            let channels = Int(buffer.format.channelCount)
            if let src = buffer.floatChannelData, let dst = copy.floatChannelData {
                for c in 0..<channels { dst[c].update(from: src[c], count: frames) }
            } else if let src = buffer.int16ChannelData, let dst = copy.int16ChannelData {
                for c in 0..<channels { dst[c].update(from: src[c], count: frames) }
            } else if let src = buffer.int32ChannelData, let dst = copy.int32ChannelData {
                for c in 0..<channels { dst[c].update(from: src[c], count: frames) }
            }
            return copy
        }
    }
}

extension SystemSpeechProvider: AVSpeechSynthesizerDelegate {
    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        finished(utterance, cancelled: false)
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        finished(utterance, cancelled: true)
    }
}

// ── 火山（手机直连）──────────────────────────────────

/// 火山 / 豆包语音合成 2.0，手机拿用户自己的 key 直连（`wss://openspeech.bytedance.com/api/v3/tts/bidirection`）。
///
/// 帧格式、事件顺序、请求头、资源 id 跟音色同代，全部照网关 `tts.py` 搬（`VolcTTS`）。
/// 和网关的不同：**一句一条连接**（不复用：手机上一句话之间可能隔几个小时，长连接留着反而
/// 要处理被服务端掐掉）；**首包超时**到了就当失败，`ClientSpeech` 这一句改用系统语音。
/// 音频一到就交出去（流式），不等整句。
///
/// 凭据每句现取（`credentials`，钥匙串），**不进日志**——日志里只有字数、耗时、错误码。
final class VolcanoSpeechProvider: SpeechSynthesizerProvider, @unchecked Sendable {
    let kind: SpeechProviderKind = .volcano
    /// 每句现取（钥匙串，线程安全）。开 App 时设一次。
    var credentials: () -> VolcanoTTSCredentials? = { nil }
    /// 音色（设置页可改）。主线程设、合成时读。
    private let voiceSetting = OSAllocatedUnfairLock(initialState: VolcTTS.defaultVoice)

    func setVoice(_ voice: String) {
        let trimmed = voice.trimmingCharacters(in: .whitespacesAndNewlines)
        voiceSetting.withLock { $0 = trimmed.isEmpty ? VolcTTS.defaultVoice : trimmed }
    }
    /// 首包超时：从开连接算起。到了就失败、这一句改用系统语音。
    var firstChunkTimeout: TimeInterval = 3.0
    /// 首包之后，两包之间最多等多久（`tts.response_timeout` 是 6 秒）。
    var responseTimeout: TimeInterval = 6.0
    let cache: TTSPhraseCache?
    /// 连哪儿。平时是火山的正式地址；本机联调指到网关测试用的假服务（`tests/fake_volc_tts.py`）。
    var endpoint: URL = VolcTTS.url
    private let session: URLSession

    init(cache: TTSPhraseCache? = TTSPhraseCache.appDefault(), session: URLSession = .shared) {
        self.cache = cache
        self.session = session
    }

    func start(_ request: SynthesisRequest, onEvent: @escaping @Sendable (SynthesisEvent) -> Void) -> SynthesisHandle {
        let job = Job(onEvent: onEvent)
        guard let creds = credentials(), creds.isComplete else {
            job.emit(.failed(SpeechFallback.cloudNoKey.reason, timeout: false))
            return job
        }
        let voice = voiceSetting.withLock { $0 }
        let rate = SpeechRateMapping.volcanoRate(request.rate)
        let key = TTSPhraseCache.key(text: request.text, voice: voice, speechRate: rate, sampleRate: VolcTTS.sampleRate)
        if request.fixed, let cached = cache?.load(key) {
            // 固定句命中缓存：不连云端、不花钱，直接交出去。
            job.task = Task.detached {
                var offset = 0
                while offset < cached.count, !job.isCancelled {
                    let end = min(cached.count, offset + 3200)
                    job.emit(.audio(cached.subdata(in: offset..<end)))
                    offset = end
                }
                job.emit(.finished)
            }
            return job
        }
        let firstTimeout = firstChunkTimeout
        let responseTimeout = responseTimeout
        let session = session
        let cache = request.fixed ? cache : nil
        let endpoint = endpoint
        job.task = Task.detached {
            await Self.run(
                job: job, endpoint: endpoint, text: request.text, creds: creds, voice: voice, rate: rate,
                firstTimeout: firstTimeout, responseTimeout: responseTimeout,
                session: session, cache: cache, cacheKey: key
            )
        }
        return job
    }

    private static func run(
        job: Job, endpoint: URL, text: String, creds: VolcanoTTSCredentials, voice: String, rate: Int,
        firstTimeout: TimeInterval, responseTimeout: TimeInterval,
        session: URLSession, cache: TTSPhraseCache?, cacheKey: String
    ) async {
        var request = URLRequest(url: endpoint)
        request.timeoutInterval = firstTimeout + responseTimeout
        let headers = VolcTTS.headers(
            appID: creds.appID, accessToken: creds.accessToken,
            resourceID: VolcTTS.resourceID(forVoice: voice),
            requestID: UUID().uuidString, connectID: UUID().uuidString
        )
        for (name, value) in headers { request.setValue(value, forHTTPHeaderField: name) }
        let socket = session.webSocketTask(with: request)
        job.socket = socket
        socket.resume()
        let started = Date()
        let deadline = started.addingTimeInterval(firstTimeout)
        var gotAudio = false
        var collected = Data()
        do {
            try await send(socket, .startConnection, [:])
            try await expect(socket, .connectionStarted, until: deadline, job: job)
            let sessionID = UUID().uuidString
            let params = VolcTTS.requestParams(voice: voice, speechRate: rate)
            try await send(socket, .startSession, VolcTTS.sessionPayload(event: .startSession, uid: "speech2agent-ios", params: params), sessionID: sessionID)
            try await expect(socket, .sessionStarted, until: deadline, job: job)
            // 文本交出去这一刻算钱（和网关 `usage.add_tts_chars` 同一个时刻）。
            job.emit(.billed(chars: text.count))
            try await send(socket, .taskRequest, VolcTTS.sessionPayload(event: .taskRequest, uid: "speech2agent-ios", params: params, text: text), sessionID: sessionID)
            try await send(socket, .finishSession, VolcTTS.sessionPayload(event: .finishSession, uid: "speech2agent-ios", params: nil), sessionID: sessionID)
            while !job.isCancelled {
                let limit = gotAudio ? Date().addingTimeInterval(responseTimeout) : deadline
                let message = try await receive(socket, until: limit, job: job)
                if message.isError {
                    throw VolcFailure.server(message.errorText)
                }
                if message.isAudio, !message.payload.isEmpty {
                    gotAudio = true
                    if cache != nil { collected.append(message.payload) }
                    job.emit(.audio(message.payload))
                    continue
                }
                switch message.event.flatMap(VolcTTS.Event.init(rawValue:)) {
                case .sessionFinished?:
                    if let cache, !collected.isEmpty, !job.isCancelled { cache.store(collected, for: cacheKey) }
                    job.emit(.finished)
                    try? await send(socket, .finishConnection, [:])
                    socket.cancel(with: .normalClosure, reason: nil)
                    return
                case .sessionFailed?:
                    throw VolcFailure.server(String(data: message.payload, encoding: .utf8) ?? String(localized: "会话失败"))
                default:
                    continue  // SentenceStart / SentenceEnd / TTSResponse 的 JSON
                }
            }
            socket.cancel(with: .goingAway, reason: nil)
        } catch VolcFailure.timeout {
            socket.cancel(with: .goingAway, reason: nil)
            job.emit(.failed(gotAudio ? String(localized: "火山直连中途卡住了") : SpeechFallback.cloudTimeout.reason, timeout: !gotAudio))
        } catch {
            socket.cancel(with: .goingAway, reason: nil)
            job.emit(.failed(Self.describe(error), timeout: false))
        }
    }

    /// 带的那句话会上屏（设置页「火山直连出错：…」，`SpeechFallback.cloudFailed`）：查字符串表；服务端的原话原样。
    enum VolcFailure: Error {
        case timeout
        case server(String)
        case unexpected(String)
    }

    private static func describe(_ error: Error) -> String {
        switch error {
        case VolcFailure.server(let text):
            // 服务端的原话可能带请求 id 之类，不带凭据；截短。
            if VolcTTS.isPermanent(text) { return String(localized: "额度用完或鉴权不过（\(String(text.prefix(80)))）") }
            return String(text.prefix(120))
        case VolcFailure.unexpected(let text):
            return text
        default:
            return (error as NSError).localizedDescription
        }
    }

    private static func send(_ socket: URLSessionWebSocketTask, _ event: VolcTTS.Event, _ payload: [String: JSONValue], sessionID: String? = nil) async throws {
        try await socket.send(.data(VolcTTS.clientFrame(event: event, payload: payload, sessionID: sessionID)))
    }

    private static func expect(_ socket: URLSessionWebSocketTask, _ event: VolcTTS.Event, until deadline: Date, job: Job) async throws {
        let message = try await receive(socket, until: deadline, job: job)
        if message.isError { throw VolcFailure.server(message.errorText) }
        guard message.event == event.rawValue else {
            throw VolcFailure.unexpected(String(localized: "期待事件 \(String(event.rawValue))，收到 \(message.event.map(String.init) ?? "-")"))
        }
    }

    /// 收一帧，到点没来就超时（`URLSessionWebSocketTask.receive` 自己不带超时）。
    ///
    /// **超时靠掐连接**：`receive()` 不理会任务取消，拿 task group 去和一个计时器赛跑的话，
    /// group 收尾时还得等它——实测首包超时 3 秒变成了 5.3 秒（等到假服务 5 秒后才来的首包）。
    /// 所以到点直接把连接掐掉，`receive()` 当场抛错，再按「超时」报。这一句反正要改用系统语音了。
    private static func receive(_ socket: URLSessionWebSocketTask, until deadline: Date, job: Job) async throws -> VolcTTS.Message {
        let wait = max(0.05, deadline.timeIntervalSinceNow)
        let timedOut = OSAllocatedUnfairLock(initialState: false)
        let timer = Task {
            try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
            guard !Task.isCancelled else { return }
            timedOut.withLock { $0 = true }
            socket.cancel(with: .goingAway, reason: nil)
        }
        defer { timer.cancel() }
        let raw: URLSessionWebSocketTask.Message
        do {
            raw = try await socket.receive()
        } catch {
            if timedOut.withLock({ $0 }) { throw VolcFailure.timeout }
            throw error
        }
        switch raw {
        case .data(let data): return try VolcTTS.parse(data)
        case .string(let text): throw VolcFailure.unexpected(String(localized: "收到文本帧：\(String(text.prefix(80)))"))
        @unknown default: throw VolcFailure.unexpected(String(localized: "收到不认识的帧"))
        }
    }

    final class Job: SynthesisHandle, @unchecked Sendable {
        private let onEvent: @Sendable (SynthesisEvent) -> Void
        private let state = OSAllocatedUnfairLock(initialState: (cancelled: false, ended: false))
        var task: Task<Void, Never>?
        var socket: URLSessionWebSocketTask?

        init(onEvent: @escaping @Sendable (SynthesisEvent) -> Void) { self.onEvent = onEvent }

        var isCancelled: Bool { state.withLock { $0.cancelled } }

        func emit(_ event: SynthesisEvent) {
            let deliver = state.withLock { s -> Bool in
                guard !s.cancelled, !s.ended else { return false }
                switch event {
                case .finished, .failed: s.ended = true
                case .audio, .billed: break
                }
                return true
            }
            if deliver { onEvent(event) }
        }

        func cancel() {
            state.withLock { $0.cancelled = true }
            task?.cancel()
            socket?.cancel(with: .goingAway, reason: nil)
        }
    }
}
