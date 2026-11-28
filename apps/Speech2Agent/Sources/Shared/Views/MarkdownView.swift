// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// agent 回复按 Markdown 排版（2026-11-08，解析在 `MarkdownBlocks`，有单测）。
///
/// 一块一个视图：标题 / 段落是 `Text`，列表是「记号 + 缩进内容」，引用左边一道竖线，
/// 代码块等宽、浅底、**横向滚动不折行**（终端输出折了行就看不懂了），表格是 `Grid`
/// 放在横向滚动里（列多的表在手机上滑着看，单格最宽 260pt、再长就格内折行）。
///
/// **没有块级语法的纯文字走老路**：就是一个 `Text(linkified(...))`，和改之前一模一样——
/// 大多数短回复根本不带 Markdown，长相不该因为这次改动变。
///
/// 选中复制：每一块各自能选（`.textSelection(.enabled)`）；跨块选不了，这是 SwiftUI
/// `Text` 的限制（见文档「已知边界」）。
struct MarkdownView: View {
    let text: String
    var font: Font = .body

    var body: some View {
        let blocks = MarkdownBlocks.parse(text)
        if MarkdownBlocks.isPlainParagraph(blocks) {
            Text(styled(blocks.first.flatMap(paragraphText) ?? AttributedString(text)))
                .font(font)
                .textSelection(.enabled)
        } else {
            MarkdownBlocksView(blocks: blocks, font: font)
                .textSelection(.enabled)
        }
    }

    private func paragraphText(_ block: MarkdownBlocks.Block) -> AttributedString? {
        if case .paragraph(let t) = block { return t }
        return nil
    }
}

private struct MarkdownBlocksView: View {
    let blocks: [MarkdownBlocks.Block]
    let font: Font

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                MarkdownBlockView(block: block, font: font)
            }
        }
    }
}

private struct MarkdownBlockView: View {
    let block: MarkdownBlocks.Block
    let font: Font

    var body: some View {
        switch block {
        case .heading(let level, let text):
            Text(styled(text))
                .font(headingFont(level))
                .padding(.top, level <= 2 ? 4 : 2)
        case .paragraph(let text):
            Text(styled(text)).font(font)
        case .code(let language, let code):
            CodeBlockView(language: language, code: code)
        case .list(_, let items):
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        marker(item.marker)
                        MarkdownBlocksView(blocks: item.blocks, font: font)
                    }
                }
            }
        case .quote(let inner):
            HStack(alignment: .top, spacing: 8) {
                RoundedRectangle(cornerRadius: 1.5)
                    .fill(.tertiary)
                    .frame(width: 3)
                MarkdownBlocksView(blocks: inner, font: font)
                    .foregroundStyle(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)
        case .rule:
            Divider().padding(.vertical, 2)
        case .table(let table):
            TableBlockView(table: table, font: font)
        }
    }

    /// 列表记号。任务列表的 ☑ / ☐（`MarkdownBlocks` 给的字符）画成 SF Symbol，别的照原样。
    @ViewBuilder
    private func marker(_ text: String) -> some View {
        switch text {
        case "☑":
            Image(systemName: "checkmark.square.fill").font(font).foregroundStyle(.tint)
                .accessibilityLabel("已完成")
        case "☐":
            Image(systemName: "square").font(font).foregroundStyle(.secondary)
                .accessibilityLabel("未完成")
        default:
            Text(text)
                .font(font.monospacedDigit())
                .foregroundStyle(.secondary)
        }
    }

    private func headingFont(_ level: Int) -> Font {
        // transcript 正文是 .body，标题只大一两档：这是聊天记录，不是文章。
        switch level {
        case 1: return .title2.weight(.bold)
        case 2: return .title3.weight(.bold)
        case 3: return .headline
        default: return .subheadline.weight(.bold)
        }
    }
}

private struct CodeBlockView: View {
    let language: String
    let code: String

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            if !language.isEmpty {
                Text(language)
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, Theme.Space.m)
                    .padding(.top, Theme.Space.s)
            }
            ScrollView(.horizontal, showsIndicators: true) {
                Text(styled(LinkText.attributed(code)))
                    .font(.system(.callout, design: .monospaced))
                    .fixedSize(horizontal: true, vertical: true)
                    .padding(.horizontal, 8)
                    .padding(.vertical, language.isEmpty ? 8 : 4)
                    .padding(.bottom, language.isEmpty ? 0 : 4)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Theme.Fill.code, in: RoundedRectangle(cornerRadius: Theme.Radius.small))
    }
}

private struct TableBlockView: View {
    let table: MarkdownBlocks.Table
    let font: Font

    var body: some View {
        ScrollView(.horizontal, showsIndicators: true) {
            Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                GridRow {
                    ForEach(Array(table.header.enumerated()), id: \.offset) { column, cell in
                        cellView(cell, column: column).fontWeight(.semibold)
                    }
                }
                .background(.quaternary.opacity(0.5))
                ForEach(Array(table.rows.enumerated()), id: \.offset) { _, row in
                    Divider().gridCellUnsizedAxes(.horizontal)
                    GridRow {
                        ForEach(Array(row.enumerated()), id: \.offset) { column, cell in
                            cellView(cell, column: column)
                        }
                    }
                }
            }
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(.quaternary))
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .padding(1)
        }
    }

    private func cellView(_ cell: AttributedString, column: Int) -> some View {
        let alignment = column < table.alignments.count ? table.alignments[column] : .leading
        return Text(styled(cell))
            .font(font)
            .multilineTextAlignment(textAlignment(alignment))
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: 260, alignment: frameAlignment(alignment))
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .gridColumnAlignment(gridAlignment(alignment))
    }

    private func textAlignment(_ a: MarkdownBlocks.Table.Alignment) -> TextAlignment {
        switch a { case .leading: .leading; case .center: .center; case .trailing: .trailing }
    }

    private func frameAlignment(_ a: MarkdownBlocks.Table.Alignment) -> Alignment {
        switch a { case .leading: .leading; case .center: .center; case .trailing: .trailing }
    }

    private func gridAlignment(_ a: MarkdownBlocks.Table.Alignment) -> HorizontalAlignment {
        switch a { case .leading: .leading; case .center: .center; case .trailing: .trailing }
    }
}

/// 视图层补的样式：链接蓝（同 `linkified`）、行内代码等宽 + 浅底。
/// 粗体 / 斜体 SwiftUI `Text` 看 `inlinePresentationIntent` 自己会画（中文字体没有斜体，斜体字看不出来）。
private func styled(_ text: AttributedString) -> AttributedString {
    var result = text
    for run in result.runs {
        if run.link != nil {
            result[run.range].foregroundColor = .blue
        }
        if run.inlinePresentationIntent?.contains(.code) == true {
            result[run.range].backgroundColor = Color.secondary.opacity(0.15)
        }
        // 删除线显式画一道：只靠 intent 的话部分系统版本上中文不画线。
        if run.inlinePresentationIntent?.contains(.strikethrough) == true {
            result[run.range].strikethroughStyle = .single
        }
    }
    return result
}
