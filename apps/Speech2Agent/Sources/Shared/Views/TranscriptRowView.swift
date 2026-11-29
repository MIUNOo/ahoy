// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// 终端里的一行。样式照方案文档「可视化 = 终端」那段示意，2026-11-28 统一成四个层级：
///
/// - **你说的话**：强调色浅底的卡片、半粗体——一屏里最先找得到的东西；
/// - **agent 的回复**：灰底卡片，按 Markdown 排；
/// - **工具调用 / 结果**：不带底、等宽小字、灰色，折叠着，点开看全文；
/// - **权限请求**：橙色卡片，按钮大、点得中（≥44pt）。
///
/// 图标全是 SF Symbols（不用 ▶ ✖ ⚠ 这类字符当图标），读屏念的是字不是符号。
struct TranscriptRowView: View {
    let line: TerminalLine
    /// 绑着的会话：全屏 diff 页按它去取完整 diff。
    var sessionID: String? = nil
    /// 「全屏查看」/ 汇总里点了某个文件。
    var onOpenDiff: (DiffTarget) -> Void = { _ in }
    /// 点了「你说的话」下面那排缩略图里的一张（2026-11-01）。
    var onOpenImage: (ImageViewerTarget) -> Void = { _ in }
    @State private var expanded = false

    /// 工具那几行比正文缩进一档（「这是 agent 在干的事，不是它说的话」）。
    private static let toolIndent: CGFloat = Theme.Space.l

    var body: some View {
        switch line.style {
        case .userInstruction:
            // 文字类的行右边挂一个小喇叭：点一下把这句读出来（M7，用户明确
            // 要的）。只给文字类——工具调用那几行是给眼睛看的摘要，读出来是
            // 一串路径和参数，没有人想听。
            VStack(alignment: .leading, spacing: Theme.Space.s) {
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                    UserSpeechText(text: line.text, final: true)
                    Spacer(minLength: 0)
                    SpeakButton(id: "line-\(line.id)", text: line.text)
                }
                // 跟着这句话发出去的图（2026-11-01）：一排缩略图，点开看大图。
                if !line.images.isEmpty, let sessionID {
                    UserImagesRow(sessionID: sessionID, refs: line.images, leading: 0, onOpen: onOpenImage)
                }
            }
            .userSpeechCard()
            .padding(.top, Theme.Space.l)
        case .assistantText:
            // agent 的话按 Markdown 排（2026-11-08，`MarkdownView`）；小喇叭念去掉记号的纯文字，
            // 不然会念出「星号星号」。
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                MarkdownView(text: line.text)
                    .lineSpacing(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                SpeakButton(id: "line-\(line.id)", text: MarkdownBlocks.plainText(line.text))
            }
            .padding(.leading, Theme.Space.l)
            .padding(.trailing, Theme.Space.xs)
            .padding(.vertical, Theme.Space.m)
            .cardBackground()
            .padding(.vertical, Theme.Space.xxs)
        case .toolUse:
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                Image(systemName: "terminal")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                    .accessibilityHidden(true)
                Text(line.toolName).font(.system(.caption, design: .monospaced).weight(.semibold))
                    .foregroundStyle(.secondary)
                Text(linkified(line.text)).font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.secondary).lineLimit(1)
            }
            .padding(.leading, Self.toolIndent)
            .padding(.top, Theme.Space.xs)
            .accessibilityElement(children: .combine)
            .accessibilityLabel("工具 \(line.toolName)：\(line.text)")
        case .toolResult(let isError):
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                // 折叠是显示层的事，全文一直在 detail 里 —— 一个 cat 能有
                // 几千行，默认摊开的话终端就没法看了。
                Button {
                    expanded.toggle()
                } label: {
                    HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                        Image(systemName: isError ? "xmark.circle.fill" : "arrow.turn.down.right")
                            .font(.caption2)
                            .foregroundStyle(isError ? AnyShapeStyle(StatusTone.error.color) : AnyShapeStyle(.tertiary))
                            .accessibilityHidden(true)
                        Text(line.toolName).font(.system(.caption, design: .monospaced))
                            .foregroundStyle(.secondary)
                        // 折叠那一行整行是展开按钮：网址照样染色，但点它是展开，
                        // 展开后的全文里才能点开网址（一个按钮里塞不下两种点法）。
                        Text(linkified(line.text)).font(.system(.caption, design: .monospaced))
                            .foregroundStyle(isError ? StatusTone.error.color : .secondary)
                            .lineLimit(1)
                        if line.isExpandable {
                            Image(systemName: expanded ? "chevron.down" : "chevron.right")
                                .font(.caption2).foregroundStyle(.tertiary)
                                .accessibilityHidden(true)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(!line.isExpandable)
                .accessibilityLabel(isError ? "出错 \(line.toolName)：\(line.text)" : "结果 \(line.toolName)：\(line.text)")
                .accessibilityHint(line.isExpandable ? (expanded ? String(localized: "收起全文") : String(localized: "展开全文")) : "")
                if expanded {
                    Text(linkified(line.detail))
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .padding(Theme.Space.m)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Theme.Fill.code, in: RoundedRectangle(cornerRadius: Theme.Radius.small))
                }
            }
            .padding(.leading, Self.toolIndent + Theme.Space.l)
        case .decision(let allow):
            Label(allow ? "已放行" : "已拒绝", systemImage: allow ? "checkmark.circle" : "xmark.circle")
                .font(.caption)
                .foregroundStyle(allow ? StatusTone.ok.color : StatusTone.waiting.color)
                .padding(.leading, Self.toolIndent + Theme.Space.l)
        case .turnResult:
            Label(line.text, systemImage: "checkmark.seal")
                .font(.caption).foregroundStyle(.secondary)
                .padding(.leading, Self.toolIndent)
                .padding(.top, Theme.Space.xs)
                .padding(.bottom, Theme.Space.s)
        case .error:
            Label {
                Text(linkified(line.text)).textSelection(.enabled)
            } icon: {
                Image(systemName: "exclamationmark.octagon.fill")
            }
            .font(.callout).foregroundStyle(StatusTone.error.color)
            .padding(.leading, Self.toolIndent)
            .padding(.vertical, Theme.Space.xs)
        case .fileDiff:
            if let diff = line.diff {
                FileDiffRowView(diff: diff, sessionID: sessionID, onOpen: onOpenDiff)
            }
        case .changeSummary:
            if let changes = line.changes {
                ChangeSummaryRowView(changes: changes, sessionID: sessionID, onOpen: onOpenDiff)
            }
        case .agentImages:
            // agent 发来的图（2026-11-01 下半篇）：和 agent 的话同一层缩进，一排缩略图，
            // 附的那句说明在下面。点开和「你发的图」是同一个看大图的页面（能存到相册）。
            if let sessionID {
                VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                    UserImagesRow(sessionID: sessionID, refs: line.images, leading: Theme.Space.l,
                                  accessibilityText: String(localized: "agent 发来的图片，点开看大图"),
                                  onOpen: onOpenImage)
                    if !line.text.isEmpty {
                        Text(linkified(line.text))
                            .font(.callout).foregroundStyle(.secondary)
                            .textSelection(.enabled)
                            .padding(.leading, Theme.Space.l)
                    }
                }
                .padding(.vertical, Theme.Space.xxs)
            }
        }
    }
}

