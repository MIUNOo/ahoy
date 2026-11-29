// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
#if os(iOS)
import UIKit
#else
import AppKit
#endif

// 文件改动的三处界面（2026-10-02）：
//
// ```
// ── 折叠 ──────────────────          ── 原地展开 ─────────────────────
// ✎ AudioIO.swift      +12 −3   ▸    ✎ AudioIO.swift      +12 −3   ▾
//                                    ┌─ Sources/Shared/Audio/ ────────┐
//                                    │ 412  func repair() {           │
//                                    │−413    rebuildEngine()         │
//                                    │+413    guard !inCall else {    │
//                                    │ … 还有 9 行改动   [ 全屏查看 ] │
//                                    └────────────────────────────────┘
// ```
//
// Bash 改的文件（2026-10-03）用同一套：删除是红色垃圾桶 +「已删除 −12」，展开全是
// 红底 `−` 行；内容没留住的只说「已删除（12 字节）」；重命名是「旧名 → 新名」；
// 一次改太多是「这一步改动了 N 个文件」，展开是文件清单。
//
// 再加一个全屏代码页（`DiffScreen`）和回合结束下面的「本次改动」（`ChangeSummaryRowView`）。
// 怎么摆（行号、缩进、续行）的规则都在 `DiffLayout` 里，有单测；这里只管画。

/// 联调 / 截图用的后门（只在 DEBUG 包里有）：和 `-autoOpenSession` 同一种做法，
/// 没有手指的场景（模拟器截图、CLI 验收）也能把折叠行展开、把全屏页打开。
///
/// - `-autoExpandDiffs all`（或某个文件名）：这些改动行和「本次改动」默认展开。
/// - `-autoOpenDiff first`（或某个文件名 / diff_id）：进会话后自动打开那一份的全屏页。
enum DiffDebug {
    static func expands(_ name: String) -> Bool {
        #if DEBUG
        guard let value = UserDefaults.standard.string(forKey: "autoExpandDiffs"), !value.isEmpty else {
            return false
        }
        return value == "all" || value == name
        #else
        return false
        #endif
    }

    static var openTarget: String? {
        #if DEBUG
        let value = UserDefaults.standard.string(forKey: "autoOpenDiff") ?? ""
        return value.isEmpty ? nil : value
        #else
        return nil
        #endif
    }
}

/// 点「全屏查看」时要打开的那一份。
struct DiffTarget: Identifiable, Equatable {
    var diffID: String
    var path: String
    var name: String
    var dir: String
    var added: Int
    var removed: Int
    var sessionID: String?
    var change: String = "modified"

    var id: String { diffID }
}

// ── 颜色 ────────────────────────────────────────────────

/// 增删配色。深浅两套分开调过：底色只是淡淡一层，正文一律用主文字色（对比度
/// 在两种模式下都 > 12:1）；行首的 `+` / `−` 和计数用饱和一些的绿 / 红（在各自
/// 底色上 ≥ 4.5:1）。**不只靠颜色**——符号一直在。
enum DiffPalette {
    static let addedBackground = dynamic(light: (0.90, 1.00, 0.93, 1), dark: (0.18, 0.63, 0.26, 0.26))
    static let removedBackground = dynamic(light: (1.00, 0.92, 0.91, 1), dark: (0.97, 0.32, 0.29, 0.26))
    static let addedGutter = dynamic(light: (0.80, 1.00, 0.85, 1), dark: (0.18, 0.63, 0.26, 0.42))
    static let removedGutter = dynamic(light: (1.00, 0.84, 0.83, 1), dark: (0.97, 0.32, 0.29, 0.42))
    static let addedInk = dynamic(light: (0.10, 0.50, 0.22, 1), dark: (0.25, 0.73, 0.31, 1))
    static let removedInk = dynamic(light: (0.81, 0.13, 0.18, 1), dark: (1.00, 0.48, 0.45, 1))
    static let hunkBackground = dynamic(light: (0.87, 0.96, 1.00, 1), dark: (0.22, 0.55, 0.99, 0.16))
    static let gutter = dynamic(light: (0.0, 0.0, 0.0, 0.035), dark: (1.0, 1.0, 1.0, 0.05))

