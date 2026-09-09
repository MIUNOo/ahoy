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
        // 「有一条播报要念给你听」。挂在最外层而不是列表页里：不管此刻在
        // 列表页还是会话页，这条铃都得看得见。
        .safeAreaInset(edge: .top) {
            if let report = model.incomingReport {
                IncomingReportBar(
                    report: report,
                    onAccept: { model.acceptReport(taskID: report.taskID) },
                    onDecline: { model.declineReport(taskID: report.taskID) }
                )
            }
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
        // Bark 通知点开、以及 macOS 上 `open speech2agent://report?...`。
        // 冷启动和热启动都走这里 —— SwiftUI 会把启动时那条 URL 也送进来。
        .onOpenURL { url in model.handleOpenURL(url) }
        .onChange(of: scenePhase) { _, phase in
            switch phase {
            case .active:
                model.refreshMicAuthStatus()
                model.alerts.refreshAuthorization()
                // 回到前台就不用保活了：真正在用的时候系统本来也不会杀它。
                model.setOnDuty(false)
            case .background:
                // 退后台：值班开关开着才挂静音会话。见 AppSettings.onDuty。
                model.setOnDuty(settings.onDuty)
            default:
                break
            }
        }
    }

    private func startIfNeeded() {
        guard !started else { return }
        started = true
        model.start()
    }
}
