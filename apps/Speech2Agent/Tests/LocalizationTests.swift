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

    // ── 英文走查的护栏（2026-12-12）────────────────────
    //
    // 字符串表这一页由 `CatalogLint` 查：缺英文、英文没译完、英文里混进汉字 / 全角标点、英文还是那句中文、
    // 首尾多出空格、占位符两边对不上。代码那一页由 `SourceScan` 查两样：界面上会查表的中文原文，表里得有；
    // 不查表的中文字面量（普通 `String`，2026-12-15 加），每一处都得在 `SourceScan.plainAllowed` 里说得出为什么不上屏。
    // 检查器各有一条「故意弄坏」的自测，护栏自己坏了也会红。

    func testCatalogPassesTheLint() throws {
        XCTAssertEqual(CatalogLint.problems(try catalog("Localizable")), [])
        XCTAssertEqual(CatalogLint.problems(try catalog("InfoPlist")), [])
    }

    func testCatalogLintCatchesBrokenEntries() {
        func unit(_ v: String, state: String = "translated") -> [String: Any] { ["stringUnit": ["state": state, "value": v]] }
        func entry(en: Any?, zh: String? = nil) -> [String: Any] {
            var locs: [String: Any] = [:]
            if let en { locs["en"] = en }
            if let zh { locs["zh-Hans"] = unit(zh) }
            return ["localizations": locs]
        }
        let plural: [String: Any] = ["variations": ["plural": ["one": unit("%lld 个 session"), "other": unit("%lld sessions")]]]
        let broken: [String: Any] = [
            "没有英文": entry(en: nil),
            "英文是空的": entry(en: unit("")),
            "还没译完": entry(en: unit("Half done", state: "needs_review")),
            "混了汉字": entry(en: unit("Open 设置")),
            "全角标点": entry(en: unit("Saved（hidden）")),
            "原样照抄": entry(en: unit("原样照抄")),
            "MANUAL_KEY": entry(en: unit("照抄中文"), zh: "照抄中文"),
            "尾巴有空格": entry(en: unit("Trailing space ")),
            "第 %lld 步：%@": entry(en: unit("Step %@")),
            "%lld 个会话": entry(en: plural),
            // 下面几条是好的：两种语言本来就一样的（产品名、型号、纯占位符），不该报。
            "Ahoy!": entry(en: unit("Ahoy!")),
            "Token": entry(en: unit("Token")),
            "%lld": entry(en: unit("%lld")),
            "PUSH_TITLE": entry(en: unit("Ahoy!"), zh: "Ahoy!"),
            " · 延迟 %@ ms": entry(en: unit(" · latency %@ ms")),
            "已保存": entry(en: unit("Saved")),
        ]
        let problems = CatalogLint.problems(broken)
        for key in ["没有英文", "英文是空的", "还没译完", "混了汉字", "全角标点", "原样照抄", "MANUAL_KEY", "尾巴有空格", "第 %lld 步：%@", "%lld 个会话"] {
            XCTAssertTrue(problems.contains { $0.contains("「\(key)」") }, "该报没报：\(key)\n\(problems)")
        }
        for key in ["Ahoy!", "Token", "%lld", "PUSH_TITLE", " · 延迟 %@ ms", "已保存"] {
            XCTAssertFalse(problems.contains { $0.contains("「\(key)」") }, "不该报：\(key)\n\(problems)")
        }
    }

    func testEveryLocalizedLiteralInSourcesIsInTheCatalog() throws {
        let strings = try catalog("Localizable")
        let known = Set(strings.keys.map(SourceScan.normalize))
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources")
        let files = (FileManager.default.enumerator(at: root, includingPropertiesForKeys: nil)?.allObjects as? [URL] ?? [])
            .filter { $0.pathExtension == "swift" }
        XCTAssertGreaterThan(files.count, 100)
        var found = 0
        var missing: [String] = []
        for file in files {
            let source = try String(contentsOf: file, encoding: .utf8)
            for literal in SourceScan.localizedLiterals(in: source) {
                found += 1
                if !known.contains(SourceScan.normalize(literal.key)) {
                    missing.append("\(file.lastPathComponent):\(literal.line) 「\(literal.key)」")
                }
            }
        }
        XCTAssertGreaterThan(found, 900, "扫描器没扫到东西，多半是它自己坏了")
        XCTAssertEqual(missing, [], "代码里会查表的字，表里没有（英文界面上会原样显示中文）：编一次让 Xcode 同步，再补英文")
    }

    func testSourceScanFindsLocalizedLiteralsAndSkipsLogs() {
        let source = """
        // Text("注释里的不算")
        AppLog.info("日志不算 \\(count)")
        let a = String(localized: "第 \\(n) 步：\\(String(describing: x))")
        Text("已保存")
        Button(done ? "完成" : "取消") {}
        .alert(
            "重启任务服务？",
            isPresented: $shown
        )
        let plain = "不查表的串"
        Label("100% 完成 \\(name)", systemImage: "checkmark")
        """
        let keys = SourceScan.localizedLiterals(in: source).map(\.key)
        XCTAssertEqual(keys, ["第 %@ 步：%@", "已保存", "完成", "取消", "重启任务服务？", "100%% 完成 %@"])
        XCTAssertEqual(SourceScan.normalize("第 %lld 步：%@"), SourceScan.normalize("第 %@ 步：%@"))
        XCTAssertEqual(SourceScan.normalize("未连接 %1$@：%2$@"), SourceScan.normalize("未连接 %@：%@"))
        XCTAssertNotEqual(SourceScan.normalize("已保存"), SourceScan.normalize("已保存。"))
    }

    /// 不查表的中文字面量（普通 `String`）每一处都得在白名单里有着落：要么是日志 / 协议 / 调试用的，要么就该去查表。
    /// 漏网的那一类（2026-12-15）：`ServiceOutcome(output: "…")`、`throw VolcFailure.unexpected("…")`——先是个普通
    /// `String`，存起来、拼起来，最后才上屏，`String(localized:)` / `Text` 那条检查看不见它们。
    func testNoPlainChineseLiteralIsLeftUnaccountedFor() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources")
        let files = (FileManager.default.enumerator(at: root, includingPropertiesForKeys: nil)?.allObjects as? [URL] ?? [])
            .filter { $0.pathExtension == "swift" }
            .sorted { $0.path < $1.path }
        var found = 0
        var used = Set<Int>()
        var stray: [String] = []
        for file in files {
            let source = try String(contentsOf: file, encoding: .utf8)
            let name = file.lastPathComponent
            for literal in SourceScan.plainLiterals(in: source) {
                found += 1
                let matches = SourceScan.plainAllowed.indices.filter { SourceScan.plainAllowed[$0].matches(file: name, literal) }
                used.formUnion(matches)
                if matches.isEmpty {
                    stray.append("\(name):\(literal.line) 「\(literal.key)」（函数 \(literal.function ?? "-")，调用 \(literal.callees.last ?? "-")，标签 \(literal.label ?? "-")）")
                }
            }
        }
        XCTAssertGreaterThan(found, 400, "扫描器没扫到东西，多半是它自己坏了")
        XCTAssertEqual(stray, [], "不查表的中文字面量：会上屏的改成 String(localized:) 并在表里补英文；确实不上屏的（日志、协议、调试）在 SourceScan.plainAllowed 里加一条并写明原因")
        let unused = SourceScan.plainAllowed.indices.filter { !used.contains($0) }.map { SourceScan.plainAllowed[$0].why }
        XCTAssertEqual(unused, [], "白名单里这几条已经没有字面量用得上了，删掉（留着只会放过以后的新字面量）")
    }

    func testPlainLiteralScanSeesWhatTheLocalizedScanCannot() {
        let source = """
        enum Control {
            static func stop(_ label: String) -> Outcome {
                AppLog.info("日志不算 \\(label)")
                return Outcome(exitCode: 1, output: "\\(label) 没关掉：\\(ok ? "还在跑" : "不知道")")
            }

            var logText: String {
                "协议版本对得上"
            }
        }
        func hangUp() {
            model.hangUpCall(why: "用户按了挂断")
            let shown = String(localized: "已挂断：\\(busy ? "占线" : String(localized: "没人接"))")
            throw Failure.unexpected("收到不认识的帧")
        }
        let raw = #"原始字符串"#
        """
        let plain = SourceScan.plainLiterals(in: source)
        XCTAssertEqual(plain.map(\.key), ["日志不算 %@", "%@ 没关掉：%@", "还在跑", "不知道", "协议版本对得上", "用户按了挂断", "占线", "收到不认识的帧", "原始字符串"])
        XCTAssertEqual(plain.map(\.function), ["stop", "stop", "stop", "stop", "logText", "hangUp", "hangUp", "hangUp", nil])
        XCTAssertEqual(plain[0].callees, ["AppLog.info"])
        XCTAssertEqual(plain[1].label, "output")
        XCTAssertEqual(plain[2].callees, ["Outcome"], "插值里的字面量带着外面那个字面量所在的调用")
        XCTAssertEqual(plain[5].label, "why")
        XCTAssertEqual(plain[5].callees, ["model.hangUpCall"])
        XCTAssertEqual(plain[7].callees, ["Failure.unexpected"])
        XCTAssertEqual(SourceScan.localizedLiterals(in: source).map(\.key), ["已挂断：%@", "没人接"])

        // 白名单按「在哪个调用里 / 哪个标签 / 哪个文件的哪个函数 / 哪一句」认；认不上的就是要报的。
        let rules = [
            SourceScan.Allowed(callee: "AppLog", why: "日志"),
            SourceScan.Allowed(label: "why", why: "挂断原因只进日志"),
            SourceScan.Allowed(file: "Version.swift", functions: ["logText"], why: "给日志看的一句"),
        ]
        let stray = plain.filter { literal in !rules.contains { $0.matches(file: "Version.swift", literal) } }
        XCTAssertEqual(stray.map(\.key), ["%@ 没关掉：%@", "还在跑", "不知道", "占线", "收到不认识的帧", "原始字符串"])
        XCTAssertFalse(rules[2].matches(file: "Other.swift", plain[4]), "别的文件里同名的函数不算")
    }

    // ── 拼句子、时间、服务端给的名字 ─────────────────────

    func testSentencesJoinWithASpaceOnlyInEnglish() {
        XCTAssertEqual(Sentences.join(["第一句。", "第二句。"], language: .zh), "第一句。第二句。")
        XCTAssertEqual(Sentences.join(["First.", "Second."], language: .en), "First. Second.")
        XCTAssertEqual(Sentences.join(["First.", "", "Third."], language: .en), "First. Third.", "空的那句不占位")
        XCTAssertEqual(Sentences.join("一。", "二。"), "一。二。", "单测 bundle 里是中文：和以前直接相加一字不差")
    }

    func testSessionTimeUsesLocalTimeZoneAndLanguage() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: -8 * 3600)!
        let now = ConsoleText.parseISO("2026-12-12T20:00:00+00:00")!
        // 服务端给的是 UTC：06:05 UTC = 前一天 22:05（UTC-8）。
        let utc = "2026-12-12T06:05:33.123456+00:00"
        XCTAssertEqual(ConsoleText.sessionTime(utc, now: now, calendar: cal, language: .zh), "12月11日 22:05")
        let en = ConsoleText.sessionTime(utc, now: now, calendar: cal, language: .en)
        XCTAssertTrue(en.contains("Dec 11") && en.contains("10:05") && en.contains("PM"), en)
        // 今天的只说钟点。
        XCTAssertEqual(ConsoleText.sessionTime("2026-12-12T18:30:00Z", now: now, calendar: cal, language: .zh), "10:30")
        let today = ConsoleText.sessionTime("2026-12-12T18:30:00Z", now: now, calendar: cal, language: .en)
        XCTAssertTrue(today.hasPrefix("10:30") && today.contains("AM") && !today.contains("Dec"), today)
        // 不带时区（演示模式的假数据）按本地时间算。
        XCTAssertEqual(ConsoleText.sessionTime("2026-12-12T09:15:00", now: now, calendar: cal, language: .zh), "09:15")
        XCTAssertEqual(ConsoleText.sessionTime("", now: now, calendar: cal, language: .en), "")
        XCTAssertEqual(ConsoleText.sessionTime("昨天下午", now: now, calendar: cal, language: .en), "昨天下午", "认不出来的不丢")
    }

    func testEnglishClockIsTwelveHour() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let now = ConsoleText.parseISO("2026-12-12T20:00:00Z")!
        let at = ConsoleText.parseISO("2026-12-12T14:05:00Z")!
        let text = ConsoleText.clock(at, now: now, calendar: cal, language: .en)
        XCTAssertTrue(text.hasPrefix("2:05") && text.contains("PM"), text)
        XCTAssertEqual(ConsoleText.clock(at, now: now, calendar: cal, language: .zh), "14:05")
    }

    func testServerModelNamesAreReadableInEnglish() {
        XCTAssertEqual(ServerText.modelName("Opus（最新）", id: "opus", language: .en), "Opus (latest)")
        XCTAssertEqual(ServerText.modelName("Kimi K3（1M 上下文）", id: "kimi-k3[1m]", language: .en), "Kimi K3 (1M context)")
        XCTAssertEqual(ServerText.modelName("Claude Sonnet（最新，经 OpenRouter）", id: "~anthropic/claude-sonnet-latest", language: .en),
                       "Claude Sonnet (latest, via OpenRouter)")
        XCTAssertEqual(ServerText.modelName("公司自己训的模型", id: "acme-coder-2", language: .en), "acme-coder-2", "换不干净就退回模型 id")
        XCTAssertEqual(ServerText.modelName("gpt-6.1-sol", id: "gpt-6.1-sol", language: .en), "gpt-6.1-sol")
        XCTAssertEqual(ServerText.modelName("Opus（最新）", id: "opus", language: .zh), "Opus（最新）", "中文界面原样")
    }

    func testKnownEffortLevelsUseTheAppsOwnNames() {
        // 服务端的 label 是中文、不跟语言走；认识的档位用 App 自己的表（单测 bundle 里表是中文原文）。
        XCTAssertEqual(EffortChoice(id: "high", label: "高").label, EffortNames.label("high"))
        XCTAssertEqual(EffortChoice(id: "xhigh", label: "随便什么").label, EffortNames.label("xhigh"))
        XCTAssertEqual(EffortChoice(id: "turbo", label: "涡轮").label, "涡轮", "不认识的档位用服务端给的")
        XCTAssertEqual(EffortChoice(id: "turbo").label, "turbo")
        XCTAssertEqual(EffortNames.display(label: "高", effort: nil), EffortNames.label("high"), "只有名字也认得回档位")
        XCTAssertEqual(EffortNames.display(label: "高", effort: "max"), EffortNames.label("max"))
        XCTAssertEqual(EffortNames.display(label: "涡轮", effort: nil), "涡轮")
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

/// 字符串表的检查（2026-12-12，英文走查）。输入是 `.xcstrings` 的 `strings` 那一层；输出一条条问题，空 = 没问题。
enum CatalogLint {
    /// 汉字、假名、谚文、CJK 标点（「」、。）、全角字符（（）：，！）。
    static func containsCJK(_ s: String) -> Bool {
        s.unicodeScalars.contains {
            switch $0.value {
            case 0x2E80...0x9FFF, 0xAC00...0xD7AF, 0xF900...0xFAFF, 0xFE30...0xFE4F, 0xFF00...0xFFEF: return true
            default: return false
            }
        }
    }

    static func containsHan(_ s: String) -> Bool {
        s.unicodeScalars.contains { (0x3400...0x9FFF).contains($0.value) }
    }

    static func specifiers(_ s: String) -> [String] {
        let re = try! NSRegularExpression(pattern: "%(?:\\d+\\$)?(?:\\.\\d+)?(?:lld|ld|d|@|f|%)")
        return re.matches(in: s, range: NSRange(s.startIndex..., in: s)).map {
            String(s[Range($0.range, in: s)!]).replacingOccurrences(of: "\\d+\\$", with: "", options: .regularExpression)
        }.sorted()
    }

    /// 一种语言下的所有取值和状态：单值，或复数变体里的每一支。
    static func units(_ entry: [String: Any], _ lang: String) -> [(value: String, state: String)] {
        guard let loc = (entry["localizations"] as? [String: Any])?[lang] as? [String: Any] else { return [] }
        func read(_ unit: Any?) -> (value: String, state: String)? {
            guard let unit = unit as? [String: Any], let value = unit["value"] as? String else { return nil }
            return (value, unit["state"] as? String ?? "")
        }
        if let single = read(loc["stringUnit"]) { return [single] }
        let plural = (loc["variations"] as? [String: Any])?["plural"] as? [String: Any] ?? [:]
        return plural.keys.sorted().compactMap { read((plural[$0] as? [String: Any])?["stringUnit"]) }
    }

    static func problems(_ strings: [String: Any]) -> [String] {
        var out: [String] = []
        for key in strings.keys.sorted() where !key.isEmpty {
            guard let entry = strings[key] as? [String: Any] else { out.append("「\(key)」不是一条词条"); continue }
            let english = units(entry, "en")
            // 中文原文：手动维护的键（PUSH_TITLE、SESSION_FALLBACK_TITLE……）看 zh-Hans 那一栏，别的键本身就是。
            let chinese = units(entry, "zh-Hans").first?.value ?? key
            if english.isEmpty { out.append("「\(key)」缺英文"); continue }
            for unit in english {
                let v = unit.value
                if v.isEmpty { out.append("「\(key)」英文是空的") }
                if unit.state != "translated" { out.append("「\(key)」英文的状态是 \(unit.state)，不是 translated") }
                if containsCJK(v) { out.append("「\(key)」英文里有汉字或全角标点：\(v)") }
                // 原文带汉字、英文却一字不差 = 没翻。原文不带汉字的（产品名、型号、占位符）本来就该一样。
                if containsHan(chinese), v == chinese { out.append("「\(key)」英文还是中文原文") }
                if v.hasPrefix(" ") != chinese.hasPrefix(" ") || (v.hasSuffix(" ") && !chinese.hasSuffix(" ") && !allowedTrailingSpace.contains(key)) {
                    out.append("「\(key)」英文首尾的空格和原文对不上：两句话相接用 Sentences.join，别在译文里留空格")
                }
                if specifiers(v) != specifiers(chinese) { out.append("「\(key)」占位符对不上：\(v)") }
            }
        }
        return out
    }

    /// 顿号在英文里是「逗号 + 空格」，尾巴上的空格是它自己的一部分。
    static let allowedTrailingSpace: Set<String> = ["、"]
}

/// 在 Swift 源码里找中文字面量（2026-12-12；2026-12-15 扩成「所有中文字面量」）。不是 Swift 语法分析，只认这几种写法：
///
/// - **会查表的**（`localized == true`）：`String(localized: "…")`、`Text("…")` / `Button("…")` 这类直接收
///   `LocalizedStringKey` 的调用、以及它们参数里的 `条件 ? "甲" : "乙"`。这些的键表里得有。
/// - **不查表的**（`localized == false`）：别的所有带汉字的字面量——普通 `String`、`"\(a ? "甲" : "乙")"` 插值里的、
///   `#"…"#` 和多行字符串。它们只要流到界面上，英文界面就会露出中文（`ServiceOutcome(output: "…")`、
///   `throw Failure.unexpected("…")`、`return "…"` 都是这么漏过去的）。每一处都得落在 `plainAllowed` 的某一条里。
///
/// 注释不算。每个字面量带着它周围的情况（在哪些调用里、紧跟的参数标签、在哪个函数里），白名单按这些来认。
enum SourceScan {
    struct Literal: Equatable {
        var key: String
        var line: Int
    }

    struct Found: Equatable {
        var key: String
        var line: Int
        /// 会去查字符串表（见上）。
        var localized: Bool
        /// 套着它的调用，从外到里（`AppLog.info`、`self.audio.release`）；插值里的字面量把外面那个字面量的也带上。
        var callees: [String]
        /// 紧跟在 `标签:` 后面时的那个标签（`reason`、`why`、`defaultValue`）。
        var label: String?
        /// 所在的函数 / 计算属性的名字（按缩进认，够用）。
        var function: String?
    }

    /// 直接收本地化键的调用（字面量紧跟在它的左括号后面）。
    static let calls: Set<String> = [
        "Text", "Button", "Label", "Toggle", "Picker", "Section", "TextField", "SecureField", "Menu", "Link",
        "LabeledContent", "DisclosureGroup", "ProgressView", "ContentUnavailableView", "NavigationLink", "Stepper",
        "help", "navigationTitle", "accessibilityLabel", "accessibilityHint", "accessibilityValue",
        "confirmationDialog", "alert", "LocalizedStringKey", "LocalizedStringResource",
    ]

    /// 键里的占位符统一成一个记号：`%lld`、`%@`、`%1$@` 在这里都算同一个（代码里看不出插值的类型）。
    static func normalize(_ key: String) -> String {
        // 先把 `%%` 收成 `%`：`String(format: String(localized: "%.1f 倍"), …)` 这种写法里字面量的 % 就是占位符，
        // 表里的键不带转义；有插值的串（`"100% \\(x)"`）表里才写成 `%%`。两种都要对得上。
        key.replacingOccurrences(of: "%%", with: "%")
            .replacingOccurrences(of: "%(?:\\d+\\$)?(?:\\.\\d+)?(?:lld|ld|d|@|f)", with: "%#", options: .regularExpression)
    }

    static func localizedLiterals(in source: String) -> [Literal] {
        literals(in: source).filter(\.localized).map { Literal(key: $0.key, line: $0.line) }
    }

    /// 不查表的中文字面量（白名单还没筛）。
    static func plainLiterals(in source: String) -> [Found] {
        literals(in: source).filter { !$0.localized }
    }

    /// 所有带汉字的字面量。
    static func literals(in source: String) -> [Found] {
        var out: [Found] = []
        scan(Array(source), firstLine: 1, outerCallees: [], functions: functionByLine(source), into: &out)
        return out
    }

    /// 每一行在哪个函数 / 计算属性里（下标 = 行号）。按缩进认：`func 名字` 或 `var 名字: 类型 {` 开头，
    /// 到缩进不比它深的那个 `}` 为止。仓库里的代码缩进是齐的，这样够用；认错了只会让白名单对不上、测试变红。
    static func functionByLine(_ source: String) -> [String?] {
        let funcRE = try! NSRegularExpression(pattern: "\\bfunc\\s+([A-Za-z_][A-Za-z0-9_]*)")
        let propRE = try! NSRegularExpression(pattern: "\\bvar\\s+([A-Za-z_][A-Za-z0-9_]*)\\s*:[^=]*\\{")
        var out: [String?] = [nil]
        var stack: [(name: String, indent: Int)] = []
        for raw in source.split(separator: "\n", omittingEmptySubsequences: false) {
            let line = String(raw)
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            guard !trimmed.isEmpty, !trimmed.hasPrefix("//") else { out.append(stack.last?.name); continue }
            let indent = line.prefix { $0 == " " }.count
            // 缩进退回到它的开头那一列、而且是个 `}`（多行签名收尾的 `) -> X {` 不算），或者退得更浅：这个函数完了。
            while let top = stack.last, indent < top.indent || (indent == top.indent && trimmed.hasPrefix("}")) {
                stack.removeLast()
            }
            let range = NSRange(line.startIndex..., in: line)
            if let match = funcRE.firstMatch(in: line, range: range) ?? propRE.firstMatch(in: line, range: range),
               let name = Range(match.range(at: 1), in: line) {
                out.append(String(line[name]))
                // 一行写完的（`var x: String { "…" }`）：只有这一行算它的。
                let opens = line.filter { $0 == "{" }.count
                if !(opens > 0 && opens == line.filter({ $0 == "}" }).count) {
                    stack.append((String(line[name]), indent))
                }
                continue
            }
            out.append(stack.last?.name)
        }
        return out
    }

    private static func scan(_ chars: [Character], firstLine: Int, outerCallees: [String], functions: [String?], into out: inout [Found]) {
        var i = 0
        var line = firstLine
        // 最近一次「直接收键的调用」的左括号到现在，括号还没合上：里面的 `? "甲" : "乙"` 也算。
        var localizingDepth: [Int] = []
        var depth = 0
        // 还没合上的调用（`foo.bar(` 记成 `foo.bar`，单纯的括号记成空串）。
        var callees: [String] = []
        func word(before index: Int) -> String {
            var j = index
            while j >= 0, chars[j].isWhitespace { j -= 1 }
            var end = j
            guard end >= 0 else { return "" }
            if chars[end] == ":" {
                // `String(localized: "…")`
                end -= 1
                var start = end
                while start >= 0, chars[start].isLetter { start -= 1 }
                let label = String(chars[(start + 1)...max(start + 1, end)])
                // 带标签的参数（`verbatim:`、`systemImage:`）不是三目的那个冒号。
                return label.isEmpty || !(label.first?.isLetter ?? false) ? ":" : label + ":"
            }
            guard chars[end] == "(" else { return String(chars[end]) }
            end -= 1
            var start = end
            while start >= 0, chars[start].isLetter || chars[start].isNumber || chars[start] == "_" { start -= 1 }
            guard start < end else { return "(" }
            return String(chars[(start + 1)...end])
        }
        /// 左括号前面的整条名字：`self?.client.reconnectNow` → `self.client.reconnectNow`。
        func callee(before index: Int) -> String {
            var start = index
            while start >= 0, chars[start].isLetter || chars[start].isNumber || "_.?!".contains(chars[start]) { start -= 1 }
            guard start < index else { return "" }
            return String(chars[(start + 1)...index].filter { $0 != "?" && $0 != "!" })
        }
        func emit(_ key: String, at startLine: Int, localized: Bool, label: String?) {
            guard CatalogLint.containsHan(key) else { return }
            out.append(Found(
                key: key, line: startLine, localized: localized,
                callees: outerCallees + callees.filter { !$0.isEmpty }, label: label,
                function: startLine < functions.count ? functions[startLine] : nil
            ))
        }
        while i < chars.count {
            let c = chars[i]
            if c == "\n" { line += 1; i += 1; continue }
            if c == "/", i + 1 < chars.count, chars[i + 1] == "/" {
                while i < chars.count, chars[i] != "\n" { i += 1 }
                continue
            }
            if c == "(" {
                depth += 1
                callees.append(callee(before: i - 1))
                if calls.contains(word(before: i)) { localizingDepth.append(depth) }
                i += 1
                continue
            }
            if c == ")" {
                if localizingDepth.last == depth { localizingDepth.removeLast() }
                depth -= 1
                if !callees.isEmpty { callees.removeLast() }
                i += 1
                continue
            }
            if c == "/", i + 1 < chars.count, chars[i + 1] == "*" {
                i += 2
                while i + 1 < chars.count, !(chars[i] == "*" && chars[i + 1] == "/") {
                    if chars[i] == "\n" { line += 1 }
                    i += 1
                }
                i += 2
                continue
            }
            // 原始字符串 #"…"# 和多行字符串 \"\"\"…\"\"\"：里面可以有落单的引号，整段读过去（界面字不用这两种写法，
            // 所以带汉字的一律算「不查表的」）。
            if c == "#", i + 1 < chars.count, chars[i + 1] == "\"" {
                let startLine = line
                var body = ""
                i += 2
                while i + 1 < chars.count, !(chars[i] == "\"" && chars[i + 1] == "#") {
                    if chars[i] == "\n" { line += 1 }
                    body.append(chars[i])
                    i += 1
                }
                i += 2
                emit(body, at: startLine, localized: false, label: nil)
                continue
            }
            if c == "\"", i + 2 < chars.count, chars[i + 1] == "\"", chars[i + 2] == "\"" {
                let startLine = line
                var body = ""
                i += 3
                while i + 2 < chars.count, !(chars[i] == "\"" && chars[i + 1] == "\"" && chars[i + 2] == "\"") {
                    if chars[i] == "\n" { line += 1 }
                    body.append(chars[i])
                    i += 1
                }
                i += 3
                emit(body, at: startLine, localized: false, label: nil)
                continue
            }
            guard c == "\"" else { i += 1; continue }
            // 字面量：读到配对的引号，插值 `\( … )` 整段换成 %@（插值里面的字面量另外再扫一遍）。
            let before = word(before: i - 1)
            let startLine = line
            var key = ""
            var interpolations: [(body: [Character], line: Int)] = []
            var j = i + 1
            while j < chars.count, chars[j] != "\"" {
                if chars[j] == "\\", j + 1 < chars.count {
                    if chars[j + 1] == "(" {
                        var nest = 1
                        j += 2
                        let bodyStart = j
                        let bodyLine = line
                        while j < chars.count, nest > 0 {
                            if chars[j] == "\"" {
                                // 插值里的字面量：整个跳过去（它里面的括号不算数）。
                                j += 1
                                while j < chars.count, chars[j] != "\"" {
                                    if chars[j] == "\\" { j += 1 }
                                    j += 1
                                }
                            } else if chars[j] == "(" {
                                nest += 1
                            } else if chars[j] == ")" {
                                nest -= 1
                            }
                            j += 1
                        }
                        interpolations.append((Array(chars[bodyStart..<max(bodyStart, j - 1)]), bodyLine))
                        key += "%@"
                        continue
                    }
                    switch chars[j + 1] {
                    case "n": key += "\n"
                    case "t": key += "\t"
                    default: key.append(chars[j + 1])
                    }
                    j += 2
                    continue
                }
                if chars[j] == "\n" { line += 1 }
                key += chars[j] == "%" ? "%%" : String(chars[j])
                j += 1
            }
            i = j + 1
            let direct = before == "localized:" || calls.contains(before)
            // 三目里的两支：前面是 `?` 或 `:`，而且人在一个收键的调用里面。
            let ternary = (before == "?" || before == ":") && localizingDepth.last == depth
            let label = before.count > 1 && before.hasSuffix(":") ? String(before.dropLast()) : nil
            emit(key, at: startLine, localized: direct || ternary, label: label)
            let here = outerCallees + callees.filter { !$0.isEmpty }
            for interpolation in interpolations {
                scan(interpolation.body, firstLine: interpolation.line, outerCallees: here, functions: functions, into: &out)
            }
        }
    }
}

extension SourceScan {
    /// 白名单里的一条：给出的条件全都对上才算（没给的不看）。
    struct Allowed {
        /// 文件名（不带目录）。
        var file: String?
        /// 套着它的任何一层调用：整条名字、或者它的头 / 尾一段（`AppLog` 认 `AppLog.info`，`release` 认 `self.audio.release`）。
        var callee: String?
        /// 紧跟的参数标签。
        var label: String?
        /// 所在的函数 / 计算属性（给了就得是其中一个）。
        var functions: Set<String> = []
        /// 字面量本身（给了就得是其中一句；插值写成 %@）。
        var literals: Set<String> = []
        /// 为什么它不上屏。
        var why: String

        init(file: String? = nil, callee: String? = nil, label: String? = nil, functions: Set<String> = [],
             literals: Set<String> = [], why: String) {
            self.file = file
            self.callee = callee
            self.label = label
            self.functions = functions
            self.literals = literals
            self.why = why
        }

        func matches(file name: String, _ literal: Found) -> Bool {
            if let file, file != name { return false }
            if let callee, !literal.callees.contains(where: { $0 == callee || $0.hasSuffix("." + callee) || $0.hasPrefix(callee + ".") }) {
                return false
            }
            if let label, label != literal.label { return false }
            if !functions.isEmpty, !functions.contains(literal.function ?? "") { return false }
            if !literals.isEmpty, !literals.contains(literal.key) { return false }
            return true
        }
    }

    /// 不查表、也确实不上屏的中文字面量（2026-12-15 逐条核过去向）。每一条都说为什么；没有字面量用得上的条目测试会报。
    ///
    /// 加新条目之前先想：这句话真的到不了界面吗？到得了就改成 `String(localized:)`，别往这里加。
    static let plainAllowed: [Allowed] = [
        // ── 日志 ──
        Allowed(callee: "AppLog", why: "AppLog.info / warn / error：写进 app.log，不上屏"),
        Allowed(file: "AppLog.swift", callee: "write", why: "app.log 里每次启动的分隔行"),
        Allowed(callee: "assertionFailure", why: "断言的文字：只在 DEBUG 包里崩给开发者看"),
        Allowed(callee: "MainThreadWatchdog.shared.mark", why: "主线程看门狗的记号：卡住时写进日志"),
        Allowed(file: "MainThreadWatchdog.swift", callee: "log", why: "看门狗的日志回调（接的是 AppLog.warn）"),
        Allowed(file: "MainThreadWatchdog.swift", literals: ["（还没有记号）"], why: "看门狗记号的初值，只出现在卡顿日志里"),
        Allowed(functions: ["logText", "logLine"], why: "名字就叫 logText / logLine 的函数：约定只拼日志行，调用处都是 AppLog"),
        // ── 「为什么」类的参数：一路传到 AppLog，或者写进发给网关的帧（say_ack.reason、utterance dropped） ──
        Allowed(label: "reason", why: "reason: 参数是动作的原因，只进日志 / 发给网关的帧（上屏的原因走 String(localized:)）"),
        Allowed(label: "why", why: "why: 参数同上（挂断、收铃、推送策略变化的原因），只进日志"),
        Allowed(label: "trigger", why: "trigger: 参数是「谁触发的这次检查」，只进日志"),
        Allowed(label: "when", why: "when: 参数是延迟汇总那行日志的时机"),
        Allowed(file: "AppModel.swift", label: "source", why: "applyCallMute(source:)：谁按的静音，只进日志"),
        Allowed(file: "AudioIO.swift", label: "path", why: "noteDownlinkUnderrun(path:)：断供日志里说是哪台引擎"),
        Allowed(file: "AudioIO.swift", label: "context", why: "inputNodeIfAllowed(context:)：断言和日志里说是谁碰了 inputNode"),
        Allowed(file: "AudioIO.swift", label: "deviceName", why: "联调后门的假采集源名字，只进日志"),
        Allowed(file: "AudioIO.swift", callee: "onCallKitPlaybackFailed", why: "回调的参数传给 hangUpCall(why:)，只进日志；界面上那句另有 String(localized:)"),
        Allowed(file: "AudioIO.swift", callee: "mutateSession", why: "日志里说这一步对 AVAudioSession 做了什么"),
        Allowed(file: "AudioIO.swift", callee: ".engineDead", why: "通话专用引擎起不来的原因，调用处只写日志"),
        Allowed(file: "SpeechRecognizerProvider.swift", callee: "Self.reason", why: "第二个参数是「哪一步出的错」，只进日志；上屏的是系统给的那句说明"),
        Allowed(file: "SpeechSynthesizerProvider.swift", callee: "job.fail", why: "系统语音合成不出来的原因：进日志和 say_ack.reason（发给网关），界面不显示"),
        Allowed(file: "BundledServiceHome.swift", callee: "report.notes.append", why: "BundledSetupReport.notes 只进日志（AppModel.noteBundledSetup）"),
        Allowed(file: "VolcTTSWire.swift", callee: "WireError.truncated", why: "帧解析错误带的说明：界面上只显示系统给的错误描述，这句只在调试时看得到"),
        Allowed(label: "debugDescription", why: "EncodingError / DecodingError 的 debugDescription，不上屏"),
        // ── 拼日志行的函数（返回值的去向都是 AppLog） ──
        Allowed(file: "AppModel.swift", functions: ["confirmPairing", "pairingOffer", "refreshSystemVoices", "armPushRingTimeout",
                                                    "noteServerVersion", "checkServiceVersions", "noteBundledSetup"],
                why: "这几个函数里的普通字面量都是在拼一行日志（配对、系统语音、推送来电超时、版本检查、打包模式首启）"),
        Allowed(file: "AudioIO.swift", functions: ["playbackDiagnostics", "outputDiagnostics", "inputDiagnostics", "captureDiagnostics",
                                                   "diagnostics", "names", "ports", "describe", "installCaptureObservers", "reviveIfStopped"],
                why: "音频现场的诊断串（引擎在不在跑、路由、采样率）：只拼进 AppLog 的行里"),
        Allowed(file: "AudioPolicy.swift", functions: ["ensureRunning", "releaseReason", "meterText", "decide", "drainSummary", "underrunNote"],
                why: "音频策略给日志的原因 / 汇总（界面上的读数另有 liveMeterText 和 String(localized:) 的横幅）"),
        Allowed(file: "IrohTunnel.swift", functions: ["describe"], why: "「已拨通」那行日志里说走的是中继还是直连"),
        Allowed(file: "AllowedDirs.swift", functions: ["line"], why: "ConsoleAPILog.line：本机管理接口的日志行"),
        Allowed(file: "ClientUtterance.swift", functions: ["summary", "line"], why: "本机识别延迟汇总，进日志"),
        Allowed(file: "OnDeviceTTS.swift", functions: ["summary"], why: "本机播报延迟汇总，进日志"),
        Allowed(file: "MainThreadWatchdog.swift", functions: ["line"], why: "LaunchRecord.line：启动时记「这是哪一份 App」的日志行"),
        Allowed(file: "ReportHandoff.swift", functions: ["reason"], why: "播报收线的原因：进日志和 hangUp / clearRing 的 why:"),
        Allowed(file: "PairingLink.swift", functions: ["redacted"], why: "日志里遮掉 token 的 URL"),
        Allowed(file: "SayAbort.swift", functions: ["apply"], why: "返回的是一行日志"),
        Allowed(file: "ClientSpeechState.swift", functions: ["label", "deadlinePassed"], why: "合成器的名字 / 播完的原因：进日志和 say_ack.reason"),
        Allowed(file: "ClientSpeechState.swift", literals: ["空块后没动静"], why: "系统语音收尾信号的 rawValue，只进日志"),
        Allowed(file: "SpeechSynthesizerProvider.swift", functions: ["arm"], why: "系统语音一段合成完的日志行"),
        Allowed(file: "CallProvider.swift", literals: ["用户或系统挂断（CXEndCallAction）"], why: "挂断原因的缺省值，进日志"),
        // ── 通话内发声自检：入口只在 DEBUG 包的设置页里 ──
        Allowed(callee: "CallSelfTestRunner", why: "自检的日志（搜「[通话自检]」）"),
        Allowed(file: "AudioIO.swift", callee: "Self.log", why: "CallSelfTestRunner 自己的日志"),
        Allowed(file: "AudioIO.swift", callee: "Self.warn", why: "CallSelfTestRunner 自己的日志"),
        Allowed(file: "AudioIO.swift", callee: "CallSelfTestPlayback", why: "自检一条探针的结果，进日志"),
        Allowed(file: "AudioIO.swift", callee: "CallSelfTestEngineIdentity", why: "自检记下的引擎身份，进日志"),
        Allowed(file: "AudioIO.swift", functions: ["sessionSnapshot"], why: "自检时记下的音频会话现场，进日志"),
        Allowed(file: "AudioPolicy.swift", functions: ["what", "summary", "read", "readAOnly"], why: "自检的结论和读法，进日志"),
        Allowed(file: "AudioPolicy.swift", literals: ["[通话自检]", "收尾标记音", "探针 %@"], why: "自检日志的前缀和探针名"),
        Allowed(file: "AppModel.swift", functions: ["ringSelfTestCall"], why: "DEBUG 包里手动报的自检来电：稿子和来电标题只给开发者看"),
        // ── 不是给人看的话：协议、匹配用的原文、数据 ──
        Allowed(file: "ServerFrame.swift", functions: ["isHandshakeFailure"], why: "老网关不带 code，按服务端消息的中文前缀「握手」认握手失败"),
        Allowed(file: "ServerFrame.swift", functions: ["decode"], why: "认不出的帧的 type 标记，只进日志"),
        Allowed(functions: ["label", "shownName", "symbol"], literals: ["扬声器", "听筒", "没有输出"],
                why: "AudioRoutePolicy.label 给的内部记号；SessionView 拿它比较，显示时才换成 String(localized:)"),
        Allowed(file: "AIProviders.swift", literals: ["不思考", "最低", "低", "中", "高", "极高", "最高", "超高", "持续"],
                why: "服务端给的强度中文名 → 档位 id 的对照表（认出来之后显示 App 自己的译名）"),
        Allowed(file: "AIProviders.swift", literals: ["最新", "上下文", "经 ", "经", "推荐", "默认"],
                why: "服务端给的模型名里的中文词 → 英文的替换表"),
        Allowed(file: "AIProviders.swift", literals: ["自定义 …"], why: "选择器里「自定义…」那一项的 tag，不显示"),
        Allowed(file: "AIProvidersSheet.swift", literals: ["自定义"], why: "和服务端给的缺省名字比较，不显示"),
        Allowed(file: "OnDeviceASR.swift", literals: ["测试", "提交", "回滚", "重构", "部署"], why: "中文识别的热词表（英文识别时不用）"),
        Allowed(file: "ConsoleModel.swift", literals: ["M月d日 HH:mm"], why: "中文界面的日期格式（英文界面走另一支）"),
        Allowed(file: "AppModel.swift", literals: ["你好，我是你的编程助手。任务做完了，测试全部通过。"], why: "试听稿的中文那一支（按语音语言挑，英文另有一句）"),
        Allowed(file: "SpeechSynthesizerProvider.swift", literals: ["嗯。"], why: "预热系统语音时念的那个字，中文那一支"),
        Allowed(label: "verbatim", literals: ["中文"], why: "语言选择器里「中文」这门语言自己的名字，哪种界面语言下都这么写"),
        // ── 其实是查表的 ──
        Allowed(label: "defaultValue", why: "String(localized: \"KEY\", defaultValue: \"…\")：手动维护的键，中文原文写在 defaultValue 里"),
        Allowed(file: "DemoBackend.swift", callee: "t", why: "演示模式的 t(\"中文\", \"English\")：两种语言成对写在一起，按界面语言挑"),
    ]
}
