// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// App 首页：一行一个会话 —— 标题、目录、状态、最近活动。
///
/// 数据来自握手后的 `session_list` 快照 + `session_event` 增量，不轮询。
struct SessionListView: View {
    @EnvironmentObject private var model: AppModel
    /// 状态卡片要跟着地址变（配对 / 取消配对），得直接观察它。
    @EnvironmentObject private var settings: AppSettings
    @State private var showSettings = false
    @State private var showNewSession = false
    @State private var newWorkdir = ""
    /// 新会话钉哪家 AI 接口（2026-11-05）。打开「新会话」时设成服务端的默认那家。
    @State private var newProvider = ProviderMenu.claude
    /// 新会话的模型 / 强度（2026-11-14）。空 = 还没拿到列表，等 `models` 帧来了再填默认的。
    @State private var newModel = ""
    @State private var newCustomModel = ""
    @State private var newEffort: String?
    @State private var openedSessionID: String?
    #if os(iOS)
    /// 列表头一回出现时的「绑了就打开」补跑做过没有，见下面 `onAppear`。
    @State private var didColdAutoOpen = false
    #endif
    @State private var showPairingGuide = false
    /// 忙着 / 正在通话的会话归档前那个确认框（`ArchiveGuard`）。
    @State private var archiveAsk: ArchiveAsk?
    #if os(macOS)
    /// 从控制台被切过来时带着的那个会话（见 `MainNavigation.pendingSessionID`）。
    @EnvironmentObject private var navigation: MainNavigation
    #endif