    typealias RGBA = (Double, Double, Double, Double)

    static func dynamic(light: RGBA, dark: RGBA) -> Color {
        #if os(iOS)
        return Color(UIColor { traits in
            let c = traits.userInterfaceStyle == .dark ? dark : light
            return UIColor(red: c.0, green: c.1, blue: c.2, alpha: c.3)
        })
        #else
        return Color(NSColor(name: nil) { appearance in
            let isDark = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            let c = isDark ? dark : light
            return NSColor(srgbRed: c.0, green: c.1, blue: c.2, alpha: c.3)
        })
        #endif
    }
}

/// 等宽字一个字多宽。行号栏、缩进、不换行时的内容宽度都按它算。
enum MonoMetrics {
    static func charWidth(size: CGFloat) -> CGFloat {
        #if os(iOS)
        let font = UIFont.monospacedSystemFont(ofSize: size, weight: .regular)
        #else
        let font = NSFont.monospacedSystemFont(ofSize: size, weight: .regular)
        #endif
        return ceil(("0" as NSString).size(withAttributes: [.font: font]).width * 100) / 100
    }
}

/// 「+12 −3」，加号绿、减号红。
struct DiffCounts: View {
    let added: Int
    let removed: Int
    var font: Font = .caption.monospacedDigit()
    /// 新建 / 删除的文件只有一边有数：「−12」比「+0 −12」干脆。
    var compact: Bool = false

    var body: some View {
        text
            .font(font)
            .accessibilityLabel("新增 \(String(added)) 行，删除 \(String(removed)) 行")
    }

    private var text: Text {
        let plus = Text("+\(String(added))").foregroundColor(DiffPalette.addedInk)
        let minus = Text("−\(String(removed))").foregroundColor(DiffPalette.removedInk)
        if compact && added == 0 && removed > 0 { return minus }
        if compact && removed == 0 && added > 0 { return plus }
        return plus + Text(" ") + minus
    }

    static func isCompact(_ change: String) -> Bool { change == "created" || change == "deleted" }
}

private func changeIcon(change: String, sensitive: Bool) -> String {
    if sensitive && change != "deleted" { return "lock" }
    switch change {
    case "created": return "doc.badge.plus"
    case "deleted": return "trash"
    case "renamed": return "arrow.right.circle"
    case "bulk": return "square.stack.3d.up"
    default: return "pencil"
    }
}

/// 图标颜色：删除用红色（和 `−` 同一个红，深浅两套都调过），别的灰。
private func changeTint(_ change: String) -> Color {
    change == "deleted" ? DiffPalette.removedInk : .secondary
}

/// 计数前面那个小标签（「已删除」「重命名」）。
private struct ChangeTag: View {
    let change: String

    var body: some View {
        if let tag = DiffText.tag(change: change) {
            Text(tag)
                .font(.caption2.weight(.medium))
                .foregroundColor(change == "deleted" ? DiffPalette.removedInk : .secondary)
                .padding(.horizontal, 5)
                .padding(.vertical, 1)
                .background(
                    (change == "deleted" ? DiffPalette.removedBackground : DiffPalette.gutter),
                    in: Capsule()
                )
        }
    }
}

// ── 一行 diff ───────────────────────────────────────────

/// diff 的一个逻辑行。软换行时正文自己折行，续行的行号栏空着（`DiffLayout.gutter`），
/// 正文对齐到缩进之后。
struct DiffLineView: View {
    let row: DiffRow
    let mode: DiffLayout.NumberMode
    let digits: Int
    let wrap: Bool
    let codeSize: CGFloat
    let charWidth: CGFloat
    /// 不换行时每行统一的宽度（底色要铺满整个可滑动的宽度）；软换行时为 nil。
    var rowWidth: CGFloat? = nil