/// 「你说的话」那几个字（会话里的定稿行和正在识别的那一行共用）。
/// 前面原来是「▶ 你：」：图标换成卡片本身（强调色浅底），读屏照旧先念「你说」。
private struct UserSpeechText: View {
    let text: String
    let final: Bool

    var body: some View {
        Text(linkified(text))
            .font(.body.weight(.semibold))
            .foregroundStyle(final ? .primary : .secondary)
            .lineSpacing(2)
            .textSelection(.enabled)
            .accessibilityLabel(final ? "你说：\(text)" : "正在识别：\(text)")
    }
}

private extension View {
    /// 你说的话：藏青浅底的卡片（2026-11-28：不用琥珀强调色，免得和橙色的批准卡撞色）。
    func userSpeechCard() -> some View {
        padding(.horizontal, Theme.Space.l)
            .padding(.vertical, Theme.Space.m)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Theme.Brand.navy.opacity(0.12),
                        in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
    }
}

/// 权限请求那一张卡片：按钮内联。
///
/// confirm 走 `permission{allow|deny|allow_always}`，choice 走
/// `answer{choice}` —— 两条不同的上行帧，别指望一个按钮打两处。
///
/// 2026-11-28：卡片更显眼（橙色描边 + 浅底），按钮用大号控件、横排放不下（大字号）
/// 就竖排，点按区域不小于 44pt。
struct PermissionRowView: View {
    let request: PermissionRequest
    let answered: Bool
    var onDecide: (PermissionDecision) -> Void
    var onChoose: (Int) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                Image(systemName: request.isChoice ? "questionmark.circle.fill" : "hand.raised.fill")
                    .font(.body)
                    .foregroundStyle(answered ? AnyShapeStyle(.secondary) : AnyShapeStyle(StatusTone.waiting.color))
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: Theme.Space.xs) {
                    if !request.isChoice, !request.tool.isEmpty {
                        Text("需要授权：\(request.tool)").font(.callout.weight(.semibold))
                    } else if request.isChoice {
                        Text("需要你选一个").font(.callout.weight(.semibold))
                    }
                    Text(linkified(request.prompt))
                        .font(.callout)
                        .lineSpacing(2)
                        .textSelection(.enabled)
                }
            }
            .accessibilityElement(children: .combine)
            if answered {
                Label("已答复", systemImage: "checkmark.circle")
                    .font(.caption).foregroundStyle(.secondary)
            } else if request.isChoice {
                // 选项从 1 开始编号，和电话上按 1/2/3 一致。
                VStack(alignment: .leading, spacing: Theme.Space.m) {
                    ForEach(Array(request.options.enumerated()), id: \.offset) { index, option in
                        Button { onChoose(index + 1) } label: {
                            Text("\(index + 1). \(option)")
                                .multilineTextAlignment(.leading)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.large)
                    }
                }
            } else {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: Theme.Space.m) { decisionButtons }
                    VStack(alignment: .leading, spacing: Theme.Space.m) { decisionButtons }
                }
            }
        }
        .padding(Theme.Space.l)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(StatusTone.waiting.color.opacity(answered ? 0.05 : 0.12),
                    in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(StatusTone.waiting.color.opacity(answered ? 0.15 : 0.45), lineWidth: 1)
        )
        .padding(.vertical, Theme.Space.s)
    }

    @ViewBuilder
    private var decisionButtons: some View {
        Button { onDecide(.allow) } label: {
            Text(PermissionDecision.allow.label).frame(minWidth: 64)
        }
        .buttonStyle(.borderedProminent)
        .controlSize(.large)
        Button(role: .destructive) { onDecide(.deny) } label: {
            Text(PermissionDecision.deny.label).frame(minWidth: 64)
        }
        .buttonStyle(.bordered)
        .controlSize(.large)
        Button { onDecide(.allowAlways) } label: {
            Text(PermissionDecision.allowAlways.label)
        }
        .buttonStyle(.bordered)
        .controlSize(.large)
    }
}


