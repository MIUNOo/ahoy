// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 手机本机播报（2026-10-21）：走哪条播报路、手机上用哪个合成器、为什么退回去。
//
// 纯判断，只 import Foundation（单测直接编进来）。真正合成的是
// `Audio/SpeechSynthesizerProvider.swift`（系统语音 `AVSpeechSynthesizer.write`、火山直连），
// 串起来的是 `Audio/ClientSpeech.swift`。决策记录：`docs/2026-10-21-手机本机播报.md`。

/// 设置页「播报：手机本机 / 火山（Mac）」。
enum SpeechOutputChoice: String, CaseIterable, Sendable {
    /// 手机自己合成、自己播：网关只送字（`say` 帧）。默认（网关认 `client_tts` 时）。
    case onDevice = "on_device"
    /// 老路：Mac 上的网关调火山合成，推 8k PCM 下来。
    case mac

    var label: String {
        switch self {
        case .onDevice: return String(localized: "手机本机")
        case .mac: return String(localized: "火山（Mac）")
        }
    }

    static let `default`: SpeechOutputChoice = .onDevice
}

/// 「手机本机」里用哪个合成器。
enum SpeechEngineChoice: String, CaseIterable, Sendable {
    /// iOS 系统语音（`AVSpeechSynthesizer`）：免费、离线。默认。
    case system
    /// 火山（豆包语音合成 2.0），手机拿用户自己填的 key 直连。花的是用户自己的钱。
    case volcano

    var label: String {
        switch self {
        case .system: return String(localized: "系统语音")
        case .volcano: return String(localized: "火山（手机直连）")
        }
    }

    static let `default`: SpeechEngineChoice = .system
}

/// 这一句（或这一整条路）没用上想用的那个、退回去的原因。设置页那一行、`say_ack.fallback`、
/// 日志写的都是它的 `reason`。
enum SpeechFallback: Equatable, Sendable {
    // ── 整条路退回火山（Mac）──
    /// Mac 上的网关是旧版本，不认 `client_tts`。
    case gatewayTooOld
    /// Mac App：一直让网关合成（本机播报只做了 iPhone）。
    case notOnThisPlatform
    /// 系统里一个中文语音都没有（几乎不会发生：zh-CN 至少有一个 compact 的）。
    case noChineseVoice
    // ── 这一句退回系统语音 ──
    /// 选了火山直连，但没填 App ID / Access Token。
    case cloudNoKey
    /// 火山直连出错（连不上、鉴权不过、额度用完、服务端报错……）。
    case cloudFailed(String)
    /// 火山直连首包超时。
    case cloudTimeout
    /// 今天手机直连云端的字数到了自己设的上限。
    case cloudCapReached(Int)

    var reason: String {
        switch self {
        case .gatewayTooOld: return String(localized: "Mac 上的网关是旧版本，不认本机播报（重启网关）")
        case .notOnThisPlatform: return String(localized: "Mac 上只用网关合成")
        case .noChineseVoice:
            return VoiceLanguageHint.current == .en
                ? String(localized: "系统里没有英文语音") : String(localized: "系统里没有中文语音")
        case .cloudNoKey: return String(localized: "没填火山的 App ID / Access Token")
        case .cloudFailed(let why): return String(localized: "火山直连出错：\(why)")
        case .cloudTimeout: return String(localized: "火山直连首包超时")
        case .cloudCapReached(let cap): return String(localized: "今天火山直连已经用到上限 \(String(cap)) 字")
        }
    }
}

/// 这一刻真正走哪条播报路。
enum SpeechOutputRoute: Equatable, Sendable {
    case onDevice
    /// 网关合成（火山，Mac）。`reason` = 为什么没用本机（用户自己选了 Mac 时是 nil）。
    case mac(reason: String?)

    var isOnDevice: Bool { self == .onDevice }
}

