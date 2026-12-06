// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 英文支持（2026-11-28）：字符串表完整性、语言 → `lang` 的映射、`hello` / `set_language` 帧、
/// 识别 / 播报的语种选择。约定见 `Protocol/AppLanguage.swift` 文件头。
final class LocalizationTests: XCTestCase {
    // ── 字符串表 ──────────────────────────────────────

    private func catalog(_ name: String) throws -> [String: Any] {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources/Shared/Resources/\(name).xcstrings")
        let data = try Data(contentsOf: url)
        let root = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(root["sourceLanguage"] as? String, "zh-Hans")
        return try XCTUnwrap(root["strings"] as? [String: Any])
    }

    /// 一条英文的所有取值：单值，或复数变体里的每一支。
    private func englishValues(_ entry: [String: Any]) -> [String] {
        guard let en = (entry["localizations"] as? [String: Any])?["en"] as? [String: Any] else { return [] }
        if let unit = en["stringUnit"] as? [String: Any], let v = unit["value"] as? String { return [v] }
        let plural = (en["variations"] as? [String: Any])?["plural"] as? [String: Any] ?? [:]
        return plural.compactMap { (($0.value as? [String: Any])?["stringUnit"] as? [String: Any])?["value"] as? String }
    }

    private func specifiers(_ s: String) -> [String] {
        let re = try! NSRegularExpression(pattern: "%(?:\\d+\\$)?(?:\\.\\d+)?(?:lld|ld|d|@|f|%)")
        return re.matches(in: s, range: NSRange(s.startIndex..., in: s)).map {
            String(s[Range($0.range, in: s)!]).replacingOccurrences(of: "\\d+\\$", with: "", options: .regularExpression)
        }.sorted()
    }

    func testEveryUIKeyHasEnglish() throws {
        let strings = try catalog("Localizable")
        XCTAssertGreaterThan(strings.count, 600)
        for (key, value) in strings where !key.isEmpty {
            let entry = try XCTUnwrap(value as? [String: Any])
            let english = englishValues(entry)
            XCTAssertFalse(english.isEmpty, "缺英文：\(key)")
            for v in english { XCTAssertFalse(v.isEmpty, "英文是空的：\(key)") }
        }
    }

    func testEnglishKeepsTheFormatSpecifiers() throws {
        for (key, value) in try catalog("Localizable") {
            let entry = try XCTUnwrap(value as? [String: Any])
            let zh = ((entry["localizations"] as? [String: Any])?["zh-Hans"] as? [String: Any])
                .flatMap { ($0["stringUnit"] as? [String: Any])?["value"] as? String } ?? key
            for v in englishValues(entry) {
                XCTAssertEqual(specifiers(v), specifiers(zh), "占位符对不上：\(key) → \(v)")
            }
        }
    }

    /// 推送通知的文字是中继负载里的本地化键（`relay/src/core/payload.ts`），系统在 App 包的
    /// `Localizable.strings` 里按键查：两种语言都要有，而且是手动维护的键（编译时不会被当成没用的丢掉）。
    func testPushLocKeysHaveBothLanguages() throws {
        let strings = try catalog("Localizable")
        for key in ["PUSH_TITLE", "PUSH_BODY_RING", "PUSH_BODY_DONE", "PUSH_BODY_WAITING", "PUSH_BODY_MISSED", "PUSH_BODY_TEST"] {
            let entry = try XCTUnwrap(strings[key] as? [String: Any], "缺 \(key)")
            XCTAssertEqual(entry["extractionState"] as? String, "manual", key)
            let locs = try XCTUnwrap(entry["localizations"] as? [String: Any])
            for lang in ["zh-Hans", "en"] {
                let unit = ((locs[lang] as? [String: Any])?["stringUnit"] as? [String: Any])?["value"] as? String
                XCTAssertFalse((unit ?? "").isEmpty, "\(key) 缺 \(lang)")
            }
        }
        XCTAssertNotNil(strings["连不上你的 Mac。等它回来后打开 Ahoy 再听。"])
        XCTAssertNotNil(strings["你的 Mac 在找你，打开 Ahoy 接听。"])
    }

    func testInfoPlistDescriptionsHaveBothLanguages() throws {
        let strings = try catalog("InfoPlist")
        XCTAssertNotNil(strings["NSMicrophoneUsageDescription"])
        for (key, value) in strings {
            let locs = try XCTUnwrap((value as? [String: Any])?["localizations"] as? [String: Any])
            for lang in ["zh-Hans", "en"] {
                let unit = ((locs[lang] as? [String: Any])?["stringUnit"] as? [String: Any])?["value"] as? String
                XCTAssertFalse((unit ?? "").isEmpty, "\(key) 缺 \(lang)")
            }
        }
    }

    // ── 语言 → lang ──────────────────────────────────

    func testSystemLanguageMapsToWireLanguage() {
        XCTAssertEqual(AppLanguage.from(localization: "zh-Hans"), .zh)
        XCTAssertEqual(AppLanguage.from(localization: "zh-Hant-TW"), .zh)
        XCTAssertEqual(AppLanguage.from(localization: "en"), .en)
        XCTAssertEqual(AppLanguage.from(localization: "fr"), .en, "别的语言一律英文")
        XCTAssertEqual(AppLanguage.from(localization: nil), .zh)
        XCTAssertEqual(AppLanguage.zh.wire, "zh")
        XCTAssertEqual(AppLanguage.en.wire, "en")
        XCTAssertEqual(AppLanguage.fromWire("en-GB"), .en)
        XCTAssertEqual(AppLanguage.fromWire("zh"), .zh)
        XCTAssertEqual(AppLanguage.fromWire(nil), .zh)
    }

