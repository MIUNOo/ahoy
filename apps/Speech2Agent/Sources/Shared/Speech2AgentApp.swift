// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

#if os(macOS)
import AppKit

/// macOS 常驻用的 delegate（M6）。
///
/// **关窗不退出**：Mac 版是「保证送达的那条通道」——挂着就是一条永远在线的
/// 回拨链路。而 macOS 默认关掉最后一个窗口就退出进程，那样回拨会在用户
/// 顺手按了红叉之后静默失效，且完全看不出来。
final class MacAppDelegate: NSObject, NSApplicationDelegate {
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }
}
#endif

#if os(macOS)
/// 菜单项「检查更新…」。单独成一个 View 是为了让它跟着 `canCheckForUpdates` 刷新
/// （直接写在 `.commands` 里读不到 ObservableObject 的变化）。
private struct CheckForUpdatesCommand: View {
    @ObservedObject var updater: AppUpdater

    var body: some View {
        if updater.isAvailable {
            Button("检查更新…") { updater.checkForUpdates() }
                .disabled(!updater.canCheckForUpdates)
        }
    }
}
#endif

/// 两个 target 共用同一个入口。平台差异（窗口大小、导航样式）就地用
/// `#if os(macOS)` 分叉 —— 为此各写一份 App 结构体的话，以后每加一个
/// 场景修饰符都要记得改两处。
@main
struct Speech2AgentApp: App {
    // 两个 StateObject 都在 init 里建：AppModel 要拿着同一个 AppSettings
    // 实例（连接地址改了要立刻生效），属性默认值那种写法会各建一个。
    @StateObject private var settings: AppSettings
    @StateObject private var model: AppModel
    #if os(macOS)
    /// 主窗口侧栏选中哪一项。菜单栏的「打开控制台」要切它，所以放在 App 级。
    @StateObject private var navigation = MainNavigation()
    @NSApplicationDelegateAdaptor(MacAppDelegate.self) private var appDelegate
    /// 自动更新（Sparkle）。只有官方出的包才真的有更新器，见 `AppUpdater` / `UpdaterGate`。
    @StateObject private var updater: AppUpdater
    #else
    /// 启动那一刻建好模型、通知 delegate、PushKit（真推送 2026-12-05，见 `AppRuntime`）。
    @UIApplicationDelegateAdaptor(PhoneAppDelegate.self) private var appDelegate
    #endif

    init() {
        #if os(macOS)
        // 换了 bundle id（2026-11-28）：老域 com.speech2agent.mac 的设置搬一次过来，得在读设置之前。
        let migrated = LegacyDefaultsMigration.run()
        #endif
        #if os(macOS)
        let settings = AppSettings()
        _settings = StateObject(wrappedValue: settings)
        _model = StateObject(wrappedValue: AppModel(settings: settings))
        #else
        // iOS：模型归 `AppRuntime`（被推送叫醒时 `PhoneAppDelegate` 可能先建了它），这里拿同一个实例。
        let runtime = AppRuntime.shared
        _settings = StateObject(wrappedValue: runtime.settings)
        _model = StateObject(wrappedValue: runtime.model)
        #endif
        #if os(macOS)
        // 顺带记下这是哪一份 App、按哪种模式管服务（只看包里有没有运行时清单和开发者覆盖，不碰配置）。
        AppLog.startSession("macOS", mode: ServiceHomes.mode(override: ServiceHomes.modeOverride()).rawValue)
        if migrated > 0 { AppLog.info("从 \(LegacyDefaultsMigration.legacyDomain) 搬来 \(migrated) 项设置") }
        // 放在启动那行日志后面建：它会记一句「自动更新：开 / 关」。
        _updater = StateObject(wrappedValue: AppUpdater.live())
        #else
        AppLog.startSession("iOS")
        #endif
    }

    /// 两个平台共用的那一屏。`#if` 只包窗口/场景修饰符，不包内容 ——
    /// SceneBuilder 里的 `#if` 只能整段是一个 Scene，不能拿它去接一个
    /// 尾随修饰符（编译器报 "unexpected tokens in '#if' expression body"）。
    private var root: some View {
        RootView()
            .environmentObject(settings)
            .environmentObject(model)
            #if os(macOS)
            .environmentObject(navigation)
            #endif
            // 「出声」按钮散在终端的每一行里，一层层往下传参数不现实；
            // 而它是个独立的 ObservableObject（不是 AppModel 的 @Published），
            // 所以必须单独注入——挂在 AppModel 下面的话，视图读
            // `model.speech.speakingID` 是不会刷新的（嵌套 ObservableObject
            // 那个安静的坑，见 `AppModel.connection` 上的注释）。
            .environmentObject(model.speech)
            // 图片缓存（2026-11-01）：transcript 每一行的缩略图都要它，理由同上。
            .environmentObject(model.images)
    }

    var body: some Scene {
        #if os(macOS)
        // 单实例的 `Window`，不是 `WindowGroup`（2026-09-24 第二轮）：主窗口首页
        // 就是控制台，一台 Mac 一个就够。菜单栏「打开控制台」调 `openWindow(id:)`
        // 时，`WindowGroup` 会每次新开一个窗口，`Window` 则是开着就带到前台。
        Window("Ahoy!", id: "main") {
            root.frame(minWidth: 680, minHeight: 520)
        }
        .defaultSize(width: 860, height: 680)
        .commands {
            // 「Ahoy」菜单里紧挨着「关于 Ahoy」。没有更新功能的包（Debug、自己出的包）整项不出现。
            CommandGroup(after: .appInfo) {
                CheckForUpdatesCommand(updater: updater)
            }
        }

        // 菜单栏图标：关了窗口之后这是唯一还看得见的入口，也是「它还在值班」
        // 的唯一凭据。图标跟着开关走——有铃在响时换成带角标的。下拉是精简版
        // （一行状态 + 打开控制台），见 `Views/Console/MenuBarPanel.swift`。
        MenuBarExtra {
            MenuBarPanel()
                .environmentObject(settings)
                .environmentObject(model)
                .environmentObject(navigation)
                .environmentObject(model.accessWatcher)
        } label: {
            Image(systemName: menuBarIcon)
        }
        // `.window` 而不是默认的 `.menu`：面板开着时要按秒刷新那一行状态
        // （`.task` 在 NSMenu 里跑不跑是没保证的），响铃时还要摆接听/稍后。
        .menuBarExtraStyle(.window)
        #else
        WindowGroup(id: "main") { root }
        #endif
    }

    #if os(macOS)
    /// 跟开关走（2026-09-24）：开 / 关 / 查询中各一个样子，有铃在响时优先。
    /// 以前跟的是 Mac 自己那条 WS，那是个代理指标。规则在 `MenuBarIcon`。
    private var menuBarIcon: String {
        MenuBarIcon.name(ringing: model.incomingReport != nil, switchState: model.console.switchState)
    }
    #endif
}
