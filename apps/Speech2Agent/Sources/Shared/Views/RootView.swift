// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// iOS：首页 = 会话列表；点进去是会话页。Mac（2026-09-24 第二轮）：左侧栏
/// 「控制台」（默认）/「会话」，会话那一项下面就是原来的列表和会话页（见
/// `MacMainView`）。首启（没配对）时 iOS 弹配对引导页、Mac 弹设置页。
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
        Group {
            #if os(macOS)
            MacMainView()
            #else
            #if DEBUG
            if CallRowDemo.enabled {
                // `-callRowDemo YES`：通话那一排的演示页（截图 / 看动画用，见 `CallRowDemo`）。
                CallRowDemoView()
            } else {
                NavigationStack {
                    SessionListView()
                }
            }
            #else
            NavigationStack {
                SessionListView()
            }
            #endif
            #endif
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
            #if os(iOS)
            // 首启是配对引导（扫 Mac 上的码），手填表单折在它下面；最底下是「先看看演示」。
            PairingGuideView(onManualSave: saved, onDemo: {
                showSettings = false
                model.enterDemo()
            })
            #else
            NavigationStack {
                SettingsView(onSave: saved)
            }
            #endif
        }
        // 连接前的同意页（扫码唤起 / 手填 / 升级上来的）。别的 sheet 开着时先收掉（见 `PairingPrompts`）。
        .pairingPrompts()
        .dismissesForConsent($showSettings)
        // 配好对了（扫码确认、或手填保存）：引导页收起。
        .onChange(of: settings.configured) { _, configured in
            if configured { showSettings = false }
        }
        .onAppear {
            #if DEBUG && os(iOS)
            // 演示页不连网关、不弹配对引导。
            if CallRowDemo.enabled { return }
            #endif
            AppLog.info("首页出现，已配置=\(settings.configured) 地址=\(LogPrivacy.address(settings.gatewayURL))")
            #if DEBUG
            // `-consentPreview YES`：直接看同意页长什么样（截图用）。
            if UserDefaults.standard.bool(forKey: "consentPreview") {
                model.consentRequest = .existing(gatewayURL: "ws://studio.local:8092")
                return
            }
            // `-demoMode YES`：没配对时一启动就进演示（见 `AppModel.enterDemoIfRequested`）。
            if model.enterDemoIfRequested() {
                started = true
                return
            }
            #endif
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
        // 只认 `.background` 和 `.active`，`.inactive` 一律不动
        // （规则和理由都在 `ScenePhasePolicy` 里，那边有单测钉着）。
        .onChange(of: scenePhase) { _, phase in
            // **麦克风第一个收**：离开前台就把正按着的「按住说话」松掉。
            // 放在最前面是因为这一步最急——晚一步就是一段用户以为自己没在
            // 录的录音。不能指望按钮那个手势的 onEnded，它在手势被系统抢走
            // 时根本不来（见 `PttSafety`）。
            model.sceneChanged(to: phase)
            switch ScenePhasePolicy.dutyIntent(for: phase, onDutyEnabled: settings.onDuty) {
            case .hold: model.setOnDuty(true)
            case .release: model.setOnDuty(false)
            case .ignore: break
            }
            // 权限状态和整条音频链路一起复查。放在 duty 之后：保活要挂静音
            // 节点，得先有个在跑的引擎。
            if phase == .active { model.enterForeground() }
        }
        // 设置页里改值班开关要立即生效，不能等下一次前后台切换。前台时
        // 本来就不保活（上面 `.active` 分支已经强制关），所以这里只在
        // 「已经在后台」这一种情况下把新值现补上去。
        .onChange(of: settings.onDuty) { _, newValue in
            if scenePhase == .background {
                model.setOnDuty(newValue)
            }
        }
    }

    private func saved() {
        showSettings = false
        started = true
        // 起过了就按新设置重连，没起过就起。两个都调的话会开出两条 WS，服务端
        // 那边就是两路会话、两个 ASR 连接，问候语也会说两遍——所以只走
        // `startOrReconnect` 这一个口子（扫码配对也可能已经先把 App 起起来了）。
        model.startOrReconnect()
    }

    private func startIfNeeded() {
        guard !started else { return }
        started = true
        // 还没同意（升级上来的老安装）：`start()` 里的 `connect()` 不连，弹同意页。
        model.start()
    }
}
