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
    /// 点了「先看看演示」（2026-12-09）。nil = 这一处不给演示入口。
    var onDemo: (() -> Void)? = nil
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
                    // 没有 Mac 端也能先看看（2026-12-09）：虚构的示例内容，全在手机上。
                    if let onDemo {
                        Divider()
                        DemoEntry(onEnter: onDemo)
                    }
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

/// 连接前的同意页（扫码唤起、手填地址、升级上来的老安装都走它），以及「这个码不收」的提示。
///
/// **只挂在 `RootView` 上一处。** 别的 sheet（配对引导、设置、新会话）开着时，各自盯着
/// `model.consentRequest` 先把自己收掉（`dismissesForConsent()`），这一页再从根上弹出来——两层同时
/// 弹 sheet，系统只认一层，另一层连同它的按钮就丢了。所以这里等一小会儿再弹，给那一层收起的动画留时间。
struct PairingPrompts: ViewModifier {
    @EnvironmentObject private var model: AppModel
    /// 真正弹着的那一页。跟着 `model.consentRequest` 走，只是晚半拍。
    @State private var shown: ConsentRequest?

    func body(content: Content) -> some View {
        content
            #if os(iOS)
            .sheet(item: $shown) { request in
                ConsentSheet(
                    request: request,
                    onAgree: { model.agreeToConsent(request) },
                    onCancel: { model.declineConsent() }
                )
            }
            .onChange(of: model.consentRequest, initial: true) { _, request in
                guard let request else {
                    shown = nil
                    return
                }
                Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(600))
                    // 等的这一会儿里换了 / 撤了，以最新的为准。
                    if model.consentRequest == request { shown = request }
                }
            }
            #endif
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

/// 别处开着的 sheet 用：同意页要弹了，自己先收掉（见 `PairingPrompts`）。
private struct DismissForConsent: ViewModifier {
    @EnvironmentObject private var model: AppModel
    @Binding var isPresented: Bool

    func body(content: Content) -> some View {
        content.onChange(of: model.consentRequest) { _, request in
            if request != nil { isPresented = false }
        }
    }
}

extension View {
    func dismissesForConsent(_ isPresented: Binding<Bool>) -> some View {
        modifier(DismissForConsent(isPresented: isPresented))
    }
}

/// 列表页顶上那张连接状态卡片（iOS），替掉以前那条红横幅。文案按失败原因换
/// （`ConnectionFailure`），网关地址只给短名。
struct ConnectionStatusCard: View {
    let card: ConnectionCard
    var onRetry: () -> Void
    var onPair: () -> Void
    /// 「查看并同意」：把连接前的同意页叫回来（2026-12-09）。
    var onReviewConsent: () -> Void = {}
    /// 「先看看演示」。nil = 不给。
    var onDemo: (() -> Void)? = nil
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
            VStack(alignment: .leading, spacing: 0) {
                box(
                    icon: "link.badge.plus",
                    tone: .unread,
                    title: String(localized: "还没和 Mac 配对"),
                    detail: String(localized: "在 Mac 菜单栏点 Ahoy 图标，再点「显示配对码」，用相机扫一下。"),
                    footer: nil,
                    button: (String(localized: "怎么配对"), onPair)
                )
                #if os(iOS)
                if let onDemo {
                    DemoEntry(onEnter: onDemo)
                        .padding(Theme.Space.l)
                        .background(Theme.Fill.card)
                }
                #endif
            }
        case .needsConsent(let name):
            box(
                icon: "hand.raised",
                tone: .unread,
                title: String(localized: "连接前需要你确认"),
                detail: String(localized: "连上 \(name) 之后，你说的话和 agent 读到的项目文件会交给你选的 AI 服务。看过说明、同意之后才会连接。"),
                footer: String(localized: "现在没有连接"),
                button: (String(localized: "查看并同意"), onReviewConsent)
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
