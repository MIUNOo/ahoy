// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// App 的语言（2026-11-28，英文支持）：界面字、手机本机识别 / 播报的语种、报给网关的 `lang`
// 三样跟着同一个值走。协议见 `docs/2026-11-28-英文支持.md`。
//
// 纯判断，只 import Foundation（单测直接编进来）。
//
// **界面字的约定**（`Resources/Localizable.xcstrings`，源语言 zh-Hans）：
//
// - **中文原文就是键**。SwiftUI 的 `Text("…")` / `Button("…")` / `Label("…")` 本来就按
//   `LocalizedStringKey` 查表；不在视图里拼的字（横幅、状态行、错误说明……）写
//   `String(localized: "…")`。插值照写（`"第 \(n) 步"`），表里的键是 `第 %lld 步`。
// - 不翻：日志（`AppLog`）、注释、协议字面量、拿来比较的串（比如 `ServerFrame` 认网关
//   「握手…」那句）。
// - 单测 bundle 不带字符串表，`String(localized:)` 在单测里原样返回中文键——老测试断言
//   中文照旧成立；表的完整性另有 `LocalizationCatalogTests` 直接读 .xcstrings 查。
// - 加了新字：编一次（Xcode 会把键同步进表），在表里补上英文。

/// 界面 / 语音用哪门语言。只有两种：中文、英文（别的系统语言一律英文）。
enum AppLanguage: String, CaseIterable, Sendable {
    case zh
    case en

    /// 报给网关的值（`hello.lang` / `set_language`）。
    var wire: String { rawValue }

    /// 手机本机识别 / 播报用的语种（`SpeechTranscriber`、`AVSpeechSynthesisVoice`）。
    var speechLocaleID: String {
        switch self {
        case .zh: return "zh-CN"
        case .en: return "en-US"
        }
    }

    var speechLocale: Locale { Locale(identifier: speechLocaleID) }

    /// 日期、数字的格式（「11月28日 14:05」/「Nov 28, 14:05」）。
    var formattingLocale: Locale {
        switch self {
        case .zh: return Locale(identifier: "zh_CN")
        case .en: return Locale(identifier: "en_US")
        }
    }

    /// 系统 / bundle 给的语言代码 → 我们的两种。`zh` 开头（zh-Hans、zh-Hant、zh_CN……）是中文，
    /// 别的一律英文（和网关 `normalize_lang` 反过来：那边默认中文，因为老 App 不报）。
    static func from(localization: String?) -> AppLanguage {
        guard let code = localization?.lowercased(), !code.isEmpty else { return .zh }
        return code.hasPrefix("zh") ? .zh : .en
    }

    /// 网关回的 `language.lang`：认 `en` / `en-US` / `EN_gb`，别的都是中文（和网关同一条规矩）。
    static func fromWire(_ value: String?) -> AppLanguage {
        guard let value = value?.lowercased(), value == "en" || value.hasPrefix("en-") || value.hasPrefix("en_") else {
            return .zh
        }
        return .en
    }

    /// 这次启动界面实际用的语言 = 字符串表这次查的是哪一份。
    ///
    /// `bundleLocalizations` 里没有我们的两份（单测 bundle、没带字符串表的产物）时是中文：
    /// 那时 `String(localized:)` 原样返回中文键，语言就该跟着说中文。
    static func resolved(preferredLocalization: String?, bundleLocalizations: [String]) -> AppLanguage {
        let ours = bundleLocalizations.contains { $0.lowercased().hasPrefix("zh") }
            && bundleLocalizations.contains { $0.lowercased().hasPrefix("en") }
        guard ours else { return .zh }
        return from(localization: preferredLocalization)
    }

    /// 界面这次启动用的语言（启动时定下，改「语言」设置要重开 App 才换界面字）。
    static let ui: AppLanguage = resolved(
        preferredLocalization: Bundle.main.preferredLocalizations.first,
        bundleLocalizations: Bundle.main.localizations
    )
}

/// 把几句各自查过表的话接成一段（2026-12-12，英文走查）。中文句子之间不加空格（老样子，
/// 单测钉着的中文一字不变）；英文句子之间要一个空格——以前靠英文译文末尾留一个空格凑，
/// 漏一处就是「…Wi-Fi?It reconnects…」。译文首尾不许带空格（`LocalizationTests` 查）。
enum Sentences {
    static func join(_ parts: [String], language: AppLanguage = .ui) -> String {
        let kept = parts.filter { !$0.isEmpty }
        return kept.joined(separator: language == .en ? " " : "")
    }

    static func join(_ parts: String..., language: AppLanguage = .ui) -> String {
        join(parts, language: language)
    }
}