    var body: some View {
        VStack(spacing: 0) {
            // 网关没连上时列表天然是空的——这条横幅就是把「空」的原因
            // 从「还没有会话」里摘出来，不然验收时撞到的就是这个坑
            // （重连了一千多次，屏幕上什么都看不出来）。
            #if os(macOS)
            // Mac 没有大标题，横幅钉在列表上面就行。iOS 的状态卡片放进了列表
            // 里（见 `list` 的 header），理由在那边。
            ConnectionBanner(
                status: model.connection,
                gatewayURL: model.settings.gatewayURL,
                failure: model.connectionFailure,
                selfInflicted: model.gatewayBannerNote
            )
            NotificationPermissionBanner(authorized: model.alerts.authorized)
            #endif
            // 英文要手机本机语音（2026-11-28）：列表页也挂，切了语言回到列表就看得到。
            LanguageSpeechBanner(message: model.languageSpeechNotice, canEnable: model.canEnableClientSpeech,
                                 onEnable: { model.enableClientSpeechForLanguage() })
            // Mac 没配云端语音（2026-11-30）：橙色提示，iPhone 上能开本机语音就带按钮，可以收起。
            LanguageSpeechBanner(message: model.cloudSpeechNotice, canEnable: model.canEnableClientSpeechForCloud,
                                 onEnable: { model.enableClientSpeechForCloudNotice() },
                                 icon: "speaker.slash", lineLimit: 6,
                                 onDismiss: { model.dismissCloudSpeechNotice() })
            list
        }
        .navigationTitle("会话")
        .navigationDestination(item: $openedSessionID) { _ in
            SessionView()
        }
        // 服务端也会主动把我们绑到某个会话上（没发 session_open 就派活时的
        // `on_agent_session`，以及启动参数指定的那条路）。绑上了就把会话页
        // 推出去 —— 不然 transcript 在后台哗哗地滚，屏幕还停在列表上。
        .onChange(of: model.boundSession?.id) { _, id in
            if let target = SessionAutoOpen.target(boundID: id, openedID: openedSessionID) {
                openedSessionID = target
            }
        }
        #if os(iOS)
        // iPhone 上 VoIP 推送冷启动：网关可能在这个列表建好之前就绑上了会话，上面的 `onChange`
        // 不会为建好那一刻已有的值触发，用户就停在列表上——所以列表**头一回**出现时补跑一次。
        // 只补这一回（`didColdAutoOpen`）：`onAppear` 和 `onChange(initial: true)` 在从会话页返回
        // 列表时都会再触发，那时会话页的 `onDisappear` 还没来得及解绑，会把 `openedSessionID`
        // 又写回刚离开的会话；页面没推出来、值却占着，之后再点这个会话就进不去了（2026-12-22）。
        .onAppear {
            guard !didColdAutoOpen else { return }
            didColdAutoOpen = true
            if let target = SessionAutoOpen.target(boundID: model.boundSession?.id,
                                                   openedID: openedSessionID) {
                openedSessionID = target
            }
        }
        #endif
        // 持续通话中从会话页回到列表 = 挂断（2026-10-06 用户改的规则，见 `SessionPageExit`）。
        .onChange(of: openedSessionID) { before, after in
            if SessionPageExit.hangsUp(inCall: model.inCall, openedBefore: before, openedAfter: after) {
                model.leftSessionPageInCall()
            }
        }
        #if os(macOS)
        // 这一页是被「Mac 在控制台时被绑进某个会话」切出来的：上面那个
        // onChange 在它出现之前就已经错过了，这里补推一次。
        .onAppear {
            if let id = navigation.takePendingSession() { openedSessionID = id }
        }
        #endif
        .safeAreaInset(edge: .bottom) {
            VStack(spacing: 0) {
                SessionOpBars()
                statusBar
            }
        }
        .toolbar {
            ToolbarItem {
                Button {
                    newWorkdir = ""
                    newProvider = model.providerMenu?.initialSelection ?? ProviderMenu.claude
                    // 再问一次：Mac 上可能刚填了一家的 Key。回来了选择器跟着变。
                    model.requestProviders()
                    resetModelPick()
                    model.requestModels(provider: chosenProvider, force: true)
                    showNewSession = true
                } label: {
                    Label("新会话", systemImage: "plus")
                }
                .keyboardShortcut("n", modifiers: .command)
                .help("新会话（⌘N）")
            }
            ToolbarItem {
                Button { showSettings = true } label: {
                    Label("设置", systemImage: "gearshape")
                }
                .keyboardShortcut(",", modifiers: .command)
                .help("设置（⌘,）")
            }
        }
        .sheet(isPresented: $showSettings) {
            NavigationStack {
                SettingsView(onSave: { model.startOrReconnect() })
            }
        }
        #if DEBUG
        // `-debugSheet settings|newSession`：一启动就把这张 sheet 弹出来（截图用，模拟器上没有手指）。
        .task {
            switch UserDefaults.standard.string(forKey: "debugSheet") {
            case "settings": showSettings = true
            case "newSession":
                newProvider = model.providerMenu?.initialSelection ?? ProviderMenu.claude
                model.requestProviders()
                resetModelPick()
                model.requestModels(provider: chosenProvider, force: true)
                showNewSession = true
            default: break
            }
        }
        #endif
        // 连接前的同意页要从根上弹：这一页开着的 sheet 先收掉（见 `PairingPrompts`）。
        .dismissesForConsent($showSettings)
        .dismissesForConsent($showNewSession)
        #if os(iOS)
        .sheet(isPresented: $showPairingGuide) {
            PairingGuideView(onManualSave: {
                showPairingGuide = false
                model.startOrReconnect()
            }, onDemo: model.canOfferDemo ? {
                showPairingGuide = false
                model.enterDemo()
            } : nil)
        }
        .dismissesForConsent($showPairingGuide)
        // 退出演示：演示里开着的会话页、各个 sheet 一起收掉。
        .onChange(of: model.demoActive) { _, active in
            if !active {
                openedSessionID = nil
                showNewSession = false
                showSettings = false
            }
        }
        .onChange(of: settings.configured) { _, configured in
            if configured { showPairingGuide = false }
        }
        #endif
        // 新会话页只吃值、套 `.equatable()`（2026-11-14）：通话还挂着时（离开会话页不挂断）
        // 这一页每 0.25 秒重画，不隔开的话打开着的「AI」/「模型」/「强度」下拉会跟着闪。
        .sheet(isPresented: $showNewSession) {
            NewSessionSheet(model: model, store: model.modelStore, projects: model.projectStore,
                            providerMenu: model.providerMenu,
                            isPresented: $showNewSession, workdir: $newWorkdir, provider: $newProvider,
                            modelPick: $newModel, customModel: $newCustomModel, effort: $newEffort,
                            openedSessionID: $openedSessionID)
                .equatable()
        }
    }

