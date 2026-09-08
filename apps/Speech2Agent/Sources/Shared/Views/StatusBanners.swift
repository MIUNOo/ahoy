import AVFoundation
import SwiftUI

#if os(macOS)
import AppKit
#else
import UIKit
#endif

/// 顶部横幅：网关没连上时提醒。列表页和会话页各挂一份，用的是同一个视图——
/// M4 验收撞过的坑就是两个页面各自空着，用户分不清「没有历史会话」和
/// 「网关根本没起来」，这条横幅就是把后者显式地钉在屏幕最上面。
///
/// 只在没连上时占位（`ViewBuilder` 让它在已连接时直接是空视图，不占布局
/// 高度，不需要外层再包一层 `if`）。
struct ConnectionBanner: View {
    let status: GatewayClient.Status
    let gatewayURL: String

    var body: some View {
        if let text = status.banner(gatewayURL: gatewayURL) {
            HStack(spacing: 8) {
                Image(systemName: "wifi.slash")
                Text(text).font(.caption)
                Spacer()
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(Color.red.opacity(0.85))
            .foregroundStyle(.white)
        }
    }
}

/// 会话页顶部：麦克风没有系统授权时提醒。
///
/// 只在会话页出现——列表页不牵扯录音，塞一条这里用不上的横幅只会让用户
/// 更迷惑。不弹窗、不打断：说话按钮该置灰的已经在 `AppModel.startTalking()`
/// 和 `SessionView` 里置灰了，这条横幅只负责说清楚「为什么灰」以及去哪儿修——
/// 没有这一条，验收时撞到的表现就是「按住说话按钮照常能按，一帧音频都
/// 没发出去」，界面上什么线索都没有。
struct MicPermissionBanner: View {
    let status: AVAuthorizationStatus

    var body: some View {
        if let text = message {
            HStack(spacing: 8) {
                Image(systemName: "mic.slash.fill")
                Text(text).font(.caption)
                Spacer()
                // 「等待授权」那个状态点这个按钮没有意义（系统弹窗还没有
                // 答案），只在真被拒/受限的时候才给这条路。
                if status == .denied || status == .restricted {
                    Button("去系统设置开启") { openSystemSettings() }
                        .font(.caption.weight(.semibold))
                        .buttonStyle(.plain)
                        .underline()
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(Color.orange.opacity(0.9))
            .foregroundStyle(.white)
        }
    }

    private var message: String? {
        switch status {
        case .authorized:
            return nil
        case .notDetermined:
            return "等待麦克风授权…"
        case .denied, .restricted:
            return "麦克风未授权，只能听不能说"
        @unknown default:
            return nil
        }
    }

    private func openSystemSettings() {
        #if os(macOS)
        // 直接跳「隐私与安全性 → 麦克风」那一页，别只开到设置 App 首页——
        // 用户还得自己找，多一步就多一次「算了」。
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(url)
        }
        #else
        if let url = URL(string: UIApplication.openSettingsURLString) {
            UIApplication.shared.open(url)
        }
        #endif
    }
}
