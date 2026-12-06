// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import SwiftUI

/// 「…」›「高级设置…」（2026-12-06，WP10）：网络范围、把对话内容记进日志、默认模型、Bark、端口、重新生成连接口令、
/// 在访达中显示设置文件。
///
/// 保存只动改到的那几行（`ConfigChangePlan` + `ServiceConfigFile`），只重启在跑、又用到这些设置的服务；任务服务手上
/// 有活时先在页面里问一句。「重新生成连接口令」是破坏性的：确认写在页面里（不弹 alert），点了立刻生效。
struct AdvancedSettingsSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var form: AdvancedForm?
    @State private var barkKeySet = false
    @State private var saving = false
    @State private var result: SettingsApplyResult?
    /// 「重新生成连接口令」在等确认。
    @State private var confirmRegenerate = false
    /// 这次等确认的是不是「重新生成口令」（任务服务要先问时，再存一次要知道存的是哪个）。
    @State private var pendingRegenerate: SettingsEdit?

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            SheetHeader(title: String(localized: "高级设置"),
                        detail: String(localized: "一般用不着改。保存后，用到这些设置的后台服务会自动重启。"))
            if let note = SettingsSave.fileNote(model.serviceHome.mode, path: model.serviceHome.layout.configFile.path) {
                Label(note, systemImage: "doc.text").font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            if let binding = Binding($form) {
                ScrollView {
                    fields(binding).padding(.trailing, Theme.Space.s)
                }
                .frame(maxHeight: 440)
            } else {
                ProgressView().controlSize(.small)
            }

            SettingsResultView(result: $result, saving: saving) {
                if let pendingRegenerate {
                    apply(pendingRegenerate, confirmed: true, regenerated: true)
                } else if let edit = form?.edit() {
                    apply(edit, confirmed: true, regenerated: false)
                }
            }

            HStack {
                Button("在访达中显示设置文件") { model.revealConfigFile() }
                if saving { ProgressView().controlSize(.small) }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存") {
                    pendingRegenerate = nil
                    if let edit = form?.edit() { apply(edit, confirmed: false, regenerated: false) }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(saving || form == nil || form?.problem() != nil || form?.edit().isEmpty != false
                          || isAsking || confirmRegenerate)
            }
        }
        .padding(Theme.Space.xxl)
        .frame(width: 560)
        .task { await load() }
    }

    private var isAsking: Bool {
        if case .needsConfirm? = result { return true }
        return false
    }

    @ViewBuilder
    private func fields(_ form: Binding<AdvancedForm>) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.xl) {
            section(String(localized: "网络范围")) {
                Picker("网络范围", selection: form.network) {
                    ForEach(NetworkRange.options(current: form.wrappedValue.originalNetwork), id: \.self) { option in
                        Text(option.label).tag(option)
                    }
                }
                .pickerStyle(.radioGroup)
                .labelsHidden()
                Text(form.wrappedValue.network.detail).footnoteStyle()
                Text(NetworkRange.cleartextNote).footnoteStyle(StatusTone.waiting.color)
            }

            section(String(localized: "日志")) {
                Toggle("把对话内容记进日志", isOn: form.logConversation)
                Text("打开后，你说的话和 AI 的回复会写进后台服务的日志，排查问题时有用。日志留在这台 Mac 上；平时建议关着。")
                    .footnoteStyle()
            }

            section(String(localized: "任务")) {
                LabeledField(String(localized: "默认模型")) {
                    TextField("", text: form.taskModel, prompt: Text(verbatim: AdvancedForm.defaultModel)).textFieldStyle(.roundedBorder).frame(width: 180)
                }
                Text("新会话没选模型时用哪个。").footnoteStyle()
            }

            section(String(localized: "Bark 推送")) {
                Text("给不带推送的 iPhone 版本兜底：任务做完时经 Bark 发一条通知。装的是带推送的版本就不用填。")
                    .footnoteStyle()
                LabeledField(String(localized: "Bark 地址")) {
                    TextField("", text: form.barkURL, prompt: Text(verbatim: "https://api.day.app")).textFieldStyle(.roundedBorder)
                        .font(.body.monospaced())
                }
                LabeledField(String(localized: "Bark Key")) {
                    HStack(spacing: Theme.Space.m) {
                        SecureField(barkKeySet && !form.wrappedValue.clearBarkKey ? String(localized: "已保存（不显示）") : String(localized: "未填"),
                                    text: form.barkKeyDraft)
                            .textFieldStyle(.roundedBorder)
                        if barkKeySet {
                            Button(form.wrappedValue.clearBarkKey ? String(localized: "不清除") : String(localized: "清除")) {
                                form.wrappedValue.clearBarkKey.toggle()
                                form.wrappedValue.barkKeyDraft = ""
                            }
                            .fixedSize()
                        }
                    }
                }
            }

            section(String(localized: "端口")) {
                LabeledField(String(localized: "网关端口")) {
                    TextField("", text: form.wsPort, prompt: Text(verbatim: "8092")).textFieldStyle(.roundedBorder).frame(width: 100)
                }
                LabeledField(String(localized: "任务服务端口")) {
                    TextField("", text: form.taskPort, prompt: Text(verbatim: "8091")).textFieldStyle(.roundedBorder).frame(width: 100)
                }
                Text("改了网关端口，iPhone 要重新扫一次配对码。").footnoteStyle()
            }

            if let problem = form.wrappedValue.problem() {
                Label(problem, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
            }

            section(String(localized: "连接口令")) {
                Text("iPhone 连这台 Mac 用的口令，在配对码里。怀疑泄露了（比如配对码截图发给了别人）就重新生成一个。")
                    .footnoteStyle()
                if confirmRegenerate {
                    VStack(alignment: .leading, spacing: Theme.Space.m) {
                        Label("重新生成连接口令？", systemImage: "exclamationmark.triangle.fill")
                            .font(.headline).foregroundStyle(StatusTone.waiting.color)
                        Text("旧的口令马上失效：所有 iPhone 都会断开，要在控制台点「显示配对码」，用每台 iPhone 重新扫一次。")
                            .font(.callout).fixedSize(horizontal: false, vertical: true)
                        HStack {
                            Spacer()
                            Button("取消", role: .cancel) { confirmRegenerate = false }
                            Button("重新生成", role: .destructive) { regenerate() }.disabled(saving)
                        }
                    }
                    .padding(Theme.Space.l)
                    .cardBackground(StatusTone.waiting.color)
                } else {
                    Button("重新生成连接口令…") { confirmRegenerate = true }.disabled(saving)
                }
            }
        }
    }

    private func section<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            Text(title).font(.headline).accessibilityAddTraits(.isHeader)
            content()
        }
    }

    private func load() async {
        let config = model.serviceSettings(AdvancedForm.readKeys)
        form = AdvancedForm.load(config: config)
        barkKeySet = await model.secretIsSet(AdvancedForm.barkKey, fileValue: config[AdvancedForm.barkKey])
    }

    private func regenerate() {
        confirmRegenerate = false
        guard let token = ServiceConfigSchema.randomToken() else {
            result = .failed(String(localized: "这台 Mac 这会儿给不出随机数。过一会儿再试。"))
            return
        }
        let edit = AdvancedForm.regenerateTokenEdit(token)
        pendingRegenerate = edit
        apply(edit, confirmed: false, regenerated: true)
    }

    private func apply(_ edit: SettingsEdit, confirmed: Bool, regenerated: Bool) {
        guard !saving else { return }
        // 改了端口：先看一眼有没有被别的程序占着（试着绑一下再关，不连任何人）。
        if !regenerated, let busy = form?.changedPorts().first(where: { PortProbe.isBusy($0) }) {
            result = .failed(String(localized: "端口 \(String(busy)) 被别的程序占着，换一个。"))
            return
        }
        saving = true
        Task { @MainActor in
            let outcome = await model.applySettings(edit, confirmed: confirmed, tokenRegenerated: regenerated)
            result = outcome
            saving = false
            if case .saved = outcome {
                pendingRegenerate = nil
                await load()
            }
        }
    }
}
#endif
