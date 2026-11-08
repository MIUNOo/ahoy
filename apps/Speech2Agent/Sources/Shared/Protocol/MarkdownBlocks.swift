// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// agent 回复里的 Markdown 拆成一块一块（2026-11-08，`docs/2026-11-08-Markdown显示.md`）。
///
/// **为什么要有它**：agent（Claude Code 之类）回话天然带 Markdown——`**重点**`、
/// 列表、```代码块```、表格。以前原样显示，手机上满屏星号和竖线。现在 agent 那一行
/// 按 Markdown 排版；「▶ 你：…」（你说的话）和工具行不动。
///
/// **块级自己切，行内交给 Foundation**：
/// - 块（标题 / 段落 / 列表 / 引用 / 代码块 / 表格 / 分隔线）是这里一个按行走的小解析器。
///   没用 `AttributedString(markdown:, .full)` + `presentationIntent`：它把段落里的单个换行
///   折成空格（CommonMark 的 soft break），而 agent 写中文时一行一句是常态，折掉就糊成一坨；
///   它也不好控制「流式到一半」的样子。自己切，规则全在下面这几十行里，单测钉得住。
/// - 行内（粗体 / 斜体 / 行内代码 / 删除线 / 链接）用 Foundation 的
///   `AttributedString(markdown:, .inlineOnlyPreservingWhitespace)`，结果带
///   `inlinePresentationIntent` 和 `.link`，SwiftUI `Text` 自己认得。不加依赖。
///
/// **流式 / 半截 Markdown 的约定**：
/// - 没收口的 ``` 一直算代码到结尾（CommonMark 本来就这么规定）——不会因为后半截还没来
///   而把整段代码当正文排、等收口了再跳回去。
/// - 没收口的 `**粗` 原样显示星号，收口后才变粗。Foundation 解析失败就退回纯文本，不会崩。
/// - 表格要等分隔行（`|---|`）到了才成表；之前那一行先当普通段落。
///
/// **链接安全**：Markdown 链接 `[字](url)` 只放行 http / https，`javascript:`、`file:`、
/// 相对路径（`README.md`）一律去掉链接、只留字。裸网址照旧走 `LinkText`（同一套规则）。
///
/// **缓存**：和 `LinkText` 一样按整段字符串记一份（`NSCache`）——transcript 每来一条事件
/// 整列重画，同一段话只解析一次。
///
/// 纯 Foundation，编进单测 bundle；上色和排版在 `MarkdownView`（视图层）。
enum MarkdownBlocks {
    enum Block: Equatable {
        /// 1...6。
        case heading(level: Int, text: AttributedString)
        case paragraph(AttributedString)
        /// `language` 是 ``` 后面那个词（可能为空）。代码原样，不做行内解析。
        case code(language: String, text: String)
        case list(ordered: Bool, items: [ListItem])
        case quote([Block])
        case rule
        case table(Table)
    }

    struct ListItem: Equatable {
        /// 已经排好的记号：「•」「3.」「☐」「☑」。
        var marker: String
        /// 一项里可以再有段落、子列表、代码块。
        var blocks: [Block]
    }

    struct Table: Equatable {
        enum Alignment: Equatable { case leading, center, trailing }
        var header: [AttributedString]
        var alignments: [Alignment]
        /// 每行补齐 / 截到和表头一样多的格子。
        var rows: [[AttributedString]]
    }

    /// 整段 → 块。走缓存。
    static func parse(_ text: String) -> [Block] {
        if let cached = cache.object(forKey: text as NSString) { return cached.blocks }
        let blocks = parseUncached(text)
        cache.setObject(Box(blocks), forKey: text as NSString)
        return blocks
    }

    /// 只是一段纯文字（没有任何块级语法）——视图走老路，长得和以前一模一样。
    static func isPlainParagraph(_ blocks: [Block]) -> Bool {
        if blocks.isEmpty { return true }
        if blocks.count == 1, case .paragraph = blocks[0] { return true }
        return false
    }

    static func parseUncached(_ text: String) -> [Block] {
        let normalized = text.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\t", with: "    ")
        let lines = normalized.components(separatedBy: "\n")
        return parseBlocks(lines[...])
    }

    // MARK: - 块级

