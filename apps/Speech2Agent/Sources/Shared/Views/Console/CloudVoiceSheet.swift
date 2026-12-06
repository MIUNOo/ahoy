// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import SwiftUI

/// 「…」›「云端语音…」（2026-12-06，WP10）：火山引擎的 App ID / Access Token 和两个每日上限。
///
/// 可选的：iPhone 的本机识别和本机播报不用它。Access Token 打包模式进登录钥匙串（设置文件里不留），仓库模式写
/// 仓库里的 `.env`（页面上写明）；这一页**读不回** Token，只显示「已保存」。保存只动改到的那几行，只重启在跑的网关。
struct CloudVoiceSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var form: CloudVoiceForm?
    @State private var tokenSet = false
    @State private var saving = false
    @State private var result: SettingsApplyResult?

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            SheetHeader(title: String(localized: "云端语音"),
                        detail: String(localized: "可选。填了火山引擎的凭据，网关这边就能听能说（中文），没开本机语音的设备也有声音。iPhone 的本机识别和本机播报不用它。"))
            if let note = SettingsSave.fileNote(model.serviceHome.mode, path: model.serviceHome.layout.configFile.path) {
                Label(note, systemImage: "doc.text").font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            Text(CloudVoiceForm.statusLine(model.gatewayStatus?.cloudSpeech, gatewayOn: model.console.switchState == .on))
                .font(.callout)
                .padding(Theme.Space.l)
                .frame(maxWidth: .infinity, alignment: .leading)
                .cardBackground()

            if let binding = Binding($form) {
                fields(binding)
            } else {
                ProgressView().controlSize(.small)
            }

            SettingsResultView(result: $result, saving: saving) { save(confirmed: true) }

            HStack {
                if saving { ProgressView().controlSize(.small) }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存") { save(confirmed: false) }
                    .keyboardShortcut(.defaultAction)
                    .disabled(saving || form == nil || form?.problem() != nil || form?.edit().isEmpty != false
                              || isAsking)
            }
        }
        .padding(Theme.Space.xxl)
        .frame(width: 500)
        .task { await load() }
    }

    private var isAsking: Bool {
        if case .needsConfirm? = result { return true }
        return false
    }

    private func fields(_ form: Binding<CloudVoiceForm>) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            LabeledField(String(localized: "App ID")) {
                TextField("", text: form.appID).textFieldStyle(.roundedBorder).font(.body.monospaced())
            }
            LabeledField(String(localized: "Access Token")) {
                HStack(spacing: Theme.Space.m) {
                    SecureField(tokenSet && !form.wrappedValue.clearToken ? String(localized: "已保存（不显示）") : String(localized: "未填"),
                                text: form.tokenDraft)
                        .textFieldStyle(.roundedBorder)
                    if tokenSet {
                        Button(form.wrappedValue.clearToken ? String(localized: "不清除") : String(localized: "清除")) {
                            form.wrappedValue.clearToken.toggle()
                            form.wrappedValue.tokenDraft = ""
                        }
                        .fixedSize()
                    }
                }
            }
            LabeledField(String(localized: "每日识别上限（秒）")) {
                TextField("", text: form.asrCap).textFieldStyle(.roundedBorder).frame(width: 120)
            }
            LabeledField(String(localized: "每日合成上限（字）")) {
                TextField("", text: form.ttsCap).textFieldStyle(.roundedBorder).frame(width: 120)
            }
            Text(model.serviceHome.mode == .bundled
                 ? String(localized: "Access Token 存在这台 Mac 的钥匙串里，不写进设置文件。上限填 0 = 不设上限；到了上限当天就不再用云端语音。")
                 : String(localized: "上限填 0 = 不设上限；到了上限当天就不再用云端语音。"))
                .footnoteStyle()
            if let problem = form.wrappedValue.problem() {
                Label(problem, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func load() async {
        let config = model.serviceSettings(CloudVoiceForm.readKeys)
        form = CloudVoiceForm.load(config: config)
        tokenSet = await model.secretIsSet(CloudVoiceForm.tokenKey, fileValue: config[CloudVoiceForm.tokenKey])
    }

    private func save(confirmed: Bool) {
        guard let edit = form?.edit(), !saving else { return }
        saving = true
        Task { @MainActor in
            let outcome = await model.applySettings(edit, confirmed: confirmed)
            result = outcome
            saving = false
            if case .saved = outcome { await load() }
        }
    }
}

/// 两页设置 sheet 共用：左边一列标签、右边控件（英文标签长，标签列放宽，不截断）。
struct LabeledField<Content: View>: View {
    let label: String
    @ViewBuilder var content: Content

    init(_ label: String, @ViewBuilder content: () -> Content) {
        self.label = label
        self.content = content()
    }

    static var labelWidth: CGFloat { AppLanguage.ui == .en ? 150 : 110 }

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Text(label).foregroundStyle(.secondary)
                .frame(width: Self.labelWidth, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
            content
        }
        .font(.callout)
    }
}

/// 存完那一句 / 要先问的那一句（写在页面里，不弹 alert）。
struct SettingsResultView: View {
    @Binding var result: SettingsApplyResult?
    var saving: Bool
    /// 「保存并重启」：确认过了再存一次。
    var onConfirm: () -> Void

    var body: some View {
        switch result {
        case .needsConfirm(let question)?:
            VStack(alignment: .leading, spacing: Theme.Space.m) {
                Label("要重启任务服务", systemImage: "exclamationmark.triangle.fill")
                    .font(.headline).foregroundStyle(StatusTone.waiting.color)
                Text(question).font(.callout).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Spacer()
                    Button("取消", role: .cancel) { result = nil }
                    Button("保存并重启", role: .destructive) { onConfirm() }.disabled(saving)
                }
            }
            .padding(Theme.Space.l)
            .cardBackground()
        case .saved(let text)?:
            Label(text, systemImage: "checkmark.circle.fill")
                .font(.caption).foregroundStyle(.green)
                .fixedSize(horizontal: false, vertical: true)
        case .failed(let text)?:
            Label(text, systemImage: "exclamationmark.triangle.fill")
                .font(.caption).foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        case nil:
            EmptyView()
        }
    }
}
#endif