    private var numberWidth: CGFloat { CGFloat(digits) * charWidth * 0.86 + 10 }
    private var gutterWidth: CGFloat {
        (mode == .double ? numberWidth * 2 : numberWidth)
    }

    var body: some View {
        Group {
            if row.kind == .hunk { hunk } else { line }
        }
        .frame(width: rowWidth, alignment: .leading)
        .frame(maxWidth: rowWidth == nil ? .infinity : nil, alignment: .leading)
    }

    private var hunk: some View {
        Text(DiffLayout.hunkLabel(row))
            .font(.system(size: codeSize - 1, design: .monospaced))
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .padding(.leading, gutterWidth + 6)
            .padding(.vertical, 3)
            .frame(maxWidth: rowWidth == nil ? .infinity : nil, alignment: .leading)
            .frame(width: rowWidth, alignment: .leading)
            .background(DiffPalette.hunkBackground)
            .accessibilityLabel(DiffLayout.accessibilityLabel(row))
    }

    private var line: some View {
        let parts = DiffLayout.parts(row, mode: mode)
        let (first, second) = DiffLayout.gutter(for: parts, visualLine: 0)
        return HStack(alignment: .firstTextBaseline, spacing: 0) {
            number(first)
            if mode == .double { number(second) }
            Text(parts.sign)
                .font(.system(size: codeSize, weight: .bold, design: .monospaced))
                .foregroundColor(signColor)
                .frame(width: charWidth * 1.7)
            if wrap {
                HStack(alignment: .firstTextBaseline, spacing: 0) {
                    if !parts.indent.isEmpty {
                        Color.clear.frame(width: CGFloat(parts.indent.count) * charWidth, height: 1)
                    }
                    Text(verbatim: parts.body)
                        .font(.system(size: codeSize, design: .monospaced))
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            } else {
                Text(verbatim: parts.indent + parts.body)
                    .font(.system(size: codeSize, design: .monospaced))
                    .lineLimit(1)
                    .fixedSize()
                Spacer(minLength: 0)
            }
        }
        .padding(.vertical, 1.5)
        .padding(.trailing, 6)
        .background(alignment: .leading) {
            ZStack(alignment: .leading) {
                background
                gutterTint.frame(width: gutterWidth)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(DiffLayout.accessibilityLabel(row))
    }

    private func number(_ text: String?) -> some View {
        Text(verbatim: text ?? "")
            .font(.system(size: codeSize - 2, design: .monospaced))
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .frame(width: numberWidth, alignment: .trailing)
            .padding(.trailing, 0)
    }

    private var signColor: Color {
        switch row.kind {
        case .added: return DiffPalette.addedInk
        case .removed: return DiffPalette.removedInk
        default: return .secondary
        }
    }

    private var background: Color {
        switch row.kind {
        case .added: return DiffPalette.addedBackground
        case .removed: return DiffPalette.removedBackground
        default: return .clear
        }
    }

    private var gutterTint: Color {
        switch row.kind {
        case .added: return DiffPalette.addedGutter
        case .removed: return DiffPalette.removedGutter
        default: return DiffPalette.gutter
        }
    }
}

// ── transcript 里的折叠行 ────────────────────────────────

/// 一次文件改动：默认折叠，点一下原地展开前十几行。
struct FileDiffRowView: View {
    let diff: FileDiffSummary
    var sessionID: String?
    var onOpen: (DiffTarget) -> Void
    @State private var expanded: Bool
    @ScaledMetric(relativeTo: .footnote) private var codeSize: CGFloat = 12.5

    init(diff: FileDiffSummary, sessionID: String?, onOpen: @escaping (DiffTarget) -> Void) {
        self.diff = diff
        self.sessionID = sessionID
        self.onOpen = onOpen
        _expanded = State(initialValue: DiffDebug.expands(diff.name))
    }

    private var expandable: Bool { diff.hasPreview }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Button {
                if expandable { withAnimation(.easeOut(duration: 0.15)) { expanded.toggle() } }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: changeIcon(change: diff.change, sensitive: diff.sensitive))
                        .font(.caption)
                        .foregroundStyle(changeTint(diff.change))
                    Text(verbatim: diff.title)
                        .font(diff.bulk == nil
                              ? .system(.callout, design: .monospaced).weight(.medium)
                              : .callout)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .layoutPriority(1)
                    Spacer(minLength: 8)
                    if let note = diff.note {
                        Text(note).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                    } else {
                        ChangeTag(change: diff.change)
                        DiffCounts(added: diff.added, removed: diff.removed,
                                   compact: DiffCounts.isCompact(diff.change))
                    }
                    if expandable {
                        Image(systemName: expanded ? "chevron.down" : "chevron.right")
                            .font(.caption2).foregroundStyle(.tertiary)
                            .frame(width: 12)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(diff.bulk?.title
                                ?? String(localized: "\(DiffText.action(change: diff.change))文件 \(diff.path)"))
            .accessibilityValue(diff.note ?? String(localized: "新增 \(String(diff.added)) 行，删除 \(String(diff.removed)) 行"))
            .accessibilityHint(expandable ? (expanded ? String(localized: "收起预览") : String(localized: "展开预览")) : "")

            if expanded {
                if let bulk = diff.bulk { bulkList(bulk) } else { preview }
            }
        }
        .padding(.leading, 12)
        .padding(.vertical, 1)
    }

    /// 「这一步改动了 N 个文件」展开：几种各几个，再列几个例子。
    private func bulkList(_ bulk: BulkChange) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if !bulk.breakdown.isEmpty {
                Text(bulk.breakdown).font(.caption).foregroundStyle(.secondary)
            }
            ForEach(bulk.samples, id: \.self) { path in
                Text(verbatim: path)
                    .font(.caption.monospaced())
                    .lineLimit(1)
                    .truncationMode(.head)
            }
            if bulk.more > 0 {
                Text("… 还有 \(bulk.more) 个").font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous).strokeBorder(.quaternary))
    }

