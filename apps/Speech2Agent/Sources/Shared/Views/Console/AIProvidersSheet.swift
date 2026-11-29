// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import SwiftUI

/// 「…」菜单 ›「AI 接口…」弹出来的这一页（2026-11-05，多接口）。
///
/// 一行一家：名字、Key 的状态（Claude「本机登录」、填了「sk-••••」、没填「未填」）、右边一个按钮
/// （测试 / 填写 / 添加）。点「填写」或铅笔在这一行下面展开：Key、模型名（自定义还有名字、地址、
/// 看不看图）。底下是「新会话默认用」。
///
/// Key 只进这台 Mac 的登录钥匙串（`ProviderConsole.storeKey`），这一页**读不回 Key**——存过的只显示
/// 「sk-••••」，要换就重新粘一把。手机上没有这一页（用户定的：Key 不上手机）。
struct AIProvidersSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @StateObject private var console = ProviderConsole()
    /// 展开着的那一行。
    @State private var editing: String?
    @State private var keyDraft = ""
    @State private var modelDraft = ""
    @State private var urlDraft = ""
    @State private var nameDraft = ""
    @State private var visionDraft = false

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            SheetHeader(title: String(localized: "AI 接口"),
                        detail: String(localized: "新建会话时选用哪家的模型，会话一旦建好就固定在那家。Claude 和 Codex (GPT) 用这台 Mac 上登录的账号——没登录就点「连接」，在浏览器里登一下；各家兼容接口填 Key。批准、改动、发图照旧。Key 只存在这台 Mac 的钥匙串里，不会到手机上。"))

            if let error = console.loadError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.callout).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
            }

            if let board = console.board {
                VStack(spacing: 0) {
                    ForEach(board.rows) { row in
                        rowView(row)
                        if row.id != board.rows.last?.id { Divider() }
                    }
                }
                .padding(.horizontal, Theme.Space.l)
                .cardBackground()

                defaultPicker(board)
            } else if console.loadError == nil {
                HStack(spacing: Theme.Space.m) {
                    ProgressView().controlSize(.small)
                    Text("正在读各家接口的状态…").font(.callout).foregroundStyle(.secondary)
                }
                .padding(.vertical, Theme.Space.m)
            }

            HStack {
                Text("改了模型名、换了 Key，下一句话起就用新的；已有的会话不换接口。")
                    .font(.caption2).foregroundStyle(.secondary)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(Theme.Space.xxl)
        .frame(width: 560)
        .task { await console.load(baseURL: model.taskServerBaseURL()) }
        .onDisappear { console.stop() }
    }

    // ── 一行 ──

    @ViewBuilder
    private func rowView(_ row: ProviderConfig) -> some View {
        if let local = row.local {
            localRowView(row, local)
        } else {
            keyRowView(row)
        }
    }

    // ── 本机登录的两家（2026-11-15）：✓ 已连接 / 未登录 [连接] / 浏览器里登录中… [取消] / 未安装 ──

    private func localRowView(_ row: ProviderConfig, _ local: LocalCLIStatus) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                Text(row.name).frame(width: 96, alignment: .leading)
                CheckmarkStatusText(text: row.statusText)
                    .foregroundStyle(local.state == .connected ? StatusTone.ok.color : Color.secondary)
                    .fixedSize()
                if !row.accountText.isEmpty {
                    Text(row.accountText).font(.callout).foregroundStyle(.secondary).lineLimit(1)
                        .help(local.email)
                }
                if local.login.isRunning {
                    ProgressView().controlSize(.small)
                }
                Spacer()
                if console.busy.contains(row.id) {
                    ProgressView().controlSize(.small)
                }
                if row.isEditable && local.state != .missing {
                    Button { toggleEditor(row) } label: { Image(systemName: "pencil") }
                        .buttonStyle(.borderless)
                        .help(row.keyOptional ? "改模型名 / 填一把 API Key（可选）" : "改模型名")
                        .accessibilityLabel("编辑 \(row.name)")
                }
                if let action = row.localAction {
                    Button(action.label) { perform(action, row) }
                        .disabled(console.busy.contains(row.id))
                }
            }
            Group {
                if local.login.isRunning {
                    HStack(spacing: 6) {
                        Text("在弹出的浏览器里登录，登完这里会自己变成「✓ 已连接」。")
                        if let url = local.login.browserURL {
                            Link("浏览器没打开？点这里", destination: url)
                        }
                    }
                } else if local.state == .missing {
                    installHelp(row, local)
                } else if !local.whereText.isEmpty {
                    Text(local.whereText).font(.caption2.monospaced()).textSelection(.enabled)
                        .lineLimit(1).truncationMode(.middle)
                }
            }
            .font(.caption).foregroundStyle(.secondary)
            .padding(.leading, 106)
            if let note = console.notes[row.id] {
                noteView(note).padding(.leading, 106)
            }
            if editing == row.id {
                editor(row)
            }
        }
        .padding(.vertical, 8)
    }

    /// 没找到命令行：官方安装命令 + 复制，装好点「重新检测」。**不替人装。**
    private func installHelp(_ row: ProviderConfig, _ local: LocalCLIStatus) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(local.problem.isEmpty
                 ? String(localized: "没找到 \(row.id == "codex" ? "Codex" : "Claude Code")，在终端里装一下（任选一条）：")
                 : local.problem)
                .fixedSize(horizontal: false, vertical: true)
            ForEach(local.install, id: \.self) { command in
                HStack(spacing: 6) {
                    Text(command).font(.caption.monospaced()).textSelection(.enabled)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Theme.Fill.chip, in: RoundedRectangle(cornerRadius: Theme.Radius.small))
                    Button {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(command, forType: .string)
                        console.noteCopied(row.id)
                    } label: { Image(systemName: "doc.on.doc") }
                        .buttonStyle(.borderless)
                        .help("复制")
                        .accessibilityLabel("复制安装命令")
                }
            }
            Text("装好后点右边的「重新检测」。").font(.caption2)
        }
    }

    private func perform(_ action: LocalAction, _ row: ProviderConfig) {
        Task {
            switch action {
            case .test: await console.test(row.id)
            case .connect: await console.connect(row.id)
            case .cancel: await console.cancelLogin(row.id)
            case .redetect: await console.redetect(row.id)
            }
        }
    }

    private func noteView(_ note: (ok: Bool, text: String)) -> some View {
        Label(note.text, systemImage: note.ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
            .font(.caption).foregroundStyle(note.ok ? Color.green : Color.red)
            .fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
    }

    // ── 要 Key 的那几家（以及老 task-server 上的 Claude / Codex）──

    @ViewBuilder
    private func keyRowView(_ row: ProviderConfig) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Text(row.name).frame(width: 96, alignment: .leading)
                CheckmarkStatusText(text: row.statusText)
                    .foregroundStyle(row.configured ? Color.primary : Color.secondary)
                    .font(row.configured && row.needsKey ? .body.monospaced() : .body)
                    .frame(width: 96, alignment: .leading)
                if row.isEditable && row.configured {
                    Text(row.model).font(.caption.monospaced()).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.middle)
                }
                Spacer()
                if console.busy.contains(row.id) {
                    ProgressView().controlSize(.small)
                }
                if !row.isEditable {
                    Image(systemName: "checkmark").foregroundStyle(StatusTone.ok.color)
                        .accessibilityLabel("可用")
                } else {
                    if row.configured {
                        Button { toggleEditor(row) } label: { Image(systemName: "pencil") }
                            .buttonStyle(.borderless)
                            .help("改 Key / 模型名")
                            .accessibilityLabel("编辑 \(row.name)")
                    }
                    Button(row.actionLabel) {
                        if row.configured {
                            Task { await console.test(row.id) }
                        } else {
                            toggleEditor(row)
                        }
                    }
                    .disabled(console.busy.contains(row.id))
                }
            }
            if let note = console.notes[row.id] {
                Label(note.text, systemImage: note.ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
                    .font(.caption).foregroundStyle(note.ok ? Color.green : Color.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            if editing == row.id {
                editor(row)
            }
        }
        .padding(.vertical, 8)
    }

    private func editor(_ row: ProviderConfig) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            if row.isCustom {
                field(String(localized: "名字")) {
                    TextField("比如 公司网关", text: $nameDraft).textFieldStyle(.roundedBorder)
                }
                field(String(localized: "地址")) {
                    TextField("https://example.com/anthropic", text: $urlDraft)
                        .textFieldStyle(.roundedBorder).font(.body.monospaced())
                }
            }
            field("Key") {
                SecureField(row.keyOptional ? String(localized: "可选：OpenAI API Key；留空 = 用本机登录的账号")
                            : (row.configured ? String(localized: "已存在钥匙串里；留空 = 不改") : String(localized: "粘贴 API Key")), text: $keyDraft)
                    .textFieldStyle(.roundedBorder).font(.body.monospaced())
            }
            field(String(localized: "模型")) {
                TextField(row.presetModel.isEmpty ? String(localized: "模型名") : row.presetModel, text: $modelDraft)
                    .textFieldStyle(.roundedBorder).font(.body.monospaced())
                // 2026-11-14：和新建会话页同一份列表（能在线拿就在线拿）。选了填进左边，也可以接着手改。
                if let menu = console.modelMenus[row.id], !menu.models.isEmpty {
                    Menu("选…") {
                        ForEach(menu.models) { choice in
                            Button(choice.id == choice.name ? choice.id : "\(choice.name)  \(choice.id)") {
                                modelDraft = choice.id == row.presetModel ? "" : choice.id
                            }
                        }
                        Divider()
                        Button("自定义（在左边输入）") { modelDraft = "" }
                    }
                    .fixedSize()
                    .help(menu.source == "online" ? "列表是刚从 \(row.name) 拿的" : "内置列表；Key 填好后会去 \(row.name) 拿最新的")
                }
            }
            Text("会话里还能另选模型和强度；这里是新会话默认用的那个。")
                .font(.caption2).foregroundStyle(.secondary)
            if row.isCustom {
                Toggle("这个模型看得了图片", isOn: $visionDraft).font(.callout)
            }
            if row.isCodex {
                Text("没登录的话点这一行的「连接」。模型名留空 = 用推荐的那个；Key 在 \(row.hint)。")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if !row.hint.isEmpty {
                Text("Key 在 \(row.hint)。模型名留空 = 用推荐的那个。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            HStack {
                if row.configured {
                    Button("删除 Key", role: .destructive) {
                        Task {
                            await console.clearKey(row.id)
                            editing = nil
                        }
                    }
                }
                Spacer()
                Button("收起") { editing = nil }
                Button("保存并测试") {
                    let row = row
                    Task {
                        await console.save(row, key: keyDraft, model: modelDraft, baseURL: urlDraft,
                                           name: nameDraft, vision: visionDraft)
                        keyDraft = ""
                        if console.notes[row.id]?.ok == true { editing = nil }
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(console.busy.contains(row.id) || !canSave(row))
            }
        }
        .padding(.leading, 106)
    }

    private func field<Content: View>(_ label: String, @ViewBuilder _ content: () -> Content) -> some View {
        HStack(spacing: 8) {
            Text(label).font(.callout).foregroundStyle(.secondary).frame(width: AppLanguage.ui == .en ? 60 : 36, alignment: .leading)
            content()
        }
    }

    private func canSave(_ row: ProviderConfig) -> Bool {
        if row.keyOptional { return true }  // Codex：只改模型名也能存
        let hasKey = !keyDraft.trimmingCharacters(in: .whitespaces).isEmpty
        if row.isCustom {
            let hasURL = !urlDraft.trimmingCharacters(in: .whitespaces).isEmpty
            let hasModel = !modelDraft.trimmingCharacters(in: .whitespaces).isEmpty
            return hasURL && hasModel && (hasKey || row.configured)
        }
        return hasKey || row.configured
    }

    private func toggleEditor(_ row: ProviderConfig) {
        if editing == row.id {
            editing = nil
            return
        }
        editing = row.id
        Task { await console.loadModels(row.id) }
        keyDraft = ""
        modelDraft = row.model == row.presetModel ? "" : row.model
        urlDraft = row.baseURL
        nameDraft = row.isCustom && row.name != "自定义" ? row.name : ""
        visionDraft = row.vision
    }

    // ── 默认 ──

    private func defaultPicker(_ board: ProviderBoard) -> some View {
        HStack(spacing: 10) {
            Text("新会话默认用").foregroundStyle(.secondary)
            Picker("新会话默认用", selection: Binding(
                get: { board.defaultID },
                set: { id in Task { await console.setDefault(id) } }
            )) {
                ForEach(board.defaultChoices) { row in
                    Text(row.name).tag(row.id)
                }
            }
            .labelsHidden()
            .fixedSize()
            Text("手机和 Mac 的「新会话」都按这个预选。").font(.caption).foregroundStyle(.secondary)
        }
        .font(.callout)
    }
}
#endif
