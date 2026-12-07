// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI

/// Mac 主窗口首页 = **网关控制台**（2026-09-24 第二轮）。
///
/// 上一轮把这些塞进了菜单栏下拉，是误解了用户：用户要的是一个专门的界面，
/// 打开 Mac App 第一眼就是它。从上到下三节，顺序就是信息层级：
///
/// 1. 网关：大开关 + 状态行（运行中 · 已运行多久）+ 关掉的代价；重启在「…」里
/// 2. 手机：连没连上、连了多久 / 没连的原因、地址、显示配对码
/// 3. 服务状态：任务服务、语音识别、语音合成——拿不到就是「未知」，不装成「正常」
///
/// 状态全部来自 `AppModel`（和菜单栏共用一份），这里不存任何状态副本，只存
/// 「码有没有在显示」和「地址问到了没有」这两样纯界面的东西。
struct ConsoleView: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var navigation: MainNavigation
    @State private var pairing: PairingCard.Phase?
    @State private var address: ConsoleAddress?
    @State private var window: NSWindow?
    /// 「重启任务服务」按下时有任务在跑：先问的那句话。nil = 没在问。
    @State private var restartTaskQuestion: String?
    /// 「…」▸ 远程连接 ▸「中转地址…」那一页开着没有（2026-10-30）。
    @State private var showRemote = false
    /// 「…」▸「AI 接口…」那一页开着没有（2026-11-05，多接口）。
    @State private var showProviders = false
    /// 「…」▸「允许的文件夹…」那一页开着没有（2026-11-28，选项目）。
    @State private var showAllowedDirs = false
    /// 「…」▸「云端语音…」「高级设置…」（2026-12-06，WP10）。
    @State private var showCloudVoice = false
    @State private var showAdvanced = false
    /// 任务服务那一行「现在重启」按下、有活在跑：在行内问（不弹 alert）。
    @State private var confirmTaskUpdate = false
    /// 首启清单全做完后点了 ×（`SetupChecklist.dismissedKey`）。
    @AppStorage(SetupChecklist.dismissedKey) private var setupDismissed = false

    var body: some View {
        // 版本对不上的横幅（2026-12-06，§6.2）：和会话列表一样钉在最上面；真对不上的是下面那张卡片。
        let versionNotice = VersionSkewNotice.make(model.protocolCompatibility, side: .mac)
        VStack(spacing: 0) {
            VersionSkewBanner(notice: versionNotice)
            ScrollView {
                VStack(alignment: .leading, spacing: Theme.Space.xxl) {
                    VersionSkewCard(notice: versionNotice)
                    // 首启清单（2026-12-06，WP9）：只在打包模式、网关那一节上面。
                    if let input = model.setupChecklistInput(dismissed: setupDismissed),
                       SetupChecklistCard.isVisible(input, model: model) {
                        SetupChecklistCard(
                            input: input,
                            onOpenAIProviders: { showProviders = true },
                            onOpenAllowedFolders: { showAllowedDirs = true },
                            onShowPairing: { showPairing() }
                        )
                    } else if model.migrationRun == .switchedBack {
                        // 刚切回之前的安装：这时已经是仓库模式（清单不再出现），这句单独说一次。
                        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                            Text("已经切回之前的安装。切换之后的会话留在 Ahoy 自己的数据里，之前那套看不到。")
                                .font(.callout).fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: Theme.Space.s)
                            Button("知道了") { model.migrationRun = nil }.fixedSize()
                        }
                        .padding(Theme.Space.xl)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .cardBackground()
                    }
                    gatewaySection
                    phoneSection
                    servicesSection
                }
                .padding(.horizontal, Theme.Space.page)
                .padding(.vertical, Theme.Space.page)
                .frame(maxWidth: 600, alignment: .leading)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .navigationTitle("控制台")
        .background(WindowReader(window: $window))
        .alert(
            "重启任务服务？",
            isPresented: Binding(
                get: { restartTaskQuestion != nil },
                set: { if !$0 { restartTaskQuestion = nil } }
            ),
            presenting: restartTaskQuestion
        ) { _ in
            Button("重启并打断", role: .destructive) { model.restartTaskServer() }
            Button("取消", role: .cancel) {}
        } message: { question in
            Text(question)
        }
        // 页面在屏幕上时才查。窗口在前台 3 秒一次；在后台（这台 Mac 当服务器
        // 用，窗口可能一挂一整天）放慢到 15 秒——每次都要 fork 一个 bash。
        .task {
            while !Task.isCancelled {
                await model.refreshGateway()
                let seconds: UInt64 = NSApp.isActive ? 3 : 15
                try? await Task.sleep(nanoseconds: seconds * 1_000_000_000)
            }
        }
        // 地址：出现时查一次；网关刚打开时再查一次（开之前可能是 Tailscale 没开，用户顺手一起开了）。
        // 只在这台 Mac 连着 tailnet 时才会去执行 Tailscale 的命令行（2026-12-07，`TailscalePresence`）：
        // 以前每次启动都执行，没登录 Tailscale 的账号上它会弹登录窗口。
        .task(id: model.console.switchState == .on) {
            address = await PairingSource.address(home: model.serviceHome)
            // 远程服务的状态也在这时读一眼（读一个小文件，不 fork 进程）；不进 3 秒那个刷新循环。
            model.refreshIrohRemote()
        }
        .sheet(isPresented: $showRemote) { RemoteConnectionSheet() }
        .sheet(isPresented: $showProviders) { AIProvidersSheet() }
        .sheet(isPresented: $showAllowedDirs) { AllowedDirsSheet() }
        .sheet(isPresented: $showCloudVoice) { CloudVoiceSheet() }
        .sheet(isPresented: $showAdvanced) { AdvancedSettingsSheet() }
        // 首启清单（打包模式）：出现时、「AI 接口」「允许的文件夹」关上时再问一次 task-server（不进 3 秒那个循环）。
        .task { await model.refreshSetupFacts() }
        .onChange(of: showProviders) { _, open in if !open { Task { await model.refreshSetupFacts() } } }
        .onChange(of: showAllowedDirs) { _, open in if !open { Task { await model.refreshSetupFacts() } } }
        // ── 配对码什么时候收（规则在 `PairingCodeGuard`，单测钉着）──
        .onDisappear { hidePairing(.disappeared) }
        .onChange(of: navigation.section) { _, section in hidePairing(.sectionChanged(to: section)) }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { note in
            if let window, (note.object as? NSWindow) === window { hidePairing(.windowResignedKey) }
        }
        // 窗口回到前台时再读一眼远程服务（用户可能刚在终端里装好 / 启停过它）。
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification)) { note in
            if let window, (note.object as? NSWindow) === window { model.refreshIrohRemote() }
        }
    }

    // ── 1. 网关 ──────────────────────────────────────────

    private var gatewaySection: some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            HStack(alignment: .center, spacing: Theme.Space.xl) {
                Text("网关").font(.title2.weight(.semibold))
                    .accessibilityAddTraits(.isHeader)
                Spacer()
                switchControl
                moreMenu
            }
            HStack(spacing: Theme.Space.m) {
                StatusDot(tone: gatewayTone, size: 9)
                Text(ConsoleText.gatewayLine(model.console.switchState, uptimeSeconds: uptime))
                    .font(.body)
            }
            .accessibilityElement(children: .combine)
            if let cost = ConsoleText.gatewayCost(model.console.switchState) {
                Text(cost).font(.callout).foregroundStyle(.secondary)
            }
            if let failure = model.console.failure {
                ConsoleProblemLabel(problem: failure, font: .callout)
            }
        }
        .padding(Theme.Space.xl)
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardBackground()
    }

    /// 网关跑了多久。只在开着、且拿到了这一帧时有。
    private var uptime: Int? {
        model.console.switchState == .on ? model.gatewayStatus?.uptimeSeconds : nil
    }

    /// 按下去之后**原地换成转圈**，脚本跑完、连接回来之后才换回开关
    /// （`GatewayConsole.switchState`，单测钉着）。
    @ViewBuilder
    private var switchControl: some View {
        switch model.console.switchState {
        case .busy:
            ProgressView().controlSize(.regular).frame(width: 60, height: 32)
        case .unknown, .on, .off:
            Toggle("网关开关", isOn: Binding(
                get: { model.console.switchState == .on },
                set: { model.controlGateway($0 ? .start : .stop) }
            ))
            .toggleStyle(.switch)
            .controlSize(.large)
            .labelsHidden()
            .disabled(model.console.switchState == .unknown)
        }
    }

    /// 重启和连接明细：给排查用，不和主开关抢位置。
    private var moreMenu: some View {
        Menu {
            Button("重启网关") { model.controlGateway(.restart) }
                .disabled(!model.console.isIdle || model.console.run != .running)
            // 常驻的 task-server 不随拉代码换新（2026-09-28 晚）。有任务在跑时先问一句。
            Button(TaskServerRestart.menuLabel) {
                if let question = TaskServerRestart.confirmation(for: model.taskServerProbe) {
                    restartTaskQuestion = question
                } else {
                    model.restartTaskServer()
                }
            }
            .disabled(model.taskServerRestarting)
            Divider()
            // AI 接口（2026-11-05）：DeepSeek / Kimi / 智谱… 的 Key 和模型名。Key 只进这台 Mac 的钥匙串。
            Button("AI 接口…") { showProviders = true }
            // 允许的文件夹（2026-11-28）：手机上的会话能在哪些文件夹里干活，加 / 删立刻生效。
            Button("允许的文件夹…") { showAllowedDirs = true }
            Divider()
            // 远程连接（2026-10-30）：状态两行 + 启停 + 改中转地址。细节只在这里，首页不放。
            Section("远程连接") {
                let remote = model.irohRemote ?? .absent
                Text(remote.statusLine(mode: model.serviceHome.mode, busy: model.irohBusy, failed: model.irohProblem != nil))
                Text(remote.relayLine(configured: model.irohRelayConfigured))
                Button("中转地址…") { showRemote = true }
                switch remote {
                case .starting, .online:
                    Button("停止远程服务") { model.controlIroh(.stop) }
                        .disabled(model.irohBusy)
                case .absent, .down:
                    Button("启动远程服务") { model.controlIroh(.start) }
                        .disabled(model.irohBusy)
                }
            }
            Divider()
            // 服务设置（2026-12-06，WP10）：不用再手改设置文件。两种模式都有；仓库模式页面上写明改的是仓库里的 .env。
            Button("云端语音…") { showCloudVoice = true }
            Button("高级设置…") { showAdvanced = true }
            // 逐条列，不按设备去重：一台设备可以同时开好几条连接。
            // 2026-11-29：地址和端口是排查用的，设置里开了「诊断信息」才列（`AppSettings.showDiagnostics`）。
            if settings.showDiagnostics {
                Divider()
                Section("连接明细") {
                    if let status = model.gatewayStatus, !status.clients.isEmpty {
                        ForEach(status.clients) { row in
                            Text("\(platformLabel(row)) \(row.peer)　连了 \(ConsoleText.duration(seconds: row.connectedSeconds))")
                        }
                    } else {
                        Text("没有连接")
                    }
                }
            }
        } label: {
            Image(systemName: "ellipsis.circle")
                .accessibilityLabel("更多")
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        .help(settings.showDiagnostics ? Text("更多：重启、AI 接口、远程连接、连接明细") : Text("更多：重启、AI 接口、远程连接"))
    }

    private var gatewayTone: StatusTone {
        switch model.console.switchState {
        case .on: return .ok
        case .off: return .idle
        case .unknown, .busy: return .waiting
        }
    }

    // ── 2. 手机 ──────────────────────────────────────────

    private var phoneSection: some View {
        let phone = PhoneSummary.make(
            gateway: model.console.switchState,
            status: model.gatewayStatus,
            phoneEverSeen: model.phoneEverSeen,
            link: ConsoleLink.from(model.connection)
        )
        return VStack(alignment: .leading, spacing: Theme.Space.m) {
            sectionTitle(String(localized: "手机"))
            Label {
                Text(phone.headline)
            } icon: {
                Image(systemName: phone.tone == .connected ? "iphone" : "iphone.slash")
                    .foregroundStyle(phone.tone == .connected ? StatusTone.ok.color : Color.secondary)
            }
            .font(.body)
            if let hint = phone.hint {
                Text(hint).font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            addressRow
            if let pairing {
                PairingCard(phase: pairing, qrSide: 240, mode: model.serviceHome.mode, onDismiss: { hidePairing(.dismissed) })
                    .padding(Theme.Space.xl)
                    .background(.background, in: RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
            } else {
                Button { showPairing() } label: {
                    Label("显示配对码", systemImage: "qrcode")
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .padding(.top, Theme.Space.xs)
            }
        }
        .padding(Theme.Space.xl)
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardBackground()
    }

    /// 「地址」「任务服务」那一列标签的宽度：英文（「Speech Recognition」）比中文长一截，不放宽就被截成省略号。
    private static var labelWidth: CGFloat { AppLanguage.ui == .en ? 140 : 64 }

    private var addressRow: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Text("地址").foregroundStyle(.secondary).frame(width: Self.labelWidth, alignment: .leading)
            switch address {
            case nil:
                Text("查询中…").foregroundStyle(.secondary)
            case .ready(let text)?:
                Text(text).textSelection(.enabled).font(.body.monospaced())
            case .lan(let text)?:
                // Tailscale 不在时的局域网地址（2026-10-25，D9）：标明出了这个 Wi-Fi 就连不上。
                Text(text).textSelection(.enabled).font(.body.monospaced())
                Label("仅同一 Wi-Fi", systemImage: "wifi").foregroundStyle(StatusTone.waiting.color)
            case .unavailable(let why)?:
                Text("未知 · \(why)").foregroundStyle(.secondary)
            }
        }
        .font(.callout)
    }

    // ── 3. 服务状态 ──────────────────────────────────────

    private var servicesSection: some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            sectionTitle(String(localized: "服务状态"))
            serviceRow(String(localized: "任务服务"), taskServerHealth)
            // 重启任务服务没成（2026-11-30）：就挂在这一行下面，带「打开日志」。
            if let problem = model.taskServerRestartProblem {
                ConsoleProblemLabel(problem: problem, font: .caption)
                    .padding(.leading, Self.labelWidth + Theme.Space.m)
            }
            // 打包模式：App 更新了、任务服务还跑着旧的，但手上有活（§6.3）。
            if let question = model.pendingTaskServerUpdate {
                pendingTaskUpdate(question)
                    .padding(.leading, Self.labelWidth + Theme.Space.m)
            }
            serviceRow(
                String(localized: "语音识别"),
                ServiceHealth.asr(model.gatewayStatus?.asr, gateway: model.console.switchState,
                                  cloudSpeech: model.gatewayStatus?.cloudSpeech)
            )
            serviceRow(
                String(localized: "语音合成"),
                ServiceHealth.tts(model.gatewayStatus?.tts, gateway: model.console.switchState,
                                  cloudSpeech: model.gatewayStatus?.cloudSpeech)
            )
            serviceRow(
                String(localized: "今日花费"),
                ServiceHealth.spend(model.gatewayStatus?.usage, gateway: model.console.switchState)
            )
        }
        .padding(Theme.Space.xl)
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardBackground()
    }

    /// 「任务服务会在当前任务结束后更新」+「现在重启」（确认写在行内）。
    @ViewBuilder
    private func pendingTaskUpdate(_ question: String) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                Label("任务服务会在当前任务结束后更新", systemImage: "arrow.triangle.2.circlepath")
                    .foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Theme.Space.s)
                if !confirmTaskUpdate {
                    Button("现在重启") { confirmTaskUpdate = true }
                        .buttonStyle(.link)
                        .fixedSize()
                        .disabled(model.taskServerRestarting)
                }
            }
            if confirmTaskUpdate {
                Text(question).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Spacer()
                    Button("取消", role: .cancel) { confirmTaskUpdate = false }
                    Button("重启并打断", role: .destructive) {
                        confirmTaskUpdate = false
                        model.restartTaskServer()
                    }
                }
            }
        }
        .font(.caption)
    }

    /// 任务服务那一行：旧版直接写「需要重启才能用打断」；正在重启 / 刚重启完
    /// 把结果写在下面。
    private var taskServerHealth: ServiceHealth {
        if model.taskServerRestarting {
            return ServiceHealth(tone: .unknown, label: String(localized: "重启中…"))
        }
        var health = ServiceHealth.taskServer(model.taskServerProbe)
        if let note = model.taskServerRestartNote {
            health.detail = [health.detail, note].compactMap { $0 }.joined(separator: " · ")
        }
        return health
    }

    private func serviceRow(_ name: String, _ health: ServiceHealth) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Text(name).foregroundStyle(.secondary).frame(width: Self.labelWidth, alignment: .leading)
            StatusDot(tone: tone(health.tone))
                .alignmentGuide(.firstTextBaseline) { $0[.bottom] - 1 }
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                Text(health.label).foregroundStyle(health.tone == .bad ? StatusTone.error.color : Color.primary)
                if let detail = health.detail {
                    Text(detail).font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                }
            }
        }
        .font(.callout)
        .accessibilityElement(children: .combine)
    }

    private func tone(_ tone: ServiceHealth.Tone) -> StatusTone {
        switch tone {
        case .ok: return .ok
        case .bad: return .error
        case .unknown: return .unknown
        }
    }

    /// 卡片里的小节标题。和「网关」那张卡片的大标题同一个位置、小一档。
    private func sectionTitle(_ text: String) -> some View {
        Text(text).font(.headline)
            .padding(.bottom, Theme.Space.xxs)
            .accessibilityAddTraits(.isHeader)
    }

    private func platformLabel(_ row: GatewayPeer) -> String {
        switch row.platform {
        case "ios": return "iPhone"
        case "macos": return "Mac"
        default: return row.isLoopback ? String(localized: "本机") : "?"
        }
    }

    // ── 配对码 ───────────────────────────────────────────

    private func showPairing() {
        pairing = .loading
        Task { @MainActor in
            let (offer, remote) = await model.pairingOffer()
            // 等 Tailscale 的那半秒里可能已经切走 / 失焦 / 点了收起。
            guard pairing == .loading else { return }
            pairing = .offer(offer, remote)
            if case .ready(let link, _) = offer {
                let text = "\(link.host):\(link.port)"
                address = PairingLink.hostKind(link.host) == .lan ? .lan(text) : .ready(text)
            }
        }
    }

    private func hidePairing(_ event: PairingCodeGuard.Event) {
        guard pairing != nil, !PairingCodeGuard.keepsShowing(after: event) else { return }
        pairing = nil
    }
}
/// 控制台上一条「没办成」（`ConsoleProblem`，2026-11-30）：红字一句人话，旁边「打开日志」在 Finder 里
/// 指出那份日志（文件还没有就打开日志文件夹）。退出码和脚本输出只在「诊断信息」打开时接在下面。
struct ConsoleProblemLabel: View {
    let problem: ConsoleProblem
    var font: Font = .callout
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xxs) {
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                Label(problem.text, systemImage: "xmark.octagon.fill")
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Theme.Space.s)
                Button("打开日志") { reveal() }
                    .buttonStyle(.link)
                    .fixedSize()
            }
            if settings.showDiagnostics, let detail = problem.diagnostic {
                Text(detail)
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .font(font)
    }

    private func reveal() {
        // 日志文件名跟着 LaunchAgent 的 label 走（`ServiceLayout.label`，2026-12-06）。
        let layout = model.serviceHome.layout
        let target = problem.log.url(in: layout)
        let folder = ConsoleProblem.Log.folder.url(in: layout)
        if FileManager.default.fileExists(atPath: target.path), problem.log.service != nil {
            NSWorkspace.shared.activateFileViewerSelecting([target])
        } else {
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            NSWorkspace.shared.open(folder)
        }
    }
}
#endif
