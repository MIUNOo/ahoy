// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 终端式 transcript 的一行。
///
/// 渲染规则一比一照 `scripts/ws-client.py` 的 `Terminal._transcript`：逐条如实
/// 回放，工具调用一行、工具结果折叠成一行摘要（点开看全文），回合结束带耗时
/// 费用。方案文档「可视化 = 终端」那一节说的「不删不改不总结」，边界就在这里：
/// 折叠的是**显示**，`detail` 里全文一直在。
struct TerminalLine: Identifiable, Equatable {
    enum Style: Equatable {
        case userInstruction
        case assistantText
        case toolUse
        case toolResult(isError: Bool)
        case decision(allow: Bool)
        case turnResult
        case error
        /// 一次文件改动（2026-10-02）：折叠行，点开看预览，再点全屏看完整 diff。
        case fileDiff
        /// 一轮任务的「本次改动」汇总，挂在回合结束那行下面。
        case changeSummary
        /// agent 发给你的图（2026-11-01 下半篇）：一排缩略图挂在 agent 的话下面，`text` 是它附的
        /// 一句说明（可能是空的）。
        case agentImages
    }

    /// seq 就是会话内唯一且递增的号，直接拿来当 id。
    var id: Int
    var style: Style
    /// 折叠后的一行。
    var text: String
    /// 展开后的全文；只有工具结果有，空串表示这一行没什么可展开的。
    var detail: String = ""
    var toolName: String = ""
    var ts: String = ""
    /// `.fileDiff` 的摘要。
    var diff: FileDiffSummary? = nil
    /// `.changeSummary` 的内容。
    var changes: ChangeSummary? = nil
    /// 这一行要**顶替**掉的那一行的 id（同一次工具调用的 tool_use 行）。
    /// 一次 Edit 在终端里原本是「· Edit 路径」+「→ 已更新」两行；有了 diff，
    /// 这两行换成一个「✎ 文件名 +12 −3」，transcript 的节奏不变。
    var replaces: Int? = nil
    /// `.userInstruction` 跟着这句话发出去的图、`.agentImages` agent 发来的图（2026-11-01）：
    /// 只有 id 和尺寸，缩略图按需取。
    var images: [ImageRef] = []

    var isExpandable: Bool { !detail.isEmpty && detail != text }
}

/// 把 transcript 事件流翻成 `TerminalLine`。
///
/// 有状态（要记 tool_use_id → 工具名，好让结果那行认领得出自己是谁的结果），
/// 所以是个类而不是纯函数。
final class TerminalRenderer {
    /// 一行摘要最多这么长。原样照 ws-client 的 `_short(limit=72)`。
    static let summaryLimit = 72

    private var toolNames: [String: String] = [:]
    /// tool_use_id → 那一行 tool_use 的 seq（file_diff 到了要顶替它）。
    private var toolUseSeqs: [String: Int] = [:]
    /// 已经有 diff 的工具调用：它们的「文件已更新」结果行不再单画。
    private var diffed: Set<String> = []

    func reset() {
        toolNames.removeAll()
        toolUseSeqs.removeAll()
        diffed.removeAll()
    }

