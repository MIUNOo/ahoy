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
    @State private var expanded = false

    var body: some View {
        switch line.style {
        case .userInstruction:
            Text("▶ 你：\(line.text)")
                .font(.body.weight(.semibold))
                .padding(.top, 8)
        case .assistantText:
            Text(line.text)
                .font(.body)
                .textSelection(.enabled)
                .padding(.leading, 12)
        case .toolUse:
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("·").foregroundStyle(.secondary)
                Text(line.toolName).font(.system(.callout, design: .monospaced).weight(.medium))
                Text(line.text).font(.system(.caption, design: .monospaced))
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
                        Text(line.text).font(.system(.caption, design: .monospaced))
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
                    Text(line.detail)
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
            Text("✖ \(line.text)")
                .font(.callout).foregroundStyle(.red)
                .padding(.leading, 12)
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
                    Text(request.prompt)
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
