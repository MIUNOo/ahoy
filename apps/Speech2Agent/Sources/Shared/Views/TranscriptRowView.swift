// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// 终端里的一行。样式照方案文档「可视化 = 终端」那段示意：
///
/// ```
/// ▶ 你：把 README 里的安装步骤改成 macOS 的
///   · Read  README.md
///     → Read  # speech2agent …
///   ⚠ 需要授权：Bash  pytest voice_gateway   [允许][总是][拒绝]
///   ✔ 回合结束  47s · $0.31
/// ```
struct TranscriptRowView: View {
    let line: TerminalLine
    /// 绑着的会话：全屏 diff 页按它去取完整 diff。
    var sessionID: String? = nil
    /// 「全屏查看」/ 汇总里点了某个文件。
    var onOpenDiff: (DiffTarget) -> Void = { _ in }
    /// 点了「▶ 你：…」下面那排缩略图里的一张（2026-11-01）。
    var onOpenImage: (ImageViewerTarget) -> Void = { _ in }
    @State private var expanded = false

    var body: some View {
        switch line.style {
        case .userInstruction:
            // 文字类的行右边挂一个小喇叭：点一下把这句读出来（M7，用户明确
            // 要的）。只给文字类——工具调用那几行是给眼睛看的摘要，读出来是
            // 一串路径和参数，没有人想听。
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Text(linkified("▶ 你：" + line.text))
                        .font(.body.weight(.semibold))
                        .textSelection(.enabled)
                    SpeakButton(id: "line-\(line.id)", text: line.text)
                }
                // 跟着这句话发出去的图（2026-11-01）：一排缩略图，点开看大图。
                if !line.images.isEmpty, let sessionID {
                    UserImagesRow(sessionID: sessionID, refs: line.images, onOpen: onOpenImage)
                }
            }
            .padding(.top, 8)
        case .assistantText:
            // agent 的话按 Markdown 排（2026-11-08，`MarkdownView`）；小喇叭念去掉记号的纯文字，
            // 不然会念出「星号星号」。
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                MarkdownView(text: line.text)
                SpeakButton(id: "line-\(line.id)", text: MarkdownBlocks.plainText(line.text))
            }
            .padding(.leading, 12)
        case .toolUse:
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("·").foregroundStyle(.secondary)
                Text(line.toolName).font(.system(.callout, design: .monospaced).weight(.medium))
                Text(linkified(line.text)).font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.secondary).lineLimit(1)
            }
            .padding(.leading, 12)
        case .toolResult(let isError):
            VStack(alignment: .leading, spacing: 2) {
                // 折叠是显示层的事，全文一直在 detail 里 —— 一个 cat 能有
                // 几千行，默认摊开的话终端就没法看了。
                Button {
                    expanded.toggle()
                } label: {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text(isError ? "✖" : "→").foregroundStyle(isError ? .red : .secondary)
                        Text(line.toolName).font(.system(.caption, design: .monospaced))
                            .foregroundStyle(.secondary)
                        // 折叠那一行整行是展开按钮：网址照样染色，但点它是展开，
                        // 展开后的全文里才能点开网址（一个按钮里塞不下两种点法）。
                        Text(linkified(line.text)).font(.system(.caption, design: .monospaced))
                            .foregroundStyle(isError ? .red : .secondary)
                            .lineLimit(1)
                        if line.isExpandable {
                            Image(systemName: expanded ? "chevron.down" : "chevron.right")
                                .font(.caption2).foregroundStyle(.tertiary)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(!line.isExpandable)
                if expanded {
                    Text(linkified(line.detail))
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .padding(8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 6))
                }
            }
            .padding(.leading, 24)
        case .decision(let allow):
            Text(allow ? "✓ 已放行" : "✗ 已拒绝")
                .font(.caption)
                .foregroundStyle(allow ? .green : .orange)
                .padding(.leading, 24)
        case .turnResult:
            Text("✔ \(line.text)")
                .font(.caption).foregroundStyle(.secondary)
                .padding(.leading, 12).padding(.bottom, 6)
        case .error:
            Text(linkified("✖ " + line.text))
                .font(.callout).foregroundStyle(.red)
                .textSelection(.enabled)
                .padding(.leading, 12)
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
                VStack(alignment: .leading, spacing: 2) {
                    UserImagesRow(sessionID: sessionID, refs: line.images, leading: 12,
                                  accessibilityText: "agent 发来的图片，点开看大图",
                                  onOpen: onOpenImage)
                    if !line.text.isEmpty {
                        Text(linkified(line.text))
                            .font(.callout).foregroundStyle(.secondary)
                            .textSelection(.enabled)
                            .padding(.leading, 12)
                    }
                }
                .padding(.vertical, 2)
            }
        }
    }
}

/// 权限请求那一行：按钮内联。
///
/// confirm 走 `permission{allow|deny|allow_always}`，choice 走
/// `answer{choice}` —— 两条不同的上行帧，别指望一个按钮打两处。
struct PermissionRowView: View {
    let request: PermissionRequest
    let answered: Bool
    var onDecide: (PermissionDecision) -> Void
    var onChoose: (Int) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(request.isChoice ? "❓" : "⚠")
                VStack(alignment: .leading, spacing: 2) {
                    if !request.isChoice, !request.tool.isEmpty {
                        Text("需要授权：\(request.tool)").font(.callout.weight(.semibold))
                    }
                    Text(linkified(request.prompt))
                        .font(.callout)
                        .textSelection(.enabled)
                }
            }
            if answered {
                Text("已答复").font(.caption).foregroundStyle(.secondary)
            } else if request.isChoice {
                // 选项从 1 开始编号，和电话上按 1/2/3 一致。
                ForEach(Array(request.options.enumerated()), id: \.offset) { index, option in
                    Button("\(index + 1). \(option)") { onChoose(index + 1) }
                        .buttonStyle(.bordered)
                }
            } else {
                HStack(spacing: 8) {
                    Button(PermissionDecision.allow.label) { onDecide(.allow) }
                        .buttonStyle(.borderedProminent)
                    Button(PermissionDecision.deny.label) { onDecide(.deny) }
                        .buttonStyle(.bordered)
                    Button(PermissionDecision.allowAlways.label) { onDecide(.allowAlways) }
                        .buttonStyle(.bordered)
                }
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(answered ? 0.06 : 0.14),
                    in: RoundedRectangle(cornerRadius: 8))
        .padding(.leading, 12)
        .padding(.vertical, 4)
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
                .frame(width: 28, height: 24)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        // 无障碍：VoiceOver 念出来的必须是动作，不是"喇叭图片"。
        .accessibilityLabel(speaking ? "停止朗读" : "朗读这一句")
        .accessibilityHint("用设备本地的语音合成把这行字读出来")
    }
}

/// 「正在说」的那一行（2026-10-20，手机本机识别 / 火山实时字幕）：样子和 `.userInstruction`
/// 那一行一样，说着的时候灰、定稿之后黑。没有小喇叭——这句还没派出去，派出去之后
/// 真正的那一行会带上。
struct LiveCaptionRow: View {
    let bubble: LiveCaption.Bubble

    var body: some View {
        Text(linkified("▶ 你：" + bubble.displayText))
            .font(.body.weight(.semibold))
            .foregroundStyle(bubble.final ? .primary : .secondary)
            .padding(.top, 8)
            .accessibilityLabel(bubble.final ? "你说：\(bubble.text)" : "正在识别：\(bubble.text)")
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
