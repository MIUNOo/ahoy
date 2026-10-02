import Foundation

// 文件改动的 diff（2026-10-02）。
//
// 服务端（`task_server/diffs.py`）在工具执行前后各读一次文件，算出带真实行号的
// diff。transcript 里两种事件：
//
// - `file_diff`：一次改动的**摘要**——文件名、`+/−`、十几行预览。会话页上画成
//   一个默认折叠的行，点一下原地展开预览。
// - `change_summary`：一轮任务结束时按文件合并的净改动，挂在回合结束那行下面。
//
// 完整 diff 不随 transcript 走，全屏页打开时发 `diff_fetch` 按需取（回帧 `diff`）。
//
// 一行 diff 在线上是四元数组 `[kind, old_no, new_no, text]`，见 `DiffRow`。

/// diff 里的一行。
struct DiffRow: Equatable, Hashable, Sendable {
    enum Kind: Equatable, Hashable, Sendable {
        case context, added, removed
        /// hunk 分隔：`oldNo/newNo` 是这一段的起始行号，`text` 是标签（notebook 是「cell 3」）。
        case hunk
    }

    var kind: Kind
    var oldNo: Int?
    var newNo: Int?
    var text: String

    init(kind: Kind, oldNo: Int?, newNo: Int?, text: String) {
        self.kind = kind
        self.oldNo = oldNo
        self.newNo = newNo
        self.text = text
    }

    /// `[kind, old_no, new_no, text]`。形状不对返回 nil（那一行不画，不整帧作废）。
    init?(json: JSONValue) {
        guard let parts = json.arrayValue, parts.count >= 4,
              let mark = parts[0].stringValue else { return nil }
        switch mark {
        case " ": kind = .context
        case "+": kind = .added
        case "-": kind = .removed
        case "@": kind = .hunk
        default: return nil
        }
        oldNo = parts[1].intValue
        newNo = parts[2].intValue
        text = parts[3].stringValue ?? ""
    }

    static func rows(_ json: JSONValue?) -> [DiffRow] {
        (json?.arrayValue ?? []).compactMap(DiffRow.init(json:))
    }

    /// 行首那个符号。**不能只靠颜色区分增删**（色弱、强光下看手机），所以
    /// `+` / `−` 一直留着。减号用 U+2212，和加号一样宽，比连字符好认。
    var sign: String {
        switch kind {
        case .added: return "+"
        case .removed: return "−"
        case .context, .hunk: return " "
        }
    }
}

/// 一次改动的摘要（`file_diff` 事件的 payload）。
struct FileDiffSummary: Equatable, Sendable {
    var diffID: String
    var toolUseID: String
    var tool: String
    var path: String
    var name: String
    var dir: String
    /// created / modified / deleted
    var change: String
    var added: Int
    var removed: Int
    var sensitive: Bool
    var binary: Bool
    var tooLarge: Bool
    var truncated: Bool
    var notebook: Bool
    var cells: [String]
    var preview: [DiffRow]
    var previewMore: Int
    var hasFull: Bool
    var sizeBefore: Int
    var sizeAfter: Int

    init(json p: [String: JSONValue]) {
        diffID = p["diff_id"]?.stringValue ?? ""
        toolUseID = p["tool_use_id"]?.stringValue ?? ""
        tool = p["tool"]?.stringValue ?? ""
        path = p["path"]?.stringValue ?? ""
        let fallbackName = path.split(separator: "/").last.map(String.init) ?? path
        name = p["name"]?.stringValue ?? fallbackName
        dir = p["dir"]?.stringValue ?? ""
        change = p["change"]?.stringValue ?? "modified"
        added = p["added"]?.intValue ?? 0
        removed = p["removed"]?.intValue ?? 0
        sensitive = p["sensitive"]?.boolValue ?? false
        binary = p["binary"]?.boolValue ?? false
        tooLarge = p["too_large"]?.boolValue ?? false
        truncated = p["truncated"]?.boolValue ?? false
        notebook = p["notebook"]?.boolValue ?? false
        cells = (p["cells"]?.arrayValue ?? []).compactMap(\.stringValue)
        preview = DiffRow.rows(p["preview"])
        previewMore = p["preview_more"]?.intValue ?? 0
        hasFull = p["has_full"]?.boolValue ?? false
        sizeBefore = p["size_before"]?.intValue ?? 0
        sizeAfter = p["size_after"]?.intValue ?? 0
    }

