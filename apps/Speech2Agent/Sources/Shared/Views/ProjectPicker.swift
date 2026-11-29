// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

// 选项目（2026-11-28，`docs/2026-11-28-选项目.md`）。新建会话页里「项目 speech2agent ›」那一行，
// 点开是一张可搜索的列表：★ 收藏 / 最近 / Mac 上的项目。iPhone 上是推进去的一页，Mac 上是气泡。
//
// 这里的视图只盯 `ProjectStore`（自己的小盒子），**不订阅 `AppModel`**：`model` 只拿来发帧。
// 通话时 `AppModel` 每 0.25 秒重画，订阅了的话选择器会跟着闪。

/// 新会话表单里的「项目」那一行。
struct ProjectField: View {
    let model: AppModel
    @ObservedObject var store: ProjectStore
    #if os(macOS)
    @State private var showPicker = false
    #endif

    var body: some View {
        #if os(iOS)
        NavigationLink {
            ProjectPickerList(model: model, store: store, onDone: nil)
        } label: { label }
        #else
        Button { showPicker = true } label: {
            HStack(spacing: Theme.Space.m) {
                label
                Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
            }
        }
        .buttonStyle(.plain)
        .popover(isPresented: $showPicker, arrowEdge: .bottom) {
            ProjectPickerList(model: model, store: store, onDone: { showPicker = false })
                .frame(width: 400, height: 480)
        }
        #endif
    }

    private var label: some View {
        LabeledContent {
            Text(valueText)
                .foregroundStyle(valueIsPlaceholder ? .secondary : .primary)
                .lineLimit(1)
                .truncationMode(.middle)
        } label: {
            Text("项目")
        }
    }

    private var valueText: String {
        switch store.state.choice {
        case .project(let id):
            return store.state.list?.item(id)?.name ?? String(localized: "选择项目")
        case .manual(let path):
            return path
        case .none:
            return String(localized: "选择项目")
        }
    }

    private var valueIsPlaceholder: Bool {
        if case .none = store.state.choice { return true }
        return false
    }
}

/// 新会话页「项目」下面那句：选了没权限的 / 在等 Mac / 被拒了。
struct ProjectFieldNote: View {
    @ObservedObject var store: ProjectStore

    var body: some View {
        if let text = note {
            Text(text).font(.footnote).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }

    private var note: String? {
        let state = store.state
        guard let item = state.selectedItem else { return nil }
        if !item.allowed {
            switch state.access.phase(for: item.id) {
            case .sending, .pending: return String(localized: "等待 Mac 确认…")
            case .refused(let message): return message
            default: return String(localized: "这个项目不在 Mac 允许的文件夹里，点开选择器申请")
            }
        }
        return nil
    }
}

/// 选择器那张列表。
struct ProjectPickerList: View {
    let model: AppModel
    @ObservedObject var store: ProjectStore
    /// Mac 气泡里选完要收；iPhone 上是 nil（用导航的 dismiss）。
    let onDone: (() -> Void)?
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""
    @State private var manualDraft = ""
    @State private var showManual = false
    #if os(macOS)
    @State private var showAllowedDirs = false
    #endif

    private var state: ProjectPickerState { store.state }

