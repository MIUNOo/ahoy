import SwiftUI

/// 网关地址 + token。首启弹一次，之后从列表页的齿轮进。
struct SettingsView: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    /// 通话内发声自检（第七轮）。**默认关**，键名在 `CallSelfTest.key`——
    /// 非视图代码（`CallProvider`、`AppModel`）读的是同一个键。
    @AppStorage(CallSelfTest.key) private var callSelfTest = false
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
            #if os(iOS)
            // 调试开关，刻意摆在最下面、字最小：它不是给日常用的。
            VStack(alignment: .leading, spacing: 6) {
                Toggle("通话内发声自检（调试）", isOn: $callSelfTest)
                Text("开着的时候，接听来电后只依次播 440 / 660 / 880 Hz 三段测试音（各 1.5 秒），不念播报、也不会自动挂断；结果在日志里搜「\(CallSelfTest.logPrefix)」。平时请关掉。")
                    .font(.caption2).foregroundStyle(.secondary)
                if callSelfTest {
                    Button("触发一通自检来电") { model.ringSelfTestCall() }
                        .buttonStyle(.bordered)
                    Text("按下之后锁屏/全屏来电 UI 会响，接听，然后把手机放在耳边或外放听这三段音。")
                        .font(.caption2).foregroundStyle(.secondary)
                }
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
