// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// agent 回复的 Markdown 拆块（2026-11-08）：各种块、链接安全、没收口的代码块、表格、中文。
final class MarkdownBlocksTests: XCTestCase {
    typealias B = MarkdownBlocks.Block

    private func parse(_ s: String) -> [B] { MarkdownBlocks.parseUncached(s) }
    private func plain(_ a: AttributedString) -> String { String(a.characters) }

    private func paragraphText(_ b: B?) -> String? {
        if case .paragraph(let t)? = b { return plain(t) }
        return nil
    }

    // MARK: 纯文字

    func testPlainTextIsOneParagraphWithLineBreaksKept() {
        let blocks = parse("第一句\n第二句")
        XCTAssertTrue(MarkdownBlocks.isPlainParagraph(blocks))
        XCTAssertEqual(paragraphText(blocks.first), "第一句\n第二句")
        XCTAssertTrue(MarkdownBlocks.isPlainParagraph(parse("")))
    }

    func testBlankLinesSplitParagraphs() {
        let blocks = parse("一\n\n二")
        XCTAssertEqual(blocks.count, 2)
        XCTAssertEqual(paragraphText(blocks.last), "二")
    }

    // MARK: 标题 / 分隔线 / 引用

    func testHeadings() {
        let blocks = parse("# 大标题\n### 小标题 ###\n#123 不是标题")
        guard case .heading(1, let h1) = blocks[0], case .heading(3, let h3) = blocks[1] else {
            return XCTFail("\(blocks)")
        }
        XCTAssertEqual(plain(h1), "大标题")
        XCTAssertEqual(plain(h3), "小标题")
        XCTAssertEqual(paragraphText(blocks[2]), "#123 不是标题")
    }

    func testRuleAndQuote() {
        let blocks = parse("上\n\n---\n\n> 引用一\n> **引用二**\n\n下")
        XCTAssertEqual(blocks[1], .rule)
        guard case .quote(let inner) = blocks[2] else { return XCTFail("\(blocks)") }
        XCTAssertEqual(paragraphText(inner.first), "引用一\n引用二")
        XCTAssertEqual(paragraphText(blocks[3]), "下")
    }

    // MARK: 行内

    func testInlineEmphasisAndCode() {
        let blocks = parse("这是**重点**和*斜体*，命令 `ls -la`，~~删掉~~")
        guard case .paragraph(let t) = blocks[0] else { return XCTFail() }
        XCTAssertEqual(plain(t), "这是重点和斜体，命令 ls -la，删掉")
        let strong = t.runs.first { $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true }
        XCTAssertEqual(strong.map { plain(AttributedString(t[$0.range])) }, "重点")
        let code = t.runs.first { $0.inlinePresentationIntent?.contains(.code) == true }
        XCTAssertEqual(code.map { plain(AttributedString(t[$0.range])) }, "ls -la")
    }

    func testUnclosedEmphasisStaysLiteral() {
        // 流式到一半：星号原样，不崩。
        XCTAssertEqual(paragraphText(parse("**还没写完").first), "**还没写完")
        XCTAssertEqual(paragraphText(parse("`半截代码").first), "`半截代码")
    }

    func testSnakeCaseIsNotItalic() {
        XCTAssertEqual(paragraphText(parse("改了 voice_gateway_main 和 a_b_c").first),
                       "改了 voice_gateway_main 和 a_b_c")
    }

    // MARK: 链接安全

    private func links(_ s: String) -> [(String, String)] {
        guard case .paragraph(let t) = parse(s)[0] else { return [] }
        return t.runs.compactMap { run in
            run.link.map { (plain(AttributedString(t[run.range])), $0.absoluteString) }
        }
    }

    func testMarkdownLinkIsKept() {
        let found = links("看[文档](https://a.com/doc)。")
        XCTAssertEqual(found.map(\.0), ["文档"])
        XCTAssertEqual(found.map(\.1), ["https://a.com/doc"])
    }

    func testUnsafeLinksAreDropped() {
        XCTAssertTrue(links("[点我](javascript:alert(1))").isEmpty)
        XCTAssertTrue(links("[文件](file:///etc/passwd)").isEmpty)
        XCTAssertTrue(links("[相对](README.md)").isEmpty)
        XCTAssertTrue(links("<mailto:a@b.com>").isEmpty)
        // 字还在，只是不是链接。
        XCTAssertEqual(paragraphText(parse("[点我](javascript:alert(1))").first), "点我")
    }

