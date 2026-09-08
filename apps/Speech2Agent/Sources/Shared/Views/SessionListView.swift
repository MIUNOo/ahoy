import SwiftUI

/// App 首页：一行一个会话 —— 标题、目录、状态、最近活动。
///
/// 数据来自握手后的 `session_list` 快照 + `session_event` 增量，不轮询。
struct SessionListView: View {
    @EnvironmentObject private var model: AppModel
    @State private var showSettings = false
    @State private var showNewSession = false
    @State private var newWorkdir = ""
    @State private var openedSessionID: String?

    var body: some View {
        VStack(spacing: 0) {
            // 网关没连上时列表天然是空的——这条横幅就是把「空」的原因
            // 从「还没有会话」里摘出来，不然验收时撞到的就是这个坑
            // （重连了一千多次，屏幕上什么都看不出来）。
            ConnectionBanner(status: model.connection, gatewayURL: model.settings.gatewayURL)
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
        .safeAreaInset(edge: .bottom) { statusBar }
        .toolbar {
            ToolbarItem {
                Button {
                    newWorkdir = ""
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
            SettingsView(onSave: { model.connect() })
        }
        .sheet(isPresented: $showNewSession) { newSessionSheet }
    }

    private var list: some View {
        List {
            if model.sessions.isEmpty {
                // 就两种可能，字面上区分开：「未连接」是网关的问题（横幅已经
                // 在说细节了，这里不重复），「还没有会话」才是真的没有历史。
                Text(model.connection == .connected ? "还没有会话" : "未连接")
                    .foregroundStyle(.secondary)
            }
            ForEach(model.sessions) { session in
                Button {
                    model.open(sessionID: session.id)
                    openedSessionID = session.id
                } label: {
                    row(session)
                }
                .buttonStyle(.plain)
            }
        }
    }

    private func row(_ session: AgentSessionInfo) -> some View {
        HStack(alignment: .top, spacing: 10) {
            // 红点：这个会话在等你批准。列表页上漏掉它，等于模型阻塞着而
            // 屏幕上什么都没有。
            Circle()
                .fill(model.attentionSessions.contains(session.id) ? Color.orange : .clear)
                .frame(width: 8, height: 8)
                .padding(.top, 6)
            VStack(alignment: .leading, spacing: 3) {
                Text(session.displayTitle).font(.body)
                Text(session.workdir).font(.caption).foregroundStyle(.secondary)
                    .lineLimit(1).truncationMode(.head)
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 3) {
                Text(session.statusLabel).font(.caption).foregroundStyle(statusColor(session))
                Text(shortTime(session.lastActiveAt)).font(.caption2).foregroundStyle(.secondary)
            }
        }
        .contentShape(Rectangle())
        .padding(.vertical, 4)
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
            Spacer()
            HStack {
                Button("取消") { showNewSession = false }
                Spacer()
                Button("创建") {
                    model.openNew(workdir: newWorkdir)
                    showNewSession = false
                    // 服务端会回一帧 bound 的 session_event 带上真 id；
                    // 这里先用占位值把页面推出去，进去之后再对齐。
                    openedSessionID = "new"
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(minWidth: 420, minHeight: 240)
    }
}