    var body: some View {
        #if os(iOS)
        content
            .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .always), prompt: Text("搜索项目"))
            .refreshable { model.requestProjects(refresh: true) }
            .navigationTitle("项目")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .primaryAction) {
                    Button { model.requestProjects(refresh: true) } label: { Label("刷新", systemImage: "arrow.clockwise") }
                }
            }
        #else
        VStack(spacing: 0) {
            HStack(spacing: Theme.Space.m) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField("搜索项目", text: $query).textFieldStyle(.plain)
                Button { model.requestProjects(refresh: true) } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
                    .help("刷新")
            }
            .padding(Theme.Space.l)
            Divider()
            content
        }
        .sheet(isPresented: $showAllowedDirs) { AllowedDirsSheet() }
        #endif
    }

    private var content: some View {
        List {
            if let message = state.lockedMessage { lockedSection(message) }
            else if state.isEmptyList { emptySection }
            ForEach(state.list?.sections(matching: query) ?? []) { section in
                Section(section.title) {
                    ForEach(section.items) { item in row(item) }
                }
            }
            if state.list == nil {
                Section {
                    HStack(spacing: Theme.Space.m) {
                        ProgressView().controlSize(.small)
                        Text("正在读项目列表…").font(.callout).foregroundStyle(.secondary)
                    }
                }
            }
            manualSection
        }
        #if os(macOS)
        .listStyle(.inset)
        #endif
    }

    // ── 空状态 ──

    private var emptySection: some View {
        Section { emptyBody(String(localized: "Mac 上还没有允许的文件夹")) }
    }

    private func lockedSection(_ message: String) -> some View {
        Section { emptyBody(message) }
    }

    private func emptyBody(_ message: String) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            Label(message, systemImage: "lock.fill")
                .font(.callout.weight(.semibold))
                .fixedSize(horizontal: false, vertical: true)
            #if os(iOS)
            Text("先在 Mac 上添加允许的文件夹")
                .font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            #else
            Text("会话只能在允许的文件夹里干活。先添加一个。")
                .font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Button("添加允许的文件夹…") { showAllowedDirs = true }
            #endif
        }
        .padding(.vertical, Theme.Space.xs)
    }

    // ── 一行 ──

    private func row(_ item: ProjectItem) -> some View {
        let selected = state.choice == .project(item.id)
        let phase = state.access.phase(for: item.id)
        return Button {
            tap(item)
        } label: {
            HStack(alignment: .top, spacing: Theme.Space.m) {
                Image(systemName: item.allowed ? (selected ? "checkmark.circle.fill" : "circle") : "lock.fill")
                    .foregroundStyle(selected ? Color.accentColor : .secondary)
                    .frame(width: 22)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                    HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                        Text(item.name).font(.body.weight(.medium)).lineLimit(1)
                        if let branch = item.branch {
                            Text(branch).font(.caption).foregroundStyle(.secondary)
                                .lineLimit(1).truncationMode(.tail)
                                .chipStyle()
                                .layoutPriority(-1)
                        }
                    }
                    Text(item.path).font(.caption).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.middle)
                    if !item.allowed { lockNote(phase) }
                }
                .opacity(item.allowed ? 1 : 0.55)
                Spacer(minLength: Theme.Space.s)
                VStack(alignment: .trailing, spacing: Theme.Space.xs) {
                    if let time = ProjectTime.relative(item.lastUsed) {
                        Text(time).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            .opacity(item.allowed ? 1 : 0.55)
                    }
                    starButton(item)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .contextMenu {
            Button { model.toggleProjectFavorite(id: item.id, on: !item.favorite) } label: {
                Label(item.favorite ? "取消收藏" : "收藏", systemImage: item.favorite ? "star.slash" : "star")
            }
        }
        #if os(iOS)
        .swipeActions(edge: .trailing) {
            Button { model.toggleProjectFavorite(id: item.id, on: !item.favorite) } label: {
                Label(item.favorite ? "取消收藏" : "收藏", systemImage: item.favorite ? "star.slash" : "star")
            }
            .tint(.yellow)
        }
        #endif
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private func starButton(_ item: ProjectItem) -> some View {
        Button { model.toggleProjectFavorite(id: item.id, on: !item.favorite) } label: {
            Image(systemName: item.favorite ? "star.fill" : "star")
                .foregroundStyle(item.favorite ? Color.yellow : .secondary)
                .frame(minWidth: 28, minHeight: 28)
        }
        .buttonStyle(.borderless)
        .accessibilityLabel(item.favorite ? "取消收藏" : "收藏")
    }

    @ViewBuilder private func lockNote(_ phase: ProjectAccessFlow.Phase) -> some View {
        switch phase {
        case .sending, .pending:
            HStack(spacing: Theme.Space.s) {
                ProgressView().controlSize(.mini)
                Text("等待 Mac 确认…")
            }
            .font(.caption).foregroundStyle(StatusTone.waiting.color)
        case .refused(let message):
            Text(message).font(.caption).foregroundStyle(StatusTone.error.color)
                .fixedSize(horizontal: false, vertical: true)
        default:
            Text("申请在 Mac 上允许").font(.caption.weight(.semibold)).foregroundStyle(Color.accentColor)
        }
    }

    private func tap(_ item: ProjectItem) {
        if item.allowed {
            store.mutate { $0.select(item.id) }
            finish()
        } else {
            // 先选上（顶部的提示和「开始」按钮都认它），再发申请。
            store.mutate { $0.select(item.id) }
            model.requestProjectAccess(id: item.id)
        }
    }

    private func finish() {
        if let onDone { onDone() } else { dismiss() }
    }

    // ── 手动输入 ──

    private var manualSection: some View {
        Section {
            if showManual {
                TextField("~/code/foo", text: $manualDraft)
                    .font(.body.monospaced())
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    #endif
                    .onSubmit(useManual)
                HStack {
                    Spacer()
                    Button("使用这个路径", action: useManual)
                        .disabled(manualDraft.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            } else {
                Button {
                    if case .manual(let text) = state.choice { manualDraft = text }
                    showManual = true
                } label: {
                    Label("手动输入路径…", systemImage: "keyboard")
                }
            }
        } footer: {
            if showManual {
                Text("路径要在 Mac 允许的文件夹里；~ 指的是那台 Mac 的主目录。")
            }
        }
    }

    private func useManual() {
        store.mutate { $0.selectManual(manualDraft) }
        finish()
    }
}

/// 建会话被 Mac 拒了（目录不在允许的文件夹里 / 一个允许的文件夹都没有）：会话页顶上的条。
/// 能申请的给「申请在 Mac 上允许」，等 Mac 确认时转圈，通过了 `AppModel` 自动重发。
struct ProjectDenialBanner: View {
    let model: AppModel
    @ObservedObject var store: ProjectStore

    var body: some View {
        if let denial = store.state.denial {
            let phase = store.state.access.phase
            switch phase {
            case .sending, .pending:
                Banner(icon: "hourglass", text: String(localized: "等待 Mac 确认…"), tone: .waiting)
            case .refused(let message):
                Banner(icon: "lock.fill", text: message, tone: .error,
                       actionTitle: denial.offersRequest ? String(localized: "再申请一次") : nil,
                       action: { request(denial) })
            default:
                Banner(icon: "lock.fill", text: denial.message, tone: .waiting,
                       actionTitle: denial.offersRequest ? String(localized: "申请在 Mac 上允许") : nil,
                       action: { request(denial) })
            }
        }
    }

    private func request(_ denial: ProjectError) {
        guard let id = denial.projectID else { return }
        model.requestProjectAccess(id: id)
    }
}