    private static func parseBlocks(_ lines: ArraySlice<String>) -> [Block] {
        var blocks: [Block] = []
        var i = lines.startIndex
        var paragraph: [String] = []

        func flushParagraph() {
            guard !paragraph.isEmpty else { return }
            blocks.append(.paragraph(inline(paragraph.joined(separator: "\n"))))
            paragraph.removeAll()
        }

        while i < lines.endIndex {
            let line = lines[i]
            let trimmed = line.trimmingCharacters(in: .whitespaces)

            if trimmed.isEmpty {
                flushParagraph()
                i += 1
                continue
            }

            // 代码块：``` / ~~~，收口要同一种字符、不短于开口。没收口就到结尾。
            if let fence = fenceOpen(line) {
                flushParagraph()
                var body: [String] = []
                var j = i + 1
                while j < lines.endIndex {
                    if isFenceClose(lines[j], fence: fence) { break }
                    body.append(stripIndent(lines[j], upTo: fence.indent))
                    j += 1
                }
                blocks.append(.code(language: fence.info, text: body.joined(separator: "\n")))
                i = min(j + 1, lines.endIndex)
                continue
            }

            if let heading = headingMatch(trimmed), indentOf(line) < 4 {
                flushParagraph()
                blocks.append(.heading(level: heading.level, text: inline(heading.text)))
                i += 1
                continue
            }

            if isRule(trimmed), indentOf(line) < 4 {
                flushParagraph()
                blocks.append(.rule)
                i += 1
                continue
            }

            if trimmed.hasPrefix(">"), indentOf(line) < 4 {
                flushParagraph()
                var inner: [String] = []
                var j = i
                while j < lines.endIndex {
                    let t = lines[j].trimmingCharacters(in: .whitespaces)
                    if t.hasPrefix(">") {
                        var rest = t.dropFirst()
                        if rest.hasPrefix(" ") { rest = rest.dropFirst() }
                        inner.append(String(rest))
                    } else if !t.isEmpty, !inner.isEmpty, !startsBlock(lines[j]) {
                        inner.append(t)  // 懒续行：引用里一段话的后半句没写 >
                    } else {
                        break
                    }
                    j += 1
                }
                blocks.append(.quote(parseBlocks(inner[...])))
                i = j
                continue
            }

            // 表格：这一行带 |，下一行是 |---|---| 分隔行。
            if line.contains("|"), i + 1 < lines.endIndex,
               let alignments = delimiterRow(lines[i + 1]) {
                let header = splitRow(line)
                // GFM：表头格数要和分隔行一样（不一样就不是表，照段落排）。
                if header.count == alignments.count {
                    flushParagraph()
                    let columns = max(header.count, 1)
                    var rows: [[AttributedString]] = []
                    var j = i + 2
                    while j < lines.endIndex {
                        let t = lines[j].trimmingCharacters(in: .whitespaces)
                        if t.isEmpty || !t.contains("|") { break }
                        rows.append(pad(splitRow(lines[j]), to: columns).map(inline))
                        j += 1
                    }
                    blocks.append(.table(Table(
                        header: pad(header, to: columns).map(inline),
                        alignments: Array(pad(alignments, to: columns, filler: .leading)),
                        rows: rows)))
                    i = j
                    continue
                }
            }

            if let first = listItemMatch(line) {
                // 段落中间冒出「1. 」也算列表开头——agent 常在一句引子后面不空行就列。
                flushParagraph()
                let (block, next) = parseList(lines, from: i, first: first)
                blocks.append(block)
                i = next
                continue
            }

            paragraph.append(stripTrailingBreak(String(line.drop(while: { $0 == " " }))))
            i += 1
        }
        flushParagraph()
        return blocks
    }

    /// 从 `from` 开始收一整个列表（同为有序 / 无序的连续若干项），返回列表块和下一行。
    private static func parseList(_ lines: ArraySlice<String>, from start: Int,
                                  first: ListMatch) -> (Block, Int) {
        var items: [ListItem] = []
        var i = start
        var number = first.number ?? 1

        while i < lines.endIndex, let item = listItemMatch(lines[i]),
              item.ordered == first.ordered, item.indent <= first.indent + 1 {
            var body: [String] = [item.content]
            var j = i + 1
            var sawBlank = false
            while j < lines.endIndex {
                let line = lines[j]
                let trimmed = line.trimmingCharacters(in: .whitespaces)
                if trimmed.isEmpty {
                    sawBlank = true
                    body.append("")
                    j += 1
                    continue
                }
                let indent = indentOf(line)
                if indent > item.indent {
                    // 缩进比记号深：属于这一项（子列表、续段、代码块）。宽松一点——
                    // 「1. 」下面只缩两格的子列表也认（agent 常这么写）。
                    body.append(stripIndent(line, upTo: min(indent, item.contentIndent)))
                    sawBlank = false
                    j += 1
                    continue
                }
                if !sawBlank, listItemMatch(line) == nil, !startsBlock(line) {
                    body.append(trimmed)  // 懒续行
                    j += 1
                    continue
                }
                break
            }
            // 尾巴上的空行不算这一项的（不然最后一项会多一段空白）。
            while body.last?.isEmpty == true { body.removeLast() }

            let marker: String
            if let checked = item.task {
                marker = checked ? "☑" : "☐"
                body[0] = String(body[0].dropFirst(3).drop(while: { $0 == " " }))
            } else if first.ordered {
                marker = "\(number)."
            } else {
                marker = "•"
            }
            number += 1
            items.append(ListItem(marker: marker, blocks: parseBlocks(body[...])))
            i = j
            // 项和项之间隔着空行也还是同一个列表；隔着别的东西就结束。
        }
        return (.list(ordered: first.ordered, items: items), i)
    }