    func testBareURLStillLinkedAlongsideMarkdown() {
        let found = links("**看**这里https://a.com/x，还有[b](https://b.org)")
        XCTAssertEqual(found.map(\.1), ["https://a.com/x", "https://b.org"])
        XCTAssertEqual(found.first?.0, "https://a.com/x")
    }

    func testImageBecomesLinkToImage() {
        let found = links("![截图](https://a.com/x.png)")
        XCTAssertEqual(found.map(\.0), ["截图"])
        XCTAssertEqual(found.map(\.1), ["https://a.com/x.png"])
    }

    // MARK: 代码块

    func testFencedCodeKeepsContentVerbatim() {
        let src = "前\n```swift\nlet a = **b**\n    缩进  保留\n```\n后"
        let blocks = parse(src)
        XCTAssertEqual(blocks.count, 3)
        XCTAssertEqual(blocks[1], .code(language: "swift", text: "let a = **b**\n    缩进  保留"))
        XCTAssertEqual(paragraphText(blocks[2]), "后")
    }

    func testUnclosedFenceRunsToEnd() {
        let blocks = parse("说明：\n```bash\nls\n# 不是标题\n- 不是列表")
        XCTAssertEqual(blocks.count, 2)
        XCTAssertEqual(blocks[1], .code(language: "bash", text: "ls\n# 不是标题\n- 不是列表"))
        // 只有开口那一行（流式刚到）：空代码块，不崩。
        XCTAssertEqual(parse("```")[0], .code(language: "", text: ""))
    }

    func testTildeFenceAndLongerFence() {
        XCTAssertEqual(parse("~~~\n```\n~~~")[0], .code(language: "", text: "```"))
        XCTAssertEqual(parse("````\n```\n````")[0], .code(language: "", text: "```"))
    }

    // MARK: 列表

    private func list(_ b: B) -> (Bool, [MarkdownBlocks.ListItem])? {
        if case .list(let o, let items) = b { return (o, items) }
        return nil
    }

    func testBulletAndNumberedLists() {
        let blocks = parse("步骤：\n1. 装依赖\n1. 跑测试\n1. 提交\n\n- 甲\n* 乙")
        XCTAssertEqual(paragraphText(blocks[0]), "步骤：")
        guard let (ordered, items) = list(blocks[1]) else { return XCTFail("\(blocks)") }
        XCTAssertTrue(ordered)
        XCTAssertEqual(items.map(\.marker), ["1.", "2.", "3."])
        XCTAssertEqual(paragraphText(items[1].blocks.first), "跑测试")
        guard let (o2, bullets) = list(blocks[2]) else { return XCTFail("\(blocks)") }
        XCTAssertFalse(o2)
        XCTAssertEqual(bullets.map(\.marker), ["•", "•"])
    }

    func testOrderedListKeepsStartNumber() {
        guard let (_, items) = list(parse("3. 丙\n4. 丁")[0]) else { return XCTFail() }
        XCTAssertEqual(items.map(\.marker), ["3.", "4."])
    }

    func testNestedLists() {
        let src = "- 外一\n  - 内一\n  - 内二\n    1. 更深\n- 外二\n1. 新的有序列表"
        let blocks = parse(src)
        XCTAssertEqual(blocks.count, 2)
        guard let (_, outer) = list(blocks[0]) else { return XCTFail("\(blocks)") }
        XCTAssertEqual(outer.count, 2)
        XCTAssertEqual(paragraphText(outer[0].blocks[0]), "外一")
        guard let (_, inner) = list(outer[0].blocks[1]) else { return XCTFail("\(outer)") }
        XCTAssertEqual(inner.count, 2)
        guard let (deepOrdered, deep) = list(inner[1].blocks[1]) else { return XCTFail("\(inner)") }
        XCTAssertTrue(deepOrdered)
        XCTAssertEqual(paragraphText(deep[0].blocks[0]), "更深")
        XCTAssertNotNil(list(blocks[1]))
    }

    func testNestedUnderNumberWithTwoSpaces() {
        // agent 常这么写：「1. 」下面只缩两格。
        guard let (_, items) = list(parse("1. 第一步\n  - 细节\n2. 第二步")[0]) else { return XCTFail() }
        XCTAssertEqual(items.count, 2)
        XCTAssertNotNil(list(items[0].blocks[1]))
    }

    func testCodeBlockInsideListItem() {
        let src = "1. 运行：\n   ```bash\n   make test\n   ```\n2. 看结果"
        guard let (_, items) = list(parse(src)[0]) else { return XCTFail() }
        XCTAssertEqual(items.count, 2)
        XCTAssertEqual(items[0].blocks[1], .code(language: "bash", text: "make test"))
    }

