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
                startIfNeeded()
                // 地址可能改了，重连一次。
                model.connect()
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
