// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import UserNotifications

/// 系统通知：任务有结果时把人叫过来（M6）。
///
/// **为什么不是 App 内弹窗就够**：Mac 上这个 App 多半在后台、窗口关着甚至
/// 只剩菜单栏图标。App 内的那条「接听 / 稍后」横幅只有在窗口开着时才看得见，
/// 而回拨的全部意义就是"人没在看这个窗口"。系统通知带声音，锁屏也能响。
///
/// iOS 上通知只是配角：那边走 CallKit 报来电（见 `CallProvider`），全屏
/// 来电 UI 比一条通知强得多。两条路都留着——CallKit 起不来（值班开关关着、
/// 进程刚被唤醒）时通知是兜底。
///
/// **远程推送通知（真推送 2026-12-05，设计 §3.6）**：中继发来的 alert 推送也落到这里。文字是本地化键
/// （`PUSH_TITLE` / `PUSH_BODY_*`，在 `Localizable.xcstrings` 里），任务 id 在 `userInfo.s2a.d.t`。
/// 冷启动点开推送通知时 delegate 必须在 `didFinishLaunching` 之前就设好——所以 iOS 上
/// `AppModel`（连同这个对象）由 `PhoneAppDelegate` 在启动那一刻建出来，不再等 SwiftUI 第一次要它。
@MainActor
final class ReportAlerts: NSObject, ObservableObject {
    /// 点了通知（或通知里的「接听」）要接哪一条。由 `AppModel` 接线。
    var onAccept: ((String) -> Void)?
    /// 点了「稍后」。
    var onDecline: ((String) -> Void)?
    /// 点开的是一条远程推送（带 `s2a`）：在 `onAccept` / `onDecline` 之前先报一声，`AppModel` 据此把这次
    /// 接听算成推送来路（连 Mac 要从头拨，多等一会儿）。
    var onPushTapped: ((String) -> Void)?

    /// 系统给没给通知权限。被拒时会话页上挂一条横幅说明——沉默地不响铃是
    /// 最坏的结果：用户以为回拨坏了，其实是他自己关掉了通知。
    @Published private(set) var authorized = true

    private let center = UNUserNotificationCenter.current()
    private static let category = "REPORT"
    private static let acceptAction = "REPORT_ACCEPT"
    private static let declineAction = "REPORT_DECLINE"
    /// `userInfo` 里标明「这是本地兜底通知」：点开时多半要从头连 Mac，和推送来路一样多等一会儿。
    fileprivate nonisolated static let noticeKey = "local_notice"

    override init() {
        super.init()
        center.delegate = self
        center.setNotificationCategories([
            UNNotificationCategory(
                identifier: Self.category,
                actions: [
                    UNNotificationAction(
                        identifier: Self.acceptAction, title: String(localized: "接听"),
                        options: [.foreground]
                    ),
                    UNNotificationAction(
                        identifier: Self.declineAction, title: String(localized: "稍后"), options: []
                    ),
                ],
                intentIdentifiers: [],
                options: []
            )
        ])
    }

    /// 首启请求一次。被拒不再反复问——系统本来也只弹一次，之后只能去设置里开。
    ///
    /// 回调在系统自己的线程上来，`authorized` 是 `@Published`（会话列表顶上那条
    /// 横幅盯着它）——不跳主线程就是在后台线程上发 objectWillChange。
    func requestAuthorization() {
        center.requestAuthorization(options: [.alert, .sound, .badge]) { granted, error in
            MainThread.run {
                self.authorized = granted
                if let error {
                    AppLog.warn("通知授权请求出错：\(error.localizedDescription)")
                } else {
                    AppLog.info("通知授权 granted=\(granted)")
                }
            }
        }
    }

    func refreshAuthorization() {
        center.getNotificationSettings { settings in
            let denied = settings.authorizationStatus == .denied
            MainThread.run { self.authorized = !denied }
        }
    }

