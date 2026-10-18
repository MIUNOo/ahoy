// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 文件改动展示（2026-10-02）：协议解码、transcript 里的合并规则、排版纯函数。
final class FileDiffTests: XCTestCase {
    private func event(_ seq: Int, _ kind: String, _ payload: [String: JSONValue]) -> TranscriptEvent {
        TranscriptEvent(sessionID: "s1", seq: seq, event: [
            "kind": .string(kind), "ts": .string("t"), "payload": .object(payload),
        ])
    }

    private func row(_ k: String, _ o: Int?, _ n: Int?, _ s: String) -> JSONValue {
        .array([.string(k), o.map { .number(Double($0)) } ?? .null,
                n.map { .number(Double($0)) } ?? .null, .string(s)])
    }

    private var summaryPayload: [String: JSONValue] {
        [
            "diff_id": .string("d1"), "tool_use_id": .string("tu1"), "tool": .string("Edit"),
            "path": .string("Sources/Shared/Audio/AudioIO.swift"), "name": .string("AudioIO.swift"),
            "dir": .string("Sources/Shared/Audio/"), "change": .string("modified"),
            "added": .number(12), "removed": .number(3), "sensitive": .bool(false),
            "preview": .array([
                row("@", 411, 411, ""), row(" ", 412, 412, "func repair() {"),
                row("-", 413, nil, "    rebuildEngine()"), row("+", nil, 413, "    guard !inCall else {"),
            ]),
            "preview_more": .number(9), "has_full": .bool(true),
        ]
    }

    // ── 解码 ──────────────────────────────────────────

    func testRowDecodesTheFourTuple() throws {
        XCTAssertEqual(DiffRow(json: row("-", 413, nil, "x")),
                       DiffRow(kind: .removed, oldNo: 413, newNo: nil, text: "x"))
        XCTAssertEqual(DiffRow(json: row("@", 1, 1, "cell 2"))?.kind, .hunk)
        XCTAssertNil(DiffRow(json: .array([.string("?"), .null, .null, .string("")])))
        XCTAssertNil(DiffRow(json: .string("+ x")))
    }

    func testSummaryDecodes() {
        let s = FileDiffSummary(json: summaryPayload)
        XCTAssertEqual(s.name, "AudioIO.swift")
        XCTAssertEqual(s.dir, "Sources/Shared/Audio/")
        XCTAssertEqual(s.preview.count, 4)
        XCTAssertEqual(s.previewMore, 9)
        XCTAssertTrue(s.hasPreview && s.hasFull)
        XCTAssertNil(s.note)
        XCTAssertEqual(DiffText.counts(added: s.added, removed: s.removed), "+12 −3")
    }

    func testSensitiveSummaryOnlySaysHowManyLines() {
        var p = summaryPayload
        p["sensitive"] = .bool(true)
        p["preview"] = .array([])
        p["has_full"] = .bool(false)
        let s = FileDiffSummary(json: p)
        XCTAssertFalse(s.hasPreview)
        XCTAssertEqual(s.note, "改了 15 行，内容已隐藏")
    }

    func testBinaryAndHugeHaveNotes() {
        var p = summaryPayload
        p["binary"] = .bool(true)
        XCTAssertEqual(FileDiffSummary(json: p).note, "二进制文件")
        p["binary"] = .bool(false)
        p["too_large"] = .bool(true)
        p["size_after"] = .number(0)
        XCTAssertEqual(FileDiffSummary(json: p).note, "文件太大，没有逐行对比")
    }

