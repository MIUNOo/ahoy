// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// 网关地址 + token。首启弹一次，之后从列表页的齿轮进。
struct SettingsView: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    /// 通话内发声自检（第七轮）。**默认关**，键名在 `CallSelfTest.key`——
    /// 非视图代码（`CallProvider`、`AppModel`）读的是同一个键。
    @AppStorage(CallSelfTest.key) private var callSelfTest = false
    /// 「只测探针 A」（第八轮）。上面那个总开关的从属开关，**默认关**，
    /// 键名在 `CallSelfTest.aOnlyKey`。关着时自检照旧跑 D→A→B→C。
    @AppStorage(CallSelfTest.aOnlyKey) private var callSelfTestAOnly = false
    var onSave: () -> Void
    #if os(iOS)
    /// 已配对时，手填的两栏折起来（给排查用）。没配对时直接展开。
    @State private var showManual = false
    @State private var confirmUnpair = false
    @State private var confirmWithdraw = false
    /// 火山直连的 key 输入框（2026-10-21）。**只在这一页的内存里**，点「保存」才进钥匙串；
    /// 不绑 `AppSettings`（那会写进 UserDefaults）。
    @State private var cloudAppID = ""
    @State private var cloudToken = ""
    /// 「当前路径：…」那一行（2026-10-30）。页面开着时每两秒现查一次。
    /// 「当前路径」那一行：走的哪条路 + 延迟（延迟只在「诊断信息」打开时写，2026-11-30）。
    @State private var path: TransportPath?
    @State private var pathRTTms: Int?
    #endif

    /// 作为 sheet 弹出来时左上角给一个「取消」（Mac 上按 Esc 也关）。从配对引导页 push 进来时
    /// 传 false：那里已经有返回键。
    var showsCancel = true

    var body: some View {
        #if DEBUG
        // `-debugSettingsScroll language|recognition|calls|privacy|speech|diagnostics`：打开时滚到那一节
        // （截图用，模拟器上没法滑）。Release 里就是 `form` 本身。
        ScrollViewReader { proxy in
            form.task {
                guard let anchor = UserDefaults.standard.string(forKey: "debugSettingsScroll"), !anchor.isEmpty else { return }
                try? await Task.sleep(for: .milliseconds(600))
                proxy.scrollTo("settings.\(anchor)", anchor: .top)
            }
        }
        #else
        form
        #endif
    }

    private var form: some View {
        // 2026-11-28：原来是一列手排的 VStack，改成系统 Form——分组、说明小字、点按区域、
        // 大字号下的折行都交给系统。设置项和它们的行为一个没变。
        Form {
            connectionSection
            languageSection
            #if os(iOS)
            // 值班只在自己编的包里有（2026-12-03，`BuildFlavor`）：上架包里不显示开关，
            // 换成一句「后台时汇报怎么到」。编进了推送的包（2026-12-05）不要那一句：下面「通话」之后
            // 有完整的「回拨」一节。
            if DutyAvailability.isOffered(isStore: BuildFlavor.isStore) {
                Section {
                    Toggle("值班：退到后台也保持连接，能接回拨", isOn: $settings.onDuty)
                } footer: {
                    if BuildFlavor.hasPush {
                        Text("默认关。开着的话退到后台也一直连着 Mac，回拨直接在 App 里响，代价是退到后台期间一直占着扬声器（循环播静音）：会打断别的 App 的音乐、蓝牙耳机会被占住，也更耗电。关掉也能接回拨：Mac 会经推送叫你（见下面「回拨」）。")
                    } else {
                        Text("默认关。开着的话锁屏、切到别的 App 也能响铃接回拨，代价是退到后台期间一直占着扬声器（循环播静音）：会打断别的 App 的音乐、蓝牙耳机会被占住，也更耗电。关掉后 App 平时不占扬声器和麦克风，退后台不久会被系统冻住，回拨靠 Bark 通知兜底，点开通知再接。")
                    }
                }
            } else if !BuildFlavor.hasPush {
                Section {
                    Text("App 在后台时会被系统暂停。汇报会在你打开 App 时送到；如果配了通知（Bark），会先收到一条通知，点开就能听。")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } header: {
                    Text("回拨")
                }
            }
            // 识别在哪做（2026-10-20）：手机本机（iOS 26 的系统识别，默认）/ 火山（Mac）。
            Section {
                Picker("识别", selection: $settings.recognition) {
                    ForEach(RecognitionChoice.allCases, id: \.self) { choice in
                        Text(choice.label).tag(choice)
                    }
                }
                .pickerStyle(.segmented)
                .id("settings.recognition")
                HStack(spacing: Theme.Space.m) {
                    statusLine(model.recognitionStatusLine, active: model.clientASRActive)
                    Spacer(minLength: 0)
                    if settings.recognition == .onDevice, model.onDeviceStatus.fallback?.retryable == true {
                        Button("重试") { model.retryRecognition() }
                            .buttonStyle(.bordered).controlSize(.small)
                    }
                }
            } header: {
                Text("识别")
            } footer: {
                Text("手机本机：在 iPhone 上把话识别成字，只把字送给 Mac，不花火山的钱；第一次要下载系统的中文模型。用不了（系统低于 iOS 26、模型装不上、出错、Mac 上的网关太旧）时自动改用火山。")
            }
            speechSection
            Section {
                Toggle("回拨汇报念完不挂断，接着通话", isOn: $settings.continueAfterReport)
                    .id("settings.calls")
                Stepper(
                    settings.callIdleMinutes == 0
                        ? "通话里没动静也不自动挂断"
                        : "通话里 \(settings.callIdleMinutes) 分钟没动静就自动挂断",
                    value: $settings.callIdleMinutes, in: 0...60
                )
            } header: {
                Text("通话")
            } footer: {
                VStack(alignment: .leading, spacing: Theme.Space.xs) {
                    Text("念完不挂断：接了回拨、汇报念完之后电话不挂，可以直接说话回应或派新活，想结束自己挂；关掉则念完 2 秒自动挂断。没人说话、agent 也没在干活才算没动静——静音不花钱，自动挂断是防忘挂、省电。")
                    // 中国大陆店面不用 CallKit（2026-12-03，`CallKitRegion`）。
                    switch model.systemCallBackend {
                    case .callKit:
                        EmptyView()
                    case .liveCommunication:
                        Text("在你所在的地区，回拨会像来电一样响铃，显示为横幅或灵动岛；你打给 Mac 的通话在 App 里进行。")
                    case .none:
                        Text("在你所在的地区，Ahoy 不使用 iPhone 的系统通话界面：回拨在 App 里响铃并发通知，接听后直接播报；通话在 App 里进行。")
                    }
                }
            }
            // 回拨（真推送 WP6，2026-12-05，位置主人定的：紧跟「通话」）。只在编进了推送的包里有。
            // 值全在这里取好再传进去（`CallbackSection` 不盯 `AppModel`）；中继那边的读数它自己盯 registrar。
            if BuildFlavor.hasPush, model.demoActive {
                // 演示模式不碰推送（不要令牌、不找中继），这一节没有可设的。
                Section {
                    Text("演示模式不使用推送。连上自己的 Mac 之后，这里可以设置回拨方式。")
                        .font(.footnote).foregroundStyle(.secondary)
                } header: {
                    Text("回拨")
                }
            } else if BuildFlavor.hasPush {
                CallbackSection(
                    snapshot: CallbackSnapshot(
                        availability: model.pushAvailability,
                        backend: model.systemCallBackend,
                        connected: model.connection == .connected,
                        macRegistered: model.pushRegisteredWithGateway,
                        gatewayAdvertised: model.pushGatewayAdvertised,
                        gatewayState: model.pushGatewayState,
                        testResult: model.pushTestResult,
                        environment: model.pushEnvironment?.environment
                    ),
                    registrar: model.pushRegistrar,
                    model: model,
                    settings: settings
                )
            }
            #if DEBUG
            debugSection
            #endif
            #endif
            #if os(macOS)
            // 控制台那三个启停按钮要靠它找到 gatewayctl.sh。iOS 上没有控制台，
            // 这一行不显示（值也用不上，见 `AppSettings.defaultRepoRoot`）。
            // 只在仓库模式显示（2026-12-06，§1.3 G）；打包模式（WP7）的服务不靠仓库路径。
            if model.serviceHome.mode == .repository {
                Section {
                    TextField("仓库路径", text: $settings.repoRoot, prompt: Text(AppSettings.defaultRepoRoot))
                } header: {
                    Text("仓库")
                } footer: {
                    Text("菜单栏里启停网关要用它拼出 scripts/gatewayctl.sh 的绝对路径。填错了按钮会报「起不来」。")
                }
            }
            #endif
            #if os(iOS)
            privacySection
            #endif
            // 诊断信息（2026-11-29，开源前）：排查用的读数默认藏着，打开才出现
            // （`AppSettings.showDiagnostics`）。日志文件的位置也收在这里。
            Section {
                Toggle("诊断信息", isOn: $settings.showDiagnostics)
                    .id("settings.diagnostics")
                if settings.showDiagnostics, let path = AppLog.fileURL?.path {
                    VStack(alignment: .leading, spacing: Theme.Space.xs) {
                        Text("日志文件")
                        Text(path)
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
            } footer: {
                #if os(macOS)
                Text("排查问题时打开：会话页多一行麦克风读数（送出了多少音频、音量多大），控制台「…」菜单里多出连接明细，这里显示日志文件的位置——报问题时附上它最有用。")
                #else
                Text("排查问题时打开：会话页多一行麦克风读数（送出了多少音频、音量多大），这里显示日志文件的位置——报问题时附上它最有用。")
                #endif
            }
        }
        .formStyle(.grouped)
        .navigationTitle("连接设置")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .toolbar {
            if showsCancel {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }
                }
            }
            ToolbarItem(placement: .confirmationAction) {
                if model.demoActive {
                    // 演示模式里没有要连的 Mac：只是关掉这一页。
                    Button("完成") { dismiss() }
                        .keyboardShortcut(.defaultAction)
                } else {
                    // 还没同意过的（iOS）：`onSave` → `connect()` 不连，先弹同意页（`AIConsent`）。
                    Button("保存并连接") {
                        settings.configured = true
                        onSave()
                        dismiss()
                    }
                    .keyboardShortcut(.defaultAction)
                }
            }
        }
        #if os(macOS)
        .frame(minWidth: 460, idealWidth: 520, minHeight: 360, idealHeight: 440)
        #endif
    }

    /// 「连接」这一节的标题。单独一个键（2026-12-12）：中文和「连接」按钮同字，英文是 Connection / Connect。
    private static var connectionHeader: LocalizedStringResource {
        LocalizedStringResource("SETTINGS_CONNECTION_SECTION", defaultValue: "连接")
    }

    /// 连接那一节：已配对 → 配对信息 +（折起来的）手填两栏；没配对 → 直接是手填两栏。
    @ViewBuilder
    private var connectionSection: some View {
        #if os(iOS)
        if model.demoActive {
            // 演示模式：不给填地址（填了也不连），说明一句，给个出口。
            Section {
                Text("演示模式不连接 Mac。要连自己的 Mac，先退出演示，再扫 Mac 上的配对码。")
                    .font(.callout)
                Button("退出演示") {
                    dismiss()
                    model.exitDemo()
                }
            } header: {
                Text(Self.connectionHeader)
            }
        } else if let name = pairedName {
            Section {
                pairedRow(name)
            } header: {
                Text(Self.connectionHeader)
            } footer: {
                Text("重新配对：在 Mac 菜单栏点「显示配对码」，用 iPhone 相机再扫一次，新的会替掉旧的。")
            }
            Section {
                DisclosureGroup("手动填写", isExpanded: $showManual) { manualFields }
            } footer: {
                if showManual { manualFooter }
            }
        } else {
            Section {
                manualFields
            } header: {
                Text(Self.connectionHeader)
            } footer: {
                manualFooter
            }
        }
        #else
        Section {
            manualFields
        } header: {
            Text(Self.connectionHeader)
        } footer: {
            manualFooter
        }
        #endif
    }

    /// 语言（2026-11-28）：跟随系统 / 中文 / English。语音马上换；界面字下次启动换。
    private var languageSection: some View {
        Section {
            Picker("语言", selection: $settings.languagePreference) {
                Text("跟随系统").tag(AppLanguagePreference.system)
                // 两门语言的名字各用自己的写法，不随界面翻译。
                Text(verbatim: "中文").tag(AppLanguagePreference.zh)
                Text(verbatim: "English").tag(AppLanguagePreference.en)
            }
            .id("settings.language")
        } header: {
            Text("语言")
        } footer: {
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                if settings.voiceLanguage != AppLanguage.ui {
                    Text("界面文字重开 Ahoy 后换过来。")
                        .foregroundStyle(StatusTone.waiting.color)
                }
                #if os(iOS)
                Text("识别、播报和 agent 说的话马上换。英文要用手机本机识别和播报（下面两节选「手机本机」），第一次要下载系统的英文模型。")
                #else
                Text("Mac 上的按住说话走网关的火山语音，只会说中文；英文请在 iPhone 上用手机本机识别和播报。")
                #endif
            }
        }
    }

    #if os(iOS)
    /// 「更自然的声音」那段提示：按语音此刻的语言说去哪下载（界面可能还是上次的语言）。
    private var voiceHint: String {
        let standardOnly: String
        let download: String
        switch settings.voiceLanguage {
        case .zh:
            standardOnly = String(localized: "现在只有「标准」质量的中文语音，听着比较机械。")
            download = String(localized: "更自然的声音：iPhone「设置 → 辅助功能 → 朗读内容 → 声音 → 中文」里下载「增强」或「高级」语音（几十到几百 MB），回来点「刷新语音列表」。")
        case .en:
            standardOnly = String(localized: "现在只有「标准」质量的英文语音，听着比较机械。")
            download = String(localized: "更自然的声音：iPhone「设置 → 辅助功能 → 朗读内容 → 声音 → 英语」里下载「增强」或「高级」语音（几十到几百 MB），回来点「刷新语音列表」。")
        }
        return model.onlyStandardVoices ? standardOnly + (AppLanguage.ui == .en ? " " : "") + download : download
    }

    /// 系统语音的选择存两份（中文 / 英文），设置页只改此刻语言的那一份。
    private var systemVoiceSelection: Binding<String> {
        settings.voiceLanguage == .en ? $settings.systemVoiceIDEn : $settings.systemVoiceID
    }
    #endif

    /// 状态那一行：在用的时候绿字带勾。
    private func statusLine(_ text: String, active: Bool) -> some View {
        Label {
            Text(text)
        } icon: {
            Image(systemName: active ? StatusTone.ok.symbol : "circle.dashed")
        }
        .font(.caption)
        .foregroundStyle(active ? StatusTone.ok.color : .secondary)
    }

    #if os(iOS) && DEBUG
    /// 通话内发声自检（第七、八轮）：**只在 DEBUG 包里**（2026-11-28，开源前收起来）。
    /// 正式包里这一节整个没有，两个开关的默认值都是关，`CallProvider` / `AppModel` 读到的也就是关。
    @ViewBuilder
    private var debugSection: some View {
        Section {
            Toggle("通话内发声自检（调试）", isOn: $callSelfTest)
            if callSelfTest {
                // 从属开关：只在总开关开着时才出现，关着时行为和上一轮
                // （cb52311）逐字一样。
                Toggle("只测探针 A（440 Hz 长鸣）", isOn: $callSelfTestAOnly)
                Button("触发一通自检来电") { model.ringSelfTestCall() }
            }
        } header: {
            Text("调试")
        } footer: {
            VStack(alignment: .leading, spacing: Theme.Space.s) {
                Text("开着的时候，接听来电后只依次播 440 / 660 / 880 Hz 三段测试音（各 1.5 秒），不念播报、也不会自动挂断；结果在日志里搜「\(CallSelfTest.logPrefix)」。平时请关掉。")
                if callSelfTest {
                    Text("只测探针 A：接听后只播一声 3 秒的 440 Hz 长鸣（现有播放引擎，就是怀疑哑掉的那条路），停 0.5 秒，再用已经证明能出声的那条路补一声 0.4 秒的 880 Hz 短促标记音。听到「长鸣→滴」= 那条路是好的；只听到「滴」= 它确实一帧都没出去。")
                    Text(callSelfTestAOnly
                        ? "按下之后锁屏/全屏来电 UI 会响，接听，然后把手机放在耳边或外放，听「长鸣 → 滴」这两声。"
                        : "按下之后锁屏/全屏来电 UI 会响，接听，然后把手机放在耳边或外放听这三段音。")
                }
            }
        }
    }
    #endif

    #if os(iOS)
    /// 隐私（2026-12-09）：和连接前同意页同一份说明，随时能再看；隐私政策的链接；撤回同意。
    @ViewBuilder
    private var privacySection: some View {
        Section {
            VStack(alignment: .leading, spacing: Theme.Space.l) {
                Text("连上 Mac 之后：").font(.callout.weight(.semibold))
                ConsentDisclosure()
            }
            .padding(.vertical, Theme.Space.xs)
            .id("settings.privacy")
            PrivacyPolicyLink()
            if model.aiConsent != nil {
                Button("撤回同意并断开", role: .destructive) { confirmWithdraw = true }
                    .confirmationDialog("撤回同意？", isPresented: $confirmWithdraw, titleVisibility: .visible) {
                        Button("撤回并断开", role: .destructive) {
                            model.withdrawConsent()
                            dismiss()
                        }
                    } message: {
                        Text("Ahoy 会立刻断开和 Mac 的连接，在你再次同意之前不再连接。配对信息会留着，不用重新扫码。")
                    }
            }
        } header: {
            Text("隐私")
        } footer: {
            if let record = model.aiConsent {
                Text("你在 \(record.agreedAt.formatted(Date.FormatStyle(date: .abbreviated, time: .shortened, locale: AppLanguage.ui.formattingLocale))) 同意了以上内容。")
            } else if model.demoActive {
                Text("演示模式什么都不发出这台 iPhone，所以不需要同意。")
            } else {
                Text("你还没有同意。第一次连接 Mac 之前会先问你。")
            }
        }
    }

    /// 播报在哪合成（2026-10-21）：手机本机（系统语音 / 火山直连）/ 火山（Mac）。
    /// 和上面「识别」同一个样子：分段选择 + 一行状态 + 一段说明。
    @ViewBuilder
    private var speechSection: some View {
        Section {
            Picker("播报", selection: $settings.speechOutput) {
                ForEach(SpeechOutputChoice.allCases, id: \.self) { choice in
                    Text(choice.label).tag(choice)
                }
            }
            .pickerStyle(.segmented)
            .id("settings.speech")
            statusLine(model.speechStatusLine, active: model.clientTTSActive)
            if settings.speechOutput == .onDevice {
                Picker("合成", selection: $settings.speechEngine) {
                    ForEach(SpeechEngineChoice.allCases, id: \.self) { engine in
                        Text(engine.label).tag(engine)
                    }
                }
                .pickerStyle(.segmented)
                systemVoiceRows
            }
        } header: {
            Text("播报")
        } footer: {
            Text("手机本机：Mac 只把要念的字发过来，手机自己合成、自己播，网关不花合成的钱。系统语音免费、不联网；火山（手机直连）用你自己填的 key，花的是你自己的额度，连不上或超时就这一句改用系统语音。网关太旧时自动改回 Mac 合成。")
        }
        if settings.speechOutput == .onDevice, settings.speechEngine == .volcano {
            cloudRows
        }
    }

    /// 系统语音：选哪个、语速、试听、去哪下载更好的。
    /// 下载更好的语音在「设置 → 辅助功能 → 朗读内容」，那一页没有公开的跳转地址，
    /// 所以不放按钮，路径写在下面的 `voiceHint` 里（中英文都有）。
    @ViewBuilder
    private var systemVoiceRows: some View {
        Picker("系统语音", selection: systemVoiceSelection) {
            if let voice = model.activeSystemVoice {
                Text("自动（\(voice.label)）").tag("")
            } else {
                Text("自动（无）").tag("")
            }
            ForEach(model.systemVoices) { voice in
                Text(voice.label).tag(voice.id)
            }
        }
        .pickerStyle(.menu)
        HStack {
            Text("语速 \(SpeechRateMapping.label(settings.speechRate))").monospacedDigit()
            Slider(value: $settings.speechRate, in: SpeechRateMapping.range, step: 0.1)
                .accessibilityLabel("语速")
        }
        HStack(spacing: Theme.Space.m) {
            Button("试听") { model.previewSpeech() }
            Button("刷新语音列表") { model.refreshSystemVoices() }
        }
        .buttonStyle(.bordered).controlSize(.small)
        Text(voiceHint)
            .footnoteStyle(model.onlyStandardVoices ? StatusTone.waiting.color : .secondary)
    }

    /// 火山（手机直连）：key（钥匙串）、音色、每日上限。
    @ViewBuilder
    private var cloudRows: some View {
        Section {
            if model.hasCloudKey {
                HStack {
                    Label("已保存 key：App ID \(model.maskedCloudAppID)", systemImage: "key.fill")
                        .font(.callout).foregroundStyle(.secondary)
                    Spacer()
                    Button("清除", role: .destructive) { model.clearCloudKey() }
                        .buttonStyle(.bordered).controlSize(.small)
                }
            }
            TextField(model.hasCloudKey ? "换一个 App ID" : "火山 App ID", text: $cloudAppID)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            SecureField(model.hasCloudKey ? "换一个 Access Token" : "火山 Access Token", text: $cloudToken)
            Button("保存 key 到钥匙串") {
                model.saveCloudKey(appID: cloudAppID, accessToken: cloudToken)
                cloudAppID = ""
                cloudToken = ""
            }
            .disabled(cloudAppID.trimmingCharacters(in: .whitespaces).isEmpty || cloudToken.trimmingCharacters(in: .whitespaces).isEmpty)
            TextField("音色", text: $settings.cloudVoice, prompt: Text(VolcTTS.defaultVoice))
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .font(.callout.monospaced())
            Stepper(
                settings.cloudDailyCap == 0
                    ? "每天火山直连不设上限"
                    : "每天火山直连最多 \(String(settings.cloudDailyCap)) 字",
                value: $settings.cloudDailyCap, in: 0...200_000, step: 1000
            )
        } header: {
            Text("火山（手机直连）")
        } footer: {
            Text("今天已用 \(String(settings.cloudCapToday.used)) 字。到了上限当天改用系统语音；固定句（问候、回执、确认）合成一次就存在手机上，之后不再花钱。key 只存在这台 iPhone 的钥匙串里，不写日志、不发给 Mac。")
        }
    }

    /// 已配对的那台 Mac 的短名。地址是空的就是没配对。
    private var pairedName: String? {
        PairingLink.shortName(ofGatewayURL: settings.gatewayURL)
    }

    /// 「已配对：your-mac · 当前路径 · 取消配对」。
    @ViewBuilder
    private func pairedRow(_ name: String) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
            Label {
                Text("已配对：\(name)").font(.body.weight(.semibold))
            } icon: {
                Image(systemName: "laptopcomputer").foregroundStyle(.tint)
            }
            // 当前走的哪条路（2026-10-30，用户定的：只在这里显示，别的页面不加东西）。
            Text(TransportPath.line(path, rttMs: settings.showDiagnostics ? pathRTTms : nil))
                .font(.caption).foregroundStyle(.secondary)
                .task {
                    while !Task.isCancelled {
                        (path, pathRTTms) = await model.client.currentPath()
                        try? await Task.sleep(for: .seconds(2))
                    }
                }
        }
        .accessibilityElement(children: .combine)
        Button("取消配对", role: .destructive) { confirmUnpair = true }
            .confirmationDialog("忘掉这台 Mac 的地址和密钥？", isPresented: $confirmUnpair, titleVisibility: .visible) {
                Button("取消配对", role: .destructive) {
                    model.unpair()
                    dismiss()
                }
            }
    }
    #endif

    /// 网关地址 + token 两栏。
    @ViewBuilder
    private var manualFields: some View {
        TextField("网关地址", text: $settings.gatewayURL, prompt: Text(AppSettings.gatewayURLPlaceholder))
            .font(.body.monospaced())
            #if os(iOS)
            .keyboardType(.URL)
            .textInputAutocapitalization(.never)
            .autocorrectionDisabled()
            #endif
        // 用 TextField 而不是 SecureField：这不是密码，是 .env 里的
        // WS_AUTH_TOKEN，看得见才好核对（默认还是空的）。界面上不提 .env / 变量名（2026-11-30）。
        TextField("Token", text: $settings.token, prompt: Text("Mac 上设的连接口令，没设就留空"))
            .font(.body.monospaced())
            #if os(iOS)
            .textInputAutocapitalization(.never)
            .autocorrectionDisabled()
            #endif
    }

    private var manualFooter: some View {
        #if os(iOS)
        Text("网关地址填 Mac 的地址：同一个 Wi-Fi 下可以填 ws://192.168.1.20:8092 这样的地址；用 Tailscale 时填 Mac 的名字，以 .ts.net 结尾（ws://你的Mac名.tailXXXX.ts.net:8092），不要填 100. 开头的数字地址，iPhone 会拦下它。Token 是 Mac 上设的连接口令，没设就留空。扫配对码最省事，这两栏会自动填好。")
        #else
        Text("连这台 Mac 上的网关就填 ws://127.0.0.1:8092。Token 是网关设的连接口令，没设就留空。")
        #endif
    }
}