    private var list: some View {
        List {
            Section {
                if model.activeSessions.isEmpty {
                    // 就两种可能，字面上区分开：「未连接」是网关的问题（横幅 / 状态卡片
                    // 已经在说细节了，这里不重复），「还没有会话」才是真的没有历史。
                    emptyState
                        .listRowBackground(Color.clear)
                        .listRowSeparator(.hidden)
                }
                ForEach(model.activeSessions) { session in
                    Button {
                        model.open(sessionID: session.id)
                        openedSessionID = session.id
                    } label: {
                        row(session)
                    }
                    .buttonStyle(.plain)
                    // 左滑：最外侧「归档」、里面「置顶」（2026-10-05）。不许一滑到底：
                    // 归档是一下就让一行消失的操作，误触的代价比多点一下大。
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button { archiveTapped(session) } label: {
                            Label("归档", systemImage: "archivebox")
                        }
                        .tint(.red)
                        Button { model.togglePin(session) } label: {
                            Label(session.pinned ? "取消置顶" : "置顶",
                                  systemImage: session.pinned ? "pin.slash" : "pin")
                        }
                        .tint(.orange)
                    }
                    // Mac 右键 / iOS 长按：同样两件事。
                    .contextMenu {
                        Button { model.togglePin(session) } label: {
                            Label(session.pinned ? "取消置顶" : "置顶",
                                  systemImage: session.pinned ? "pin.slash" : "pin")
                        }
                        Button(role: .destructive) { archiveTapped(session) } label: {
                            Label("归档", systemImage: "archivebox")
                        }
                    }
                }
            } header: {
                #if os(iOS)
                listHeader
                #endif
            }
            // 已归档的会话：数量为 0 时不占地方。
            if !model.archivedSessions.isEmpty {
                Section {
                    NavigationLink {
                        ArchivedSessionsView()
                    } label: {
                        Label("已归档的会话", systemImage: "archivebox")
                            .badge(model.archivedSessions.count)
                    }
                }
            }
        }
        // 居中的 alert，不用 confirmationDialog：iOS 26 上后者变成挂在整个列表上的
        // 气泡，箭头指不到被滑的那一行，也没有显式的「取消」。
        .alert(
            archiveAsk?.confirmation.title ?? "",
            isPresented: Binding(get: { archiveAsk != nil }, set: { if !$0 { archiveAsk = nil } }),
            presenting: archiveAsk
        ) { ask in
            Button(ask.confirmation.confirmLabel, role: .destructive) {
                model.archive(ask.session, stop: ask.confirmation.stopsTasks, hangUp: ask.confirmation.hangsUp)
            }
            Button("取消", role: .cancel) {}
        } message: { ask in
            Text(ask.confirmation.message)
        }
    }

    @ViewBuilder
    private var emptyState: some View {
        if model.connection == .connected {
            ContentUnavailableView {
                Label("还没有会话", systemImage: "bubble.left.and.bubble.right")
            } description: {
                Text("点右上角的「+」新建一个。")
            }
        } else {
            ContentUnavailableView {
                Label("未连接", systemImage: "wifi.slash")
            } description: {
                Text("连上 Mac 上的网关之后，会话会出现在这里。")
            }
        }
    }

    private func archiveTapped(_ session: AgentSessionInfo) {
        switch model.archiveDecision(for: session) {
        case .archiveNow:
            model.archive(session, stop: false)
        case .confirm(let confirmation):
            archiveAsk = ArchiveAsk(session: session, confirmation: confirmation)
        }
    }

    #if os(iOS)
    /// iOS 的连接状态卡片和通知横幅：**放在列表第一节的 header 里**（2026-10-05）。
    ///
    /// 以前它们和列表一起摆在 VStack 里、夹在大标题和列表中间。那样导航栏认不出
    /// 列表是它的内容滚动视图：在顶上继续往下拉，大标题不跟着拉伸、状态行钉死
    /// 不动，列表却整块往下滑，中间露出一道空白；浅色下状态行那一条还是白底、
    /// 列表是灰底，一条硬边。放进列表之后，列表紧贴导航栏，大标题、状态行、会话行
    /// 作为一个整体跟手，背景也是同一块。
    private var listHeader: some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            if model.demoActive {
                // 演示模式：没有连接可说，换成那条一直挂着的「演示模式 · 退出」。
                DemoBar(onExit: { model.exitDemo() })
                    .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            } else {
                ConnectionStatusCard(
                    card: ConnectionCard.make(
                        gatewayURL: settings.gatewayURL,
                        isConnected: model.connection.isConnected,
                        isUnauthorized: model.connection.isUnauthorized,
                        failure: model.connectionFailure,
                        consentMissing: model.consentMissing
                    ),
                    onRetry: { model.retryConnection() },
                    onPair: { showPairingGuide = true },
                    onReviewConsent: { model.reviewConsent() },
                    onDemo: model.canOfferDemo ? { model.enterDemo() } : nil,
                    connectedInset: 0
                )
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            }
            // Mac 和 iPhone 版本对不上（2026-12-06，§6.2）：旧一点是横幅，真对不上是卡片。
            let versionNotice = VersionSkewNotice.make(model.protocolCompatibility, side: .phone)
            VersionSkewCard(notice: versionNotice)
            VersionSkewBanner(notice: versionNotice)
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            if !model.alerts.authorized {
                NotificationPermissionBanner(authorized: false)
                    .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            }
        }
        // header 默认是小号灰字、全大写；这里是正文级的卡片，按原样显示。
        .textCase(nil)
        .foregroundStyle(.primary)
        .listRowInsets(EdgeInsets(top: 0, leading: 0, bottom: Theme.Space.m, trailing: 0))
    }
    #endif

    /// 一行（2026-11-28 统一）：
    ///
    ///     ●  标题（📌）                        ⏵ 在跑
    ///        ~/项目/目录
    ///        DeepSeek · deepseek-chat · 11-05 14:20
    ///
    /// 状态是「图标 + 字」，不只靠颜色；读屏把一行合成一句。
    private func row(_ session: AgentSessionInfo) -> some View {
        HStack(alignment: .top, spacing: Theme.Space.m) {
            // 点：这个会话有事等你。**两种颜色**（2026-10-05，`AttentionDot`）：
            // 橙 = 等你批准（看过不算，批了才灭）；蓝 = 有新汇报没看（打开会话页
            // 看到文字就灭）。列表页上漏掉它，等于模型阻塞着而屏幕上什么都没有。
            //
            // 数字来自服务端的计数，`attentionSessions` 只是「等批准」的本地兜底：
            // 权限请求可能在 session_list 之前就推过来了（`send_pending_permissions`），
            // 那一刻服务端算的计数还没重新推。宁可多亮不可漏。
            dot(session)
                .frame(width: 18, height: 18)
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                    if session.pinned {
                        Image(systemName: "pin.fill")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                            .accessibilityLabel("已置顶")
                    }
                    Text(session.displayTitle)
                        .font(.body)
                        .lineLimit(2)
                    Spacer(minLength: Theme.Space.s)
                    StatusBadge(text: session.statusLabel, tone: StatusTone.session(session.status))
                        .layoutPriority(1)
                }
                if !session.workdir.isEmpty {
                    Text(session.workdir).font(.caption).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.head)
                }
                let meta = metaLine(session)
                if !meta.isEmpty {
                    Text(meta)
                        .font(.caption2).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.middle)
                }
            }
        }
        .contentShape(Rectangle())
        .padding(.vertical, Theme.Space.xs)
        .accessibilityElement(children: .combine)
    }

    /// 第三行：`接口 · 模型 · 时间`，哪样没有就省掉哪样（老网关不带接口和模型）。
    private func metaLine(_ session: AgentSessionInfo) -> String {
        [session.providerName ?? "", session.modelLabel, shortTime(session.lastActiveAt)]
            .filter { !$0.isEmpty }
            .joined(separator: " · ")
    }

    @ViewBuilder
    private func dot(_ session: AgentSessionInfo) -> some View {
        switch AttentionDot.of(session, localDecision: model.attentionSessions.contains(session.id)) {
        case .decision(let count):
            badge(count, tone: .waiting).accessibilityLabel("等你批准 \(count) 件")
        case .unread(let count):
            badge(count, tone: .unread).accessibilityLabel("\(count) 条新汇报没看")
        case .none:
            Color.clear.accessibilityHidden(true)
        }
    }

    /// 攒了好几件事就把数字写出来：一个点画不出"三条在等你"，而那正是最该点进去的那一行。
    @ViewBuilder
    private func badge(_ count: Int, tone: StatusTone) -> some View {
        if count > 1 {
            Text("\(count)")
                .font(.caption2.weight(.bold).monospacedDigit())
                .minimumScaleFactor(0.6)
                .foregroundStyle(.white)
                .frame(minWidth: 18, minHeight: 18)
                .background(Circle().fill(tone.color))
        } else {
            Circle().fill(tone.color).frame(width: 10, height: 10)
        }
    }

    /// `last_active_at` 是 ISO 串（UTC）。换到本地时区、按界面语言排，只到分钟（`ConsoleText.sessionTime`）。
    private func shortTime(_ iso: String) -> String {
        ConsoleText.sessionTime(iso)
    }

    private var statusBar: some View {
        HStack(spacing: Theme.Space.s) {
            StatusDot(tone: model.connection == .connected ? .ok : .waiting, size: 7)
            // 重连倒计时和次数只在「诊断信息」打开时写（2026-11-30）。
            Text(model.demoActive
                 ? String(localized: "演示模式 · 没有连接任何 Mac")
                 : (settings.showDiagnostics ? model.connection.diagnosticLabel : model.connection.label))
                .font(.caption).foregroundStyle(.secondary)
            if let error = model.serverError {
                Text("· \(error)").font(.caption).foregroundStyle(StatusTone.error.color).lineLimit(1)
            }
            Spacer()
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.vertical, Theme.Space.s)
        .background(.bar)
        .accessibilityElement(children: .combine)
    }

    /// 新会话会钉在哪家：选择器出来了就是选的那家，没出来就是服务端的默认那家。
    private var chosenProvider: String {
        if let menu = model.providerMenu, menu.showsPicker { return newProvider }
        return model.providerMenu?.initialSelection ?? ProviderMenu.claude
    }

    private func resetModelPick() {
        newModel = ""
        newCustomModel = ""
        newEffort = nil
    }
}