/// 播报路的选择和设置页那一行字（和识别那一套 `RecognitionSelector` 同一个写法）。
///
/// - 选了「火山（Mac）」：网关合成。
/// - 选了「手机本机」（默认）：网关认 `client_tts` **并且**确认了（`tts_mode client`）才走本机；
///   网关还没表态时**不切**——宁可多听一会儿网关合成的，也不让一句话两边都不念。
enum SpeechOutputSelector {
    static func route(
        choice: SpeechOutputChoice,
        isPhone: Bool,
        hasChineseVoice: Bool,
        gatewaySupportsClientTTS: Bool?
    ) -> SpeechOutputRoute {
        guard choice == .onDevice else { return .mac(reason: nil) }
        guard isPhone else { return .mac(reason: SpeechFallback.notOnThisPlatform.reason) }
        guard hasChineseVoice else { return .mac(reason: SpeechFallback.noChineseVoice.reason) }
        switch gatewaySupportsClientTTS {
        case true?: return .onDevice
        case false?: return .mac(reason: SpeechFallback.gatewayTooOld.reason)
        case nil: return .mac(reason: String(localized: "还没连上 Mac 的网关"))
        }
    }

    /// `hello.tts` 带不带 `client`：iPhone、用户选了本机、有中文语音就带。网关认不认由它回的
    /// `tts_mode` 说了算（老网关不回 = 照旧收下行音频）。
    static func asksForClientTTS(choice: SpeechOutputChoice, isPhone: Bool, hasChineseVoice: Bool) -> Bool {
        choice == .onDevice && isPhone && hasChineseVoice
    }

    /// 设置页「播报」下面那一行。`active` = 这条连接此刻真的在用本机播报（网关回了
    /// `tts_mode client`）；`lastFallback` = 最近一句没用上火山直连的原因（只在选了火山直连时有）。
    static func statusLine(
        choice: SpeechOutputChoice,
        engine: SpeechEngineChoice,
        isPhone: Bool,
        hasChineseVoice: Bool,
        gatewaySupportsClientTTS: Bool?,
        active: Bool,
        hasCloudKey: Bool,
        lastFallback: SpeechFallback?
    ) -> String {
        guard choice == .onDevice else { return String(localized: "用 Mac 上的网关合成（火山）") }
        guard isPhone else { return String(localized: "不可用，已改用网关合成：\(SpeechFallback.notOnThisPlatform.reason)") }
        guard hasChineseVoice else { return String(localized: "不可用，已改用网关合成：\(SpeechFallback.noChineseVoice.reason)") }
        if !active {
            switch gatewaySupportsClientTTS {
            case false?: return String(localized: "不可用，已改用网关合成：\(SpeechFallback.gatewayTooOld.reason)")
            case true?, nil: return String(localized: "本机播报就绪（等连上网关就切过去）")
            }
        }
        switch engine {
        case .system:
            return String(localized: "本机播报就绪：系统语音")
        case .volcano:
            guard hasCloudKey else { return String(localized: "本机播报就绪：系统语音（\(SpeechFallback.cloudNoKey.reason)）") }
            if let lastFallback { return String(localized: "火山直连没用上，这句改用系统语音：\(lastFallback.reason)") }
            return String(localized: "本机播报就绪：火山（手机直连）")
        }
    }
}

/// 网关能力里的「认手机本机播报」（`ws_server.CLIENT_TTS`）。
enum GatewayTTSCapability {
    static let clientTTS = "client_tts"

    /// nil = 网关还没报过能力（老网关握手后不发 `capabilities` 帧）。
    static func supports(_ capabilities: Set<String>?) -> Bool? {
        guard let capabilities else { return nil }
        return capabilities.contains(clientTTS)
    }
}

/// 一句话用哪个合成器（系统 / 云端），以及为什么没用云端。
enum SpeechProviderPlan: Equatable, Sendable {
    case system(fallback: SpeechFallback?)
    case cloud

    var usesCloud: Bool { self == .cloud }
}

enum SpeechProviderPlanner {
    /// 选了火山直连：有 key、今天的上限还够这一句，才用云端；否则这一句用系统语音。
    static func plan(engine: SpeechEngineChoice, hasCloudKey: Bool, cap: DailyCharCap, chars: Int) -> SpeechProviderPlan {
        guard engine == .volcano else { return .system(fallback: nil) }
        guard hasCloudKey else { return .system(fallback: .cloudNoKey) }
        guard cap.allows(chars) else { return .system(fallback: .cloudCapReached(cap.limit)) }
        return .cloud
    }
}