#if os(iOS)
/// 「回拨」那一节要的、从 `AppModel` 取的值（真推送 WP6）。按值传进去：这一节不盯 `AppModel`，
/// 值没变 SwiftUI 就不重算它。
struct CallbackSnapshot: Equatable {
    var availability: PushRegistrationPolicy.Availability
    var backend: SystemCallBackend
    var connected: Bool
    var macRegistered: Bool
    var gatewayAdvertised: Bool?
    var gatewayState: PushState?
    var testResult: PushTestResult?
    var environment: ApsEnvironment?
}

/// iPhone 设置页的「回拨」（真推送 WP6，设计 §3.11；位置主人定的，紧跟「通话」）：
/// 状态一句话 / 方式（响铃 | 通知 | 关）/ 发一个测试通知。字全在 `PushSettingsText`（有单测）。
///
/// 只盯两样：`AppSettings`（方式、诊断开关、值班、配没配对）和 `PushRegistrar`（中继那边手上的
/// handle、上次登记的错——这两样 `AppModel` 不转发）。`AppModel` 只拿来调方法。
struct CallbackSection: View {
    let snapshot: CallbackSnapshot
    let registrar: PushRegistrar?
    let model: AppModel
    @ObservedObject var settings: AppSettings

    /// 测试帧发出去了、还在等 Mac 回。
    @State private var testing = false
    @State private var testOutcome: PushSettingsText.TestOutcome?
    @State private var testTimeout: Task<Void, Never>?