    private var preview: some View {
        let charWidth = MonoMetrics.charWidth(size: codeSize)
        let digits = DiffLayout.numberDigits(diff.preview)
        return VStack(alignment: .leading, spacing: 0) {
            Text(verbatim: diff.dir.isEmpty ? diff.path : diff.dir)
                .font(.caption2.monospaced())
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.head)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(DiffPalette.gutter)
            ForEach(Array(diff.preview.enumerated()), id: \.offset) { _, row in
                DiffLineView(row: row, mode: .single, digits: digits, wrap: true,
                             codeSize: codeSize, charWidth: charWidth)
            }
            if diff.previewMore > 0 || diff.hasFull {
                HStack(spacing: 8) {
                    if diff.previewMore > 0 {
                        Text(DiffText.more(diff.previewMore))
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 0)
                    if diff.hasFull {
                        Button {
                            onOpen(DiffTarget(diffID: diff.diffID, path: diff.path, name: diff.name,
                                              dir: diff.dir, added: diff.added,
                                              removed: diff.removed, sessionID: sessionID,
                                              change: diff.change))
                        } label: {
                            Label("全屏查看", systemImage: "arrow.up.left.and.arrow.down.right")
                                .font(.caption)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 6)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous).strokeBorder(.quaternary))
    }
}

/// 回合结束下面那一行：「本次改了 N 个文件 +X −Y ▸」，展开是文件清单。
///
/// 点文件进**全屏页**看它这一轮的净改动——而不是跳回 transcript 里那一行：同一个
/// 文件这一轮可能改了好几次，transcript 里是好几段，汇总要回答的是「最后变成了
/// 什么」；再说那几行可能早滚出屏幕好几屏了。
struct ChangeSummaryRowView: View {
    let changes: ChangeSummary
    var sessionID: String?
    var onOpen: (DiffTarget) -> Void
    @State private var expanded: Bool