/// 新会话页（2026-11-14 从 `SessionListView` 里拆出来）。外面这层只吃值、套 `.equatable()`：
/// 通话还挂着时（离开会话页不挂断）列表页会跟着 `AppModel` 一直重画，不隔开的话这一页也跟着重建。
/// 模型列表在里面那层盯 `ModelMenuStore`；`model` 只拿来发帧，不订阅。
private struct NewSessionSheet: View, Equatable {
    let model: AppModel
    let store: ModelMenuStore
    let projects: ProjectStore
    let providerMenu: ProviderMenu?
    @Binding var isPresented: Bool
    @Binding var workdir: String
    @Binding var provider: String
    @Binding var modelPick: String
    @Binding var customModel: String
    @Binding var effort: String?
    @Binding var openedSessionID: String?

    nonisolated static func == (lhs: NewSessionSheet, rhs: NewSessionSheet) -> Bool {
        lhs.model === rhs.model && lhs.store === rhs.store && lhs.projects === rhs.projects && lhs.providerMenu == rhs.providerMenu
            && lhs.isPresented == rhs.isPresented && lhs.workdir == rhs.workdir && lhs.provider == rhs.provider
            && lhs.modelPick == rhs.modelPick && lhs.customModel == rhs.customModel && lhs.effort == rhs.effort
            && lhs.openedSessionID == rhs.openedSessionID
    }