    var body: some View {
        if let registrar {
            RegistrarReader(registrar: registrar) { held, relayError in
                section(held: held, relayError: relayError)
            }
        } else {
            section(held: [], relayError: nil)
        }
    }

    private func section(held: Set<PushHandleKind>, relayError: RelayError?) -> some View {
        let mode = settings.pushCallbackMode
        let status = PushSettingsText.status(PushSettingsText.Inputs(
            availability: snapshot.availability,
            backend: snapshot.backend,
            mode: mode,
            paired: PairingLink.shortName(ofGatewayURL: settings.gatewayURL) != nil,
            macRegistered: snapshot.macRegistered,
            relayProblem: PushSettingsText.RelayProblem(relayError)
        ))
        return Section {
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                LabeledContent("状态") {
                    Text(status.text)
                        .foregroundStyle(color(status.tone))
                        .multilineTextAlignment(.trailing)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if settings.showDiagnostics {
                    Text(verbatim: PushSettingsText.diagnostics(
                        environment: snapshot.environment, heldKinds: held, relayError: relayError,
                        gatewaySupportsPush: snapshot.gatewayAdvertised, gatewayState: snapshot.gatewayState
                    ))
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                }
            }
            if status.action == .openNotificationSettings {
                Button("打开通知设置") { openNotificationSettings() }
            }
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                LabeledContent("方式") {
                    Picker("方式", selection: modeBinding) {
                        ForEach(PushSettingsText.choices(systemCallEnabled: snapshot.backend.ringsAsCall), id: \.self) { choice in
                            Text(PushSettingsText.label(choice)).tag(choice)
                        }
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .fixedSize()
                }
                if let note = PushSettingsText.modeNote(systemCallEnabled: snapshot.backend.ringsAsCall, mode: mode) {
                    Text(note).footnoteStyle()
                }
            }
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                Button(action: sendTest) {
                    HStack {
                        Text("发一个测试通知")
                        Spacer(minLength: Theme.Space.m)
                        if testing {
                            ProgressView()
                        } else {
                            Image(systemName: "chevron.right")
                                .font(.footnote.weight(.semibold))
                                .foregroundStyle(.tertiary)
                                .accessibilityHidden(true)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .disabled(testing || mode == .off)
                if let outcome = testOutcome, !testing {
                    let line = PushSettingsText.test(outcome)
                    Text(line.text).footnoteStyle(line.ok ? .secondary : StatusTone.waiting.color)
                }
            }
        } header: {
            Text("回拨")
        } footer: {
            Text(PushSettingsText.footer(mode: mode, dutyOn: settings.onDuty))
        }
        .onChange(of: snapshot.testResult) { _, result in
            guard testing, let result else { return }
            finishTest(.answered(result))
        }
        .onDisappear {
            testTimeout?.cancel()
            testTimeout = nil
        }
    }

    /// 分段选择：报不了系统来电时「响铃」显示成「通知」（`PushSettingsText.displayed` / `stored`）。
    private var modeBinding: Binding<PushCallbackMode> {
        Binding(
            get: { PushSettingsText.displayed(settings.pushCallbackMode, systemCallEnabled: snapshot.backend.ringsAsCall) },
            set: { picked in
                let next = PushSettingsText.stored(
                    picked: picked, current: settings.pushCallbackMode, systemCallEnabled: snapshot.backend.ringsAsCall)
                // 要通知的方式：走启动时那条问权限的路（没问过才弹框，问过的只回答当前状态）。
                if PushSettingsText.needsNotificationPermission(next) {
                    model.alerts.requestAuthorization()
                }
                model.setPushMode(next)
                testOutcome = nil
            }
        )
    }

    private func color(_ tone: PushSettingsText.Tone) -> Color {
        switch tone {
        case .ok: return StatusTone.ok.color
        case .problem: return StatusTone.waiting.color
        case .pending, .off: return .secondary
        }
    }

    private func sendTest() {
        testOutcome = nil
        guard model.sendPushTest(.notice) else {
            testOutcome = .notSent(connected: snapshot.connected)
            return
        }
        testing = true
        testTimeout?.cancel()
        testTimeout = Task { @MainActor in
            try? await Task.sleep(for: .seconds(PushSettingsText.testTimeoutSeconds))
            guard !Task.isCancelled, testing else { return }
            finishTest(.timedOut)
        }
    }

    private func finishTest(_ outcome: PushSettingsText.TestOutcome) {
        testing = false
        testOutcome = outcome
        testTimeout?.cancel()
        testTimeout = nil
    }

    /// 直达系统设置里本 App 的通知页（iOS 16+）。
    private func openNotificationSettings() {
        if let url = URL(string: UIApplication.openNotificationSettingsURLString) {
            UIApplication.shared.open(url)
        }
    }
}

/// 只盯 `PushRegistrar` 的那一小层：它的两个读数变了只重算「回拨」这一节。
private struct RegistrarReader<Content: View>: View {
    @ObservedObject var registrar: PushRegistrar
    @ViewBuilder let content: (Set<PushHandleKind>, RelayError?) -> Content

    var body: some View {
        content(registrar.heldKinds, registrar.lastRelayError)
    }
}
#endif
