// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import SwiftUI

#if os(macOS)
import AppKit
#else
import UIKit
#endif

/// 顶部横幅：网关没连上时提醒。列表页和会话页各挂一份，用的是同一个视图——
/// M4 验收撞过的坑就是两个页面各自空着，用户分不清「没有历史会话」和
/// 「网关根本没起来」，这条横幅就是把后者显式地钉在屏幕最上面。
///
/// 只在没连上时占位（`ViewBuilder` 让它在已连接时直接是空视图，不占布局
/// 高度，不需要外层再包一层 `if`）。
struct ConnectionBanner: View {
    let status: GatewayClient.Status
    let gatewayURL: String
    /// 最近一次为什么没连上（`GatewayClient.lastFailure`）：横幅上那句原因。
    var failure: ConnectionFailure? = nil
    /// 「诊断信息」打开时第二行写地址和重连次数（2026-11-30）。
    @EnvironmentObject private var settings: AppSettings
    /// 「这次断线是我自己按出来的」——Mac 控制台按了启停/重启时，`AppModel`
    /// 会把一句话放在这里（`GatewayConsole.note`）。
    ///
    /// **这条分叉不是锦上添花**：点「重启网关」必然会打断 App 自己那条 WS，
    /// 而那一刻弹出来的红横幅和「网关自己崩了」长得一模一样，用户只能猜是不是
    /// 自己按坏了。默认 nil；iOS 上永远是 nil（那边没有控制台，断线就是断线）。
    var selfInflicted: String? = nil

    var body: some View {
        if let text = selfInflicted {
            // 橙色不是红色：这是「稍等一下」，不是「出事了」。
            bar(icon: "arrow.clockwise", text: text, tone: .waiting)
        } else if let text = status.banner(gatewayURL: gatewayURL, failure: failure) {
            bar(icon: "wifi.slash", text: text, tone: .error,
                detail: settings.showDiagnostics ? status.bannerDetail(gatewayURL: gatewayURL, failure: failure) : nil)
        }
    }

    private func bar(icon: String, text: String, tone: StatusTone, detail: String? = nil) -> some View {
        Banner(icon: icon, text: text, tone: tone, detail: detail)
    }
}

/// 会话页顶部：麦克风没有系统授权时提醒。
///
/// 只在会话页出现——列表页不牵扯录音，塞一条这里用不上的横幅只会让用户
/// 更迷惑。不弹窗、不打断：说话按钮该置灰的已经在 `AppModel.startTalking()`
/// 和 `SessionView` 里置灰了，这条横幅只负责说清楚「为什么灰」以及去哪儿修——
/// 没有这一条，验收时撞到的表现就是「按住说话按钮照常能按，一帧音频都
/// 没发出去」，界面上什么线索都没有。
struct MicPermissionBanner: View {
    let status: AVAuthorizationStatus

    var body: some View {
        if let text = message {
            // 「等待授权」那个状态点按钮没有意义（系统弹窗还没有
            // 答案），只在真被拒/受限的时候才给这条路。
            let blocked = status == .denied || status == .restricted
            Banner(icon: "mic.slash.fill", text: text, tone: .waiting,
                   actionTitle: blocked ? String(localized: "去系统设置开启") : nil,
                   action: blocked ? { openSystemSettings() } : nil)
        }
    }

    private var message: String? {
        switch status {
        case .authorized:
            return nil
        case .notDetermined:
            return String(localized: "等待麦克风授权…")
        case .denied, .restricted:
            return String(localized: "麦克风未授权，只能听不能说")
        @unknown default:
            return nil
        }
    }

    private func openSystemSettings() {
        #if os(macOS)
        // 直接跳「隐私与安全性 → 麦克风」那一页，别只开到设置 App 首页——
        // 用户还得自己找，多一步就多一次「算了」。
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(url)
        }
        #else
        if let url = URL(string: UIApplication.openSettingsURLString) {
            UIApplication.shared.open(url)
        }
        #endif
    }
}

