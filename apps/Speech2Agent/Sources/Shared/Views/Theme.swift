// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

// ── 界面的一小套「设计口径」（2026-11-28，开源前的统一打磨）──────────────
//
// 方向是**原生外观、统一口径**，不是自定一套品牌皮：颜色全建在系统色上（深色模式、
// 「增强对比度」系统自己会调），字号全走 Dynamic Type 的文字样式，不写死点数。
// 这里只放「数」和「样子」——**文案一律留在各自的视图里**（之后整体换 String Catalog，
// 字符串搬家那一步不该从这里开始）。
//
// 用法：间距 `Theme.Space.m`、圆角 `Theme.Radius.card`、状态色 `StatusTone.running.color`、
// 卡片 `.cardBackground()`、横幅 `Banner(...)`、状态点 `StatusDot(tone:)`。

enum Theme {
    /// 间距刻度。2 的倍数为主，12 / 20 / 28 是列表 / 页面边距那几档。
    enum Space {
        static let xxs: CGFloat = 2
        static let xs: CGFloat = 4
        static let s: CGFloat = 6
        static let m: CGFloat = 8
        static let l: CGFloat = 12
        static let xl: CGFloat = 16
        static let xxl: CGFloat = 20
        static let page: CGFloat = 28
    }

    /// 圆角。小标签 / 代码块 6，缩略图 / 内嵌块 8，卡片 12，大按钮 14。
    enum Radius {
        static let small: CGFloat = 6
        static let medium: CGFloat = 8
        static let card: CGFloat = 12
        static let control: CGFloat = 14
    }

    /// 尺寸。
    enum Size {
        /// Apple HIG 的最小点按区域。
        static let minTap: CGFloat = 44
        /// 列表 / 状态行里那颗状态点。
        static let dot: CGFloat = 8
        /// 会话页底部两个大按钮的高度。
        static let bigButton: CGFloat = 64
    }

    /// 底色。都是「系统色 + 透明度」，深浅色下自己成立。
    enum Fill {
        /// 卡片、内嵌块的浅底。
        static let card = Color.secondary.opacity(0.08)
        /// 代码块、展开的工具输出。
        static let code = Color.secondary.opacity(0.10)
        /// 小胶囊（模型胶囊、行内标签）。
        static let chip = Color.secondary.opacity(0.14)
    }

    /// 品牌色（2026-11-28，跟着图标定）：强调色 AccentColor 是图标的金黄压深一档的琥珀
    /// （浅 #A35500 / 深 #D97706，正文大小的字在系统底色上 ≥4.5:1），和「等你批准」的系统橙
    /// 色相挨得近。所以「你说的话」卡片和「按住说话」按钮不用强调色，用图标里那个藏青——
    /// 一冷一暖，跟橙色的批准卡、「按住打断」一眼分得开。
    enum Brand {
        /// 藏青（浅 #2E4A8A / 深 #4A69B0，见 Assets.xcassets/BrandNavy）。上面压白字两种模式都 ≥5:1。
        static let navy = Color("BrandNavy")
    }
}

/// 状态的口径：同一种状态在列表、控制台、菜单栏、会话页里是同一个颜色**和**同一个图标
/// （颜色不能是唯一的信号——色弱、灰度模式下也得认得出）。
enum StatusTone: Equatable {
    /// 正常 / 已连上 / 运行中的服务。
    case ok
    /// agent 正在干活。
    case running
    /// 等你批准 / 需要你做点什么。
    case waiting
    /// 有新汇报没看。
    case unread
    /// 空闲、已关、无事。
    case idle
    /// 出错、连不上。
    case error
    /// 还不知道（查询中）。
    case unknown

    var color: Color {
        switch self {
        case .ok, .running: return .green
        case .waiting: return .orange
        case .unread: return .blue
        case .idle: return .secondary
        case .error: return .red
        case .unknown: return Color.secondary.opacity(0.6)
        }
    }

    /// 配套的 SF Symbol（状态徽标、横幅用）。
    var symbol: String {
        switch self {
        case .ok: return "checkmark.circle.fill"
        case .running: return "play.circle.fill"
        case .waiting: return "hand.raised.fill"
        case .unread: return "envelope.badge.fill"
        case .idle: return "pause.circle"
        case .error: return "exclamationmark.octagon.fill"
        case .unknown: return "questionmark.circle"
        }
    }

    /// 会话的状态字段（服务端枚举 idle / running / waiting）。
    static func session(_ status: String) -> StatusTone {
        switch status {
        case "running": return .running
        case "waiting": return .waiting
        default: return .idle
        }
    }
}