    /// 能不能原地展开：有预览才有东西可展开（敏感 / 二进制 / 太大的只有一句说明）。
    var hasPreview: Bool { !preview.isEmpty }

    /// 没有逐行内容时，折叠行右边那句说明。
    var note: String? {
        DiffText.note(sensitive: sensitive, binary: binary, tooLarge: tooLarge,
                      added: added, removed: removed, sizeAfter: sizeAfter)
    }
}

/// 「本次改动」里的一个文件。
struct ChangedFile: Equatable, Sendable, Identifiable {
    var diffID: String
    var path: String
    var name: String
    var dir: String
    var change: String
    var added: Int
    var removed: Int
    var sensitive: Bool
    var binary: Bool
    var tooLarge: Bool
    var hasFull: Bool
    /// 这一轮里改了几次（汇总按文件合并成净改动，次数单独标出来）。
    var edits: Int

    var id: String { diffID.isEmpty ? path : diffID }

    init(json p: [String: JSONValue]) {
        diffID = p["diff_id"]?.stringValue ?? ""
        path = p["path"]?.stringValue ?? ""
        name = p["name"]?.stringValue ?? (path.split(separator: "/").last.map(String.init) ?? path)
        dir = p["dir"]?.stringValue ?? ""
        change = p["change"]?.stringValue ?? "modified"
        added = p["added"]?.intValue ?? 0
        removed = p["removed"]?.intValue ?? 0
        sensitive = p["sensitive"]?.boolValue ?? false
        binary = p["binary"]?.boolValue ?? false
        tooLarge = p["too_large"]?.boolValue ?? false
        hasFull = p["has_full"]?.boolValue ?? false
        edits = p["edits"]?.intValue ?? 1
    }

    var note: String? {
        DiffText.note(sensitive: sensitive, binary: binary, tooLarge: tooLarge,
                      added: added, removed: removed, sizeAfter: 0)
    }
}

/// 一轮任务的净改动（`change_summary` 事件的 payload）。
struct ChangeSummary: Equatable, Sendable {
    var files: [ChangedFile]
    var added: Int
    var removed: Int

    init(json p: [String: JSONValue]) {
        files = (p["files"]?.arrayValue ?? []).compactMap(\.objectValue).map(ChangedFile.init(json:))
        added = p["added"]?.intValue ?? files.reduce(0) { $0 + $1.added }
        removed = p["removed"]?.intValue ?? files.reduce(0) { $0 + $1.removed }
    }

    /// 「本次改了 3 个文件」
    var headline: String { "本次改了 \(files.count) 个文件" }
}

/// 全屏页拿到的完整 diff（`diff` 帧）。
struct FileDiffDetail: Equatable, Sendable {
    var diffID: String
    var sessionID: String
    var path: String
    var name: String
    var dir: String
    var change: String
    var added: Int
    var removed: Int
    var truncated: Bool
    var omittedRows: Int
    var notebook: Bool
    var rows: [DiffRow]
    /// 最宽那一行占几列（不换行模式下定内容宽度用）。解码时算一次，别每帧算。
    var maxColumns: Int
    /// 最大的行号有几位（定行号栏宽度用）。
    var numberDigits: Int

