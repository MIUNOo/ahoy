// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI

/// 菜单栏下拉 = **精简版**（2026-09-24 第二轮）。
///
/// 上一轮把大开关、手机、配对码、等你处理都塞进了这里——那是误解了用户的
/// 意思。用户要的是主窗口里一个专门的控制台（`ConsoleView`），菜单栏只留：
///
/// - 一行状态：网关开 / 关、手机连没连上（`MenuBarSummary`，不带数字）；
/// - 正在响的播报（只有响铃时才有：图标变成铃铛，点开却什么都没有会让人懵）；
/// - 「打开控制台」：把主窗口带到前台并切到控制台；
/// - 退出（关窗不退出，这是唯一的退出入口之外的另一个）。
///
/// 状态和控制台是同一份（`AppModel`），这里只读。
struct MenuBarPanel: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var navigation: MainNavigation
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 7) {
                Circle().fill(dotColor).frame(width: 8, height: 8)
                Text(MenuBarSummary.line(gateway: model.console.switchState, status: model.gatewayStatus, link: ConsoleLink.from(model.connection)))
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let report = model.incomingReport {
                Divider()
                ringCard(report)
            }
            Divider()
            Button {
                openConsole()
            } label: {
                Label("打开控制台", systemImage: "switch.2").frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            // 说清楚退出 ≠ 关网关：网关由 launchd 托管，App 退了它照样跑。
            Button(model.console.switchState == .on ? "退出 Speech2Agent（网关照常运行）" : "退出 Speech2Agent") {
                NSApp.terminate(nil)
            }
            .buttonStyle(.plain)
            .font(.caption)
            .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(width: 270)
        // 面板开着时查一次就够看；3 秒一刷，随面板关闭取消。
        .task {
            while !Task.isCancelled {
                await model.refreshGateway()
                try? await Task.sleep(nanoseconds: 3_000_000_000)
            }
        }
    }

    private var dotColor: Color {
        switch model.console.switchState {
        case .on: return .green
        case .off: return .secondary
        case .unknown, .busy: return .orange
        }
    }

    private func ringCard(_ report: IncomingReport) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(report.title, systemImage: "bell.badge.fill").font(.callout.weight(.semibold))
            Text(report.preview).font(.caption).lineLimit(3)
            HStack {
                Button("接听") { model.acceptReport(taskID: report.taskID) }
                    .buttonStyle(.borderedProminent)
                Button("稍后") { model.declineReport(taskID: report.taskID) }
            }
        }
    }

    private func openConsole() {
        navigation.section = .console
        NSApp.activate(ignoringOtherApps: true)
        // 主窗口是单实例的 `Window` 场景：开着就带到前台，关了就重新开。
        openWindow(id: "main")
    }
}
#endif