    init(changes: ChangeSummary, sessionID: String?, onOpen: @escaping (DiffTarget) -> Void) {
        self.changes = changes
        self.sessionID = sessionID
        self.onOpen = onOpen
        _expanded = State(initialValue: DiffDebug.expands("summary"))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Button {
                withAnimation(.easeOut(duration: 0.15)) { expanded.toggle() }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: "doc.on.doc").font(.caption).foregroundStyle(.secondary)
                    Text(changes.headline).font(.callout)
                    DiffCounts(added: changes.added, removed: changes.removed)
                    Spacer(minLength: 0)
                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                        .font(.caption2).foregroundStyle(.tertiary)
                        .frame(width: 12)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint(expanded ? "收起文件清单" : "展开文件清单")

            if expanded {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(changes.files) { file in
                        fileRow(file)
                        if file.id != changes.files.last?.id { Divider().padding(.leading, 30) }
                    }
                    if let note = changes.unlistedNote {
                        if !changes.files.isEmpty { Divider().padding(.leading, 30) }
                        HStack(spacing: 6) {
                            Image(systemName: "square.stack.3d.up")
                                .font(.caption).foregroundStyle(.secondary).frame(width: 16)
                            Text(note).font(.caption).foregroundStyle(.secondary)
                        }
                        .padding(.horizontal, 8)
                        .padding(.vertical, 6)
                    }
                }
                .padding(.vertical, 2)
                .background(Theme.Fill.card, in: RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
            }
        }
        .padding(.leading, 12)
        .padding(.bottom, 6)
    }

    private func fileRow(_ file: ChangedFile) -> some View {
        Button {
            onOpen(DiffTarget(diffID: file.diffID, path: file.path, name: file.name, dir: file.dir,
                              added: file.added, removed: file.removed, sessionID: sessionID,
                              change: file.change))
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Image(systemName: changeIcon(change: file.change, sensitive: file.sensitive))
                    .font(.caption).foregroundStyle(changeTint(file.change)).frame(width: 16)
                VStack(alignment: .leading, spacing: 1) {
                    Text(verbatim: file.title)
                        .font(.system(.callout, design: .monospaced).weight(.medium))
                        .lineLimit(1).truncationMode(.middle)
                    if !file.dir.isEmpty {
                        Text(verbatim: file.dir)
                            .font(.caption2.monospaced()).foregroundStyle(.secondary)
                            .lineLimit(1).truncationMode(.head)
                    }
                }
                Spacer(minLength: 6)
                VStack(alignment: .trailing, spacing: 1) {
                    if let note = file.note {
                        Text(note).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                    } else {
                        HStack(spacing: 4) {
                            ChangeTag(change: file.change)
                            DiffCounts(added: file.added, removed: file.removed,
                                       compact: DiffCounts.isCompact(file.change))
                        }
                    }
                    if file.edits > 1 {
                        Text("改了 \(file.edits) 次").font(.caption2).foregroundStyle(.tertiary)
                    }
                }
                if file.hasFull {
                    Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.tertiary)
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!file.hasFull)
    }
}

// ── 全屏代码页 ──────────────────────────────────────────

