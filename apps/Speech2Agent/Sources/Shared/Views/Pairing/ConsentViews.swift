// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

// ── 连接 Mac 之前的同意页，和演示模式的那几块界面（iOS，2026-12-09）──────────
//
// 同意页替掉了以前扫码之后的那个确认框：扫码、手填地址、升级上来的老安装，第一次连 Mac 之前
// 都先过这一页（规则和文案在 `Protocol/AIConsent.swift`，哪些路要过它见 `AppModel.connect()`）。
// 设置页「隐私」一节用的是同一份说明（`ConsentDisclosure`）。

/// 那几条说明：发什么、发给谁。同意页和设置页共用。
struct ConsentDisclosure: View {
    var points: [AIConsent.Point] = AIConsent.points(hasPush: BuildFlavor.hasPush)

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            ForEach(points, id: \.self) { point in
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.l) {
                    Image(systemName: point.symbol)
                        .font(.callout)
                        .foregroundStyle(.tint)
                        .frame(width: 22)
                        .accessibilityHidden(true)
                    Text(point.text)
                        .font(.callout)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }
}

/// 「隐私政策 ›」。地址来自 Info.plist（`AhoyPrivacyPolicyURL`）；没配就不出这一行。
struct PrivacyPolicyLink: View {
    private let url = AIConsent.privacyPolicyURL(fromInfo: Bundle.main.infoDictionary)

    var body: some View {
        if let url {
            Link(destination: url) {
                HStack(spacing: Theme.Space.xs) {
                    Text("隐私政策")
                    Image(systemName: "chevron.right").font(.caption.weight(.semibold))
                        .accessibilityHidden(true)
                }
            }
            .font(.callout)
        }
    }
}

#if os(iOS)
/// 同意页。一个 sheet，不是 alert：要说的话 alert 里放不下，也不该让人一秒点掉。
struct ConsentSheet: View {
    let request: ConsentRequest
    var onAgree: () -> Void
    var onCancel: () -> Void

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: Theme.Space.xxl) {
                    VStack(alignment: .leading, spacing: Theme.Space.s) {
                        Text("连接到这台 Mac？").font(.title.bold())
                            .accessibilityAddTraits(.isHeader)
                        // **写明要连哪台 Mac**：`speech2agent://` 谁都能调，这一页是最后一道。
                        Label(request.macName, systemImage: "laptopcomputer")
                            .font(.headline)
                        ForEach(targetDetails, id: \.self) { line in
                            Text(line).font(.footnote.monospaced()).foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                    }
                    VStack(alignment: .leading, spacing: Theme.Space.l) {
                        Text("连接之后：").font(.callout.weight(.semibold))
                        ConsentDisclosure()
                    }
                    .padding(Theme.Space.xl)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .cardBackground()
                    PrivacyPolicyLink()
                }
                .padding(Theme.Space.page)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .safeAreaInset(edge: .bottom) {
                VStack(spacing: Theme.Space.m) {
                    Button(action: onAgree) {
                        Text("同意并连接").font(.headline).frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    Button("取消", role: .cancel, action: onCancel)
                        .frame(maxWidth: .infinity, minHeight: Theme.Size.minTap)
                }
                .padding(.horizontal, Theme.Space.page)
                .padding(.vertical, Theme.Space.l)
                .background(.bar)
            }
            .navigationBarTitleDisplayMode(.inline)
        }
        // 不让下滑收起：要么同意，要么取消，都得是点出来的。
        .interactiveDismissDisabled()
    }

    /// 短名下面那一两行小字：域名后缀、远程 id。带了远程 id 的码（2026-10-30）把 id 也写出来：
    /// iroh 不受 host 白名单约束，一条恶意链接换掉的可能正是这个 id，得让人看得见。
    private var targetDetails: [String] {
        switch request {
        case .pairing(let link):
            var lines: [String] = []
            if let suffix = link.domainSuffix { lines.append(suffix) }
            if let id = link.irohID { lines.append(String(localized: "远程：\(IrohEndpointID.short(id))")) }
            return lines
        case .existing(let url):
            return [url]
        }
    }
}

#endif

// ── 演示模式 ───────────────────────────────────────────

/// 「还没有 Mac 端？先看看演示」。配对引导页底部和列表页「还没和 Mac 配对」那张卡片上各一处。
struct DemoEntry: View {
    var onEnter: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            Text("还没有 Mac 端？").font(.callout.weight(.semibold))
            Text("演示用的是虚构的示例内容，全部在这台 iPhone 上运行，不连接任何电脑，也不发送任何数据。")
                .font(.caption).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Button(action: onEnter) {
                Label("先看看演示", systemImage: "play.circle")
            }
            .buttonStyle(.bordered)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

#if os(iOS)
/// 演示时一直挂着的那一条：「演示模式 · 内容是虚构的」＋「退出」。列表页和会话页都有。
struct DemoBar: View {
    var onExit: () -> Void

    var body: some View {
        HStack(spacing: Theme.Space.m) {
            Image(systemName: "play.circle.fill").foregroundStyle(.tint)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 0) {
                Text("演示模式 · 内容是虚构的").font(.caption.weight(.semibold))
                Text("没有连接任何 Mac，什么都不会发出这台 iPhone").font(.caption2).foregroundStyle(.secondary)
                    .lineLimit(2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: Theme.Space.s)
            Button("退出", action: onExit)
                .font(.caption.weight(.semibold))
                .buttonStyle(.bordered)
                .controlSize(.small)
                .accessibilityLabel("退出演示")
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.vertical, Theme.Space.s)
        .background(Color.accentColor.opacity(0.10))
    }
}

/// 演示会话页上多出来的那一块：让 agent 现在回拨，以及打字发一句（不想出声 / 用不了本机识别时）。
struct DemoSessionTools: View {
    @ObservedObject var model: AppModel
    @State private var draft = ""
    @FocusState private var typing: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            Button {
                typing = false
                model.demoCallNow()
            } label: {
                Label(model.demoCallPending ? "几秒后打给你…" : "让 agent 现在回拨", systemImage: "phone.arrow.down.left")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.bordered)
            .disabled(model.demoCallPending || model.inCall || model.incomingReport != nil)
            HStack(spacing: Theme.Space.s) {
                TextField("也可以打字说一句（仅演示）", text: $draft)
                    .textFieldStyle(.roundedBorder)
                    .focused($typing)
                    .submitLabel(.send)
                    .onSubmit(send)
                Button("发送", action: send)
                    .buttonStyle(.bordered)
                    .disabled(draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            .font(.callout)
        }
    }

    private func send() {
        model.demoSend(text: draft)
        draft = ""
        typing = false
    }
}
#endif
