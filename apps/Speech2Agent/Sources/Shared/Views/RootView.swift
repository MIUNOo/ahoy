import SwiftUI

/// 首页 = 会话列表；点进去是会话页。设置页首启弹一次。
struct RootView: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @State private var showSettings = false
    @State private var started = false
    /// 麦克风授权状态只在「回到前台」这一刻可能变——用户去系统设置里
    /// 点了开关，然后切回这个 App。两个平台通用（macOS 的窗口切前台也会
    /// 触发 `.active`），比分别挂 `NSApplication.didBecomeActiveNotification`
    /// 省一份 `#if os()`。
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        NavigationStack {
            SessionListView()
        }
        .sheet(isPresented: $showSettings) {
            SettingsView(onSave: {
                showSettings = false
                // 首启这一次由 startIfNeeded() 负责连；已经起过了才需要重连
                // （地址可能改了）。两个都调的话会开出两条 WS，服务端那边就是
                // 两路会话、两个 ASR 连接，问候语也会说两遍。
                if started {
                    model.connect()
                } else {
                    startIfNeeded()
                }
            })
        }
        .onAppear {
            AppLog.info("首页出现，已配置=\(settings.configured) 地址=\(settings.gatewayURL)")
            if settings.configured {
                startIfNeeded()
            } else {
                // 首启：先问地址和 token，不然一上来就是一屏「连接失败」。
                showSettings = true
            }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                model.refreshMicAuthStatus()
            }
        }
    }

    private func startIfNeeded() {
        guard !started else { return }
        started = true
        model.start()
    }
}