/// 全屏看一次改动的完整 diff。打开时才去取（`AppModel.loadDiff`）。
///
/// 右上角「自动换行」开关：开着（默认）时竖着划就能看完，长行折到下一行、续行
/// 不重复行号；关掉是不换行 + 横向滑动，看缩进对齐时用。状态记在 `@AppStorage`。
struct DiffScreen: View {
    let target: DiffTarget
    @ObservedObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @AppStorage("diffSoftWrap") private var softWrap = true
    #if os(iOS)
    @ScaledMetric(relativeTo: .footnote) private var codeSize: CGFloat = 13
    #else
    @ScaledMetric(relativeTo: .footnote) private var codeSize: CGFloat = 12.5
    #endif
    @State private var copied = false

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                pathBar
                Divider()
                content
            }
            #if os(iOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .navigationTitle(target.name)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                        .keyboardShortcut(.cancelAction)
                }
                ToolbarItem(placement: .principal) {
                    VStack(spacing: 1) {
                        Text(verbatim: target.name)
                            .font(.system(.headline, design: .monospaced))
                            .lineLimit(1).truncationMode(.middle)
                        DiffCounts(added: target.added, removed: target.removed,
                                   compact: DiffCounts.isCompact(target.change))
                    }
                }
                ToolbarItem(placement: .primaryAction) {
                    Toggle(isOn: $softWrap) {
                        Label("自动换行", systemImage: "arrow.turn.down.left")
                    }
                    .toggleStyle(.button)
                    .accessibilityHint(softWrap ? "关掉之后长行不换行，可以左右滑" : "长行折到下一行")
                }
            }
        }
        #if os(macOS)
        .frame(minWidth: 640, idealWidth: 920, minHeight: 480, idealHeight: 720)
        #endif
        .onAppear { model.loadDiff(target.diffID, sessionID: target.sessionID) }
    }

    private var pathBar: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            (Text(verbatim: target.dir).foregroundColor(.secondary)
                + Text(verbatim: target.name).foregroundColor(.primary).bold())
                .font(.footnote.monospaced())
                .lineLimit(2)
                .truncationMode(.head)
                .textSelection(.enabled)
            Spacer(minLength: 4)
            Button {
                copyToPasteboard(target.path)
                copied = true
                Task { try? await Task.sleep(nanoseconds: 1_500_000_000); copied = false }
            } label: {
                Label(copied ? "已复制" : "复制路径", systemImage: copied ? "checkmark" : "doc.on.doc")
                    .font(.caption)
            }
            .buttonStyle(.borderless)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
    }

    @ViewBuilder
    private var content: some View {
        switch model.diffLoads[target.diffID] {
        case .loaded(let detail):
            DiffCodeView(detail: detail, wrap: softWrap, codeSize: codeSize)
        case .failed(let message):
            ContentUnavailableView {
                Label("改动没取到", systemImage: "exclamationmark.triangle")
            } description: {
                Text(message)
            } actions: {
                Button("重试") { model.loadDiff(target.diffID, sessionID: target.sessionID) }
                    .buttonStyle(.bordered)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        case .loading, .none:
            ProgressView("正在取改动…")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func copyToPasteboard(_ text: String) {
        #if os(iOS)
        UIPasteboard.general.string = text
        #else
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        #endif
    }
}

/// 完整 diff 的正文。几千行也不卡：`LazyVStack`，只画屏上那几十行。
struct DiffCodeView: View {
    let detail: FileDiffDetail
    let wrap: Bool
    let codeSize: CGFloat

    var body: some View {
        GeometryReader { geo in
            let charWidth = MonoMetrics.charWidth(size: codeSize)
            let mode = DiffLayout.numberMode(forWidth: Double(geo.size.width))
            if wrap {
                ScrollView(.vertical) {
                    rows(mode: mode, charWidth: charWidth, rowWidth: nil)
                }
            } else {
                let numberWidth = CGFloat(detail.numberDigits) * charWidth * 0.86 + 10
                let gutter = (mode == .double ? numberWidth * 2 : numberWidth) + charWidth * 1.7
                let width = max(geo.size.width, gutter + CGFloat(detail.maxColumns + 2) * charWidth)
                ScrollView([.horizontal, .vertical]) {
                    // 两个方向都能滑的 ScrollView 会把比视口矮的内容居中，钉到左上角。
                    rows(mode: mode, charWidth: charWidth, rowWidth: width)
                        .frame(minHeight: geo.size.height, alignment: .top)
                }
            }
        }
    }

    private func rows(mode: DiffLayout.NumberMode, charWidth: CGFloat, rowWidth: CGFloat?) -> some View {
        LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(detail.rows.indices, id: \.self) { index in
                DiffLineView(row: detail.rows[index], mode: mode, digits: detail.numberDigits,
                             wrap: wrap, codeSize: codeSize, charWidth: charWidth, rowWidth: rowWidth)
            }
            if detail.truncated {
                Text(DiffText.truncated(detail.omittedRows))
                    .font(.caption).foregroundStyle(.secondary)
                    .padding(12)
            }
        }
        .textSelection(.enabled)
        .padding(.bottom, 24)
    }
}
