// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import CoreMedia
import Foundation
#if canImport(Speech)
import Speech
#endif

/// 手机本机识别的识别器（2026-10-20）。
///
/// 一个 provider = 一种「在手机上把音频变成字」的办法。眼下只有一种：iOS 26 的
/// `SpeechAnalyzer` + `SpeechTranscriber`（`AppleSpeechProvider`）。以后要加
/// SFSpeechRecognizer 设备端模式、sherpa-onnx、云端 BYOK，照这个协议再写一个就行——
/// 一句话的生命周期、端点、延迟打点、和网关说话那一套都在 provider 之外
/// （`ClientUtteranceTracker`、`ClientRecognition`、`AppModel`），不用跟着重写。
///
/// 时间约定：provider 自己数「喂进去多少音频」，`feed` 返回喂完之后的音频秒数；
/// 识别结果的 `start` / `end` 用同一把尺子（`RecognizerEvent`）。
protocol SpeechRecognizerProvider: AnyObject, Sendable {
    /// 写进日志、设置页的名字。
    var name: String { get }
    /// 识别结果 / 人声检测 / 出错。**在 provider 自己的任务上调**，接的人自己换线程。
    var onEvent: ((RecognizerEvent) -> Void)? { get set }
    /// 查系统支不支持、装模型（期间用 `onStatus` 报进度）、把识别器起好。
    /// 返回 `.ready` 或 `.unavailable(原因)`。
    func prepare(onStatus: @escaping (OnDeviceASRStatus) -> Void) async -> OnDeviceASRStatus
    /// 喂一块采集到的音频（**任意线程**，可能是实时音频线程：只做格式转换和入队）。
    /// 返回喂完之后的音频秒数；识别器没起好时返回 nil。
    func feed(_ buffer: AVAudioPCMBuffer) -> Double?
    /// 到目前为止喂进去的音频秒数。
    var audioSeconds: Double { get }
    /// 让识别器把 `throughAudio` 之前的结果定下来（不等更多真音频）。返回时那些结果已经从 `onEvent` 出去了。
    /// 实现可以自己补静音，所以 `audioSeconds` 可能因此往前走。
    func finalize(throughAudio: Double) async
    /// 收摊：之后不再有结果。
    func shutdown() async
}

extension OnDeviceFallback: Error {}

/// 当前平台 / 系统上能用的 provider。没有就给出为什么。
enum SpeechRecognizerFactory {
    /// `language`（2026-11-28）：识别哪门语言（zh-CN / en-US，`AppLanguage.speechLocale`）。
    static func make(language: AppLanguage = .zh) -> Result<SpeechRecognizerProvider, OnDeviceFallback> {
        #if os(iOS) && canImport(Speech)
        if #available(iOS 26.0, *) {
            return .success(AppleSpeechProvider(language: language))
        }
        return .failure(.systemTooOld)
        #else
        // Mac App 继续走火山（本机识别只做了 iPhone，见决策记录）。
        return .failure(.notOnThisPlatform)
        #endif
    }
}

#if canImport(Speech)
/// iOS 26 的 `SpeechAnalyzer` + `SpeechTranscriber`（zh-CN；英文时 en-US，2026-11-28），外加 `SpeechDetector`。
///
/// 英文模型和中文一样走 `AssetInventory`：第一次切到英文时现下（设置页显示下载进度）；下不下来
/// （没网、空间不够、语言名额满了）就是 `.assetsUnavailable`，照旧退回火山，设置页能点「重试」——
/// 网关那边会因为英文没开本机识别再提示一次（`lang_needs_client_speech`）。
///
/// API 以 Xcode 26.6 / iOS 26.5 SDK 的 `Speech.swiftinterface` 为准（不是凭记忆）：
///
/// - 能不能用：`SpeechTranscriber.isAvailable`；语言：`supportedLocale(equivalentTo:)`；
/// - 模型：`AssetInventory.status(forModules:)` → `assetInstallationRequest(supporting:)`
///   → `downloadAndInstall()`，进度在 `request.progress`；语言名额 `AssetInventory.reserve(locale:)`；
/// - 格式：`SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith:)`，采集来的 PCM 自己用
///   `AVAudioConverter` 转过去（26.5 SDK 里没有文档里提到的 `AnalyzerInputConverter`）；
/// - 结果：`transcriber.results`（`.volatileResults` 出临时结果、`.fastResults` 要快），
///   `result.isFinal` / `result.range`；说完了用 `finalize(through:)` 逼它定稿；
/// - 词表：`AnalysisContext.contextualStrings[.general]`（见 `CodingVocabulary`）；
/// - **权限**：不需要 `NSSpeechRecognitionUsageDescription` / `SFSpeechRecognizer.requestAuthorization`
///   ——Apple 文档「Asking Permission to Use Speech Recognition」写明那一套只管 SFSpeechRecognizer，
///   SpeechAnalyzer 的转写模块不把声音送到 Apple 服务器。麦克风权限照旧。
@available(iOS 26.0, macOS 26.0, *)
final class AppleSpeechProvider: SpeechRecognizerProvider, @unchecked Sendable {
    let language: AppLanguage
    var name: String { "Apple SpeechAnalyzer（\(language.speechLocaleID)）" }
    var wantedLocale: Locale { language.speechLocale }