    /// 响一条。标识符就是 task_id —— 别人接走了要按它撤掉（见 `dismiss`）。
    func post(_ report: IncomingReport) {
        let content = UNMutableNotificationContent()
        content.title = report.title
        content.body = report.preview
        content.sound = .default
        content.categoryIdentifier = Self.category
        content.userInfo = ["task_id": report.taskID, "session_id": report.sessionID]

        // trigger 为 nil = 立刻送达。
        let request = UNNotificationRequest(
            identifier: report.taskID, content: content, trigger: nil
        )
        center.add(request) { error in
            if let error {
                AppLog.warn("发通知失败：\(error.localizedDescription)")
            } else {
                AppLog.info("已发出播报通知 \(report.taskID) 标题", content: report.title)
            }
        }
    }

    /// 收铃：别人接走了、超时了、或者自己接了。通知中心里那条也得撤掉，
    /// 不然用户过一会儿点开它，接的是一通早就结束的"来电"。
    ///
    /// 远程推送的通知标识符是系统给的（不一定等于 collapse id，设计 §1.4），所以再翻一遍已送达的，
    /// 把 `userInfo.s2a.d.t` 是这个任务的也撤掉。
    func dismiss(taskID: String) {
        center.removeDeliveredNotifications(withIdentifiers: [taskID])
        center.removePendingNotificationRequests(withIdentifiers: [taskID])
        center.getDeliveredNotifications { notes in
            let ids = notes
                .filter { S2APayload.taskID(fromUserInfo: $0.request.content.userInfo) == taskID }
                .map(\.request.identifier)
            guard !ids.isEmpty else { return }
            UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ids)
        }
    }

    /// 会话页上看到汇报的文字了：这几条的通知撤掉。
    func dismissSeen(taskIDs: Set<String>) {
        guard !taskIDs.isEmpty else { return }
        center.getDeliveredNotifications { notes in
            let ids = notes
                .filter { S2APayload.taskID(fromUserInfo: $0.request.content.userInfo).map(taskIDs.contains) ?? false }
                .map(\.request.identifier)
            guard !ids.isEmpty else { return }
            UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ids)
        }
    }

    /// 本地发一条时效性通知（真推送的兜底，2026-12-05）。点开 = 接听那一条（`task_id`）。
    /// 标识符就是 task_id，和播报通知、远程「未接」推送的 collapse id 同一个：同一条播报只留最新的一条。
    /// - `missed`：没接到 / 没听到（`MissedReport`，2026-12-29）。
    /// - `macCalling`：VoIP 推送到了、CallKit 却不能用（设计 §3.3「地区闸关着」那一格）。
    /// - `unreachable`：推送叫醒后接听了，但连不上 Mac（§3.4 第 4 步）。
    enum LocalNotice {
        case missed
        /// 按了「稍后」：不出声、不亮屏（2026-12-29）。`known` = 知道是做完 / 出错的汇报。
        case declined(known: Bool)
        case macCalling
        case unreachable
        /// 接听回拨时麦克风没授权：汇报念完了，但没法接着通话（2026-12-06）。
        case micNeeded
    }

    /// - Parameter after: 过这么多秒才发（App 到时候不在了系统也会发）；nil = 立刻。
    func post(_ notice: LocalNotice, taskID: String?, after: TimeInterval? = nil) {
        let content = UNMutableNotificationContent()
        content.title = PushCallerName.generic
        switch notice {
        case .missed, .declined(known: false): content.body = String(localized: "PUSH_BODY_MISSED")
        case .declined(known: true): content.body = String(localized: "PUSH_BODY_DONE")
        case .macCalling: content.body = String(localized: "你的 Mac 在找你，打开 Ahoy 接听。")
        case .unreachable: content.body = String(localized: "连不上你的 Mac。等它回来后打开 Ahoy 再听。")
        case .micNeeded: content.body = String(localized: "汇报念完了。想接着和 Mac 说话，请打开 Ahoy，允许使用麦克风。")
        }
        if case .declined = notice {
            content.interruptionLevel = .passive
        } else {
            content.sound = .default
            content.interruptionLevel = .timeSensitive
        }
        if let taskID, !taskID.isEmpty {
            content.categoryIdentifier = Self.category
            content.userInfo = ["task_id": taskID, Self.noticeKey: true]
        }
        let request = UNNotificationRequest(
            identifier: taskID.flatMap { $0.isEmpty ? nil : $0 } ?? "ahoy-notice-" + UUID().uuidString,
            content: content,
            trigger: after.map { UNTimeIntervalNotificationTrigger(timeInterval: $0, repeats: false) }
        )
        center.add(request) { error in
            if let error { AppLog.warn("发本地通知失败：\(error.localizedDescription)") }
        }
    }
}

