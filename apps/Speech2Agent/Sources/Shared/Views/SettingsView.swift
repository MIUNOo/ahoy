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
    /// 火山直连的 key 输入框（2026-10-21）。**只在这一页的内存里**，点「保存」才进钥匙串；
    /// 不绑 `AppSettings`（那会写进 UserDefaults）。
    @State private var cloudAppID = ""
    @State private var cloudToken = ""
    /// 「当前路径：…」那一行（2026-10-30）。页面开着时每两秒现查一次。
    @State private var pathLine = TransportPath.line(nil, rttMs: nil)
    #endif

    var body: some View {
        #if os(iOS)
        // 加了「播报」那一节（2026-10-21）之后 iPhone 上一屏放不下：整页可以滚。
        ScrollView { form }
        #else
        form
        #endif
    }

    private var form: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("连接设置").font(.title2).bold()
            #if os(iOS)
            if let name = pairedName {
                pairedRow(name)
                DisclosureGroup("手动填写", isExpanded: $showManual) { manualFields }
                    .font(.callout)
            } else {
                manualFields
            }
            #else
            manualFields
            #endif
            #if os(iOS)
            VStack(alignment: .leading, spacing: 6) {
                Toggle("值班：退到后台也保持连接，能接回拨", isOn: $settings.onDuty)
                Text("开着的话锁屏、切到别的 App 也能响铃接回拨，代价是更耗电；关掉之后退后台不久 App 就会被系统冻住，只能靠 Bark 通知兜底。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
            #if os(iOS)
            // 识别在哪做（2026-10-20）：手机本机（iOS 26 的系统识别，默认）/ 火山（Mac）。
            VStack(alignment: .leading, spacing: 6) {
                Picker("识别", selection: $settings.recognition) {
                    ForEach(RecognitionChoice.allCases, id: \.self) { choice in
                        Text(choice.label).tag(choice)
                    }
                }
                .pickerStyle(.segmented)
                HStack(spacing: 8) {
                    Text(model.recognitionStatusLine)
                        .font(.caption).foregroundStyle(model.clientASRActive ? .green : .secondary)
                    if settings.recognition == .onDevice, model.onDeviceStatus.fallback?.retryable == true {
                        Button("重试") { model.retryRecognition() }
                            .buttonStyle(.bordered).controlSize(.mini)
                    }
                }
                Text("手机本机：在 iPhone 上把话识别成字，只把字送给 Mac，不花火山的钱；第一次要下载系统的中文模型。用不了（系统低于 iOS 26、模型装不上、出错、Mac 上的网关太旧）时自动改用火山。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
            #if os(iOS)
            speechSection
            #endif
            #if os(iOS)
            VStack(alignment: .leading, spacing: 6) {
                Toggle("回拨汇报念完不挂断，接着通话", isOn: $settings.continueAfterReport)
                Text("开着：接了回拨、汇报念完之后电话不挂，可以直接说话回应或派新活，想结束自己挂。关掉：念完 2 秒自动挂断（以前的样子）。")
                    .font(.caption2).foregroundStyle(.secondary)
                Stepper(
                    settings.callIdleMinutes == 0
                        ? "通话里没动静也不自动挂断"
                        : "通话里 \(settings.callIdleMinutes) 分钟没动静就自动挂断",
                    value: $settings.callIdleMinutes, in: 0...60
                )
                Text("没人说话、agent 也没在干活才算没动静。静音不花钱，这是防忘挂、省电。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
            #if os(iOS)
            // 调试开关，刻意摆在最下面、字最小：它不是给日常用的。
            VStack(alignment: .leading, spacing: 6) {
                Toggle("通话内发声自检（调试）", isOn: $callSelfTest)
                Text("开着的时候，接听来电后只依次播 440 / 660 / 880 Hz 三段测试音（各 1.5 秒），不念播报、也不会自动挂断；结果在日志里搜「\(CallSelfTest.logPrefix)」。平时请关掉。")
                    .font(.caption2).foregroundStyle(.secondary)
                if callSelfTest {
                    // 从属开关：只在总开关开着时才出现，关着时行为和上一轮
                    // （cb52311）逐字一样。缩进一格，读起来就知道它管的是
                    // 上面那件事的一个模式，不是另一件事。
                    Toggle("只测探针 A（440 Hz 长鸣）", isOn: $callSelfTestAOnly)
                        .padding(.leading, 16)
                    Text("上一轮三段音连着响，分不清第一声到底有没有响。开着这个：接听后只播一声 3 秒的 440 Hz 长鸣（现有播放引擎，就是怀疑哑掉的那条路），停 0.5 秒，再用已经证明能出声的那条路补一声 0.4 秒的 880 Hz 短促标记音。听到「长鸣→滴」= 那条路是好的；只听到「滴」= 它确实一帧都没出去。")
                        .font(.caption2).foregroundStyle(.secondary)
                        .padding(.leading, 16)
                    Button("触发一通自检来电") { model.ringSelfTestCall() }
                        .buttonStyle(.bordered)
                    Text(callSelfTestAOnly
                        ? "按下之后锁屏/全屏来电 UI 会响，接听，然后把手机放在耳边或外放，听「长鸣 → 滴」这两声。"
                        : "按下之后锁屏/全屏来电 UI 会响，接听，然后把手机放在耳边或外放听这三段音。")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
            #endif
            #if os(macOS)
            // 控制台那三个启停按钮要靠它找到 gatewayctl.sh。iOS 上没有控制台，
            // 这一行不显示（值也用不上，见 `AppSettings.defaultRepoRoot`）。
            VStack(alignment: .leading, spacing: 6) {
                Text("仓库路径").font(.caption).foregroundStyle(.secondary)
                TextField(AppSettings.defaultRepoRoot, text: $settings.repoRoot)
                    .textFieldStyle(.roundedBorder)
                Text("菜单栏里启停网关要用它拼出 scripts/gatewayctl.sh 的绝对路径。填错了按钮会报「起不来」。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
            if let path = AppLog.fileURL?.path {
                Text("日志：\(path)").font(.caption2).foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            Spacer()
            HStack {
                Spacer()
                Button("保存并连接") {
                    settings.configured = true
                    onSave()
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(minWidth: 420, minHeight: 320)
    }

    #if os(iOS)
    /// 播报在哪合成（2026-10-21）：手机本机（系统语音 / 火山直连）/ 火山（Mac）。
    /// 和上面「识别」同一个样子：分段选择 + 一行状态 + 一段说明。
    @ViewBuilder
    private var speechSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Picker("播报", selection: $settings.speechOutput) {
                ForEach(SpeechOutputChoice.allCases, id: \.self) { choice in
                    Text(choice.label).tag(choice)
                }
            }
            .pickerStyle(.segmented)
            Text(model.speechStatusLine)
                .font(.caption).foregroundStyle(model.clientTTSActive ? .green : .secondary)
            if settings.speechOutput == .onDevice {
                Picker("合成", selection: $settings.speechEngine) {
                    ForEach(SpeechEngineChoice.allCases, id: \.self) { engine in
                        Text(engine.label).tag(engine)
                    }
                }
                .pickerStyle(.segmented)
                systemVoiceRows
                if settings.speechEngine == .volcano {
                    cloudRows
                }
            }
            Text("手机本机：Mac 只把要念的字发过来，手机自己合成、自己播，网关不花合成的钱。系统语音免费、不联网；火山（手机直连）用你自己填的 key，花的是你自己的额度，连不上或超时就这一句改用系统语音。网关太旧时自动改回 Mac 合成。")
                .font(.caption2).foregroundStyle(.secondary)
        }
    }

    /// 系统语音：选哪个、语速、试听、去哪下载更好的。
    @ViewBuilder
    private var systemVoiceRows: some View {
        HStack {
            Text("系统语音").font(.callout)
            Spacer()
            Picker("系统语音", selection: $settings.systemVoiceID) {
                Text("自动（\(model.activeSystemVoice?.label ?? "无")）").tag("")
                ForEach(model.systemVoices) { voice in
                    Text(voice.label).tag(voice.id)
                }
            }
            .pickerStyle(.menu)
        }
        HStack {
            Text("语速 \(SpeechRateMapping.label(settings.speechRate))").font(.callout).monospacedDigit()
            Slider(value: $settings.speechRate, in: SpeechRateMapping.range, step: 0.1)
        }
        HStack(spacing: 8) {
            Button("试听") { model.previewSpeech() }
                .buttonStyle(.bordered).controlSize(.small)
            Button("刷新语音列表") { model.refreshSystemVoices() }
                .buttonStyle(.bordered).controlSize(.small)
            Button("打开系统设置") { openSystemSettings() }
                .buttonStyle(.bordered).controlSize(.small)
        }
        Text((model.onlyStandardVoices ? "现在只有「标准」质量的中文语音，听着比较机械。" : "")
            + "更自然的声音：iPhone「设置 → 辅助功能 → 朗读内容 → 声音 → 中文」里下载「增强」或「高级」语音（几十到几百 MB），回来点「刷新语音列表」。")
            .font(.caption2).foregroundStyle(model.onlyStandardVoices ? .orange : .secondary)
    }

    /// 火山（手机直连）：key（钥匙串）、音色、每日上限。
    @ViewBuilder
    private var cloudRows: some View {
        VStack(alignment: .leading, spacing: 6) {
            if model.hasCloudKey {
                HStack {
                    Text("已保存 key：App ID \(model.maskedCloudAppID)").font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("清除", role: .destructive) { model.clearCloudKey() }
                        .buttonStyle(.bordered).controlSize(.mini)
                }
            }
            TextField(model.hasCloudKey ? "换一个 App ID" : "火山 App ID", text: $cloudAppID)
                .textFieldStyle(.roundedBorder)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            SecureField(model.hasCloudKey ? "换一个 Access Token" : "火山 Access Token", text: $cloudToken)
                .textFieldStyle(.roundedBorder)
            Button("保存 key 到钥匙串") {
                model.saveCloudKey(appID: cloudAppID, accessToken: cloudToken)
                cloudAppID = ""
                cloudToken = ""
            }
            .buttonStyle(.bordered).controlSize(.small)
            .disabled(cloudAppID.trimmingCharacters(in: .whitespaces).isEmpty || cloudToken.trimmingCharacters(in: .whitespaces).isEmpty)
            HStack {
                Text("音色").font(.callout)
                TextField(VolcTTS.defaultVoice, text: $settings.cloudVoice)
                    .textFieldStyle(.roundedBorder)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .font(.caption)
            }
            Stepper(
                settings.cloudDailyCap == 0
                    ? "每天火山直连不设上限"
                    : "每天火山直连最多 \(settings.cloudDailyCap) 字",
                value: $settings.cloudDailyCap, in: 0...200_000, step: 1000
            )
            Text("今天已用 \(settings.cloudCapToday.used) 字。到了上限当天改用系统语音；固定句（问候、回执、确认）合成一次就存在手机上，之后不再花钱。key 只存在这台 iPhone 的钥匙串里，不写日志、不发给 Mac。")
                .font(.caption2).foregroundStyle(.secondary)
        }
    }

    /// 「打开系统设置」：iOS 不让第三方 App 直达「辅助功能 → 朗读内容」，先试设置首页，
    /// 打不开就退到本 App 的设置页（从那里返回一级就是设置首页）。
    private func openSystemSettings() {
        let fallback = URL(string: UIApplication.openSettingsURLString)
        guard let root = URL(string: "App-prefs:") else { return }
        UIApplication.shared.open(root) { opened in
            if !opened, let fallback { UIApplication.shared.open(fallback) }
        }
    }

    /// 已配对的那台 Mac 的短名。地址是空的就是没配对。
    private var pairedName: String? {
        PairingLink.shortName(ofGatewayURL: settings.gatewayURL)
    }

    /// 「已配对：your-mac · 重新配对 / 取消配对」。
    private func pairedRow(_ name: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("已配对：\(name)").font(.body.weight(.semibold))
            // 当前走的哪条路（2026-10-30，用户定的：只在这里显示，别的页面不加东西）。
            Text(pathLine).font(.caption).foregroundStyle(.secondary)
                .task {
                    while !Task.isCancelled {
                        let (path, rtt) = await model.client.currentPath()
                        pathLine = TransportPath.line(path, rttMs: rtt)
                        try? await Task.sleep(for: .seconds(2))
                    }
                }
            Text("重新配对：在 Mac 菜单栏点「显示配对码」，用 iPhone 相机再扫一次，新的会替掉旧的。")
                .font(.caption2).foregroundStyle(.secondary)
            Button("取消配对", role: .destructive) { confirmUnpair = true }
                .confirmationDialog("忘掉这台 Mac 的地址和密钥？", isPresented: $confirmUnpair) {
                    Button("取消配对", role: .destructive) {
                        model.unpair()
                        dismiss()
                    }
                }
        }
    }
    #endif

    /// 网关地址 + token 两栏。
    @ViewBuilder
    private var manualFields: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("网关地址").font(.caption).foregroundStyle(.secondary)
            TextField(AppSettings.gatewayURLPlaceholder, text: $settings.gatewayURL)
                .textFieldStyle(.roundedBorder)
                #if os(iOS)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                #endif
            #if os(iOS)
            Text("填 Mac 的地址，如 ws://192.168.x.x:8092 或 Tailscale 的 ws://你的Mac名.tailXXXX.ts.net:8092（MagicDNS 主机名，别填裸 IP，ATS 不放行）。")
                .font(.caption2).foregroundStyle(.secondary)
            #else
            Text("本机联调用 ws://127.0.0.1:8092；手机走 Tailscale 时换成这台 Mac 的地址。")
                .font(.caption2).foregroundStyle(.secondary)
            #endif
        }
        VStack(alignment: .leading, spacing: 6) {
            Text("Token").font(.caption).foregroundStyle(.secondary)
            // 用 TextField 而不是 SecureField：这不是密码，是 .env 里的
            // WS_AUTH_TOKEN，看得见才好核对（默认还是空的）。
            TextField("对应 .env 的 WS_AUTH_TOKEN，留空表示不校验", text: $settings.token)
                .textFieldStyle(.roundedBorder)
                #if os(iOS)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                #endif
        }
    }
}