/// 语音此刻用的语言（识别 / 播报 / 网关）：纯函数文案（`OnDeviceFallback.reason` 一类）
/// 要说「中文模型」还是「英文模型」时看它。`AppModel` 在启动和换语言时写，默认 = 界面语言。
enum VoiceLanguageHint {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var stored: AppLanguage?

    static var current: AppLanguage {
        get { lock.lock(); defer { lock.unlock() }; return stored ?? AppLanguage.ui }
        set { lock.lock(); stored = newValue; lock.unlock() }
    }
}

/// 设置页「语言」：跟随系统 / 中文 / English。
enum AppLanguagePreference: String, CaseIterable, Sendable {
    case system
    case zh
    case en

    /// 语音（识别、播报、网关）此刻用哪门语言：选了就是它，跟随系统就是界面这次用的。
    func effective(ui: AppLanguage) -> AppLanguage {
        switch self {
        case .system: return ui
        case .zh: return .zh
        case .en: return .en
        }
    }

    /// 写进 `AppleLanguages` 的值（下次启动界面用它）；跟随系统 = 删掉这个键。
    var appleLanguages: [String]? {
        switch self {
        case .system: return nil
        case .zh: return ["zh-Hans"]
        case .en: return ["en"]
        }
    }

    static let `default`: AppLanguagePreference = .system
}

/// 网关能力里的「认英文」（`ws_server.LANG_EN_CAPABILITY`）和那条提示的 code。
enum GatewayLanguageCapability {
    static let langEN = "lang_en"
    /// `error {code}`：这门语言要手机本机识别 + 播报，而这条连接没全开（`ERROR_CODE_LANG_SPEECH`）。
    static let needsClientSpeechCode = "lang_needs_client_speech"

    /// nil = 网关还没报过能力。
    static func supports(_ capabilities: Set<String>?) -> Bool? {
        guard let capabilities else { return nil }
        return capabilities.contains(langEN)
    }

    /// 换了语言要不要发 `set_language`：只有网关明说认 `lang_en` 才发（老网关不认这一帧，
    /// 发了只会在它日志里多一行「不认识的帧」）。
    static func sendsSetLanguage(_ capabilities: Set<String>?) -> Bool {
        supports(capabilities) == true
    }
}

/// 「这台 Mac 没配云端语音」（2026-11-30）：网关 `error {code: cloud_speech_unavailable}`
/// （`ws_server.ERROR_CODE_CLOUD_SPEECH`，一条连接最多发一次）。
///
/// 和 `lang_needs_client_speech` 同一个摆法：橙色提示、不是红色故障。iPhone 上能用本机语音时带
/// 「开启本机语音」；这台手机用不了本机识别（系统低于 iOS 26、设备 / 语言不支持）、或者两样都已经
/// 选了本机，按钮帮不上，只留说明。Mac 上没有本机语音，只有说明。可以点「×」收起，这条连接里不再出现。
enum CloudSpeechNotice {
    static let code = "cloud_speech_unavailable"

    /// 网关没给话时的兜底（正常都会给，按连接的语言说）。
    static var fallbackMessage: String {
        String(localized: "这台 Mac 没有配置云端语音，网关这边听不了、也念不了，文字照常显示。")
    }

    /// 横幅上带不带「开启本机语音」。
    ///
    /// - `systemSupportsOnDevice`：系统够新（iOS 26 起才有本机识别）。
    /// - `status`：本机识别此刻的状态；明说「这台设备 / 这门语言用不了」就不给按钮。
    static func showsEnableButton(
        isPhone: Bool,
        systemSupportsOnDevice: Bool,
        status: OnDeviceASRStatus,
        recognition: RecognitionChoice,
        speechOutput: SpeechOutputChoice
    ) -> Bool {
        guard isPhone, systemSupportsOnDevice else { return false }
        switch status.fallback {
        case .systemTooOld?, .deviceUnsupported?, .localeUnsupported?, .notOnThisPlatform?:
            return false
        default:
            break
        }
        return recognition != .onDevice || speechOutput != .onDevice
    }
}

/// 终端那一行的小喇叭（`LocalSpeech`）念哪门语言（2026-11-28）。
enum LocalSpeechVoice {
    /// 中文 App：一律 zh-CN（老样子）。英文 App：这一行带汉字就用 zh-CN（agent 用中文回的话、
    /// 中文文件名），否则 en-US。
    static func languageCode(for text: String, appLanguage: AppLanguage) -> String {
        guard appLanguage == .en else { return AppLanguage.zh.speechLocaleID }
        return containsHan(text) ? AppLanguage.zh.speechLocaleID : AppLanguage.en.speechLocaleID
    }

    static func containsHan(_ text: String) -> Bool {
        text.unicodeScalars.contains { (0x4E00...0x9FFF).contains($0.value) || (0x3400...0x4DBF).contains($0.value) }
    }
}