/// 手机直连云端的每日字数上限（用户在设置里填，0 = 不设上限）。按本地自然日记，跨天清零。
///
/// 和网关 `UsageLedger.would_exceed_tts` 同一个口径：**一句话要么整句用云端、要么整句用系统**，
/// 不拆；这一句会让今天的用量超过上限，就这一句用系统语音。
struct DailyCharCap: Equatable, Sendable, Codable {
    /// 0 = 不设上限。
    var limit: Int
    /// 记账的那一天（`yyyy-MM-dd`，本地时区）。
    private(set) var day: String
    private(set) var used: Int

    init(limit: Int, day: String, used: Int = 0) {
        self.limit = max(0, limit)
        self.day = day
        self.used = max(0, used)
    }

    static func dayKey(_ date: Date, calendar: Calendar = .current) -> String {
        let parts = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", parts.year ?? 0, parts.month ?? 0, parts.day ?? 0)
    }

    /// 换天了就清零。
    mutating func roll(to today: String) {
        guard today != day else { return }
        day = today
        used = 0
    }

    func allows(_ chars: Int) -> Bool {
        limit == 0 || used + max(0, chars) <= limit
    }

    var remaining: Int? { limit == 0 ? nil : max(0, limit - used) }

    mutating func add(_ chars: Int) { used += max(0, chars) }
}

/// 一个系统语音的样子（`AVSpeechSynthesisVoice` 的纯数据版，好排序、好单测）。
struct SystemVoiceInfo: Equatable, Sendable, Identifiable {
    enum Quality: Int, Comparable, Sendable {
        case standard = 1
        case enhanced = 2
        case premium = 3

        static func < (a: Quality, b: Quality) -> Bool { a.rawValue < b.rawValue }

        var label: String {
            switch self {
            case .standard: return String(localized: "标准")
            case .enhanced: return String(localized: "增强")
            case .premium: return String(localized: "高级")
            }
        }
    }

    let id: String
    let name: String
    let language: String
    let quality: Quality

    /// 设置页语音列表那一行：「婷婷 · 增强」。
    var label: String { "\(name) · \(quality.label)" }
}

enum SystemVoicePicker {
    /// 中文普通话（zh-CN）的语音，按质量从高到低、同质量按名字排。
    static func chineseVoices(_ all: [SystemVoiceInfo]) -> [SystemVoiceInfo] {
        voices(all, language: .zh)
    }

    /// 这门语言的语音（2026-11-28）：中文只要 zh-CN；英文要所有 en-*（en-US 排最前，
    /// 再按质量、名字），设置页的列表就是它。
    static func voices(_ all: [SystemVoiceInfo], language: AppLanguage) -> [SystemVoiceInfo] {
        let wanted = language.speechLocaleID.lowercased()
        func code(_ v: SystemVoiceInfo) -> String { v.language.replacingOccurrences(of: "_", with: "-").lowercased() }
        switch language {
        case .zh:
            return all.filter { code($0) == wanted }
                .sorted { $0.quality != $1.quality ? $0.quality > $1.quality : $0.name < $1.name }
        case .en:
            return all.filter { code($0) == "en" || code($0).hasPrefix("en-") }
                .sorted { a, b in
                    let aUS = code(a) == wanted, bUS = code(b) == wanted
                    if aUS != bUS { return aUS }
                    return a.quality != b.quality ? a.quality > b.quality : a.name < b.name
                }
        }
    }

