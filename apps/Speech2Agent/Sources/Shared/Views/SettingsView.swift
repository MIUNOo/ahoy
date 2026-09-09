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
                TextField(AppSettings.gatewayURLPlaceholder, text: $settings.gatewayURL)
                    .textFieldStyle(.roundedBorder)
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    #endif
                #if os(iOS)
                Text("填 Mac 的地址，如 ws://192.168.x.x:8092 或 Tailscale 的 ws://100.x.x.x:8092。")
                    .font(.caption2).foregroundStyle(.secondary)
                #else
                Text("本机联调用 ws://127.0.0.1:8092；手机走 Tailscale 时换成这台 Mac 的地址。")
                    .font(.caption2).foregroundStyle(.secondary)
                #endif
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
            #if os(iOS)
            VStack(alignment: .leading, spacing: 6) {
                Toggle("值班：退到后台也保持连接，能接回拨", isOn: $settings.onDuty)
                Text("开着的话锁屏、切到别的 App 也能响铃接回拨，代价是更耗电；关掉之后退后台不久 App 就会被系统冻住，只能靠 Bark 通知兜底。")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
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
