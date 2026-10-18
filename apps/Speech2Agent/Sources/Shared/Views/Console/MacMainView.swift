// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI

/// 主窗口此刻在侧栏的哪一项。菜单栏的「打开控制台」要能把它切回控制台，
/// 所以不能是视图里的 `@State`，得是 App 级别的一份。
@MainActor
final class MainNavigation: ObservableObject {
    @Published var section: ConsoleSection = .initial
    /// 在控制台时 Mac 这边被绑进了某个会话（接了一条播报、服务端主动绑定）：
    /// 切到「会话」之后要直接推出这个会话页。`SessionListView` 出现时取走。
    @Published var pendingSessionID: String?

    func takePendingSession() -> String? {
        defer { pendingSessionID = nil }
        return pendingSessionID
    }
}

/// Mac 主窗口：左侧栏「控制台」（默认）/「会话」（2026-09-24 第二轮）。
///
/// 「会话」下面就是原来那个主窗口（列表 → 会话页），功能不变。
struct MacMainView: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var navigation: MainNavigation

    var body: some View {
        NavigationSplitView {
            List(selection: Binding(
                get: { Optional(navigation.section) },
                // 点空白处 List 会送 nil 进来：别让侧栏变成什么都没选。
                set: { if let section = $0 { navigation.section = section } }
            )) {
                ForEach(ConsoleSection.allCases) { section in
                    row(section).tag(section)
                }
            }
            .navigationSplitViewColumnWidth(min: 140, ideal: 160, max: 220)
        } detail: {
            switch navigation.section {
            case .console:
                ConsoleView()
            case .sessions:
                NavigationStack { SessionListView() }
            }
        }
        // Mac 这边被绑进了某个会话，而人正在控制台：切过去。
        .onChange(of: model.boundSession?.id) { _, id in
            guard let id, navigation.section != .sessions else { return }
            navigation.pendingSessionID = id
            navigation.section = .sessions
        }
    }

    @ViewBuilder
    private func row(_ section: ConsoleSection) -> some View {
        let label = Label(section.title, systemImage: section.systemImage)
        if section == .sessions {
            // 「等你的事」挂在这里，不进控制台：数字和它指向的列表在一起，
            // 点一下就到；也不会和控制台上的连接状态挤在一处被看混。
            label.badge(sessionsBadge)
        } else {
            label
        }
    }

    /// 网关关着时会话数据是旧的，不挂数字。
    private var sessionsBadge: Int {
        guard model.console.switchState != .off else { return 0 }
        return AttentionSummary.sessionsNeedingYou(model.sessions)
    }
}

/// 拿到 SwiftUI 视图所在的 `NSWindow`。用来认「是这个窗口失焦了」。
struct WindowReader: NSViewRepresentable {
    @Binding var window: NSWindow?

    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async { window = view.window }
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        if nsView.window !== window {
            DispatchQueue.main.async { window = nsView.window }
        }
    }
}
#endif
