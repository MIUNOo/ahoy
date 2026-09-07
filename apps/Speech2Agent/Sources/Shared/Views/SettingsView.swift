import SwiftUI

/// 网关地址 + token。首启弹一次，之后从列表页的齿轮进。
struct SettingsView: View {
    @EnvironmentObject private var settings: AppSettings
    @Environment(\.dismiss) private var dismiss
    var onSave: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("连接设置").font(.title2).bold()
            VStack(alignment: .leading, spacing: 6) {
                Text("网关地址").font(.caption).foregroundStyle(.secondary)
                TextField(AppSettings.defaultGatewayURL, text: $settings.gatewayURL)
                    .textFieldStyle(.roundedBorder)
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    #endif
                Text("本机联调用 ws://127.0.0.1:8092；手机走 Tailscale 时换成这台 Mac 的地址。")
                    .font(.caption2).foregroundStyle(.secondary)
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
}