/// 授权给了、但麦克风采集根本没起来时的提醒。M7 补的第四条。
///
/// **为什么非要有这一条**：iPhone 15 上「派活收不到输入」的真实形状是
/// ——系统授权好好的（所以 `MicPermissionBanner` 不出现）、按钮是亮的、
/// 日志上「按住说话」照打、`talk_start` 照发到服务端，而 tap 根本没装上，
/// 音频一帧没有。用户在界面上看不到任何线索，只能猜是网络还是服务端。
/// 这条横幅就是把那个真值摆到脸上：**失败必须是响的**。
///
/// 「重试」而不是「去系统设置」：权限没问题，问题在音频图（0Hz 的输入格式、
/// 被别的 App 抢走的会话、插了个不提供输入的蓝牙设备）——这些都是重装一次
/// tap 就可能好的，让用户按一下比让他去设置里瞎找强。
struct CaptureDeadBanner: View {
    let authorized: Bool
    let captureAlive: Bool
    /// 通话里：采集在后台自动重试，字换成「正在自动重试…也可以挂断改用按住说话」。
    var inCall = false
    let onRetry: () -> Void

    var body: some View {
        if TalkGate.showsCaptureDeadBanner(authorized: authorized, captureAlive: captureAlive) {
            Banner(icon: "waveform.badge.exclamationmark", text: CallBar.captureDeadText(inCall: inCall),
                   tone: .waiting, actionTitle: String(localized: "重试"), action: onRetry)
        }
    }
}

/// 服务端说「这条路彻底不通了」时的提醒。
///
/// **为什么值得单独一条**：2026-09-17 用户的火山 ASR 终身音频配额被烧光，
/// 服务端从此对每一片上行音频都回一句 `quota exceeded`。而 App 这头的表现是
/// ——按住说话一切正常、按钮亮着、`talk_start` 照发、音频照送，就是**永远不
/// 出字**。真相只存在于网关日志里（那一晚刷了 37 万行），用户在屏幕上看不到
/// 任何线索，只会得出「语音又坏了」这个结论。
///
/// 红色、不带按钮：这不是点一下就能好的事（得去火山控制台充值），按钮给不出
/// 有意义的动作，**文案本身就是行动指引**——所以服务端送来的必须是中文人话，
/// 不是 API 的英文原文（见 `asr.user_message_for`）。
struct ServerErrorBanner: View {
    let message: String?

    var body: some View {
        // 显隐规矩在 `TalkGate` 里，那边三个 target 都编得到、也被单测钉着；
        // 这个文件没进单测目标。
        if let message, TalkGate.showsServerErrorBanner(message) {
            Banner(icon: "exclamationmark.triangle.fill", text: message, tone: .error)
        }
    }
}

/// 「英文要用手机本机识别和播报」（2026-11-28）：网关 `error {code: lang_needs_client_speech}`。
///
/// 网关照常干活（火山识别多半还认得英文，播报却是一口中文腔），所以是橙色的「建议」，
/// 不是红色的故障。按钮把识别、播报都改成手机本机；都已经选了本机还在提示，说明本机那条路
/// 此刻用不了（英文模型在下载 / 装不上），按钮帮不上，不给——设置页那两行写着原因。
///
/// 2026-11-30 起「这台 Mac 没配云端语音」（`CloudSpeechNotice`）也用这一条：换个图标、能点「×」收起。
struct LanguageSpeechBanner: View {
    let message: String?
    let canEnable: Bool
    let onEnable: () -> Void
    var icon = "character.bubble"
    var lineLimit = 4
    /// 给了就带「×」（收起）。
    var onDismiss: (() -> Void)? = nil

    var body: some View {
        if let message {
            Banner(icon: icon, text: message, tone: .waiting, lineLimit: lineLimit,
                   actionTitle: canEnable ? String(localized: "开启本机语音") : nil,
                   action: canEnable ? onEnable : nil,
                   onDismiss: onDismiss)
        }
    }
}

