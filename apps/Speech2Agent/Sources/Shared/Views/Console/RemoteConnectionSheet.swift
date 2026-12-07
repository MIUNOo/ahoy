// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import SwiftUI

/// 「…」菜单 ▸ 远程连接 ▸「中转地址…」弹出来的这一页（2026-10-30）。
///
/// 远程服务的细节都在这儿，控制台首页和配对卡片上只有一行总结（用户定的）。菜单里放不下
/// 输入框（`Menu` 只收按钮和文字），所以状态的几行在菜单里看，改中转地址到这一页。
///
/// 中转地址**只在 Mac 上设**，写进 `.env` 的 `IROH_RELAY_URL`，跟着配对码走到手机——手机上
/// 没有对应的设置项，所以改完必须重扫一次码。
struct RemoteConnectionSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var relay = ""
    @State private var saving = false
    @State private var result: (ok: Bool, message: String)?

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            SheetHeader(title: String(localized: "远程连接"),
                        detail: String(localized: "手机不在同一个 Wi-Fi 时，经这台 Mac 上的远程服务（iroh）连进来：能打洞就直连，打不通走中转。"))

            let remote = model.irohRemote ?? .absent
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                Text(remote.statusLine(mode: model.serviceHome.mode, busy: model.irohBusy, failed: model.irohProblem != nil))
                Text(remote.relayLine(configured: model.irohRelayConfigured))
                    .foregroundStyle(.secondary)
                if case .down(_, let why?) = remote {
                    Text(why).font(.caption).foregroundStyle(StatusTone.waiting.color)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if remote == .absent {
                    // 打包模式不提仓库和脚本（2026-12-06，§1.3 F）。
                    Text(ServiceTexts.remoteFirstUse(model.serviceHome.mode))
                        .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let problem = model.irohProblem {
                    ConsoleProblemLabel(problem: problem, font: .caption)
                }
            }
            .font(.callout)
            .padding(Theme.Space.l)
            .frame(maxWidth: .infinity, alignment: .leading)
            .cardBackground()

            VStack(alignment: .leading, spacing: Theme.Space.s) {
                Text("中转地址").font(.caption).foregroundStyle(.secondary)
                TextField("留空 = n0 公共中继", text: $relay)
                    .textFieldStyle(.roundedBorder)
                    .font(.body.monospaced())
                Text("留空用 n0 的公共中继：海外快、国内慢（实测 400–600 ms）。自己搭了 iroh-relay 就填 https://你的中继地址。")
                    .font(.caption2).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Label("改完要用手机重新扫一次配对码。", systemImage: "qrcode.viewfinder")
                    .font(.caption2.weight(.semibold)).foregroundStyle(StatusTone.waiting.color)
            }

            if let result {
                Label(result.message, systemImage: result.ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(result.ok ? .green : .orange)
                    .fixedSize(horizontal: false, vertical: true)
            }

            HStack {
                if saving || model.irohBusy { ProgressView().controlSize(.small) }
                Spacer()
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("保存") {
                    saving = true
                    Task { @MainActor in
                        result = await model.saveRelay(relay)
                        saving = false
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(saving || model.irohBusy || relay.trimmingCharacters(in: .whitespaces) == model.irohRelayConfigured)
            }
        }
        .padding(Theme.Space.xxl)
        .frame(width: 480)
        .onAppear {
            model.refreshIrohRemote()
            relay = model.irohRelayConfigured
        }
    }
}
#endif
