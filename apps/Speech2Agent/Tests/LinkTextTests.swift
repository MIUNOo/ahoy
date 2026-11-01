// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// transcript 里的网址变链接（2026-11-01）：识别范围、中文紧贴、多个、没有。
final class LinkTextTests: XCTestCase {
    private func found(_ text: String) -> [String] {
        LinkText.matches(in: text).map { String(text[$0.range]) }
    }

    func testNoURLsMeansNoMatches() {
        XCTAssertEqual(found("把 README 里的安装步骤改成 macOS 的"), [])
        XCTAssertEqual(found(""), [])
        XCTAssertEqual(LinkText.attributed("没有网址").runs.count, 1)
    }

    func testChineseFullStopIsNotSwallowed() {
        let text = "看这里https://a.com/x。"
        XCTAssertEqual(found(text), ["https://a.com/x"])
        XCTAssertEqual(LinkText.matches(in: text).first?.url.absoluteString, "https://a.com/x")
    }

    func testAdjacentChineseCharactersAreCutOff() {
        XCTAssertEqual(found("看这里https://a.com/x看看"), ["https://a.com/x"])
        XCTAssertEqual(found("链接：https://a.com/x，还有https://b.org/y）"),
                       ["https://a.com/x", "https://b.org/y"])
        XCTAssertEqual(found("看https://example.com/a?b=c！"), ["https://example.com/a?b=c"])
    }

    func testMultipleURLsInOrder() {
        let text = "先看 https://a.com/1 再看 http://127.0.0.1:8080/x?a=1&b=2#f 最后 www.b.com"
        XCTAssertEqual(found(text), ["https://a.com/1", "http://127.0.0.1:8080/x?a=1&b=2#f", "www.b.com"])
        XCTAssertEqual(LinkText.matches(in: text).last?.url.absoluteString, "http://www.b.com")
    }

    func testFileNamesAndNonWebSchemesAreNotLinks() {
        XCTAssertEqual(found("改了 README.md 和 setup.py"), [])
        XCTAssertEqual(found("ws://host:1/x 和 x@y.com"), [])
    }

    func testTruncatedSummaryURLIsNotALink() {
        XCTAssertEqual(found("https://a.com/very/long/pa…"), [])
    }

    func testAttributedStringCarriesLinkOnlyOnTheURL() {
        let attributed = LinkText.attributed("看这里https://a.com/x。")
        let linked = attributed.runs.filter { $0.link != nil }
        XCTAssertEqual(linked.count, 1)
        XCTAssertEqual(String(attributed[linked[0].range].characters), "https://a.com/x")
        XCTAssertEqual(linked[0].link, URL(string: "https://a.com/x"))
        // 原文一个字不少（念的时候用的是原文，这里也不该改字）。
        XCTAssertEqual(String(attributed.characters), "看这里https://a.com/x。")
    }

    func testRepeatedCallsAreStable() {
        // 第二次走缓存，结果必须一样。
        let text = "见 https://a.com/x 。"
        XCTAssertEqual(found(text), found(text))
        XCTAssertEqual(found(text), ["https://a.com/x"])
    }
}