    init(json p: [String: JSONValue]) {
        diffID = p["diff_id"]?.stringValue ?? ""
        sessionID = p["session_id"]?.stringValue ?? ""
        path = p["path"]?.stringValue ?? ""
        name = p["name"]?.stringValue ?? (path.split(separator: "/").last.map(String.init) ?? path)
        dir = p["dir"]?.stringValue ?? ""
        change = p["change"]?.stringValue ?? "modified"
        added = p["added"]?.intValue ?? 0
        removed = p["removed"]?.intValue ?? 0
        truncated = p["truncated"]?.boolValue ?? false
        omittedRows = p["omitted_rows"]?.intValue ?? 0
        notebook = p["notebook"]?.boolValue ?? false
        rows = DiffRow.rows(p["rows"])
        maxColumns = rows.reduce(0) { max($0, DiffLayout.displayWidth(DiffLayout.expandTabs($1.text))) }
        numberDigits = DiffLayout.numberDigits(rows)
    }
}

/// 全屏页取 diff 的状态。
enum DiffLoad: Equatable, Sendable {
    case loading
    case loaded(FileDiffDetail)
    case failed(String)
}

/// 几句固定的话。
enum DiffText {
    /// 「+12 −3」
    static func counts(added: Int, removed: Int) -> String {
        "+\(added) −\(removed)"
    }

    static func note(sensitive: Bool, binary: Bool, tooLarge: Bool,
                     added: Int, removed: Int, sizeAfter: Int) -> String? {
        if sensitive { return "改了 \(added + removed) 行，内容已隐藏" }
        if binary { return "二进制文件" }
        if tooLarge {
            let size = ByteCountFormatter.string(fromByteCount: Int64(sizeAfter), countStyle: .file)
            return sizeAfter > 0 ? "文件太大（\(size)），没有逐行对比" : "文件太大，没有逐行对比"
        }
        return nil
    }

    /// 「… 还有 9 行改动」
    static func more(_ count: Int) -> String { "… 还有 \(count) 行改动" }

    /// 全屏页底部：完整 diff 太长被截断了。
    static func truncated(_ omitted: Int) -> String {
        omitted > 0 ? "… 还有 \(omitted) 行太长没有显示" : "… 后面太长没有显示"
    }
}

// ── 排版（纯函数，有单测）────────────────────────────────

/// diff 一行怎么摆。视图只管照着画，规则都在这里。
///
/// **行号**：手机上用**单栏**——删除行显示旧行号，其余显示新行号。双栏（旧、新
/// 各一列）要多占 5～6 个字宽，竖屏 iPhone 一行只有 40 来个等宽字，代码本身就
/// 挤；而读 diff 时要的是「改完以后在第几行」，被删的那几行看旧行号就够定位。
/// 宽屏（Mac 窗口、横屏）放得下就用双栏，和 git 的习惯一致。
///
/// **软换行**：一行太长时由文字排版自己折行，**续行的行号栏留空**（行号只出现
/// 在逻辑行的第一行）——否则一眼看去像多出了几行。续行和这一行的代码对齐：
/// 前导缩进单独占一格（`indent`），正文在它右边折，于是续行自然缩进到同一层级。
/// 缩进最多保留 `maxHangingIndent` 列，再深的话手机上正文就没地方了。
enum DiffLayout {
    enum NumberMode: Equatable { case single, double }

    /// 一个逻辑行摆出来的样子。
    struct Parts: Equatable {
        /// 行号栏：单栏模式只有 `primary`；双栏 `primary` 是旧、`secondary` 是新。
        /// nil 表示这一栏留空。
        var primary: String?
        var secondary: String?
        var sign: String
        /// 前导缩进（已展开 tab、已封顶），续行会对齐到它后面。
        var indent: String
        /// 缩进之后的正文（超出封顶的那部分缩进留在这里头）。
        var body: String
    }

    static let tabWidth = 4
    static let maxHangingIndent = 8
    /// 宽于这么多点就用双栏行号。
    static let doubleColumnMinWidth: Double = 640

    static func numberMode(forWidth width: Double) -> NumberMode {
        width >= doubleColumnMinWidth ? .double : .single
    }

