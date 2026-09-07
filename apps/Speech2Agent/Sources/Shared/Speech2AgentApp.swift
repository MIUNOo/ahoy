import SwiftUI

/// 两个 target 共用同一个入口。平台差异（窗口大小、导航样式）就地用
/// `#if os(macOS)` 分叉 —— 为此各写一份 App 结构体的话，以后每加一个
/// 场景修饰符都要记得改两处。
@main
struct Speech2AgentApp: App {
    // 两个 StateObject 都在 init 里建：AppModel 要拿着同一个 AppSettings
    // 实例（连接地址改了要立刻生效），属性默认值那种写法会各建一个。
    @StateObject private var settings: AppSettings
    @StateObject private var model: AppModel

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

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(settings)
                .environmentObject(model)
                #if os(macOS)
                .frame(minWidth: 620, minHeight: 520)
                #endif
        }
        #if os(macOS)
        .defaultSize(width: 760, height: 720)
        #endif
    }
}