/// 一条文字右边那个小喇叭：点一下读出来，再点一下停（M7，用户明确要的）。
///
/// **为什么是设备本地合成**：这是个「刚才那句没听清，补听一遍」的便利功能，
/// 要的是即点即出。走服务端 TTS 的话要加一条 WS 协议、等一次网络往返、
/// 断网失效、每点一次都在花钱。取舍（音色和火山 TTS 不一样）写在
/// `LocalSpeech` 的文件头里。
///
/// **视图这一层刻意很薄**：状态全在 `LocalSpeech`（以及它背后被单测钉住的
/// `LocalSpeechState`）里。"同一时刻只有一条在念"这条规则必须只有一个实现，
/// 散在视图里就会变成"每行各念各的"。
struct SpeakButton: View {
    let id: String
    let text: String
    @EnvironmentObject private var speech: LocalSpeech

    private var speaking: Bool { speech.speakingID == id }

    var body: some View {
        Button {
            speech.toggle(id: id, text: text)
        } label: {
            Image(systemName: speaking ? "speaker.wave.2.fill" : "speaker.wave.2")
                .font(.caption)
                .foregroundStyle(speaking ? Color.accentColor : Color.secondary)
                // 命中区域比图标大一圈：一个 12pt 的喇叭在手机上点不中。
                .frame(width: 32, height: 28)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        // 无障碍：VoiceOver 念出来的必须是动作，不是"喇叭图片"。
        .accessibilityLabel(speaking ? "停止朗读" : "朗读这一句")
        .accessibilityHint("用设备本地的语音合成把这行字读出来")
    }
}

/// 「正在说」的那一行（2026-10-20，手机本机识别 / 火山实时字幕）：样子和「你说的话」
/// 那张卡片一样，说着的时候灰、定稿之后黑。没有小喇叭——这句还没派出去，派出去之后
/// 真正的那一行会带上。
struct LiveCaptionRow: View {
    let bubble: LiveCaption.Bubble

    var body: some View {
        UserSpeechText(text: bubble.displayText, final: bubble.final)
            .accessibilityLabel(bubble.final ? "你说：\(bubble.text)" : "正在识别：\(bubble.text)")
            .userSpeechCard()
            .opacity(bubble.final ? 1 : 0.85)
            .padding(.top, Theme.Space.l)
    }
}

/// 字里的网址染成链接色、可点（2026-11-01，`LinkText`）。
///
/// 识别和缓存在 `LinkText`（纯 Foundation、有单测）；这里只补颜色——Foundation 层
/// 没有颜色，而 iOS / macOS 上 `Text` 给链接默认用的 tint 不一定是蓝（Mac 跟着系统
/// 强调色走），用户要的是一眼认得出的「蓝色网址」，所以显式上 `Color.blue`（系统蓝，
/// 深浅色模式下自己会调亮度）。显式的属性色压得过外面的 `.foregroundStyle(.secondary)`，
/// 所以灰字行里的网址也是蓝的。点了走 SwiftUI 的 `openURL`，默认就是系统浏览器。
///
/// 小喇叭（`SpeakButton`）照旧拿原始纯文本念，不经过这里。
func linkified(_ text: String) -> AttributedString {
    var result = LinkText.attributed(text)
    for run in result.runs where run.link != nil {
        result[run.range].foregroundColor = .blue
    }
    return result
}