/// 通知没授权时的提醒。M4 那套横幅的第三条。
///
/// 为什么值得单独一条：回拨的整条链路都指望那声铃。通知被拒时 App 一切
/// 正常、日志一切正常，只是**永远不响**——而用户的结论会是「回拨坏了」。
struct NotificationPermissionBanner: View {
    let authorized: Bool

    var body: some View {
        if !authorized {
            Banner(icon: "bell.slash.fill", text: String(localized: "通知未授权，任务完成时不会响铃"), tone: .waiting,
                   actionTitle: String(localized: "去系统设置开启"), action: { openNotificationSettings() })
        }
    }

    private func openNotificationSettings() {
        #if os(macOS)
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.notifications") {
            NSWorkspace.shared.open(url)
        }
        #else
        if let url = URL(string: UIApplication.openSettingsURLString) {
            UIApplication.shared.open(url)
        }
        #endif
    }
}

/// 「有一条播报等着念给你听」——App 内那条接听条（M6）。
///
/// 和系统通知并存，不是二选一：通知负责把人叫过来（窗口关着、在别的空间），
/// 这条负责人已经在看着屏幕时那一路——那时再让他去点通知中心就太绕了。
struct IncomingReportBar: View {
    let report: IncomingReport
    let onAccept: () -> Void
    let onDecline: () -> Void

    var body: some View {
        // 大字号下一排放不下两个按钮：按钮挪到字下面（`ViewThatFits`）。
        ViewThatFits(in: .horizontal) {
            HStack(spacing: Theme.Space.l) {
                summary
                Spacer(minLength: Theme.Space.s)
                buttons
            }
            VStack(alignment: .leading, spacing: Theme.Space.m) {
                summary
                HStack(spacing: Theme.Space.m) {
                    Spacer(minLength: 0)
                    buttons
                }
            }
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.vertical, Theme.Space.m)
        .background(.thinMaterial)
    }

    private var tone: StatusTone { report.needsDecision ? .waiting : .ok }

    private var summary: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Image(systemName: report.needsDecision ? "hand.raised.fill" : "bell.badge.fill")
                .foregroundStyle(tone.color)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                Text(report.title).font(.callout.weight(.semibold))
                Text(report.preview).font(.caption).foregroundStyle(.secondary).lineLimit(2)
            }
        }
        .accessibilityElement(children: .combine)
    }

    private var buttons: some View {
        HStack(spacing: Theme.Space.m) {
            Button("稍后", action: onDecline).buttonStyle(.bordered)
            Button("接听", action: onAccept).buttonStyle(.borderedProminent)
        }
        .fixedSize()
    }
}

/// 两头版本对不上（2026-12-06，§6.2）：一头只是旧一点 → 橙色横幅（不挡事）；真对不上 → 卡片（`blocking`）。
/// 字和「该更新哪一边」在 `VersionSkewNotice`（单测钉着）。横幅放在现成的横幅那一处：iPhone 会话列表、Mac 控制台。
struct VersionSkewBanner: View {
    let notice: VersionSkewNotice?

    var body: some View {
        if let notice, !notice.blocking {
            Banner(icon: "arrow.down.app", text: notice.text, tone: .waiting, lineLimit: 4)
        }
    }
}

/// 版本真对不上时的那张卡片（挡住：连上了也用不了）。
struct VersionSkewCard: View {
    let notice: VersionSkewNotice?

    var body: some View {
        if let notice, notice.blocking {
            VStack(alignment: .leading, spacing: Theme.Space.s) {
                Label(notice.title, systemImage: "exclamationmark.octagon.fill")
                    .font(.headline)
                    .foregroundStyle(StatusTone.error.color)
                Text(notice.text)
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(Theme.Space.xl)
            .frame(maxWidth: .infinity, alignment: .leading)
            .cardBackground(StatusTone.error.color)
            .accessibilityElement(children: .combine)
        }
    }
}
