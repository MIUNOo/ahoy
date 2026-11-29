// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import Foundation

/// 终端里每条文字右边那个小喇叭：点一下把这句读出来，再点一下停（M7）。
///
/// **为什么用系统自带的 `AVSpeechSynthesizer`，而不是走服务端的火山 TTS**：
/// 这个按钮的用途是「刚才那句没听清，补看一眼顺便补听一遍」——它要的是
/// **即点即出**。走服务端的话要加一条 WS 协议（"念这段给我听"）、要等一次
/// TTS 往返（首包几百毫秒起步）、断网时直接失效、每点一次都在花钱。本地合成
/// 三样全免：离线可用、零成本、按下就响。
///
/// **代价写在这儿，别以后当成 bug 来修**：本地音色和火山 TTS 明显不同，
/// 同一句话用两个按钮听会是两个人在说。这是刻意的取舍——这个按钮不是"重播
/// 刚才那段音频"，是"把这行字读出来"。真要音色一致，那是另一个功能
/// （服务端缓存播报音频 + 一条重放协议），不在这一版里。
///
/// **和 `AudioIO` 共存的规矩**：
///
/// - 绝不碰 `AudioIO` 那条会话的 category / mode / `setActive` / override ——
///   这个 App 里 `AudioIO` 是它的唯一 owner（见那边的文件头）。
/// - **iOS 上用一条完全独立的会话**（见 `LocalSpeechSessionPolicy`）。以前
///   这里用的是默认的 `usesApplicationAudioSession = true`（"跟着 App 现有
///   会话走"），理由是听起来最省事；真机验收推翻了这个假设——那条会话上
///   正跑着一个在收/在播的 `AVAudioEngine`，本地朗读一开口就是
///   `IPCAUClient: can't connect to server (-66748)`，一个字都读不出来。
///   独立会话之后两条路各用各的 IO，互不相干。
/// - 绝不停引擎。本地合成走的是它自己的输出路径，和 `AVAudioEngine` 无关。
/// - **服务端一开口就先把本地合成停掉**（`AppModel` 在 `say_start` 和
///   「按住说话」两处调 `stop()`）：两个声音叠在同一个扬声器上是灾难，
///   两句都听不清。
///
/// macOS 上一样能用 —— `AVSpeechSynthesizer` 两端都有，而且不需要麦克风
/// 权限，所以这是这一版里唯一能在本机真验到底的出声路径。
@MainActor
final class LocalSpeech: NSObject, ObservableObject {
    /// 正在念的那一行的 id。`nil` = 没在念。视图靠它画高亮/换图标。
    @Published private(set) var speakingID: String?

    /// 纯状态机在 `AudioPolicy.swift` 里，能被单测钉住（合成器本身在 CI 上
    /// 出不了声）。这里只负责把意图翻成对 `AVSpeechSynthesizer` 的调用。
    private var state = LocalSpeechState() {
        didSet { speakingID = state.speakingID }
    }

    private let synthesizer = AVSpeechSynthesizer()

    /// 念哪门语言（2026-11-28）：跟着 App 的语音语言走。不指定的话系统会按 App 的首选语言猜，
    /// 中英混排的行上经常猜成英文，读出来是一串字母——所以中文照旧钉 zh-CN；英文时
    /// 带汉字的行仍用 zh-CN（`LocalSpeechVoice.languageCode`）。
    var language: AppLanguage = .zh

    override init() {
        super.init()
        synthesizer.delegate = self
        #if os(iOS)
        // 见 `LocalSpeechSessionPolicy`：这条会话必须和 `AudioIO` 那条完全
        // 独立，否则在真机上一开口就是 `IPCAUClient: can't connect to
        // server (-66748)`，一个字都读不出来。
        synthesizer.usesApplicationAudioSession = !LocalSpeechSessionPolicy.usesIndependentAudioSession
        #endif
    }

    /// 诊断用：确认这台合成器真的按 `LocalSpeechSessionPolicy` 配好了。
    /// **没有接进单测**——这个文件 `import AVFoundation`，测试目标只编不碰
    /// 硬件的 `AudioPolicy.swift`（见那边 `LocalSpeechSessionPolicyTests` 上
    /// 的说明）。真机/模拟器上排查时可以在调用处断言或打日志核对这个值。
    /// 只读，别的地方不该有理由去改它。
    var usesIndependentAudioSession: Bool {
        #if os(iOS)
        !synthesizer.usesApplicationAudioSession
        #else
        // macOS 没有 AVAudioSession，这个开关在那边不存在，恒为「独立」。
        true
        #endif
    }

    func isSpeaking(_ id: String) -> Bool { state.isSpeaking(id) }

    /// 点一下喇叭。同一条再点 = 停；点另一条 = 停掉这条、念那条。
    func toggle(id: String, text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        switch state.toggle(id: id) {
        case .stop:
            halt()
            AppLog.info("本地朗读停止 \(id)")
        case .speak(let target):
            // 切换到另一条时，先把上一条掐干净再开新的。`.immediate` 而不是
            // `.word`：用户点的是"换一条"，等上一条把当前这个词念完会让两条
            // 的开头叠在一起。
            halt()
            let utterance = AVSpeechUtterance(string: trimmed)
            let voiceLanguage = LocalSpeechVoice.languageCode(for: trimmed, appLanguage: language)
            utterance.voice = AVSpeechSynthesisVoice(language: voiceLanguage)
            // id 借道 `AVSpeechUtterance` 带到回调里：`didFinish` 只给
            // utterance，不给我们自己的行号，不带的话回调认不出是哪一条念完了。
            utteranceIDs[ObjectIdentifier(utterance)] = target
            synthesizer.speak(utterance)
            AppLog.info("本地朗读开始 \(target)（\(trimmed.count) 字，\(voiceLanguage)）")
        case .nothing:
            break
        }
    }

    /// 外部要求闭嘴：服务端开始播报、用户按住说话。幂等。
    func stop() {
        guard case .stop = state.stop() else { return }
        halt()
        AppLog.info("本地朗读让路（服务端要出声 / 用户要说话）")
    }

    private func halt() {
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
    }

    /// utterance → 行 id。`AVSpeechUtterance` 不是 `Hashable`，用对象身份做键。
    private var utteranceIDs: [ObjectIdentifier: String] = [:]

    fileprivate func finished(_ utterance: AVSpeechUtterance) {
        guard let id = utteranceIDs.removeValue(forKey: ObjectIdentifier(utterance)) else { return }
        state.didFinish(id: id)
    }
}

extension LocalSpeech: AVSpeechSynthesizerDelegate {
    /// 念完了。**回调不保证在主线程**，而它改的是 `@Published` ——
    /// 不跳主线程的话 SwiftUI 会在后台线程收到 `objectWillChange`，
    /// 运行时紫色警告起步、偶发崩溃收尾（M7 通知点开那次崩溃就是这个形状）。
    nonisolated func speechSynthesizer(
        _ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance
    ) {
        MainThread.run { self.finished(utterance) }
    }

    /// 被 `stopSpeaking` 掐掉的那一条。状态在 `toggle`/`stop` 里已经改过了，
    /// 这里只把 id 表清干净，别让它无限长。
    nonisolated func speechSynthesizer(
        _ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance
    ) {
        MainThread.run { self.finished(utterance) }
    }
}