    var body: some View {
        NewSessionForm(model: model, store: store, projects: projects, providerMenu: providerMenu, isPresented: $isPresented,
                       workdir: $workdir, provider: $provider, modelPick: $modelPick, customModel: $customModel,
                       effort: $effort, openedSessionID: $openedSessionID)
    }
}

/// 新会话页的表单（2026-11-14 改成 Form）。「AI」「模型」在 iPhone 上是点进去的一页列表
/// （`.navigationLink`），不是弹出菜单：弹出菜单在页面重画时会闪。
private struct NewSessionForm: View {
    let model: AppModel
    @ObservedObject var store: ModelMenuStore
    /// 选项目的盒子（2026-11-28）：页面只盯它，不盯 `AppModel`。
    @ObservedObject var projects: ProjectStore
    let providerMenu: ProviderMenu?
    @Binding var isPresented: Bool
    @Binding var workdir: String
    @Binding var provider: String
    @Binding var modelPick: String
    @Binding var customModel: String
    @Binding var effort: String?
    @Binding var openedSessionID: String?

    /// 新会话会钉在哪家：选择器出来了就是选的那家，没出来就是服务端的默认那家。
    private var chosenProvider: String {
        if let menu = providerMenu, menu.showsPicker { return provider }
        return providerMenu?.initialSelection ?? ProviderMenu.claude
    }

