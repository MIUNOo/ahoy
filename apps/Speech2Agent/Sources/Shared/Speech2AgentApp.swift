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
    @NSApplicationDelegateAdaptor(MacAppDelegate.self) private var appDelegate
    #endif

    init() {
        let settings = AppSettings()
        _settings = StateObject(wrappedValue: settings)
        _model = StateObject(wrappedValue: AppModel(settings: settings))
        #if os(macOS)
        AppLog.startSession("macOS")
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
            // 「出声」按钮散在终端的每一行里，一层层往下传参数不现实；
            // 而它是个独立的 ObservableObject（不是 AppModel 的 @Published），
            // 所以必须单独注入——挂在 AppModel 下面的话，视图读
            // `model.speech.speakingID` 是不会刷新的（嵌套 ObservableObject
            // 那个安静的坑，见 `AppModel.connection` 上的注释）。
            .environmentObject(model.speech)
    }

    var body: some Scene {
        #if os(macOS)
        WindowGroup(id: "main") {
            root.frame(minWidth: 620, minHeight: 520)
        }
        .defaultSize(width: 760, height: 720)

        // 菜单栏图标：关了窗口之后这是唯一还看得见的入口，也是「它还在值班」
        // 的唯一凭据。图标跟着开关走——有铃在响时换成带角标的，扫一眼就知道
        // 有没有事等着。面板本体在 `Views/Console/MenuBarPanel.swift`。
        MenuBarExtra {
            MenuBarPanel()
                .environmentObject(settings)
                .environmentObject(model)
        } label: {
            Image(systemName: menuBarIcon)
        }
        // `.window` 而不是默认的 `.menu`（2026-09-16 改）。这个下拉从「两行字 +
        // 两个按钮」长成了一个小控制台，三件事逼着换样式：面板开着时要按秒
        // 刷新网关状态（`.task` 在 NSMenu 里跑不跑是没保证的），一排启停按钮
        // 要并排摆，连接明细要列成几行。顺带一提，`MenuBarPanel` 末尾那句
        // `.padding(12).frame(width:)` 本来就只有 window 样式下才生效——
        // 在 `.menu` 下它一直是句没人理的话。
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
