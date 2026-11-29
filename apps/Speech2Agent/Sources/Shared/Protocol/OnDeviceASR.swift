// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 手机本机识别（2026-10-20）：用哪条识别路、本机那条现在什么状态、为什么退回火山。
//
// 纯判断，只 import Foundation（单测直接编进来）。真正跑识别的是
// `Audio/SpeechRecognizerProvider.swift`（iOS 26 的 SpeechAnalyzer），这里不碰它。
// 决策记录：`docs/2026-10-20-手机本机识别.md`。

/// 设置页「识别：手机本机 / 火山（Mac）」。
enum RecognitionChoice: String, CaseIterable, Sendable {
    /// iOS 26 的 SpeechAnalyzer + SpeechTranscriber，在手机上识别，手机只送字。默认。
    case onDevice = "on_device"
    /// 老路：手机送音频，Mac 上的网关做门控、交给火山识别。
    case volcano

    var label: String {
        switch self {
        case .onDevice: return String(localized: "手机本机")
        case .volcano: return String(localized: "火山（Mac）")
        }
    }

    static let `default`: RecognitionChoice = .onDevice
}

/// 本机识别用不了 / 不用了的原因。设置页那一行「不可用，已改用火山：<原因>」写的就是它。
enum OnDeviceFallback: Equatable, Sendable {
    /// 系统低于 iOS 26（SpeechAnalyzer 是 iOS 26 才有的）。
    case systemTooOld
    /// `SpeechTranscriber.isAvailable` 是假：这台设备跑不了系统的识别模型。
    case deviceUnsupported
    /// `SpeechTranscriber.supportedLocales` 里没有 zh-CN。
    case localeUnsupported
    /// 中文模型装不上（下载失败、空间不够、系统不让占这个语言的名额……）。
    case assetsUnavailable(String)
    /// 识别引擎跑着跑着出错了（这一次启动里不再用，设置页可以点「重试」）。
    case engineFailed(String)
    /// Mac 上的网关是旧版本，不认 `client_asr`。
    case gatewayTooOld
    /// Mac App：一直用火山（本机识别只做了 iPhone）。
    case notOnThisPlatform

    var reason: String {
        switch self {
        case .systemTooOld: return String(localized: "系统低于 iOS 26")
        case .deviceUnsupported: return String(localized: "这台设备不支持系统的本机识别")
        case .localeUnsupported:
            return VoiceLanguageHint.current == .en
                ? String(localized: "系统的本机识别不支持英文（en-US）")
                : String(localized: "系统的本机识别不支持中文（zh-CN）")
        case .assetsUnavailable(let why):
            return VoiceLanguageHint.current == .en
                ? String(localized: "英文模型装不上：\(why)")
                : String(localized: "中文模型装不上：\(why)")
        case .engineFailed(let why): return String(localized: "识别引擎出错：\(why)")
        case .gatewayTooOld: return String(localized: "Mac 上的网关是旧版本，不认本机识别（重启网关）")
        case .notOnThisPlatform: return String(localized: "Mac 上只用火山")
        }
    }

    /// 设置页给不给「重试」按钮：装模型、引擎出错是可能自己好的；系统版本、设备、语言不会。
    var retryable: Bool {
        switch self {
        case .assetsUnavailable, .engineFailed: return true
        case .systemTooOld, .deviceUnsupported, .localeUnsupported, .gatewayTooOld, .notOnThisPlatform:
            return false
        }
    }
}

/// 本机识别这台引擎此刻的状态（和网关认不认无关，那一半见 `RecognitionRoute`）。
enum OnDeviceASRStatus: Equatable, Sendable {
    /// 还没查过（App 刚起来 / 设置成了火山）。
    case idle
    /// 在查系统支不支持、模型装没装。
    case checking
    /// 在下中文模型。`fraction` 是 0…1，系统不给进度时是 nil。
    case downloading(fraction: Double?)
    /// 模型在、识别器起好了。
    case ready
    /// 用不了。
    case unavailable(OnDeviceFallback)

    var isReady: Bool { self == .ready }

    var fallback: OnDeviceFallback? {
        if case .unavailable(let why) = self { return why }
        return nil
    }
}

/// 这一刻真正走哪条识别路。
enum RecognitionRoute: Equatable, Sendable {
    case onDevice
    /// 走火山。`reason` 是「为什么没用本机」（用户自己选了火山时是 nil）。
    case volcano(reason: String?)

    var isOnDevice: Bool { self == .onDevice }
}

