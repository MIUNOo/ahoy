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
        // 的唯一凭据。图标跟着状态走——有铃在响时换成带角标的，扫一眼就知道
        // 有没有事等着。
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
    private var menuBarIcon: String {
        if model.incomingReport != nil { return "bell.badge.fill" }
        return model.connection == .connected ? "waveform.circle" : "waveform.circle.fill"
    }
    #endif
}

#if os(macOS)
/// 菜单栏那个下拉 = **网关控制台**（2026-09-16 起）。
///
/// 原来它刻意只有几行，回答「它连上了吗、有没有事等我」。现在多回答一个
/// 问题：**那个常驻的网关进程到底还在不在跑、谁连着它**——常驻的东西如果
/// 看不见，用户就没法判断它是「正常值守」还是「早就挂了只是没人发现」。
///
/// 仍然刻意不长：连接明细就那么几行，真要干活的人会打开主窗口。日志尾部、
/// 独立的详情窗口都明确不做（见方案文档的分档）。
struct MenuBarPanel: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(model.connection.label).font(.caption)
            if let report = model.incomingReport {
                Divider()
                Text(report.title).font(.callout.weight(.semibold))
                Text(report.preview).font(.caption).lineLimit(3)
                HStack {
                    Button("接听") { model.acceptReport(taskID: report.taskID) }
                    Button("稍后") { model.declineReport(taskID: report.taskID) }
                }
            } else {
                let waiting = model.sessions.filter(\.needsAttention).count
                Text(waiting > 0 ? "\(waiting) 个会话在等你" : "没有等你的事")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Divider()
            gatewayConsole
            Divider()
            Button("打开主窗口") {
                NSApp.activate(ignoringOtherApps: true)
                openWindow(id: "main")
            }
            Button("退出") { NSApp.terminate(nil) }
        }
        .padding(12)
        .frame(width: 280)
        // **只在面板开着的时候查。** 每查一次就是 fork 一个 bash 出去跑
        // launchctl/lsof，没人看的时候按秒烧这个纯属浪费。`.task` 随面板
        // 关闭一起取消，所以这个循环的生命周期正好就是"用户在看"。
        .task {
            while !Task.isCancelled {
                await model.refreshGateway()
                try? await Task.sleep(nanoseconds: 3_000_000_000)
            }
        }
    }

    /// 网关那一块：状态一行、谁连着几行、三个按钮。
    @ViewBuilder
    private var gatewayConsole: some View {
        Text(model.console.statusLabel).font(.caption.weight(.semibold))
        if let status = model.gatewayStatus {
            Text(status.summary).font(.caption2).foregroundStyle(.secondary)
            // **逐条列，不按设备去重**：一台设备可以同时开好几条连接（用户的
            // iPhone 真这么干过，同一台手机两个 CallSession），去重会把
            // 「两条连着」显示成「一条」，而那正是这个面板要如实回答的问题。
            ForEach(status.clients) { row in
                Text("· \(row.peer)　连了 \(row.durationLabel)")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
        if let failure = model.console.failure {
            Text(failure).font(.caption2).foregroundStyle(.red)
        }
        HStack(spacing: 6) {
            Button("启动") { model.controlGateway(.start) }
                .disabled(!model.console.canStart)
            Button("停止") { model.controlGateway(.stop) }
                .disabled(!model.console.canStop)
            Button("重启") { model.controlGateway(.restart) }
                .disabled(!model.console.isIdle)
        }
        .controlSize(.small)
    }
}
#endif