    private struct ListMatch: Equatable {
        var indent: Int
        var ordered: Bool
        var number: Int?
        /// 正文从第几列开始（子内容去缩进用）。
        var contentIndent: Int
        var content: String
        /// `- [ ]` / `- [x]` 任务项。
        var task: Bool?
    }

    private static func listItemMatch(_ line: String) -> ListMatch? {
        let indent = indentOf(line)
        let rest = line.dropFirst(indent)
        guard let firstChar = rest.first else { return nil }
        var markerLength = 0
        var ordered = false
        var number: Int?
        if "-*+".contains(firstChar) {
            markerLength = 1
        } else if firstChar.isASCII, firstChar.isNumber {
            let digits = rest.prefix(while: { $0.isASCII && $0.isNumber })
            guard digits.count <= 9 else { return nil }
            let after = rest.dropFirst(digits.count)
            guard let delimiter = after.first, delimiter == "." || delimiter == ")" else { return nil }
            markerLength = digits.count + 1
            ordered = true
            number = Int(digits)
        } else {
            return nil
        }
        let afterMarker = rest.dropFirst(markerLength)
        // 记号后面必须是空格（`-1`、`1.5`、`*强调*` 都不是列表），或者整行就一个记号。
        guard afterMarker.isEmpty || afterMarker.first == " " else { return nil }
        let spaces = afterMarker.prefix(while: { $0 == " " }).count
        let content = String(afterMarker.dropFirst(spaces))
        // `* * *` / `- - -` 是分隔线不是列表。
        if !ordered, isRule(String(rest).trimmingCharacters(in: .whitespaces)) { return nil }
        var task: Bool?
        if !ordered {
            if content.hasPrefix("[ ] ") || content == "[ ]" { task = false }
            if content.lowercased().hasPrefix("[x] ") || content.lowercased() == "[x]" { task = true }
        }
        return ListMatch(indent: indent, ordered: ordered, number: number,
                         contentIndent: indent + markerLength + min(max(spaces, 1), 4),
                         content: content, task: task)
    }

    private struct Fence { var char: Character; var length: Int; var indent: Int; var info: String }

    private static func fenceOpen(_ line: String) -> Fence? {
        let indent = indentOf(line)
        guard indent < 4 else { return nil }
        let rest = line.dropFirst(indent)
        guard let c = rest.first, c == "`" || c == "~" else { return nil }
        let run = rest.prefix(while: { $0 == c }).count
        guard run >= 3 else { return nil }
        let info = rest.dropFirst(run).trimmingCharacters(in: .whitespaces)
        if c == "`", info.contains("`") { return nil }  // ```x``` 是行内代码
        let language = info.split(separator: " ").first.map(String.init) ?? ""
        return Fence(char: c, length: run, indent: indent, info: language)
    }

    private static func isFenceClose(_ line: String, fence: Fence) -> Bool {
        let t = line.trimmingCharacters(in: .whitespaces)
        guard indentOf(line) < 4, t.first == fence.char else { return false }
        let run = t.prefix(while: { $0 == fence.char }).count
        return run >= fence.length && run == t.count
    }

    private static func headingMatch(_ trimmed: String) -> (level: Int, text: String)? {
        let hashes = trimmed.prefix(while: { $0 == "#" }).count
        guard (1...6).contains(hashes) else { return nil }
        let rest = trimmed.dropFirst(hashes)
        guard rest.isEmpty || rest.first == " " else { return nil }  // `#123` 不是标题
        var text = rest.trimmingCharacters(in: .whitespaces)
        // 结尾那串可选的 `###` 去掉。
        if let range = text.range(of: #"\s+#+$"#, options: .regularExpression) {
            text.removeSubrange(range)
        } else if text.allSatisfy({ $0 == "#" }) {
            text = ""
        }
        return (hashes, text)
    }