    func testBundleWithoutOurCatalogsSpeaksChinese() {
        XCTAssertEqual(AppLanguage.resolved(preferredLocalization: "en", bundleLocalizations: ["Base"]), .zh)
        XCTAssertEqual(AppLanguage.resolved(preferredLocalization: "en", bundleLocalizations: ["zh-Hans", "en"]), .en)
    }

    func testLanguagePreferenceOverride() {
        XCTAssertEqual(AppLanguagePreference.system.effective(ui: .en), .en)
        XCTAssertEqual(AppLanguagePreference.zh.effective(ui: .en), .zh)
        XCTAssertEqual(AppLanguagePreference.en.effective(ui: .zh), .en)
        XCTAssertNil(AppLanguagePreference.system.appleLanguages)
        XCTAssertEqual(AppLanguagePreference.en.appleLanguages, ["en"])
    }

    // ── 帧 ──────────────────────────────────────────

    func testHelloCarriesLangOnlyWhenGiven() throws {
        let withLang = try ClientFrame.hello(token: nil, deviceToken: nil, lang: "en").jsonString()
        XCTAssertTrue(withLang.contains(#""lang":"en""#), withLang)
        let without = try ClientFrame.hello(token: nil, deviceToken: nil).jsonString()
        XCTAssertFalse(without.contains("lang"), "老 App / 没配置时不带")
    }

    func testSetLanguageFrame() throws {
        XCTAssertEqual(try ClientFrame.setLanguage(lang: "en").jsonString(), #"{"lang":"en","type":"set_language"}"#)
        XCTAssertEqual(ClientFrame.setLanguage(lang: "zh").kindForLog, "set_language")
    }

    func testLanguageFrameDecoding() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"language","lang":"en","client_speech_required":true}"#),
            .language(lang: .en, clientSpeechRequired: true)
        )
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"language","lang":"zh"}"#),
            .language(lang: .zh, clientSpeechRequired: false)
        )
    }

    func testSetLanguageOnlyForGatewaysThatAdvertiseIt() {
        XCTAssertFalse(GatewayLanguageCapability.sendsSetLanguage(nil), "还没报过能力：不发")
        XCTAssertFalse(GatewayLanguageCapability.sendsSetLanguage(["mute"]), "老网关：不发")
        XCTAssertTrue(GatewayLanguageCapability.sendsSetLanguage(["mute", "lang_en"]))
        XCTAssertEqual(GatewayLanguageCapability.needsClientSpeechCode, "lang_needs_client_speech")
    }

    // ── 语音选语种 ───────────────────────────────────

    func testSpeechLocalePerLanguage() {
        XCTAssertEqual(AppLanguage.zh.speechLocaleID, "zh-CN")
        XCTAssertEqual(AppLanguage.en.speechLocaleID, "en-US")
        XCTAssertEqual(LocalSpeechVoice.languageCode(for: "done", appLanguage: .zh), "zh-CN", "中文 App 老样子")
        XCTAssertEqual(LocalSpeechVoice.languageCode(for: "All tests passed", appLanguage: .en), "en-US")
        XCTAssertEqual(LocalSpeechVoice.languageCode(for: "改好了 main.swift", appLanguage: .en), "zh-CN", "带汉字的按中文念")
    }

    func testEnglishVoicePickerPrefersUSAndQuality() {
        func voice(_ id: String, _ lang: String, _ q: SystemVoiceInfo.Quality) -> SystemVoiceInfo {
            SystemVoiceInfo(id: id, name: id, language: lang, quality: q)
        }
        let all = [
            voice("ting", "zh-CN", .premium), voice("daniel", "en-GB", .premium),
            voice("samantha", "en-US", .standard), voice("ava", "en_US", .enhanced),
        ]
        XCTAssertEqual(SystemVoicePicker.voices(all, language: .zh).map(\.id), ["ting"])
        XCTAssertEqual(SystemVoicePicker.voices(all, language: .en).map(\.id), ["ava", "samantha", "daniel"])
        XCTAssertEqual(SystemVoicePicker.pick(all, preferred: nil, language: .en)?.id, "ava", "en-US 优先于更高质量的英音")
        XCTAssertEqual(SystemVoicePicker.pick(all, preferred: "daniel", language: .en)?.id, "daniel", "用户选过就用选的")
        XCTAssertEqual(SystemVoicePicker.pick(all, preferred: "daniel", language: .zh)?.id, "ting", "别的语言的选择不串")
    }

    func testRecognitionVocabularyDropsChineseTermsForEnglish() {
        XCTAssertTrue(CodingVocabulary.terms(for: .zh).contains("测试"))
        XCTAssertFalse(CodingVocabulary.terms(for: .en).contains("测试"))
        XCTAssertTrue(CodingVocabulary.terms(for: .en).contains("pytest"))
    }

    func testClockFormatFollowsLanguage() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let now = Date(timeIntervalSince1970: 1_795_000_000)
        let other = now.addingTimeInterval(-3 * 86_400)
        XCTAssertTrue(ConsoleText.clock(other, now: now, calendar: cal, language: .zh).contains("月"))
        XCTAssertFalse(ConsoleText.clock(other, now: now, calendar: cal, language: .en).contains("月"))
    }
}
