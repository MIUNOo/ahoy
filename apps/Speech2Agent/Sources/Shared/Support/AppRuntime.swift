// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation
import UIKit

/// iOS 上 `AppSettings` 和 `AppModel` 的唯一主人（真推送 2026-12-05，设计 §3.1）。
///
/// **为什么要它**：以前 `AppModel` 由 `StateObject(wrappedValue:)` 建（自动闭包，SwiftUI 第一次要它时才建），
/// 而被 VoIP 推送冷启动时没有界面、SwiftUI 可能根本不要它——那时既没有 `PKPushRegistry` 也没有通知
/// delegate，推送就没人报来电。现在 `PhoneAppDelegate.didFinishLaunching` 先摸一下 `shared`，模型连同
/// 它里面的 `ReportAlerts`（通知 delegate）、`CallProvider`、地区闸就在启动那一刻建好；SwiftUI 那边
/// `StateObject(wrappedValue: AppRuntime.shared.model)` 拿到的是同一个实例，谁先谁后都一样。
///
/// 建模型不连网、不起音频、不弹权限（那些在 `start()` / `startCore()` 里）；`init` 里只有接线、
/// 读设置、主线程看门狗和地区闸（同步读缓存，StoreKit 在后台问）。
@MainActor
final class AppRuntime {
    static let shared = AppRuntime()

    let settings: AppSettings
    let model: AppModel
    /// 编进了推送的包里才有（`BuildFlavor.hasPush`）。
    private(set) var push: PushRegistrar?
    private var launched = false

    private init() {
        settings = AppSettings()
        model = AppModel(settings: settings)
    }

    /// `application(_:didFinishLaunchingWithOptions:)` 里调。被推送冷启动时，这里跑完之后 PushKit
    /// 才把那条推送交给 `PushRegistrar` → `AppModel.handleVoipPush`。
    func didFinishLaunching() {
        guard !launched else { return }
        launched = true
        let state = UIApplication.shared.applicationState
        AppLog.info("App 启动（\(state == .background ? "后台：推送 / 系统叫醒" : "前台")，推送\(BuildFlavor.hasPush ? "编进了包" : "没编进包")）")
        if BuildFlavor.hasPush {
            let registrar = PushRegistrar.fromBundle()
            push = registrar
            // 先接线再建 registry：registry 一建好，排着的那条 VoIP 推送就可能到。
            model.attachPush(registrar)
            registrar.startAtLaunch(blocking: model.calls.needsBlockingPushDelivery)
            model.applyPushPolicy(why: "启动")
        }
        #if DEBUG
        model.fireFakeVoipPushIfRequested()
        #endif
    }
}

/// iOS 的 app delegate（真推送，设计 §3.1）：启动那一刻把 `AppRuntime` 建好，转 APNs 令牌回调。
/// Mac 那边是 `MacAppDelegate`（`Speech2AgentApp.swift`），互不相干。
final class PhoneAppDelegate: NSObject, UIApplicationDelegate {
    func application(
        _ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        AppRuntime.shared.didFinishLaunching()
        return true
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        AppRuntime.shared.push?.didRegisterAlertToken(deviceToken)
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        AppRuntime.shared.push?.didFailAlertRegistration(error)
    }
}
#endif