    private static func isRule(_ trimmed: String) -> Bool {
        let chars = trimmed.filter { $0 != " " }
        guard chars.count >= 3, let c = chars.first, "-*_".contains(c) else { return false }
        return chars.allSatisfy { $0 == c }
    }

    /// 这一行自己就是另一种块的开头（打断懒续行用）。
    private static func startsBlock(_ line: String) -> Bool {
        let t = line.trimmingCharacters(in: .whitespaces)
        return fenceOpen(line) != nil || headingMatch(t) != nil || isRule(t)
            || t.hasPrefix(">") || listItemMatch(line) != nil
    }

    // MARK: - 表格

    private static func delimiterRow(_ line: String) -> [Table.Alignment]? {
        let t = line.trimmingCharacters(in: .whitespaces)
        guard t.contains("-") else { return nil }
        let cells = splitRow(line)
        // 只有一列时必须有竖线（不然 `---` 就是分隔线 / setext）。
        guard !cells.isEmpty, cells.count > 1 || t.contains("|") else { return nil }
        var out: [Table.Alignment] = []
        for cell in cells {
            let c = cell.trimmingCharacters(in: .whitespaces)
            guard !c.isEmpty else { return nil }
            let left = c.hasPrefix(":"), right = c.hasSuffix(":")
            let dashes = c.drop(while: { $0 == ":" }).reversed().drop(while: { $0 == ":" })
            guard !dashes.isEmpty, dashes.allSatisfy({ $0 == "-" }) else { return nil }
            out.append(left && right ? .center : right ? .trailing : .leading)
        }
        return out
    }

    /// `| a | b |` → ["a", "b"]。`\|` 和反引号里的 `|` 不切。
    static func splitRow(_ line: String) -> [String] {
        var t = line.trimmingCharacters(in: .whitespaces)
        if t.hasPrefix("|") { t.removeFirst() }
        if t.hasSuffix("|"), !t.hasSuffix("\\|") { t.removeLast() }
        var cells: [String] = []
        var current = ""
        var inCode = false
        var escaped = false
        for c in t {
            if escaped {
                current.append(c == "|" ? "|" : "\\\(c)")
                escaped = false
                continue
            }
            if c == "\\" { escaped = true; continue }
            if c == "`" { inCode.toggle() }
            if c == "|", !inCode {
                cells.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            } else {
                current.append(c)
            }
        }
        if escaped { current.append("\\") }
        cells.append(current.trimmingCharacters(in: .whitespaces))
        return cells
    }

    private static func pad<T>(_ cells: [T], to count: Int, filler: T) -> [T] {
        if cells.count >= count { return Array(cells.prefix(count)) }
        return cells + Array(repeating: filler, count: count - cells.count)
    }

    private static func pad(_ cells: [String], to count: Int) -> [String] {
        pad(cells, to: count, filler: "")
    }

    // MARK: - 行内

    private static let inlineOptions = AttributedString.MarkdownParsingOptions(
        allowsExtendedAttributes: false,
        interpretedSyntax: .inlineOnlyPreservingWhitespace,
        failurePolicy: .returnPartiallyParsedIfPossible)

    /// 行内 Markdown → 富文本：不安全的链接去掉、图片变成指向图片的链接（只留 alt 字）、
    /// 裸网址补上链接（`LinkText` 同一套规则）。
    static func inline(_ source: String) -> AttributedString {
        // 快速路径：一个行内记号都没有，就是原文 + 裸网址。
        let markers: Set<Character> = ["*", "_", "`", "[", "<", "\\", "~", "&", "!"]
        guard source.contains(where: { markers.contains($0) }) else {
            return LinkText.attributed(source)
        }
        guard var result = try? AttributedString(markdown: protectBareURLs(source),
                                                  options: inlineOptions) else {
            return LinkText.attributed(source)
        }
        for run in result.runs {
            if let url = run.link {
                if !isSafe(url) { result[run.range].link = nil }
            } else if let image = run.imageURL {
                result[run.range].imageURL = nil
                if isSafe(image) { result[run.range].link = image }
            }
        }
        autolink(&result)
        return result
    }