    private func resetModelPick() {
        modelPick = ""
        customModel = ""
        effort = nil
    }

    var body: some View {
        NavigationStack {
            Form {
                if projects.state.usesPicker {
                    // 选项目（2026-11-28）：点着选，不再手输绝对路径。
                    Section {
                        ProjectField(model: model, store: projects)
                        ProjectFieldNote(store: projects)
                    } footer: {
                        Text("会话固定在这个项目里。不在 Mac「允许的文件夹」里的要先申请，Mac 上点了才算。")
                    }
                } else {
                    // 老网关（没有 `projects` 能力）：照旧手输。
                    Section {
                        TextField("留空 = 服务端的当前项目目录", text: $workdir)
                            #if os(iOS)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            #endif
                    } header: {
                        Text("项目目录")
                    } footer: {
                        Text("会话固定在这一个目录里，目录要在 Mac 允许的文件夹里。")
                    }
                }
                // 选 AI 接口（2026-11-05）：只列 Mac 上填好了 Key 的。只有 Claude 一家时不出来。
                if let menu = providerMenu, menu.showsPicker {
                    Section {
                        Picker("AI", selection: $provider) {
                            ForEach(menu.choices) { choice in
                                Text(choice.name).tag(choice.id)
                            }
                        }
                        .choicePickerStyle()
                        .onChange(of: menu) { _, menu in
                            if !menu.choices.contains(where: { $0.id == provider }) {
                                provider = menu.initialSelection
                            }
                        }
                        .onChange(of: provider) { _, provider in
                            // 换了一家：模型 / 强度回到那家的默认，列表现问。
                            resetModelPick()
                            model.requestModels(provider: provider)
                        }
                    } footer: {
                        Text("AI 建好之后不能换；模型和强度在会话里也能改。Key 在 Mac 控制台「…」›「AI 接口」里填。")
                    }
                }
                // 选模型和强度（2026-11-14）。老网关不回 `models`：这两栏不出来，照旧用默认。
                if let menu = store.menus[chosenProvider] {
                    ModelEffortFields(menu: menu, model: $modelPick, customModel: $customModel, effort: $effort)
                }
            }
            .formStyle(.grouped)
            .navigationTitle("新会话")
            #if os(iOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .onAppear { model.prepareProjectPicker() }
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { isPresented = false }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("开始") { create() }
                        .keyboardShortcut(.defaultAction)
                        .disabled(projects.state.usesPicker && !projects.state.canStart)
                }
            }
        }
        #if os(macOS)
        .frame(minWidth: 420, minHeight: providerMenu?.showsPicker == true ? 460 : 380)
        #endif
    }

    private func create() {
        let menu = store.menus[chosenProvider]
        let modelID = modelPick == ModelMenu.customTag ? customModel : modelPick
        let target = projects.state.usesPicker ? projects.state.openTarget : (projectID: nil, workdir: workdir)
        model.openNew(workdir: target.workdir, projectID: target.projectID,
                      provider: providerMenu?.providerToSend(selected: provider),
                      model: ModelPick.modelToSend(menu: menu, selected: modelPick, custom: customModel),
                      effort: ModelPick.effortToSend(menu: menu, modelID: modelID, selected: effort))
        isPresented = false
        // 服务端会回一帧 bound 的 session_event 带上真 id；
        // 这里先用占位值把页面推出去，进去之后再对齐。
        openedSessionID = "new"
    }
}