extension ReportAlerts {
    /// 通知被点开之后真正要干的事。**必须在主线程上调**（见下面 delegate 里的
    /// 那段注释）——它会一路走到 `AppModel.acceptReport`，碰 `@Published`、碰
    /// 导航栈。
    fileprivate func route(taskID: String, action: String, fromPush: Bool) {
        guard !taskID.isEmpty else { return }
        if fromPush { onPushTapped?(taskID) }
        if action == Self.declineAction {
            AppLog.info("通知里点了稍后 \(taskID)")
            onDecline?(taskID)
        } else {
            // 点通知本体（`UNNotificationDefaultActionIdentifier`）和点
            // 「接听」是一件事：用户的意思都是"现在就听"。
            AppLog.info("通知被点开 \(taskID) action=\(action)")
            onAccept?(taskID)
        }
    }
}

extension ReportAlerts: UNUserNotificationCenterDelegate {
    // ──────────────────────────────────────────────────────────────
    // 这两个方法**故意写成带 completionHandler 的老形式，而不是 `async`**。
    //
    // 写成 `nonisolated func … async` 时，方法体里 `await MainActor.run { … }`
    // 只保证我们自己那几行在主线程上；await 回来之后函数落在并发池的线程上，
    // Swift 生成的 @objc 桥接就在**那条后台线程**上回调 UIKit 给的 completion
    // block，UIKit 接着在同一条线程上收尾「通知被点开」，走到 SwiftUI 的导航
    // push，最后死在 `-[UIApplication _performBlockAfterCATransactionCommits:]`
    // 的 `pthread_main_np()` 断言上（iPhone 15 上那次崩溃，完整推导和实测探针
    // 都记在 `MainThread` 的文件头里）。
    //
    // 所以：整段——**连同 completionHandler 那一句**——都放进 `MainThread.run`。
    // 别改回 `async` 形式，除非你确认 Swift 已经保证 @objc 桥接在主线程上回调。
    // ──────────────────────────────────────────────────────────────

    /// App 在前台时也要显示。默认行为是不显示——而"人在电脑前但窗口在别的
    /// 空间/被挡着"恰恰是最常见的场景。
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        MainThread.run { completionHandler([.banner, .sound]) }
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        // 取值放在跳线程之前：`UNNotificationResponse` 不是 Sendable，跨线程
        // 传的只有两个 String。
        // 本地通知 / Bark 用 `userInfo["task_id"]`，远程推送用 `userInfo.s2a.d.t`（真推送 2026-12-05）。
        let userInfo = response.notification.request.content.userInfo
        let taskID = S2APayload.taskID(fromUserInfo: userInfo) ?? ""
        let fromPush = userInfo[Self.noticeKey] != nil
            || (userInfo["task_id"] == nil && S2APayload.parse(userInfo) != nil)
        let action = response.actionIdentifier
        MainThread.run { [weak self] in
            self?.route(taskID: taskID, action: action, fromPush: fromPush)
            // 不管认不认得这条通知都要回一句，不然系统会一直等着我们
            //（旧版在 task_id 为空时直接 return，那条路上 completion 是被
            // `async` 形式隐式补上的，改成显式之后必须自己记得调）。
            completionHandler()
        }
    }
}
