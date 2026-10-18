// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 「这一段必须在主线程上跑」的唯一入口。
///
/// **为什么值得单开一个文件**：iPhone 15 上那次崩溃就死在这条规矩没人把守——
/// 锁屏收到播报通知、点开接听，App 当场炸掉：
///
/// ```
/// INFO  通知被点开 158cb1eb42ee action=com.apple.UNNotificationDefaultActionIdentifier
/// INFO  接听播报 158cb1eb42ee
/// *** Assertion failure in -[SwiftUIApplication _performBlockAfterCATransactionCommitSynchronizes:]
/// *** Terminating app due to uncaught exception 'NSInternalInconsistencyException',
///     reason: 'Call must be made on main thread'
/// ```
///
/// 拆开看是这样的：`UNUserNotificationCenterDelegate` 那两个方法原来写成
/// `nonisolated func … async`，方法体里老老实实 `await MainActor.run` 跳了主线程
/// ——**但跳的只是我们自己那几行**。`nonisolated async` 函数 await 回来之后落在
/// 并发池的线程上，Swift 生成的 @objc 桥接就在**那条后台线程**上回调了 UIKit 交给
/// 我们的 completion block。UIKit 拿回控制权后接着在同一条线程上收尾「通知被点开」
/// 这件事，一路走到 SwiftUI 的 `NavigationBridge_PhoneTV.push`（接听会把会话页
/// 推出去），它去调 `-[UIApplication _performBlockAfterCATransactionCommits:]`，
/// 而那个方法第一句就是 `pthread_main_np()` 断言。于是进程当场没了。
///
/// 模拟器上量过（探针打在 `willPresent` 上，它和 `didReceive` 共用同一套桥接）：
///
/// ```
/// INFO  探针 willPresent 体内 main=true            ← MainActor.run 里面，没问题
/// INFO  探针 willPresent 交还 UIKit … main=false   ← completion 是在后台线程上调的
/// ```
///
/// 所以规矩是：**凡是系统回调进来、又要回一个 completion handler 的地方，整段
/// （含 completion 那一句）都塞进 `MainThread.run`，别只包自己那几行。**
///
/// 为什么不是到处散写 `DispatchQueue.main.async`：
///
/// - 已经在主线程时它也要排到下一轮 runloop。CallKit 的 `CXAction` 要求当场
///   `fulfill()`/`fail()`（超时就被系统当成没处理），通知的 completion 也是越早
///   越好——白排一轮只有坏处；
/// - 一个名字说不出「为什么」的 `DispatchQueue.main.async` 散在五个文件里，下一个
///   人只会照抄不会照想。理由写在这里一次。
///
/// 不 import UIKit/SwiftUI，纯 Foundation——为的是它能直接编进单测 target
/// （和 `AudioPolicy.swift` 同一个理由），线程约定才钉得住。
enum MainThread {
    /// 在主线程上跑一段活儿。**已经在主线程就当场同步跑完**，不在才排到主队列。
    static func run(_ body: @escaping @MainActor () -> Void) {
        if Thread.isMainThread {
            MainActor.assumeIsolated(body)
        } else {
            DispatchQueue.main.async { MainActor.assumeIsolated(body) }
        }
    }

    /// DEBUG 下的自检：调用方声称自己已经在主线程上了。
    ///
    /// 摆在「碰 SwiftUI 状态」的那几个入口（接听、稍后、收铃、URL 唤起）上。下次
    /// 有人从后台线程把它们调进来，DEBUG 构建当场炸在**源头**，而不是等 SwiftUI
    /// 在几十帧之后抛一个看不出因果的 `_performBlockAfterCATransactionCommit`
    /// 断言——上一轮排查的全部代价就在这个「看不出因果」上。
    ///
    /// Release 里整个消失：自用 App，线上宁可行为稍微错一点也别多崩一次。
    static func assertOnMain(_ what: @autoclosure () -> String) {
        #if DEBUG
        if !Thread.isMainThread {
            assertionFailure("\(what()) 必须在主线程上调，现在在 \(Thread.current)")
        }
        #endif
    }
}
