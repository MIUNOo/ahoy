// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

// ── iOS 的连接与配对界面（2026-09-24）─────────────────────────
//
// 方案见 `docs/2026-09-24-面板重设计与自动配对方案.md`「iOS：只管连接和配对」。
// **会话页、按住说话区、会话列表的排布都不在这里**——那是「持续通话」产品
// 形态讨论的范围，还没定；这里只动列表页顶上那条连接状态、首启和设置页的配对。

/// 首启（没配对时）的引导页。替掉以前一上来就弹的「手填地址和 token」表单。
struct PairingGuideView: View {
    /// 「手动填写地址 ›」之后按了保存。
    var onManualSave: () -> Void
    @State private var manual = false

    var body: some View {
        NavigationStack {
            // 大字号下一屏放不下：整页能滚。
            ScrollView {
                VStack(alignment: .leading, spacing: Theme.Space.xxl) {
                    Image(systemName: "laptopcomputer.and.iphone")
                        .font(.system(.largeTitle))
                        .foregroundStyle(.tint)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: Theme.Space.s) {
                        Text("连上你的 Mac").font(.largeTitle.bold())
                            .accessibilityAddTraits(.isHeader)
                        Text("Mac 上要先装好并打开 Ahoy。")
                            .font(.callout).foregroundStyle(.secondary)
                        // 品牌口号（2026-11-28）：只在未配对的欢迎页出现这一处。
                        Text("Ahoy! Your agent is calling you.")
                            .font(.footnote.italic()).foregroundStyle(.tertiary)
                    }
                    VStack(alignment: .leading, spacing: Theme.Space.l) {
                        step(1, String(localized: "在 Mac 菜单栏点 Ahoy 图标"))
                        step(2, String(localized: "点「显示配对码」"))
                        step(3, String(localized: "用 iPhone 自带的相机扫那个码"))
                    }
                    .padding(Theme.Space.xl)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .cardBackground()
                    Label("扫完会自动回到这里，确认一下就连上了。", systemImage: "checkmark.circle")
                        .font(.callout).foregroundStyle(.secondary)
                }
                .padding(Theme.Space.page)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .safeAreaInset(edge: .bottom) {
                // 折叠起来的旧表单，给排查用。
                Button { manual = true } label: {
                    Label("手动填写地址", systemImage: "keyboard")
                }
                .font(.callout)
                .padding(.vertical, Theme.Space.l)
                .frame(maxWidth: .infinity)
                .background(.bar)
            }
            .navigationDestination(isPresented: $manual) {
                SettingsView(onSave: onManualSave, showsCancel: false)
            }
        }
    }

    private func step(_ number: Int, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.l) {
            Image(systemName: "\(number).circle.fill")
                .font(.title3)
                .foregroundStyle(.tint)
                .accessibilityHidden(true)
            Text(text).font(.body)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("第 \(number) 步：\(text)")
    }
}

/// 扫码唤起之后的确认框，以及「这个码不收」的提示。
///
/// **只挂在 `RootView` 上一处。** 模拟器上验过：引导页（sheet）开着时扫码，
/// 根视图弹 alert 会先把 sheet 收掉再弹出来，正好是想要的；而 sheet 里再挂
/// 一份的话，两层抢着弹，结果是 sheet 收了、alert 一个也没出来。
struct PairingPrompts: ViewModifier {
    @EnvironmentObject private var model: AppModel

    func body(content: Content) -> some View {
        content
            .alert(
                "连接到这台 Mac？",
                isPresented: Binding(
                    get: { model.pendingPairing != nil },
                    // 两个按钮各自清 `pendingPairing`，这里不用再做什么。
                    set: { _ in }
                ),
                presenting: model.pendingPairing
            ) { link in
                Button("取消", role: .cancel) { model.cancelPairing() }
                Button("连接") { model.confirmPairing(link) }
            } message: { link in
                // **写明要连哪台 Mac**：`speech2agent://` 谁都能调，确认框是最后一道。
                // 带了远程 id 的码（2026-10-30）把 id 也写出来：iroh 不受 host 白名单约束，
                // 一条恶意链接换掉的可能正是这个 id，得让人看得见。
                let remote = link.irohID.map { String(localized: "\n远程：\(IrohEndpointID.short($0))") } ?? ""
                if let suffix = link.domainSuffix {
                    Text("\(link.shortName)\n(\(suffix))\(remote)")
                } else {
                    Text(link.shortName + remote)
                }
            }
            .alert(
                "这个配对码不能用",
                isPresented: Binding(
                    get: { model.pairingError != nil },
                    set: { if !$0 { model.pairingError = nil } }
                )
            ) {
                Button("好") { model.pairingError = nil }
            } message: {
                Text(model.pairingError ?? "")
            }
    }
}

extension View {
    func pairingPrompts() -> some View { modifier(PairingPrompts()) }
}

/// 列表页顶上那张连接状态卡片（iOS），替掉以前那条红横幅。文案按失败原因换
/// （`ConnectionFailure`），网关地址只给短名。
struct ConnectionStatusCard: View {
    let card: ConnectionCard
    var onRetry: () -> Void
    var onPair: () -> Void
    /// 「已连上」那一行的左右留白。列表页把卡片放进列表 header 时传 0，
    /// 让圆点和大标题「会话」左边对齐。
    var connectedInset: CGFloat = 14

    var body: some View {
        switch card {
        case .connected(let name):
            // 连上了就一行，不占地方。
            HStack(spacing: Theme.Space.s) {
                StatusDot(tone: .ok)
                Text("已连上 \(name)").font(.caption)
                Spacer()
            }
            .padding(.horizontal, connectedInset)
            .padding(.vertical, Theme.Space.s)
            .accessibilityElement(children: .combine)
        case .connecting(let name):
            HStack(spacing: Theme.Space.m) {
                ProgressView().controlSize(.small)
                Text("正在连 \(name)…").font(.callout)
                Spacer()
            }
            .padding(Theme.Space.l)
            .background(Theme.Fill.card)
            .accessibilityElement(children: .combine)
        case .notPaired:
            box(
                icon: "link.badge.plus",
                tone: .unread,
                title: String(localized: "还没和 Mac 配对"),
                detail: String(localized: "在 Mac 菜单栏点 Ahoy 图标，再点「显示配对码」，用相机扫一下。"),
                footer: nil,
                button: (String(localized: "怎么配对"), onPair)
            )
        case .failed(let failure, let name, let retrying):
            box(
                icon: "wifi.exclamationmark",
                tone: .waiting,
                title: failure.title,
                detail: failure.detail(macName: name),
                footer: retrying ? String(localized: "正在等 \(name)…") : String(localized: "已停止自动重试"),
                button: failure.action == .repair ? (String(localized: "重新配对"), onPair) : (String(localized: "立即重试"), onRetry)
            )
        }
    }

    private func box(icon: String, tone: StatusTone, title: String, detail: String, footer: String?,
                     button: (String, () -> Void)) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            Label {
                Text(title).font(.callout.weight(.semibold))
            } icon: {
                Image(systemName: icon).foregroundStyle(tone.color)
            }
            Text(detail).font(.caption).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack(alignment: .center) {
                if let footer {
                    Text(footer).font(.caption2).foregroundStyle(.secondary)
                }
                Spacer()
                Button(button.0, action: button.1)
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(Theme.Space.l)
        .background(tone.color.opacity(0.10))
    }
}