    /// 用哪个：用户在设置里选过、并且还装着就用它；否则挑质量最高的（高级 > 增强 > 标准）。
    /// eloquence 那一族（Eddy / Flo / Grandma……，iOS 的「趣味」语音）质量同为标准时排在
    /// 普通的 Tingting 后面——它们念中文很怪。英文另外还有 macOS 的「新奇」语音
    /// （`speech.synthesis.voice.*`：Bells、Zarvox……），一样往后排；en-US 优先于别的口音。
    static func pick(_ all: [SystemVoiceInfo], preferred: String?, language: AppLanguage = .zh) -> SystemVoiceInfo? {
        let voices = voices(all, language: language)
        if let preferred, let chosen = voices.first(where: { $0.id == preferred }) { return chosen }
        let us = language.speechLocaleID.lowercased()
        return voices.min { a, b in
            if language == .en {
                let aUS = a.language.replacingOccurrences(of: "_", with: "-").lowercased() == us
                let bUS = b.language.replacingOccurrences(of: "_", with: "-").lowercased() == us
                if aUS != bUS { return aUS }
            }
            if a.quality != b.quality { return a.quality > b.quality }
            let aFun = isNovelty(a), bFun = isNovelty(b)
            if aFun != bFun { return !aFun }
            return a.name < b.name
        }
    }

    /// 只有标准质量的：设置页提示去系统里下载「增强 / 高级」语音。
    static func onlyStandard(_ all: [SystemVoiceInfo], language: AppLanguage = .zh) -> Bool {
        let voices = voices(all, language: language)
        return !voices.isEmpty && voices.allSatisfy { $0.quality == .standard }
    }

    private static func isNovelty(_ v: SystemVoiceInfo) -> Bool {
        v.id.contains(".eloquence.") || v.id.contains("speech.synthesis.voice.")
    }
}

/// 设置页语速滑块 ↔ `AVSpeechUtterance.rate`（0…1，系统默认 0.5）↔ 火山 `speech_rate`（-50…100）。
enum SpeechRateMapping {
    /// 滑块范围：0.5 倍到 2 倍。1 = 系统默认语速。
    static let range: ClosedRange<Double> = 0.5...2.0
    static let `default`: Double = 1.0

    /// 倍速 → `AVSpeechUtterance.rate`。系统的 rate 不是线性倍速：0.5 是默认，往上走得快。
    /// 这里用分段线性：0.5x → 0.35，1x → 0.5，2x → 0.65（Mac 实测 0.6 已经快了 1.6 倍）。
    static func systemRate(_ multiplier: Double) -> Float {
        let m = min(max(multiplier, range.lowerBound), range.upperBound)
        if m <= 1 { return Float(0.35 + (m - 0.5) / 0.5 * 0.15) }
        return Float(0.5 + (m - 1) / 1 * 0.15)
    }

    /// 倍速 → 火山 `audio_params.speech_rate`（-50 = 0.5 倍，0 = 正常，100 = 2 倍）。
    static func volcanoRate(_ multiplier: Double) -> Int {
        // 两段正好是同一条直线：0.5 倍 → -50、1 倍 → 0、2 倍 → 100。
        let m = min(max(multiplier, range.lowerBound), range.upperBound)
        return Int(((m - 1) * 100).rounded())
    }

    static func label(_ multiplier: Double) -> String {
        String(format: String(localized: "%.1f 倍"), multiplier)
    }
}

/// 一句播报的延迟账：收到 `say` → 第一块音频交给播放引擎（`firstAudioMs`）。
struct SpeechLatencyStats: Equatable, Sendable {
    private(set) var samples: [String: [Int]] = [:]

    mutating func add(provider: String, firstAudioMs: Int) {
        samples[provider, default: []].append(firstAudioMs)
    }

    mutating func reset() { samples.removeAll() }
    var isEmpty: Bool { samples.isEmpty }

    /// 挂断 / 退出会话页时那一行：「本机播报延迟汇总：系统语音 5 句 首包 p50 40 / p90 300 毫秒；…」。
    var summary: String {
        let parts = samples.keys.sorted().map { provider -> String in
            let values = samples[provider] ?? []
            let p50 = LatencyStats.percentile(values, 50).map(String.init) ?? "-"
            let p90 = LatencyStats.percentile(values, 90).map(String.init) ?? "-"
            return "\(provider) \(values.count) 句 首包 p50 \(p50) / p90 \(p90) 毫秒"
        }
        return "本机播报延迟汇总：" + parts.joined(separator: "；")
    }
}