    func testTaskListAndNotALists() {
        guard let (_, items) = list(parse("- [ ] 待办\n- [x] 完成")[0]) else { return XCTFail() }
        XCTAssertEqual(items.map(\.marker), ["☐", "☑"])
        XCTAssertEqual(paragraphText(items[0].blocks[0]), "待办")
        XCTAssertTrue(MarkdownBlocks.isPlainParagraph(parse("-1 度，1.5 倍，*强调*")))
        XCTAssertEqual(parse("* * *"), [.rule])
    }

    // MARK: 表格

    func testTable() {
        let src = "| 文件 | 行数 | 说明 |\n|:---|---:|:-:|\n| a.swift | 10 | **新** |\n| b | 2 |\n\n后"
        let blocks = parse(src)
        guard case .table(let table) = blocks[0] else { return XCTFail("\(blocks)") }
        XCTAssertEqual(table.header.map(plain), ["文件", "行数", "说明"])
        XCTAssertEqual(table.alignments, [.leading, .trailing, .center])
        XCTAssertEqual(table.rows.count, 2)
        XCTAssertEqual(table.rows[0].map(plain), ["a.swift", "10", "新"])
        XCTAssertEqual(table.rows[1].map(plain), ["b", "2", ""])  // 缺的格子补空
        XCTAssertEqual(paragraphText(blocks[1]), "后")
    }

    func testTableCellPipesInCodeAndEscaped() {
        XCTAssertEqual(MarkdownBlocks.splitRow("| `a|b` | c\\|d |"), ["`a|b`", "c|d"])
    }

    func testHeaderWithoutDelimiterIsParagraph() {
        // 流式：分隔行还没到。
        XCTAssertTrue(MarkdownBlocks.isPlainParagraph(parse("| a | b |")))
        // 格数对不上也不是表。
        guard case .paragraph = parse("| a | b |\n|---|")[0] else { return XCTFail() }
    }

    // MARK: 中文 / 纯文字 / 缓存

    func testCJKAroundMarkdown() {
        let blocks = parse("## 总结\n改好了：**三个文件**，见https://a.com/pr/1。")
        guard case .heading(2, let h) = blocks[0] else { return XCTFail() }
        XCTAssertEqual(plain(h), "总结")
        XCTAssertEqual(paragraphText(blocks[1]), "改好了：三个文件，见https://a.com/pr/1。")
        XCTAssertEqual(links("改好了：**三个文件**，见https://a.com/pr/1。").map(\.1),
                       ["https://a.com/pr/1"])
    }

    func testPlainTextForSpeechDropsMarkers() {
        let text = "# 标题\n- **甲**\n- 乙\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        XCTAssertEqual(MarkdownBlocks.plainText(text), "标题\n• 甲\n• 乙\na，b\n1，2")
    }

    func testCachedParseMatchesUncached() {
        let text = "- a\n- b\n```\nx\n```"
        XCTAssertEqual(MarkdownBlocks.parse(text), parse(text))
        XCTAssertEqual(MarkdownBlocks.parse(text), MarkdownBlocks.parse(text))
    }

    func testGarbageDoesNotCrash() {
        for s in ["|", "||", "|-|", "> ", ">", "- ", "1.", "#", "```~~~", "\\", "[](", "***", "- [ ]",
                  "  \n\t\n", "| a |\n|", "1) x\n   \n   y", String(repeating: "> ", count: 50) + "深"] {
            _ = parse(s)
            _ = MarkdownBlocks.plainText(s)
        }
    }
}

extension MarkdownBlocksTests {
    func testURLWithMarkdownPunctuationIsNotMangled() {
        let found = links("**注意** https://a.com/a_b_c/*x*?q=1&r=2 完")
        XCTAssertEqual(found.map(\.0), ["https://a.com/a_b_c/*x*?q=1&r=2"])
        XCTAssertEqual(paragraphText(parse("**注意** https://a.com/a_b_c/*x*?q=1&r=2 完").first),
                       "注意 https://a.com/a_b_c/*x*?q=1&r=2 完")
    }

    func testURLInsideInlineCodeStaysCode() {
        guard case .paragraph(let t) = parse("跑 `curl https://a.com/x` 看看")[0] else { return XCTFail() }
        XCTAssertEqual(plain(t), "跑 curl https://a.com/x 看看")
        // 整段都还是行内代码（里面的网址照样可点，所以会多切出一个带链接的 run）。
        let code = t.runs.filter { $0.inlinePresentationIntent?.contains(.code) == true }
            .map { plain(AttributedString(t[$0.range])) }.joined()
        XCTAssertEqual(code, "curl https://a.com/x")
    }
}