/// 一颗状态点。默认 8pt；读屏不念它（旁边总有字）。
struct StatusDot: View {
    let tone: StatusTone
    var size: CGFloat = Theme.Size.dot

    var body: some View {
        Circle()
            .fill(tone.color)
            .frame(width: size, height: size)
            .accessibilityHidden(true)
    }
}

/// 「图标 + 字」的状态徽标：列表右上角那个「在跑」「等你批准」。
struct StatusBadge: View {
    let text: String
    let tone: StatusTone
    var font: Font = .caption

    var body: some View {
        Label {
            Text(text)
        } icon: {
            Image(systemName: tone.symbol).imageScale(.small)
        }
        .labelStyle(.titleAndIcon)
        .font(font)
        .foregroundStyle(tone == .idle ? Color.secondary : tone.color)
        .lineLimit(1)
    }
}

/// 页面顶部那一条横幅（连不上、麦克风没授权、通知没授权……）。
///
/// 浅色底 + 有色图标 + 正文色字：比原来实底白字安静，「增强对比度」下也读得清。
/// 右边最多一个动作按钮（「重试」「去系统设置开启」）。
struct Banner: View {
    let icon: String
    let text: String
    let tone: StatusTone
    var lineLimit: Int? = 3
    var actionTitle: String? = nil
    var action: (() -> Void)? = nil
    /// 第二行灰色小字（「诊断信息」打开时的地址之类）。nil = 没有。
    var detail: String? = nil
    /// 给了就在最右边多一个「×」：点了收起这条（2026-11-30，云端语音提示）。
    var onDismiss: (() -> Void)? = nil

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Image(systemName: icon)
                .foregroundStyle(tone.color)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                Text(text)
                    .font(.footnote)
                    .lineLimit(lineLimit)
                    .fixedSize(horizontal: false, vertical: true)
                if let detail {
                    Text(detail)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .textSelection(.enabled)
                }
            }
            Spacer(minLength: Theme.Space.s)
            if let actionTitle, let action {
                Button(actionTitle, action: action)
                    .font(.footnote.weight(.semibold))
                    .buttonStyle(.borderless)
            }
            if let onDismiss {
                Button(action: onDismiss) {
                    Image(systemName: "xmark")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(Text("关闭"))
            }
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.vertical, Theme.Space.m)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(tone.color.opacity(0.14))
        .background(.bar)
        .accessibilityElement(children: .combine)
    }
}

extension View {
    /// 卡片底：浅灰底 + 12 圆角。`tint` 给了就用那个颜色的浅底（权限请求的橙卡）。
    func cardBackground(_ tint: Color? = nil, radius: CGFloat = Theme.Radius.card) -> some View {
        background(
            tint.map { $0.opacity(0.12) } ?? Theme.Fill.card,
            in: RoundedRectangle(cornerRadius: radius, style: .continuous)
        )
    }

    /// 小胶囊：模型胶囊、行内标签。
    func chipStyle() -> some View {
        padding(.horizontal, Theme.Space.m)
            .padding(.vertical, Theme.Space.xs)
            .background(Theme.Fill.chip, in: Capsule())
    }

    /// 表单 / 设置页里那段灰色小字说明。
    func footnoteStyle(_ color: Color = .secondary) -> some View {
        font(.caption).foregroundStyle(color).fixedSize(horizontal: false, vertical: true)
    }
}

/// Mac 上不带导航栏的 sheet 顶部那一行：大标题 + 可选的一段说明。
struct SheetHeader: View {
    let title: String
    var detail: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            Text(title).font(.title2.weight(.semibold))
                .accessibilityAddTraits(.isHeader)
            if let detail {
                Text(detail)
                    .font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// 「✓ 已连接」「本机登录 ✓」这类带勾的状态字（字来自 `AIProviders`，有单测钉着）：
/// 把勾画成 SF Symbol，字里不带符号。没有勾就原样显示。
struct CheckmarkStatusText: View {
    let text: String

    var body: some View {
        if let stripped = Self.stripped(text) {
            Label(stripped, systemImage: "checkmark.circle.fill")
                .labelStyle(.titleAndIcon)
        } else {
            Text(text)
        }
    }

    static func stripped(_ text: String) -> String? {
        if text.hasPrefix("✓ ") { return String(text.dropFirst(2)) }
        if text.hasSuffix(" ✓") { return String(text.dropLast(2)) }
        return nil
    }
}
