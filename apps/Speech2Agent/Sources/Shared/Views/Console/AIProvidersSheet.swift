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
        VStack(alignment: .leading, spacing: 14) {
            Text("AI 接口").font(.title2.weight(.semibold))
            Text("新建会话时选用哪家的模型，会话一旦建好就固定在那家。Claude 和各家兼容接口走 Claude Code，Codex (GPT) 走 OpenAI 的 Codex（用这台 Mac 上 codex login 的账号）；批准、改动、发图照旧。Key 只存在这台 Mac 的钥匙串里，不会到手机上。")
                .font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            if let error = console.loadError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.callout).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }

            if let board = console.board {
                VStack(spacing: 0) {
                    ForEach(board.rows) { row in
                        rowView(row)
                        if row.id != board.rows.last?.id { Divider() }
                    }
                }
                .padding(.horizontal, 12)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))

                defaultPicker(board)
            } else if console.loadError == nil {
                ProgressView().controlSize(.small)
            }

            HStack {
                Text("改了模型名、换了 Key，下一句话起就用新的；已有的会话不换接口。")
                    .font(.caption2).foregroundStyle(.secondary)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(22)
        .frame(width: 540)
        .task { await console.load(baseURL: model.taskServerBaseURL()) }
    }

    // ── 一行 ──

    @ViewBuilder
    private func rowView(_ row: ProviderConfig) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Text(row.name).frame(width: 96, alignment: .leading)
                Text(row.statusText)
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
                    Image(systemName: "checkmark").foregroundStyle(.green)
                } else {
                    if row.configured {
                        Button { toggleEditor(row) } label: { Image(systemName: "pencil") }
                            .buttonStyle(.borderless)
                            .help("改 Key / 模型名")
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
                field("名字") {
                    TextField("比如 公司网关", text: $nameDraft).textFieldStyle(.roundedBorder)
                }
                field("地址") {
                    TextField("https://example.com/anthropic", text: $urlDraft)
                        .textFieldStyle(.roundedBorder).font(.body.monospaced())
                }
            }
            field("Key") {
                SecureField(row.keyOptional ? "可选：OpenAI API Key；留空 = 用本机 codex login"
                            : (row.configured ? "已存在钥匙串里；留空 = 不改" : "粘贴 API Key"), text: $keyDraft)
                    .textFieldStyle(.roundedBorder).font(.body.monospaced())
            }
            field("模型") {
                TextField(row.presetModel.isEmpty ? "模型名" : row.presetModel, text: $modelDraft)
                    .textFieldStyle(.roundedBorder).font(.body.monospaced())
            }
            if row.isCustom {
                Toggle("这个模型看得了图片", isOn: $visionDraft).font(.callout)
            }
            if row.isCodex {
                Text("没登录的话在终端运行 codex login。模型名留空 = 用推荐的那个；Key 在 \(row.hint)。")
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
            Text(label).font(.callout).foregroundStyle(.secondary).frame(width: 36, alignment: .leading)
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