    static func expandTabs(_ text: String, width: Int = tabWidth) -> String {
        guard text.contains("\t") else { return text }
        var out = ""
        var column = 0
        for ch in text {
            if ch == "\t" {
                let pad = width - column % width
                out += String(repeating: " ", count: pad)
                column += pad
            } else {
                out.append(ch)
                column += charWidth(ch)
            }
        }
        return out
    }

    /// 等宽字体里一个字占几列：中日韩全角字、全角标点、emoji 占两列。
    static func charWidth(_ ch: Character) -> Int {
        guard let scalar = ch.unicodeScalars.first else { return 1 }
        let v = scalar.value
        let wide: Bool =
            (0x1100...0x115F).contains(v) || (0x2E80...0xA4CF).contains(v)
            || (0xAC00...0xD7A3).contains(v) || (0xF900...0xFAFF).contains(v)
            || (0xFE30...0xFE4F).contains(v) || (0xFF00...0xFF60).contains(v)
            || (0xFFE0...0xFFE6).contains(v) || (0x1F300...0x1FAFF).contains(v)
            || (0x20000...0x3FFFD).contains(v)
        return wide ? 2 : 1
    }

    static func displayWidth(_ text: String) -> Int {
        text.reduce(0) { $0 + charWidth($1) }
    }

    /// 最大行号的位数，至少 2 位（行号栏别忽宽忽窄）。
    static func numberDigits(_ rows: [DiffRow]) -> Int {
        let top = rows.reduce(0) { max($0, $1.oldNo ?? 0, $1.newNo ?? 0) }
        return max(2, String(top).count)
    }

    /// 一个逻辑行 → 行号、符号、缩进、正文。hunk 分隔行不走这里（见 `hunkLabel`）。
    static func parts(_ row: DiffRow, mode: NumberMode,
                      maxIndent: Int = maxHangingIndent) -> Parts {
        let text = expandTabs(row.text)
        let leading = text.prefix(while: { $0 == " " }).count
        let kept = min(leading, maxIndent)
        let indent = String(repeating: " ", count: kept)
        let body = String(text.dropFirst(kept))

        let old = row.oldNo.map(String.init)
        let new = row.newNo.map(String.init)
        switch mode {
        case .single:
            let number = row.kind == .removed ? old : new
            return Parts(primary: number, secondary: nil, sign: row.sign, indent: indent, body: body)
        case .double:
            return Parts(primary: old, secondary: new, sign: row.sign, indent: indent, body: body)
        }
    }

    /// 续行的行号栏：**一律留空**。单独写成函数是为了把这条规则钉进单测——
    /// 哪天有人把行号挂到每个视觉行上，测试会先红。
    static func gutter(for parts: Parts, visualLine: Int) -> (String?, String?) {
        visualLine == 0 ? (parts.primary, parts.secondary) : (nil, nil)
    }

    /// hunk 之间的分隔条：「⋯ 第 120 行 ⋯」；notebook 是「⋯ cell 3 ⋯」。
    static func hunkLabel(_ row: DiffRow) -> String {
        if !row.text.isEmpty { return "⋯ \(row.text) ⋯" }
        if let line = row.newNo ?? row.oldNo { return "⋯ 第 \(line) 行 ⋯" }
        return "⋯"
    }

    /// 给读屏的那一句：颜色和符号之外再说一遍这一行是什么。
    static func accessibilityLabel(_ row: DiffRow) -> String {
        switch row.kind {
        case .added: return "新增，第 \(row.newNo ?? 0) 行：\(row.text)"
        case .removed: return "删除，原第 \(row.oldNo ?? 0) 行：\(row.text)"
        case .context: return "第 \(row.newNo ?? 0) 行：\(row.text)"
        case .hunk: return hunkLabel(row)
        }
    }

    /// 文件名和目录拆开：目录灰显、文件名突出（线框里那样）。
    static func splitPath(_ path: String) -> (dir: String, name: String) {
        guard let slash = path.lastIndex(of: "/") else { return ("", path) }
        return (String(path[...slash]), String(path[path.index(after: slash)...]))
    }
}
