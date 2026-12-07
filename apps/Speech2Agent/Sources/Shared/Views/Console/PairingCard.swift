// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI

/// 控制台里的配对卡片（2026-09-24 第二轮起住在主窗口控制台，不再在菜单栏）：一个 `speech2agent://pair?...` 二维码，iPhone 用**系统
/// 相机**扫（App 里不写扫码器、不要相机权限）。
///
/// 码里就是**能给 Claude Code 派活的凭据**，所以（方案「安全」一节）：
///
/// 1. 只在按「显示配对码」时生成，**2 分钟**、切到「会话」、窗口失焦或关掉
///    就收起（规则在 `PairingCodeGuard`），不缓存图片；
/// 2. **不提供「复制配对链接」**：剪贴板会经「通用剪贴板」同步到别的设备，
///    还会被别的 App 读到；
/// 3. 链接本身不以文字显示，token 更不显示。
struct PairingCard: View {
    enum Phase: Equatable {
        case loading
        /// 第二个值：远程服务此刻怎么样（2026-10-30），卡片上那一行总结看它。
        case offer(PairingOffer, IrohRemote)
    }

    let phase: Phase
    /// 二维码边长。窗口里给大一点，手机隔着半米也扫得上。
    var qrSide: CGFloat = 240
    /// 仓库模式还是打包模式：只影响「远程服务没装 / 没在跑」那几个字（2026-12-07）。
    var mode: ServiceMode = .repository
    let onDismiss: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            switch phase {
            case .loading:
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    // 不只问 Tailscale 了：它不在时还要看局域网地址（2026-10-25，D9）。
                    Text("正在查这台 Mac 的地址…").font(.callout)
                }
            case .offer(.blocked(let title, let detail), _):
                Label(title, systemImage: "exclamationmark.triangle.fill")
                    .font(.callout.weight(.semibold)).foregroundStyle(.orange)
                Text(detail).font(.caption).foregroundStyle(.secondary)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            case .offer(.ready(let link, let notes), let remote):
                ready(link, notes: notes, remote: remote)
            }
            HStack {
                Spacer()
                Button("收起", action: onDismiss)
            }
        }
        // 2 分钟后自动收起。`.task` 跟着卡片的生命周期走，提前收起就一起取消。
        .task {
            try? await Task.sleep(nanoseconds: PairingCodeGuard.lifetime * 1_000_000_000)
            if !Task.isCancelled { onDismiss() }
        }
    }

    @ViewBuilder
    private func ready(_ link: PairingLink, notes: [String], remote: IrohRemote) -> some View {
        Text("用 iPhone 相机扫这个码").font(.callout.weight(.semibold))
        HStack {
            Spacer()
            QRImage(text: link.url.absoluteString, side: qrSide)
            Spacer()
        }
        VStack(alignment: .leading, spacing: 2) {
            Text("Mac：\(link.host)").font(.caption)
            Text("端口：\(String(link.port)) · 已包含连接密钥（不显示）").font(.caption)
            // **只有这一行总结**（2026-10-30，用户定的）：在外面能不能连。远程服务的细节
            // （id、中继、中转地址）在「…」菜单的「远程连接」里，不往这儿堆。
            // 局域网码只在同一个 Wi-Fi 下能用时，为什么、怎么办在下面第一条提醒里（D9）。
            let summary = remote.pairingSummary(tailnet: PairingLink.hostKind(link.host) == .tailnet, mode: mode)
            Label(summary.text, systemImage: summary.ok ? "checkmark.circle.fill" : "wifi")
                .font(summary.ok ? .caption : .caption.weight(.semibold))
                .foregroundStyle(summary.ok ? .green : .orange)
        }
        ForEach(notes, id: \.self) { note in
            Label(note, systemImage: "exclamationmark.triangle")
                .font(.caption2).foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
        Text("这个码能给 Claude Code 派活，别截图外传。\n2 分钟后、切到别处或窗口失焦时自动收起。")
            .font(.caption2).foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }
}

/// 二维码本体。图片只在内存里、只活在这个视图上。
private struct QRImage: View {
    let text: String
    let side: CGFloat
    @State private var image: NSImage?

    var body: some View {
        Group {
            if let image {
                Image(nsImage: image)
                    .interpolation(.none)
                    .resizable()
                    .frame(width: side, height: side)
            } else {
                Rectangle().fill(.quaternary).frame(width: side, height: side)
            }
        }
        // 白底留静区：深色模式下黑底上的码，手机相机不认。
        .padding(8)
        .background(Color.white)
        .clipShape(RoundedRectangle(cornerRadius: 6))
        .task(id: text) { image = QRCode.image(for: text, side: side) }
    }
}
#endif
