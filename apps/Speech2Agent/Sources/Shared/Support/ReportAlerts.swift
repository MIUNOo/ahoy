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
@MainActor
final class ReportAlerts: NSObject, ObservableObject {
    /// 点了通知（或通知里的「接听」）要接哪一条。由 `AppModel` 接线。
    var onAccept: ((String) -> Void)?
    /// 点了「稍后」。
    var onDecline: ((String) -> Void)?

    /// 系统给没给通知权限。被拒时会话页上挂一条横幅说明——沉默地不响铃是
    /// 最坏的结果：用户以为回拨坏了，其实是他自己关掉了通知。
    @Published private(set) var authorized = true

    private let center = UNUserNotificationCenter.current()
    private static let category = "REPORT"
    private static let acceptAction = "REPORT_ACCEPT"
    private static let declineAction = "REPORT_DECLINE"

    override init() {
        super.init()
        center.delegate = self
        center.setNotificationCategories([
            UNNotificationCategory(
                identifier: Self.category,
                actions: [
                    UNNotificationAction(
                        identifier: Self.acceptAction, title: "接听",
                        options: [.foreground]
                    ),
                    UNNotificationAction(
                        identifier: Self.declineAction, title: "稍后", options: []
                    ),
                ],
                intentIdentifiers: [],
                options: []
            )
        ])
    }

    /// 首启请求一次。被拒不再反复问——系统本来也只弹一次，之后只能去设置里开。
    func requestAuthorization() {
        center.requestAuthorization(options: [.alert, .sound, .badge]) { granted, error in
            Task { @MainActor in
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
            Task { @MainActor in
                self.authorized = settings.authorizationStatus != .denied
            }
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
                AppLog.info("已发出播报通知 \(report.taskID) \(report.title)")
            }
        }
    }

    /// 收铃：别人接走了、超时了、或者自己接了。通知中心里那条也得撤掉，
    /// 不然用户过一会儿点开它，接的是一通早就结束的"来电"。
    func dismiss(taskID: String) {
        center.removeDeliveredNotifications(withIdentifiers: [taskID])
        center.removePendingNotificationRequests(withIdentifiers: [taskID])
    }
}

extension ReportAlerts: UNUserNotificationCenterDelegate {
    /// App 在前台时也要显示。默认行为是不显示——而"人在电脑前但窗口在别的
    /// 空间/被挡着"恰恰是最常见的场景。
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let info = response.notification.request.content.userInfo
        guard let taskID = info["task_id"] as? String, !taskID.isEmpty else { return }
        let action = response.actionIdentifier
        await MainActor.run {
            if action == Self.declineAction {
                AppLog.info("通知里点了稍后 \(taskID)")
                self.onDecline?(taskID)
            } else {
                // 点通知本体（`UNNotificationDefaultActionIdentifier`）和点
                // 「接听」是一件事：用户的意思都是"现在就听"。
                AppLog.info("通知被点开 \(taskID) action=\(action)")
                self.onAccept?(taskID)
            }
        }
    }
}