    /// 一条事件 → 一行；`nil` 表示这条不显示。
    ///
    /// `permission_request` 这个 kind 故意返回 nil：带 `request_id`（也就是
    /// 按钮能打回去的那个）的是单独的 `permission_request` 帧，transcript 里
    /// 这条只是「发生过」的存根。两边都画就会出现两行一模一样、只有一行的
    /// 按钮能按。
    func line(for event: TranscriptEvent) -> TerminalLine? {
        let p = event.payload
        switch event.kind {
        case "user_instruction":
            return TerminalLine(id: event.seq, style: .userInstruction,
                                text: event.text("text"), ts: event.ts,
                                images: ImageRef.list(p["images"]))
        case "assistant_text":
            let text = event.text("text").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { return nil }
            return TerminalLine(id: event.seq, style: .assistantText, text: text, ts: event.ts)
        case "tool_use":
            let name = Self.displayToolName(p["name"]?.stringValue ?? "?")
            if let useID = p["tool_use_id"]?.stringValue {
                toolNames[useID] = name
                toolUseSeqs[useID] = event.seq
            }
            return TerminalLine(id: event.seq, style: .toolUse,
                                text: Self.toolSummary(p["input"]?.objectValue ?? [:]),
                                toolName: name, ts: event.ts)
        case "tool_result":
            let isError = p["is_error"]?.boolValue ?? false
            if let useID = p["tool_use_id"]?.stringValue, diffed.contains(useID), !isError {
                return nil  // diff 那一行已经说了「改成了什么」
            }
            let name = (p["tool_use_id"]?.stringValue).flatMap { toolNames[$0] } ?? ""
            let full = p["content"]?.stringValue ?? ""
            return TerminalLine(id: event.seq,
                                style: .toolResult(isError: p["is_error"]?.boolValue ?? false),
                                text: Self.short(full), detail: full,
                                toolName: name, ts: event.ts)
        case "permission_decision":
            let allow = p["allow"]?.boolValue ?? false
            return TerminalLine(id: event.seq, style: .decision(allow: allow),
                                text: allow ? String(localized: "已放行") : String(localized: "已拒绝"), ts: event.ts)
        case "result":
            let seconds = (p["duration_ms"]?.doubleValue ?? 0) / 1000
            var text = String(format: String(localized: "回合结束  %.0fs"), seconds)
            if let cost = p["cost_usd"]?.doubleValue {
                text += String(format: " · $%.2f", cost)
            }
            return TerminalLine(id: event.seq, style: .turnResult, text: text, ts: event.ts)
        case "error":
            return TerminalLine(id: event.seq, style: .error,
                                text: event.text("message"), ts: event.ts)
        case "file_diff":
            let diff = FileDiffSummary(json: p)
            var replaces: Int?
            if !diff.toolUseID.isEmpty {
                diffed.insert(diff.toolUseID)
                replaces = toolUseSeqs[diff.toolUseID]
            }
            return TerminalLine(id: event.seq, style: .fileDiff, text: diff.path,
                                toolName: diff.tool, ts: event.ts, diff: diff, replaces: replaces)
        case "change_summary":
            let changes = ChangeSummary(json: p)
            guard !changes.isEmpty else { return nil }
            return TerminalLine(id: event.seq, style: .changeSummary, text: changes.headline,
                                ts: event.ts, changes: changes)
        case "agent_image":
            // agent 发来的图（2026-11-01）。老 App 走 `default` 返回 nil，这一行直接不显示。
            let images = ImageRef.list(p["images"])
            guard !images.isEmpty else { return nil }
            let caption = event.text("caption").trimmingCharacters(in: .whitespacesAndNewlines)
            return TerminalLine(id: event.seq, style: .agentImages, text: caption,
                                toolName: p["name"]?.stringValue ?? "", ts: event.ts, images: images)
        default:
            return nil
        }
    }

    /// 发图工具的全名（`mcp__speech2agent__send_image_to_user`）太长、也不是人话，终端里那一行
    /// 换个说法。别的工具原样。
    static func displayToolName(_ name: String) -> String {
        name == "mcp__speech2agent__send_image_to_user" ? String(localized: "发图") : name
    }

    /// 折成一行。工具结果动辄几千行，屏上要的是「它干了什么」。
    static func short(_ text: String, limit: Int = summaryLimit) -> String {
        let flat = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard flat.count > limit else { return flat }
        return String(flat.prefix(limit - 1)) + "…"
    }

    /// 一次工具调用的一行摘要。
    ///
    /// 按工具挑最有信息量的那个入参：Bash 是命令，读写是路径，抓网页是 URL。
    /// 整个 input 打出来的话，一次 Edit 就能刷满半屏（它带着 old/new 全文）。
    static func toolSummary(_ input: [String: JSONValue]) -> String {
        for key in ["command", "file_path", "pattern", "url", "path", "prompt", "query"] {
            if let value = input[key]?.stringValue,
               !value.trimmingCharacters(in: .whitespaces).isEmpty {
                return short(value)
            }
        }
        guard !input.isEmpty else { return "" }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try? encoder.encode(input)
        return short(data.flatMap { String(data: $0, encoding: .utf8) } ?? "")
    }
}