/// 识别路的选择和设置页那一行字。规则（用户拍板的默认）：
///
/// - 选了「火山」：就走火山。
/// - 选了「手机本机」（默认）：引擎就绪 **并且** 网关认 `client_asr` 才走本机；
///   否则自动走火山，设置页写明原因。网关还没表态（刚连上、老网关不发 `capabilities`）
///   时**不切**：宁可多走一会儿火山，也不让音频哪边都没去。
enum RecognitionSelector {
    static func route(
        choice: RecognitionChoice,
        status: OnDeviceASRStatus,
        gatewaySupportsClientASR: Bool?
    ) -> RecognitionRoute {
        guard choice == .onDevice else { return .volcano(reason: nil) }
        switch status {
        case .ready:
            switch gatewaySupportsClientASR {
            case true?: return .onDevice
            case false?: return .volcano(reason: OnDeviceFallback.gatewayTooOld.reason)
            case nil: return .volcano(reason: String(localized: "还没连上 Mac 的网关"))
            }
        case .unavailable(let why):
            return .volcano(reason: why.reason)
        case .idle, .checking:
            return .volcano(reason: String(localized: "本机识别还在准备"))
        case .downloading:
            return .volcano(reason: VoiceLanguageHint.current == .en
                ? String(localized: "英文模型还在下载") : String(localized: "中文模型还在下载"))
        }
    }

    /// `hello.asr` 带不带 `client`：引擎就绪、用户选的是本机就带。网关认不认由它回的
    /// `asr_mode` 说了算（老网关不回 = 照旧送音频）。
    static func asksForClientASR(choice: RecognitionChoice, status: OnDeviceASRStatus) -> Bool {
        choice == .onDevice && status.isReady
    }

    /// 设置页「识别」下面那一行。`active` = 这条连接此刻真的在用本机识别（网关回了
    /// `asr_mode client`）。
    static func statusLine(
        choice: RecognitionChoice,
        status: OnDeviceASRStatus,
        gatewaySupportsClientASR: Bool?,
        active: Bool
    ) -> String {
        guard choice == .onDevice else { return String(localized: "用火山识别（音频送到 Mac）") }
        switch status {
        case .idle, .checking:
            return String(localized: "正在检查本机识别…")
        case .downloading(let fraction):
            let english = VoiceLanguageHint.current == .en
            if let fraction {
                let percent = Int((max(0, min(1, fraction)) * 100).rounded())
                return english
                    ? String(localized: "正在下载英文模型 \(percent)%")
                    : String(localized: "正在下载中文模型 \(percent)%")
            }
            return english ? String(localized: "正在下载英文模型…") : String(localized: "正在下载中文模型…")
        case .ready:
            if active { return String(localized: "本机识别就绪") }
            switch gatewaySupportsClientASR {
            case false?: return String(localized: "不可用，已改用火山：\(OnDeviceFallback.gatewayTooOld.reason)")
            case true?, nil: return String(localized: "本机识别就绪（等连上网关就切过去）")
            }
        case .unavailable(let why):
            return String(localized: "不可用，已改用火山：\(why.reason)")
        }
    }
}

/// 网关能力里的「认手机本机识别」（`ws_server.CLIENT_ASR`）。
enum GatewayASRCapability {
    static let clientASR = "client_asr"

    /// nil = 网关还没报过能力（老网关握手后不发 `capabilities` 帧）。
    static func supports(_ capabilities: Set<String>?) -> Bool? {
        guard let capabilities else { return nil }
        return capabilities.contains(clientASR)
    }
}

/// 一把锁加一个布尔：音频线程读、主线程写（「这一帧要不要送到网关」）。
final class LockedFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Bool

    init(_ value: Bool = false) { self.value = value }

    var isOn: Bool {
        lock.lock()
        defer { lock.unlock() }
        return value
    }

    func set(_ on: Bool) {
        lock.lock()
        value = on
        lock.unlock()
    }
}

/// 给识别器的「中文 + 写代码」常用词（`AnalysisContext.contextualStrings`）。
///
/// **SDK 里只有 `AnalysisContext.contextualStrings` 这一个口子**（iOS 26.5 SDK，
/// `Speech.swiftinterface` 核过）：`SpeechTranscriber` 没有自定义语言模型的选项（那是
/// `DictationTranscriber.ContentHint.customizedLanguage` 才有），第三方文章说
/// SpeechTranscriber 不吃 contextualStrings。照样设上——不认也没坏处，认了就是白赚。
enum CodingVocabulary {
    static let terms: [String] = [
        "Claude", "Claude Code", "Codex", "agent",
        "git", "commit", "push", "pull", "rebase", "merge", "branch", "diff", "PR", "pull request",
        "README", "pytest", "npm", "pip", "Xcode", "Swift", "Python", "TypeScript", "JSON",
        "API", "bug", "issue", "log", "测试", "提交", "回滚", "重构", "部署",
    ]

    /// 这门语言用的词表（2026-11-28）：英文去掉中文那几个词。
    static func terms(for language: AppLanguage) -> [String] {
        switch language {
        case .zh: return terms
        case .en: return terms.filter { !LocalSpeechVoice.containsHan($0) }
        }
    }
}
