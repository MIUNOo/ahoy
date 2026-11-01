// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// transcript 里的网址变成蓝色、可点的链接（2026-11-01）。
///
/// **为什么要有它**：agent 回复里常带链接（文档、PR、报错页），以前全是一坨黑字，
/// 手机上想打开只能长按选中、复制、切到浏览器粘贴。现在识别出来的网址染成链接色，
/// 点一下交给系统默认浏览器（SwiftUI `Text` 遇到 `.link` 属性自己会走 `openURL`）。
///
/// **识别交给 `NSDataDetector(.link)`**，不自己写正则：它认得裸域名（`a.com`、
/// `www.b.com`），又**不会**把 `README.md`、`setup.py` 这种文件名当成网址（实测过）——
/// 自己写正则这两头很难同时顾到，而 transcript 里文件名比网址多得多。
///
/// 在它上面只加了三条收窄：
/// 1. **只要 http/https**（裸域名它给的也是 http）。`mailto:`、`ws://`、`file://` 这类
///    点了要么拉起别的 App、要么根本打不开，终端里的邮箱和 ws 地址多半是配置值，不是让人点的。
/// 2. **遇到中文就截断**：`看这里https://a.com/x看看` 它会把「看看」也吞进网址里
///    （IRI 允许非 ASCII）。中文句子里紧贴着网址写字是常态，网址路径里带裸中文则少见
///    （复制出来的一般是 %E8… 编码过的），两害相权，截在第一个汉字 / 全角标点前。
///    句末的「。」「，」「）」它本来就不吞（也实测过），这条主要管紧贴的汉字。
/// 3. **被截断成「…」的半截网址不要**：工具调用 / 结果折叠行是截到 72 字的摘要，
///    半截网址点开是错页；全文（展开后）里的那一份照样可点。
///
/// **缓存**：transcript 每来一条事件整列都可能重画，一行的字却不会变。按字符串记一份
/// 结果（`NSCache`，内存紧了系统自己清），同一句话只跑一次检测器。
///
/// 纯 Foundation，编进单测 bundle。上色（链接色）是视图层的事，见 `LinkedText`。
enum LinkText {
    struct Match: Equatable {
        /// 在原字符串里的范围（按 `String.Index`，配合 `AttributedString(text)` 用）。
        var range: Range<String.Index>
        var url: URL
    }

    /// 字符串里所有可点的网址，按出现顺序。
    static func matches(in text: String) -> [Match] {
        // 快速路径：连个点都没有的字（大多数中文口语指令）不可能有网址，省一次检测器。
        guard text.contains(".") else { return [] }
        if let cached = cache.object(forKey: text as NSString) { return cached.matches }
        let found = detect(text)
        cache.setObject(Box(found), forKey: text as NSString)
        return found
    }

    /// 带 `.link` 属性的富文本；没有网址时就是原文。颜色不在这里上（Foundation 层没有颜色）。
    static func attributed(_ text: String) -> AttributedString {
        var result = AttributedString(text)
        for match in matches(in: text) {
            // String.Index → AttributedString.Index：同一份字符序列，按 unicode 标量偏移换算。
            guard let lower = AttributedString.Index(match.range.lowerBound, within: result),
                  let upper = AttributedString.Index(match.range.upperBound, within: result)
            else { continue }
            result[lower..<upper].link = match.url
        }
        return result
    }

    // MARK: - 内部

    private final class Box {
        let matches: [Match]
        init(_ matches: [Match]) { self.matches = matches }
    }

    private static let cache: NSCache<NSString, Box> = {
        let cache = NSCache<NSString, Box>()
        cache.countLimit = 2000
        return cache
    }()

    /// `NSDataDetector` 构造不便宜，建一次复用（它本身线程安全）。
    private static let detector = try? NSDataDetector(
        types: NSTextCheckingResult.CheckingType.link.rawValue)

    static func detect(_ text: String) -> [Match] {
        guard let detector else { return [] }
        let ns = text as NSString
        var out: [Match] = []
        for result in detector.matches(in: text, range: NSRange(location: 0, length: ns.length)) {
            guard let range = Range(result.range, in: text) else { continue }
            let trimmed = trimAtCJK(text[range])
            guard !trimmed.isEmpty else { continue }
            let end = text.index(range.lowerBound, offsetBy: trimmed.count)
            // 被 `TerminalRenderer.short` 截过的网址（后面紧跟「…」）是半截，点开是错页，不做链接。
            if end < text.endIndex, text[end] == "…" { continue }
            let raw = String(text[range.lowerBound..<end])
            guard let url = makeURL(raw) else { continue }
            out.append(Match(range: range.lowerBound..<end, url: url))
        }
        return out
    }

    /// 截到第一个汉字 / 全角标点之前（见文件头第 2 条）。
    private static func trimAtCJK(_ s: Substring) -> Substring {
        guard let cut = s.firstIndex(where: isCJK) else { return s }
        return s[s.startIndex..<cut]
    }

    private static func isCJK(_ c: Character) -> Bool {
        c.unicodeScalars.contains { scalar in
            switch scalar.value {
            case 0x3000...0x303F,   // CJK 标点（。、「」…）
                 0x3040...0x30FF,   // 假名
                 0x3400...0x4DBF,   // 扩展 A
                 0x4E00...0x9FFF,   // 基本汉字
                 0xF900...0xFAFF,   // 兼容汉字
                 0xFF00...0xFFEF:   // 全角符号（，！？（））
                return true
            default:
                return false
            }
        }
    }

    /// 只放行 http/https；没写 scheme 的裸域名补 http://（和检测器自己的做法一致）。
    private static func makeURL(_ raw: String) -> URL? {
        let lower = raw.lowercased()
        let candidate: String
        if lower.hasPrefix("http://") || lower.hasPrefix("https://") {
            candidate = raw
        } else if lower.contains("://") || lower.hasPrefix("mailto:") || raw.contains("@") {
            return nil  // ws://、file://、邮箱……不做成链接
        } else {
            candidate = "http://" + raw
        }
        // 截断之后可能有裸中文以外的非 ASCII（极少）；URL(string:) 不认就退回检测器的编码。
        if let url = URL(string: candidate), url.host != nil { return url }
        let encoded = candidate.addingPercentEncoding(withAllowedCharacters: .urlFragmentAllowed
            .union(.urlPathAllowed).union(.urlQueryAllowed).union(CharacterSet(charactersIn: "#%")))
        return encoded.flatMap(URL.init(string:)).flatMap { $0.host != nil ? $0 : nil }
    }
}
