import SwiftUI

/// 首页 = 会话列表；点进去是会话页。设置页首启弹一次。
struct RootView: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @State private var showSettings = false
    @State private var started = false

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
    }

    private func startIfNeeded() {
        guard !started else { return }
        started = true
        model.start()
    }
}