    init(language: AppLanguage = .zh) {
        self.language = language
    }

    var onEvent: ((RecognizerEvent) -> Void)?

    private var analyzer: SpeechAnalyzer?
    private var resultTasks: [Task<Void, Never>] = []
    /// 喂音频这一侧（任意线程）：格式、转换器、续体、已喂帧数都在这把锁下。
    private let feedLock = NSLock()
    private var analyzerFormat: AVAudioFormat?
    private var continuation: AsyncStream<AnalyzerInput>.Continuation?
    private var converter: AVAudioConverter?
    private var fedFrames: Int64 = 0
    /// 识别器看到哪了（也在 `feedLock` 下）：分析到第几秒、有没有还没定下来的临时字。
    private var analyzedSeconds: Double = 0
    private var hasVolatileText = false

    func prepare(onStatus: @escaping (OnDeviceASRStatus) -> Void) async -> OnDeviceASRStatus {
        onStatus(.checking)
        guard SpeechTranscriber.isAvailable else { return .unavailable(.deviceUnsupported) }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: wantedLocale) else {
            return .unavailable(.localeUnsupported)
        }
        let transcriber = SpeechTranscriber(
            locale: locale,
            transcriptionOptions: [],
            reportingOptions: [.volatileResults, .fastResults],
            attributeOptions: [.audioTimeRange]
        )
        var modules: [any SpeechModule] = [transcriber]
        var detector: SpeechDetector?
        // SpeechDetector 只在 26.1 起才挂上：早期 SDK 里它对 SpeechModule 的遵从有过问题
        // （WWDC25 beta），26.0 的机器上不冒这个险——端点照样靠电平 + 停顿（ClientUtteranceTracker）。
        if #available(iOS 26.1, macOS 26.1, *) {
            let made = SpeechDetector(detectionOptions: .init(sensitivityLevel: .medium), reportResults: true)
            detector = made
            modules.append(made)
        }

        // 模型：系统统一管，装过的不再下。
        do {
            if !(await AssetInventory.reservedLocales).contains(where: { $0.identifier == locale.identifier }) {
                try await AssetInventory.reserve(locale: locale)
            }
        } catch {
            // 名额不够之类：先不判死，下面装模型那一步会给出真话。
            AppLog.warn("本机识别：占用 \(locale.identifier) 的语言名额失败：\(Self.describe(error))")
        }
        switch await AssetInventory.status(forModules: modules) {
        case .unsupported:
            return .unavailable(.localeUnsupported)
        case .installed:
            break
        case .supported, .downloading:
            do {
                if let request = try await AssetInventory.assetInstallationRequest(supporting: modules) {
                    onStatus(.downloading(fraction: nil))
                    let progress = request.progress
                    let ticker = Task {
                        while !Task.isCancelled {
                            onStatus(.downloading(fraction: progress.fractionCompleted))
                            try? await Task.sleep(for: .milliseconds(500))
                        }
                    }
                    defer { ticker.cancel() }
                    try await request.downloadAndInstall()
                }
            } catch {
                return .unavailable(.assetsUnavailable(Self.reason(error, "装模型")))
            }
            guard await AssetInventory.status(forModules: modules) == .installed else {
                return .unavailable(.assetsUnavailable(String(localized: "装完了系统还说没装好")))
            }
        @unknown default:
            break
        }

        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: modules) else {
            return .unavailable(.engineFailed(String(localized: "识别器没有可用的音频格式")))
        }
        let (stream, continuation) = AsyncStream.makeStream(of: AnalyzerInput.self)
        let analyzer = SpeechAnalyzer(
            modules: modules,
            // 模型常驻到进程结束前一会儿：通话里一句接一句，每句都冷启动会慢。
            options: SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .lingering)
        )
        let context = AnalysisContext()
        context.contextualStrings[.general] = CodingVocabulary.terms(for: language)
        do {
            try await analyzer.setContext(context)
        } catch {
            AppLog.info("本机识别：词表没设上（\(Self.describe(error))），不影响识别")
        }
        do {
            try await analyzer.prepareToAnalyze(in: format)
            try await analyzer.start(inputSequence: stream)
        } catch {
            continuation.finish()
            return .unavailable(.engineFailed(Self.reason(error, "起识别器")))
        }

        installFeed(format: format, continuation: continuation)
        await analyzer.setVolatileRangeChangedHandler { [weak self] range, _, _ in
            self?.noteAnalyzed(through: Self.seconds(range.end))
        }
        self.analyzer = analyzer
        resultTasks = [
            Task { [weak self] in
                do {
                    for try await result in transcriber.results {
                        let text = String(result.text.characters)
                        self?.onEvent?(.text(
                            text,
                            isFinal: result.isFinal,
                            start: Self.seconds(result.range.start),
                            end: Self.seconds(result.range.end)
                        ))
                        // 在 onEvent 之后记：`finalize` 看见「没有临时字了」时，定稿一定已经交出去了。
                        self?.noteResult(isFinal: result.isFinal, text: text)
                    }
                } catch is CancellationError {
                } catch {
                    self?.onEvent?(.failed(Self.reason(error, "识别结果流")))
                }
            },
        ]
        if let detector {
            resultTasks.append(Task { [weak self] in
                do {
                    for try await result in detector.results {
                        self?.onEvent?(.speech(
                            detected: result.speechDetected,
                            start: Self.seconds(result.range.start),
                            end: Self.seconds(result.range.end)
                        ))
                    }
                } catch {
                    // 检测器出错不算识别出错：端点还有电平那一条。
                    AppLog.info("本机识别：人声检测停了（\(Self.describe(error))）")
                }
            })
        }
        AppLog.info(
            "本机识别就绪：\(locale.identifier)，格式 \(Int(format.sampleRate))Hz \(format.channelCount) 声道，"
            + "人声检测=\(detector != nil)，词表 \(CodingVocabulary.terms.count) 个"
        )
        return .ready
    }

    /// 换掉喂音频那一侧的格式和续体（同步方法：锁不能在 async 函数里直接拿）。返回旧的续体。
    @discardableResult
    private func installFeed(
        format: AVAudioFormat?, continuation: AsyncStream<AnalyzerInput>.Continuation?
    ) -> AsyncStream<AnalyzerInput>.Continuation? {
        feedLock.lock()
        defer { feedLock.unlock() }
        let old = self.continuation
        analyzerFormat = format
        self.continuation = continuation
        converter = nil
        fedFrames = 0
        analyzedSeconds = 0
        hasVolatileText = false
        return old
    }

    private func noteAnalyzed(through seconds: Double) {
        feedLock.lock()
        analyzedSeconds = max(analyzedSeconds, seconds)
        feedLock.unlock()
    }

    private func noteResult(isFinal: Bool, text: String) {
        feedLock.lock()
        hasVolatileText = !isFinal && !text.isEmpty
        feedLock.unlock()
    }

    /// 喂进去的都分析完了没有、还有没有没定下来的临时字。
    private var progress: (caughtUp: Bool, pending: Bool) {
        feedLock.lock()
        defer { feedLock.unlock() }
        guard let format = analyzerFormat else { return (true, false) }
        return (analyzedSeconds >= Double(fedFrames) / format.sampleRate - Self.finalizeMargin, hasVolatileText)
    }

    /// 补一段静音。识别器已经收摊了返回假。
    private func feedSilence(seconds: Double) -> Bool {
        feedLock.lock()
        defer { feedLock.unlock() }
        guard let format = analyzerFormat, let continuation,
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(seconds * format.sampleRate))
        else { return false }
        buffer.frameLength = buffer.frameCapacity
        for part in UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList) {
            if let data = part.mData { memset(data, 0, Int(part.mDataByteSize)) }
        }
        fedFrames += Int64(buffer.frameLength)
        continuation.yield(AnalyzerInput(buffer: buffer))
        return true
    }

    var audioSeconds: Double {
        feedLock.lock()
        defer { feedLock.unlock() }
        guard let format = analyzerFormat, format.sampleRate > 0 else { return 0 }
        return Double(fedFrames) / format.sampleRate
    }

    func feed(_ buffer: AVAudioPCMBuffer) -> Double? {
        feedLock.lock()
        defer { feedLock.unlock() }
        guard let format = analyzerFormat, let continuation, buffer.frameLength > 0 else { return nil }
        if converter?.inputFormat != buffer.format {
            converter = AVAudioConverter(from: buffer.format, to: format)
            if converter == nil {
                AppLog.warn("本机识别：建不出 \(Int(buffer.format.sampleRate))→\(Int(format.sampleRate)) 的转换器")
                return nil
            }
        }
        guard let converter else { return nil }
        let ratio = format.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return nil }
        var supplied = false
        var error: NSError?
        converter.convert(to: out, error: &error) { _, status in
            // 一次 convert 只喂这一块（同 AudioIO.capture 的写法）。
            if supplied {
                status.pointee = .noDataNow
                return nil
            }
            supplied = true
            status.pointee = .haveData
            return buffer
        }
        if error != nil || out.frameLength == 0 {
            return Double(fedFrames) / format.sampleRate
        }
        fedFrames += Int64(out.frameLength)
        continuation.yield(AnalyzerInput(buffer: out))
        return Double(fedFrames) / format.sampleRate
    }

    /// 补静音，让识别器**自己**定稿（2026-12-29）。
    ///
    /// 以前是说完就 `SpeechAnalyzer.finalize(through:)` 硬截。真机上定稿变成「.....」「., what's up?」
    /// 「, to., hello to me.」——临时结果明明是好的。Mac 上用同一个框架复现：硬截会把模型的上下文清掉，
    /// **下一句**的定稿开头就冒出一串标点，常常还吞掉头几个字、整句只剩标点；从不硬截就一次都没有。
    /// 可是说完之后网关不听了、没有音频再喂进来，识别器等不到静音就不会自己定，所以静音由我们补：
    /// 一次性塞进去，不用等真的过那么久，实测 0.1～0.45 秒定完，和硬截差不多快。
    func finalize(throughAudio: Double) async {
        guard let analyzer else { return }
        let deadline = ProcessInfo.processInfo.systemUptime + Self.settleTimeout
        var added = 0.0
        var settled = 0
        while ProcessInfo.processInfo.systemUptime < deadline {
            let state = progress
            // 离说完的地方至少要有 `minTrailingSilence` 的静音：刚松手时最后几个字可能还没出临时结果。
            if state.caughtUp, !state.pending, audioSeconds - throughAudio >= Self.minTrailingSilence {
                // 一句里有两段时，前一段定稿和后一段的临时字之间有个空档：连看两次才算。
                settled += 1
                if settled >= 2 { return }
                try? await Task.sleep(for: .milliseconds(30))
                continue
            }
            settled = 0
            guard added < Self.maxAddedSilence else { break }
            guard feedSilence(seconds: Self.silenceStep) else { return }
            added += Self.silenceStep
            let stepDeadline = min(deadline, ProcessInfo.processInfo.systemUptime + 0.25)
            while !progress.caughtUp, ProcessInfo.processInfo.systemUptime < stepDeadline {
                try? await Task.sleep(for: .milliseconds(10))
            }
            try? await Task.sleep(for: .milliseconds(30))
        }
        AppLog.info("本机识别：补了 \(added) 秒静音还没自己定稿，硬截")
        // 不能定到还没喂进去的时刻，**也不能正好定到喂进去的最后一个采样**：本机实测
        // （macOS 26.6，同一个框架）`finalize(through: 已喂秒数)` 会一直挂着等下一块音频，
        // 往前让出 50ms 就 50ms 内返回、定稿照样覆盖到最后（结果的 range 到已喂的末尾）。
        let through = min(throughAudio, audioSeconds - Self.finalizeMargin)
        guard through > 0 else { return }
        do {
            try await analyzer.finalize(through: CMTime(seconds: through, preferredTimescale: 16_000))
        } catch {
            onEvent?(.failed(Self.reason(error, "定稿")))
        }
    }

    func shutdown() async {
        let continuation = installFeed(format: nil, continuation: nil)
        continuation?.finish()
        for task in resultTasks { task.cancel() }
        resultTasks = []
        if let analyzer {
            await analyzer.cancelAndFinishNow()
        }
        analyzer = nil
    }

    /// 见 `finalize(throughAudio:)`。
    static let finalizeMargin = 0.05
    static let silenceStep = 0.5
    static let minTrailingSilence = 1.2
    static let maxAddedSilence = 4.0
    /// 比 `ClientUtteranceTracker.Config.finalizeTimeout`（3 秒）短：留出硬截兜底的时间。
    static let settleTimeout = 2.0

    private static func seconds(_ time: CMTime) -> Double {
        time.isValid && time.isNumeric ? time.seconds : 0
    }

    static func describe(_ error: Error) -> String {
        let ns = error as NSError
        return "\(ns.localizedDescription)（\(ns.domain) \(ns.code)）"
    }

    /// 要上设置页那一行的出错原因（2026-11-29）：只给系统那句说明；domain / code 进日志。
    static func reason(_ error: Error, _ step: String) -> String {
        AppLog.warn("本机识别：\(step)出错：\(describe(error))")
        return (error as NSError).localizedDescription
    }
}
#endif