    func testChangeSummaryDecodes() {
        let c = ChangeSummary(json: [
            "files": .array([
                .object(["diff_id": .string("n1"), "path": .string("a.py"), "name": .string("a.py"),
                         "added": .number(3), "removed": .number(1), "edits": .number(2),
                         "has_full": .bool(true)]),
                .object(["diff_id": .string("n2"), "path": .string(".env"), "name": .string(".env"),
                         "added": .number(1), "removed": .number(0), "sensitive": .bool(true)]),
            ]),
            "added": .number(4), "removed": .number(1),
        ])
        XCTAssertEqual(c.headline, "本次改了 2 个文件")
        XCTAssertEqual(c.files[0].edits, 2)
        XCTAssertEqual(c.files[1].note, "改了 1 行，内容已隐藏")
        XCTAssertFalse(c.files[1].hasFull)
    }

    func testDiffFrameDecodes() {
        let loaded = ServerFrame.decode(
            #"{"type":"diff","diff_id":"d1","session_id":"s1","path":"a/b.py","name":"b.py","dir":"a/","added":1,"removed":1,"truncated":true,"omitted_rows":20,"rows":[["@",3,3,""],["-",3,null,"old"],["+",null,3,"新的一行"]]}"#
        )
        guard case .diff(let id, .loaded(let detail))? = loaded else {
            return XCTFail("应该解成 loaded：\(String(describing: loaded))")
        }
        XCTAssertEqual(id, "d1")
        XCTAssertEqual(detail.rows.count, 3)
        XCTAssertTrue(detail.truncated)
        XCTAssertEqual(detail.omittedRows, 20)
        XCTAssertEqual(detail.maxColumns, 8)  // 「新的一行」四个全角字
        XCTAssertEqual(detail.numberDigits, 2)

        let failed = ServerFrame.decode(#"{"type":"diff","diff_id":"gone","error":"这份改动的详情已经不在了"}"#)
        XCTAssertEqual(failed, .diff(id: "gone", load: .failed("这份改动的详情已经不在了")))
    }

    func testDiffFetchFrameEncodes() throws {
        XCTAssertEqual(try ClientFrame.diffFetch(diffID: "d1", sessionID: "s1").jsonString(),
                       #"{"diff_id":"d1","session_id":"s1","type":"diff_fetch"}"#)
        XCTAssertEqual(try ClientFrame.diffFetch(diffID: "d1", sessionID: nil).jsonString(),
                       #"{"diff_id":"d1","type":"diff_fetch"}"#)
    }

    // ── transcript 里怎么摆 ───────────────────────────

    func testDiffReplacesItsToolUseLineAndSwallowsTheSuccessResult() throws {
        let r = TerminalRenderer()
        let use = try XCTUnwrap(r.line(for: event(5, "tool_use", [
            "tool_use_id": .string("tu1"), "name": .string("Edit"),
            "input": .object(["file_path": .string("/p/AudioIO.swift")]),
        ])))
        XCTAssertEqual(use.style, .toolUse)
        let diff = try XCTUnwrap(r.line(for: event(6, "file_diff", summaryPayload)))
        XCTAssertEqual(diff.style, .fileDiff)
        XCTAssertEqual(diff.replaces, 5)
        XCTAssertEqual(diff.diff?.diffID, "d1")
        // 「文件已更新」那一行不再单画
        XCTAssertNil(r.line(for: event(7, "tool_result", [
            "tool_use_id": .string("tu1"), "is_error": .bool(false), "content": .string("updated"),
        ])))
    }

    func testFailedEditsStillShowTheirError() throws {
        let r = TerminalRenderer()
        _ = r.line(for: event(1, "tool_use", ["tool_use_id": .string("tu9"), "name": .string("Edit")]))
        let result = try XCTUnwrap(r.line(for: event(2, "tool_result", [
            "tool_use_id": .string("tu9"), "is_error": .bool(true), "content": .string("not found"),
        ])))
        XCTAssertEqual(result.style, .toolResult(isError: true))
    }

    func testDiffWithoutItsToolUseIsAppended() throws {
        // 重连时 tool_use 在上一批、或者老 transcript 没有它：照样画，只是不顶替
        let r = TerminalRenderer()
        let diff = try XCTUnwrap(r.line(for: event(6, "file_diff", summaryPayload)))
        XCTAssertNil(diff.replaces)
    }

    func testChangeSummaryLine() throws {
        let r = TerminalRenderer()
        let line = try XCTUnwrap(r.line(for: event(9, "change_summary", [
            "files": .array([.object(["diff_id": .string("n1"), "path": .string("a.py")])]),
        ])))
        XCTAssertEqual(line.style, .changeSummary)
        XCTAssertEqual(line.changes?.files.count, 1)
        XCTAssertNil(r.line(for: event(10, "change_summary", ["files": .array([])])))
    }

    // ── Bash 改的文件（2026-10-03）─────────────────────

    private func bashPayload(_ extra: [String: JSONValue]) -> [String: JSONValue] {
        var p: [String: JSONValue] = [
            "diff_id": .string("b1d"), "tool_use_id": .null, "via_tool_use_id": .string("bash1"),
            "tool": .string("Bash"), "path": .string("hello_world.txt"),
            "name": .string("hello_world.txt"), "dir": .string(""), "change": .string("deleted"),
            "added": .number(0), "removed": .number(12), "sensitive": .bool(false),
            "preview": .array([row("@", 1, nil, ""), row("-", 1, nil, "hello")]),
            "preview_more": .number(11), "has_full": .bool(true), "size_before": .number(80),
        ]
        for (k, v) in extra { p[k] = v }
        return p
    }

    func testBashDeleteDecodesWithTagAndNoNote() {
        let s = FileDiffSummary(json: bashPayload([:]))
        XCTAssertEqual(s.change, "deleted")
        XCTAssertEqual(s.toolUseID, "")
        XCTAssertEqual(s.viaToolUseID, "bash1")
        XCTAssertNil(s.note)
        XCTAssertEqual(DiffText.tag(change: s.change), "已删除")
        XCTAssertEqual(s.title, "hello_world.txt")
        XCTAssertTrue(s.hasPreview)
        XCTAssertEqual(DiffText.action(change: s.change), "删除")
    }

    func testDeleteWithoutContentSaysHowBigItWas() {
        let s = FileDiffSummary(json: bashPayload([
            "content_unavailable": .bool(true), "removed": .number(0),
            "preview": .array([]), "has_full": .bool(false), "size_before": .number(12),
        ]))
        XCTAssertEqual(s.note, "已删除（12 字节）")
        XCTAssertFalse(s.hasPreview)
    }

    func testSensitiveDeleteHidesContent() {
        let s = FileDiffSummary(json: bashPayload([
            "name": .string(".env"), "sensitive": .bool(true), "removed": .number(2),
            "preview": .array([]), "has_full": .bool(false),
        ]))
        XCTAssertEqual(s.note, "已删除 2 行，内容已隐藏")
    }

    func testRenameShowsOldAndNewName() {
        let s = FileDiffSummary(json: bashPayload([
            "change": .string("renamed"), "path": .string("src/new.py"), "name": .string("new.py"),
            "old_path": .string("src/old.py"), "removed": .number(0),
            "preview": .array([]), "has_full": .bool(false),
        ]))
        XCTAssertEqual(s.title, "old.py → new.py")
        XCTAssertEqual(s.note, "重命名，内容没变")
    }

    func testEmptyNewFileSaysSo() {
        let s = FileDiffSummary(json: bashPayload([
            "change": .string("created"), "path": .string("myfile"), "name": .string("myfile"),
            "removed": .number(0), "added": .number(0), "empty": .bool(true),
            "preview": .array([]), "has_full": .bool(false),
        ]))
        XCTAssertEqual(s.note, "新建（空文件）")
    }

    func testNewFileWithContentShowsCounts() {
        let s = FileDiffSummary(json: bashPayload([
            "change": .string("created"), "path": .string("myfile"), "name": .string("myfile"),
            "removed": .number(0), "added": .number(2),
        ]))
        XCTAssertNil(s.note)
    }

    func testBulkLine() {
        let s = FileDiffSummary(json: bashPayload([
            "change": .string("bulk"), "path": .string(""), "name": .string("120 个文件"),
            "count": .number(120), "removed": .number(0), "preview": .array([]),
            "has_full": .bool(false),
            "counts": .object(["created": .number(118), "deleted": .number(2)]),
            "samples": .array([.string("a.txt"), .string("b.txt")]),
        ]))
        let bulk = try? XCTUnwrap(s.bulk)
        XCTAssertEqual(s.title, "这一步改动了 120 个文件")
        XCTAssertEqual(s.note, "没有逐个列出")
        XCTAssertEqual(bulk?.breakdown, "新建 118 · 删除 2")
        XCTAssertEqual(bulk?.more, 118)
        XCTAssertTrue(s.hasPreview)  // 展开是文件清单
    }

    func testBashDiffKeepsTheCommandLineAndItsOutput() throws {
        let r = TerminalRenderer()
        _ = r.line(for: event(1, "tool_use", [
            "tool_use_id": .string("bash1"), "name": .string("Bash"),
            "input": .object(["command": .string("rm hello_world.txt")]),
        ]))
        let result = try XCTUnwrap(r.line(for: event(2, "tool_result", [
            "tool_use_id": .string("bash1"), "is_error": .bool(false), "content": .string(""),
        ])))
        XCTAssertEqual(result.style, .toolResult(isError: false))
        let diff = try XCTUnwrap(r.line(for: event(3, "file_diff", bashPayload([:]))))
        XCTAssertNil(diff.replaces)  // Bash 那一行还在
    }

    func testSummaryCountsUnlistedFiles() throws {
        let r = TerminalRenderer()
        let line = try XCTUnwrap(r.line(for: event(9, "change_summary", [
            "files": .array([.object([
                "diff_id": .string("n1"), "path": .string("a.txt"), "change": .string("deleted"),
                "removed": .number(3),
            ])]),
            "unlisted": .number(40),
        ])))
        XCTAssertEqual(line.changes?.headline, "本次改了 41 个文件")
        XCTAssertEqual(line.changes?.unlistedNote, "另有 40 个文件的改动没有逐个列出")
        XCTAssertEqual(line.changes?.files.first?.note, nil)
        // 只有没列出的也要有这一行
        XCTAssertNotNil(r.line(for: event(10, "change_summary", [
            "files": .array([]), "unlisted": .number(500),
        ])))
    }

    // ── 排版 ──────────────────────────────────────────

    func testSingleColumnShowsOldNumberOnlyForRemovedLines() {
        let removed = DiffLayout.parts(DiffRow(kind: .removed, oldNo: 413, newNo: nil, text: "x"), mode: .single)
        let added = DiffLayout.parts(DiffRow(kind: .added, oldNo: nil, newNo: 414, text: "y"), mode: .single)
        let context = DiffLayout.parts(DiffRow(kind: .context, oldNo: 400, newNo: 412, text: "z"), mode: .single)
        XCTAssertEqual([removed.primary, added.primary, context.primary], ["413", "414", "412"])
        XCTAssertNil(context.secondary)
        XCTAssertEqual([removed.sign, added.sign, context.sign], ["−", "+", " "])
    }

    func testDoubleColumnShowsBoth() {
        let context = DiffLayout.parts(DiffRow(kind: .context, oldNo: 400, newNo: 412, text: "z"), mode: .double)
        XCTAssertEqual(context.primary, "400")
        XCTAssertEqual(context.secondary, "412")
        let added = DiffLayout.parts(DiffRow(kind: .added, oldNo: nil, newNo: 414, text: "y"), mode: .double)
        XCTAssertNil(added.primary)
        XCTAssertEqual(added.secondary, "414")
    }

    func testContinuationLinesNeverRepeatTheLineNumber() {
        let parts = DiffLayout.parts(DiffRow(kind: .added, oldNo: nil, newNo: 88, text: "a very long line"),
                                     mode: .double)
        XCTAssertEqual(DiffLayout.gutter(for: parts, visualLine: 0).0, nil)
        XCTAssertEqual(DiffLayout.gutter(for: parts, visualLine: 0).1, "88")
        for line in 1...3 {
            let gutter = DiffLayout.gutter(for: parts, visualLine: line)
            XCTAssertNil(gutter.0)
            XCTAssertNil(gutter.1)
        }
    }

    func testIndentIsKeptForHangingWrapButCapped() {
        let shallow = DiffLayout.parts(DiffRow(kind: .context, oldNo: 1, newNo: 1, text: "    return x"), mode: .single)
        XCTAssertEqual(shallow.indent, "    ")
        XCTAssertEqual(shallow.body, "return x")

        let deep = DiffLayout.parts(DiffRow(kind: .context, oldNo: 1, newNo: 1,
                                            text: String(repeating: " ", count: 20) + "x"), mode: .single)
        XCTAssertEqual(deep.indent.count, DiffLayout.maxHangingIndent)
        // 超出封顶的缩进留在正文里，不吞掉
        XCTAssertEqual(deep.body, String(repeating: " ", count: 12) + "x")
    }

    func testTabsExpandToTheNextStop() {
        XCTAssertEqual(DiffLayout.expandTabs("\tx"), "    x")
        XCTAssertEqual(DiffLayout.expandTabs("ab\tx"), "ab  x")
        let parts = DiffLayout.parts(DiffRow(kind: .context, oldNo: 1, newNo: 1, text: "\t\tdeep"), mode: .single)
        XCTAssertEqual(parts.indent, "        ")
        XCTAssertEqual(parts.body, "deep")
    }

    func testWideCharactersCountAsTwoColumns() {
        XCTAssertEqual(DiffLayout.displayWidth("abc"), 3)
        XCTAssertEqual(DiffLayout.displayWidth("通话中"), 6)
        XCTAssertEqual(DiffLayout.displayWidth("a，b"), 4)
    }

    func testHunkLabels() {
        XCTAssertEqual(DiffLayout.hunkLabel(DiffRow(kind: .hunk, oldNo: 118, newNo: 120, text: "")), "⋯ 第 120 行 ⋯")
        XCTAssertEqual(DiffLayout.hunkLabel(DiffRow(kind: .hunk, oldNo: nil, newNo: nil, text: "cell 3")), "⋯ cell 3 ⋯")
    }

    func testNumberColumnsAndModes() {
        let rows = [DiffRow(kind: .context, oldNo: 9, newNo: 9, text: ""),
                    DiffRow(kind: .added, oldNo: nil, newNo: 1203, text: "")]
        XCTAssertEqual(DiffLayout.numberDigits(rows), 4)
        XCTAssertEqual(DiffLayout.numberDigits([]), 2)
        XCTAssertEqual(DiffLayout.numberMode(forWidth: 390), .single)
        XCTAssertEqual(DiffLayout.numberMode(forWidth: 900), .double)
    }

    func testAccessibilityDoesNotRelyOnColour() {
        XCTAssertEqual(DiffLayout.accessibilityLabel(DiffRow(kind: .removed, oldNo: 3, newNo: nil, text: "x")),
                       "删除，原第 3 行：x")
        XCTAssertEqual(DiffLayout.accessibilityLabel(DiffRow(kind: .added, oldNo: nil, newNo: 4, text: "y")),
                       "新增，第 4 行：y")
    }

    func testSplitPath() {
        XCTAssertEqual(DiffLayout.splitPath("Sources/Shared/AudioIO.swift").dir, "Sources/Shared/")
        XCTAssertEqual(DiffLayout.splitPath("Sources/Shared/AudioIO.swift").name, "AudioIO.swift")
        XCTAssertEqual(DiffLayout.splitPath("README.md").dir, "")
    }
}