private extension View {
    /// 选项多的选择器：iPhone 上点进去一页列表，Mac 上照旧下拉（2026-11-14）。
    @ViewBuilder func choicePickerStyle() -> some View {
        #if os(iOS)
        pickerStyle(.navigationLink)
        #else
        pickerStyle(.menu)
        #endif
    }
}

/// 归档确认框要的东西。
private struct ArchiveAsk: Identifiable {
    var session: AgentSessionInfo
    var confirmation: ArchiveGuard.Confirmation
    var id: String { session.id }
}

/// 底部的「已归档 · 撤销」条和「置顶没成功：……」那一句（2026-10-05）。
/// 列表页和已归档页共用。
struct SessionOpBars: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(spacing: Theme.Space.s) {
            if let notice = model.sessionOpNotice {
                HStack(spacing: Theme.Space.m) {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(StatusTone.waiting.color)
                        .accessibilityHidden(true)
                    Text(notice).font(.callout).lineLimit(2)
                    Spacer()
                }
                .padding(.horizontal, Theme.Space.l)
                .padding(.vertical, Theme.Space.m)
                .frame(minHeight: Theme.Size.minTap)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
                .accessibilityElement(children: .combine)
            }
            if let undo = model.archiveUndo {
                HStack(spacing: Theme.Space.m) {
                    Image(systemName: "archivebox.fill").foregroundStyle(.secondary)
                        .accessibilityHidden(true)
                    Text(undo.text).font(.callout).lineLimit(1)
                    Spacer()
                    Button("撤销") { model.undoArchive() }
                        .font(.callout.weight(.semibold))
                        .buttonStyle(.borderless)
                }
                .padding(.horizontal, Theme.Space.l)
                .padding(.vertical, Theme.Space.m)
                .frame(minHeight: Theme.Size.minTap)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.bottom, (model.archiveUndo != nil || model.sessionOpNotice != nil) ? Theme.Space.m : 0)
        .animation(.default, value: model.archiveUndo)
        .animation(.default, value: model.sessionOpNotice)
    }
}

/// 「模型」「强度」两栏（2026-11-14，新建会话页用，放在 Form 里）。`model` 空 = 还没选过：取这家的
/// 默认模型和它的默认档。列表最后是「自定义…」，选了下面出一个输入框。这个模型没有强度这回事就不出「强度」那一栏。
struct ModelEffortFields: View {
    let menu: ModelMenu
    @Binding var model: String
    @Binding var customModel: String
    @Binding var effort: String?

    private var modelID: String { model == ModelMenu.customTag ? customModel.trimmingCharacters(in: .whitespaces) : model }

    var body: some View {
        Group {
            Section("模型") {
                Picker("模型", selection: $model) {
                    ForEach(menu.models) { choice in
                        Text(choice.id == menu.defaultModel ? String(localized: "\(choice.name)（默认）") : choice.name).tag(choice.id)
                    }
                    Text("自定义…").tag(ModelMenu.customTag)
                }
                .choicePickerStyle()
                if model == ModelMenu.customTag {
                    TextField("模型名，比如 \(menu.defaultModel.isEmpty ? "model-name" : menu.defaultModel)", text: $customModel)
                        .font(.body.monospaced())
                        #if os(iOS)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        #endif
                }
            }
            let efforts = menu.efforts(for: modelID)
            if !efforts.isEmpty {
                Section {
                    Picker("强度", selection: $effort) {
                        if menu.offersDefaultEffort(for: modelID) {
                            Text("默认").tag(String?.none)
                        }
                        ForEach(efforts) { option in
                            Text(option.label).tag(String?.some(option.id))
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                } header: {
                    Text("强度")
                } footer: {
                    Text("越高想得越久、越贵；一般干活「中」或「高」就够。")
                }
            }
        }
        .onAppear { fillDefaults() }
        .onChange(of: menu) { _, _ in fillDefaults() }
        .onChange(of: model) { _, _ in
            // 换了模型：强度回到它的默认档（新模型可能没有原来那档）。
            effort = menu.initialEffort(for: modelID)
        }
    }

    private func fillDefaults() {
        if model.isEmpty || (model != ModelMenu.customTag && menu.model(model) == nil) {
            model = menu.initialModel
            effort = menu.initialEffort(for: model)
        }
    }
}
