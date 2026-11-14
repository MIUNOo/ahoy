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
    @State private var openedSessionID: String?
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
                selfInflicted: model.gatewayBannerNote
            )
            NotificationPermissionBanner(authorized: model.alerts.authorized)
            #endif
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
            if let id, openedSessionID != id { openedSessionID = id }
        }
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
                    showNewSession = true
                } label: {
                    Label("新会话", systemImage: "plus")
                }
            }
            ToolbarItem {
                Button { showSettings = true } label: {
                    Label("设置", systemImage: "gearshape")
                }
            }
        }
        .sheet(isPresented: $showSettings) {
            SettingsView(onSave: { model.startOrReconnect() })
        }
        #if os(iOS)
        .sheet(isPresented: $showPairingGuide) {
            PairingGuideView(onManualSave: {
                showPairingGuide = false
                model.startOrReconnect()
            })
        }
        .onChange(of: settings.configured) { _, configured in
            if configured { showPairingGuide = false }
        }
        #endif
        .sheet(isPresented: $showNewSession) { newSessionSheet }
    }

    private var list: some View {
        List {
            Section {
                if model.activeSessions.isEmpty {
                    // 就两种可能，字面上区分开：「未连接」是网关的问题（横幅已经
                    // 在说细节了，这里不重复），「还没有会话」才是真的没有历史。
                    Text(model.connection == .connected ? "还没有会话" : "未连接")
                        .foregroundStyle(.secondary)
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
                        HStack {
                            Label("已归档的会话", systemImage: "archivebox")
                            Spacer()
                            Text("\(model.archivedSessions.count)").foregroundStyle(.secondary)
                        }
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
        VStack(alignment: .leading, spacing: 8) {
            ConnectionStatusCard(
                card: ConnectionCard.make(
                    gatewayURL: settings.gatewayURL,
                    isConnected: model.connection.isConnected,
                    isUnauthorized: model.connection.isUnauthorized,
                    failure: model.connectionFailure
                ),
                onRetry: { model.retryConnection() },
                onPair: { showPairingGuide = true },
                connectedInset: 0
            )
            .clipShape(RoundedRectangle(cornerRadius: 10))
            if !model.alerts.authorized {
                NotificationPermissionBanner(authorized: false)
                    .clipShape(RoundedRectangle(cornerRadius: 10))
            }
        }
        // header 默认是小号灰字、全大写；这里是正文级的卡片，按原样显示。
        .textCase(nil)
        .foregroundStyle(.primary)
        .listRowInsets(EdgeInsets(top: 0, leading: 0, bottom: 8, trailing: 0))
    }
    #endif

    private func row(_ session: AgentSessionInfo) -> some View {
        HStack(alignment: .top, spacing: 10) {
            // 点：这个会话有事等你。**两种颜色**（2026-10-05，`AttentionDot`）：
            // 橙 = 等你批准（看过不算，批了才灭）；蓝 = 有新汇报没看（打开会话页
            // 看到文字就灭）。列表页上漏掉它，等于模型阻塞着而屏幕上什么都没有。
            //
            // 数字来自服务端的计数，`attentionSessions` 只是「等批准」的本地兜底：
            // 权限请求可能在 session_list 之前就推过来了（`send_pending_permissions`），
            // 那一刻服务端算的计数还没重新推。宁可多亮不可漏。
            dot(session)
                .frame(width: 14, height: 14)
                .padding(.top, 4)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 4) {
                    if session.pinned {
                        Image(systemName: "pin.fill")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                            .accessibilityLabel("已置顶")
                    }
                    Text(session.displayTitle).font(.body)
                }
                Text(session.workdir).font(.caption).foregroundStyle(.secondary)
                    .lineLimit(1).truncationMode(.head)
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 3) {
                Text(session.statusLabel).font(.caption).foregroundStyle(statusColor(session))
                // 钉在哪家 AI 接口上（2026-11-05）：`DeepSeek · 11-05 14:20`。老网关不带就只有时间。
                Text(session.providerLine(time: shortTime(session.lastActiveAt)))
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
        .contentShape(Rectangle())
        .padding(.vertical, 4)
    }

    @ViewBuilder
    private func dot(_ session: AgentSessionInfo) -> some View {
        switch AttentionDot.of(session, localDecision: model.attentionSessions.contains(session.id)) {
        case .decision(let count):
            badge(count, color: .orange).accessibilityLabel("等你批准 \(count) 件")
        case .unread(let count):
            badge(count, color: .blue).accessibilityLabel("\(count) 条新汇报没看")
        case .none:
            Color.clear
        }
    }

    /// 攒了好几件事就把数字写出来：一个点画不出"三条在等你"，而那正是最该点进去的那一行。
    @ViewBuilder
    private func badge(_ count: Int, color: Color) -> some View {
        if count > 1 {
            Text("\(count)")
                .font(.system(size: 9, weight: .bold))
                .foregroundStyle(.white)
                .frame(width: 14, height: 14)
                .background(Circle().fill(color))
        } else {
            Circle().fill(color).frame(width: 8, height: 8)
        }
    }

    private func statusColor(_ session: AgentSessionInfo) -> Color {
        switch session.status {
        case "running": return .green
        case "waiting": return .orange
        default: return .secondary
        }
    }

    /// `last_active_at` 是 ISO 串。只显示到分钟 —— 秒和时区在列表上没人看。
    private func shortTime(_ iso: String) -> String {
        guard !iso.isEmpty else { return "" }
        let head = iso.prefix(16).replacingOccurrences(of: "T", with: " ")
        return String(head.dropFirst(5))  // 去掉年份
    }

    private var statusBar: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(model.connection == .connected ? Color.green : Color.orange)
                .frame(width: 7, height: 7)
            Text(model.connection.label).font(.caption).foregroundStyle(.secondary)
            if let error = model.serverError {
                Text("· \(error)").font(.caption).foregroundStyle(.red).lineLimit(1)
            }
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 6)
        .background(.bar)
    }

    private var newSessionSheet: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("新会话").font(.title3).bold()
            Text("项目目录").font(.caption).foregroundStyle(.secondary)
            TextField("留空 = 服务端的当前项目目录", text: $newWorkdir)
                .textFieldStyle(.roundedBorder)
                #if os(iOS)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                #endif
            Text("会话固定一个目录，受 task-server 的 ALLOWED_DIRS 约束。")
                .font(.caption2).foregroundStyle(.secondary)
            // 选 AI 接口（2026-11-05）：只列 Mac 上填好了 Key 的。只有 Claude 一家时不出来。
            if let menu = model.providerMenu, menu.showsPicker {
                Text("AI").font(.caption).foregroundStyle(.secondary)
                Picker("AI", selection: $newProvider) {
                    ForEach(menu.choices) { choice in
                        Text(choice.name).tag(choice.id)
                    }
                }
                .labelsHidden()
                .pickerStyle(.menu)
                .onChange(of: menu) { _, menu in
                    if !menu.choices.contains(where: { $0.id == newProvider }) {
                        newProvider = menu.initialSelection
                    }
                }
                Text("建好之后不能换；要换就再开一个会话。Key 在 Mac 控制台「…」›「AI 接口」里填。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            Spacer()
            HStack {
                Button("取消") { showNewSession = false }
                Spacer()
                Button("创建") {
                    model.openNew(workdir: newWorkdir,
                                  provider: model.providerMenu?.providerToSend(selected: newProvider))
                    showNewSession = false
                    // 服务端会回一帧 bound 的 session_event 带上真 id；
                    // 这里先用占位值把页面推出去，进去之后再对齐。
                    openedSessionID = "new"
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        #if os(macOS)
        .frame(minWidth: 420, minHeight: model.providerMenu?.showsPicker == true ? 320 : 240)
        #else
        // iPhone 屏宽只有 390 上下：minWidth 420 会把整页撑出屏幕、左右各切掉一截
        // （2026-11-08）。手机上铺满就行。
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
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
        VStack(spacing: 6) {
            if let notice = model.sessionOpNotice {
                HStack(spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                    Text(notice).font(.callout).lineLimit(2)
                    Spacer()
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
            }
            if let undo = model.archiveUndo {
                HStack(spacing: 8) {
                    Image(systemName: "archivebox.fill").foregroundStyle(.secondary)
                    Text(undo.text).font(.callout).lineLimit(1)
                    Spacer()
                    Button("撤销") { model.undoArchive() }
                        .font(.callout.weight(.semibold))
                        .buttonStyle(.borderless)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .padding(.horizontal, 12)
        .padding(.bottom, (model.archiveUndo != nil || model.sessionOpNotice != nil) ? 8 : 0)
        .animation(.default, value: model.archiveUndo)
        .animation(.default, value: model.sessionOpNotice)
    }
}