    /// 裸网址先改写成显式链接 `[字](<url>)` 再交给 Foundation。
    ///
    /// 为什么：Foundation 的解析器带 GFM 的「扩展自动链接」，它认网址时会把紧贴的汉字、
    /// 甚至后面的 `[b](https://b.org)` 整个吞进去（实测：`见https://a.com/x，还有[b](…)`
    /// 整串成了一个链接，`[b](…)` 原样露在字里）。这里用 `LinkText` 的规则（遇汉字截断、
    /// 只要 http/https）先把边界定死，Foundation 就不会再越界。
    /// 行内代码里的、已经是 `[..](..)` / `<..>` 一部分的不动。
    static func protectBareURLs(_ source: String) -> String {
        let matches = LinkText.matches(in: source)
        guard !matches.isEmpty else { return source }
        // 反引号之间（行内代码）的位置不改写。
        var codeRanges: [Range<String.Index>] = []
        var open: String.Index?
        var i = source.startIndex
        while i < source.endIndex {
            if source[i] == "`" {
                if let start = open { codeRanges.append(start..<i); open = nil } else { open = i }
            }
            i = source.index(after: i)
        }
        var out = ""
        var cursor = source.startIndex
        for match in matches {
            let r = match.range
            guard r.lowerBound >= cursor else { continue }
            if codeRanges.contains(where: { $0.contains(r.lowerBound) }) { continue }
            if r.lowerBound > source.startIndex {
                let before = source[source.index(before: r.lowerBound)]
                if "([<".contains(before) { continue }  // 已经是链接目标 / 链接字 / <自动链接>
            }
            let escaped = source[r].map { c -> String in
                c.isASCII && (c.isPunctuation || c.isSymbol) ? "\\\(c)" : String(c)
            }.joined()
            let dest = match.url.absoluteString
            guard !dest.contains(">"), !dest.contains("<") else { continue }
            out += source[cursor..<r.lowerBound]
            out += "[\(escaped)](<\(dest)>)"
            cursor = r.upperBound
        }
        out += source[cursor...]
        return out
    }

    static func isSafe(_ url: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https" else {
            return false
        }
        return url.host != nil
    }

    /// 解析后的字里还没成链接的裸网址补上（`[字](url)` 已经是链接的那段不碰）。
    private static func autolink(_ text: inout AttributedString) {
        let plain = String(text.characters)
        for match in LinkText.matches(in: plain) {
            let lowerOffset = plain.distance(from: plain.startIndex, to: match.range.lowerBound)
            let upperOffset = plain.distance(from: plain.startIndex, to: match.range.upperBound)
            let lower = text.characters.index(text.startIndex, offsetBy: lowerOffset)
            let upper = text.characters.index(text.startIndex, offsetBy: upperOffset)
            let range = lower..<upper
            if text[range].runs.contains(where: { $0.link != nil }) { continue }
            text[range].link = match.url
        }
    }

    // MARK: - 小工具

    private static func indentOf(_ line: String) -> Int {
        line.prefix(while: { $0 == " " }).count
    }

    private static func stripIndent(_ line: String, upTo count: Int) -> String {
        let n = min(indentOf(line), count)
        return String(line.dropFirst(n))
    }

    /// 行尾的两个空格 / 反斜杠（硬换行记号）去掉——我们本来就按行换行。
    private static func stripTrailingBreak(_ line: String) -> String {
        var s = line
        while s.hasSuffix(" ") { s.removeLast() }
        if s.hasSuffix("\\"), !s.hasSuffix("\\\\") { s.removeLast() }
        return s
    }

    // MARK: - 纯文字（给小喇叭念）

    /// 去掉 Markdown 记号的纯文字：念出来不该有「星号星号」。代码块照念（是 agent 说的内容）。
    static func plainText(_ text: String) -> String {
        plainText(parse(text))
    }

    static func plainText(_ blocks: [Block]) -> String {
        blocks.map(plainText).joined(separator: "\n")
    }

    private static func plainText(_ block: Block) -> String {
        switch block {
        case .heading(_, let t), .paragraph(let t): return String(t.characters)
        case .code(_, let t): return t
        case .list(_, let items):
            return items.map { $0.marker + " " + plainText($0.blocks) }.joined(separator: "\n")
        case .quote(let inner): return plainText(inner)
        case .rule: return ""
        case .table(let table):
            return ([table.header] + table.rows)
                .map { $0.map { String($0.characters) }.joined(separator: "，") }
                .joined(separator: "\n")
        }
    }

    // MARK: - 缓存

    private final class Box {
        let blocks: [Block]
        init(_ blocks: [Block]) { self.blocks = blocks }
    }

    private static let cache: NSCache<NSString, Box> = {
        let cache = NSCache<NSString, Box>()
        cache.countLimit = 1000
        return cache
    }()
}
