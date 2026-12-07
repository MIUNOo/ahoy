// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import OSLog

/// 日志：`os.Logger` 一份 + 文件一份。
///
/// 为什么要文件那份：Console.app 里筛 subsystem 是给人看的，而这个 App 的
/// 主要调试者有一半时间是 CLI（`tail -f` / grep）—— 用户不在场时，
/// `log stream` 要么权限不够要么淹在系统噪声里。落一个纯文本文件最省事。
/// macOS 上就是 `~/Library/Logs/speech2agent/app.log`（App 没开沙盒，
/// 这是真的家目录）；iOS 上落在 App 容器的 Library/Logs 里，用
/// Xcode 的「Download Container」取。
///
/// **用户内容怎么记**（2026-11-30，开源前）：说的话、transcript、念的稿子、会话标题这类对话内容
/// **不拼进 message**，交给 `info(_:content:)` / `warn(_:content:)`——Release 只记长度，Debug 记原文，
/// OSLog 里那一段标 `.private`。项目文件夹用 `LogPrivacy.path(_:)`、网关地址用
/// `LogPrivacy.address(_:)`（Release 只记大概）。规矩写在 `LogPrivacy`。
///
/// **轮转**：`app.log` 过 5 MB 就挪成 `app.log.1`，从这条队列上唯一的 `LogFileWriter` 写（见那边）。
enum AppLog {
    private static let logger = Logger(subsystem: "com.speech2agent.app", category: "app")
    private static let queue = DispatchQueue(label: "app-log")
    private static let formatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss.SSS"
        return f
    }()

    /// 日志文件路径。目录不存在就建。
    static let fileURL: URL? = {
        let base: URL?
        #if os(macOS)
        // 不用 FileManager 的 .libraryDirectory：沙盒开着时它指向容器，
        // 关着时指向真家目录，两种结果都对但都不好找。写死更可预期。
        base = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent("Library/Logs/speech2agent")
        #else
        base = try? FileManager.default.url(
            for: .libraryDirectory, in: .userDomainMask, appropriateFor: nil, create: true
        ).appendingPathComponent("Logs/speech2agent")
        #endif
        guard let dir = base else { return nil }
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("app.log")
    }()

    /// 唯一的写入点，只在 `queue` 上用。
    private static let writer: LogFileWriter? = fileURL.map { LogFileWriter(url: $0) }

    static func info(_ message: String) { write("INFO ", message) }
    static func warn(_ message: String) { write("WARN ", message) }
    static func error(_ message: String) { write("ERROR", message) }

    /// 带用户内容的一行：`message` 里不放用户内容，内容放 `content`（接在后面，Release 只记长度）。
    /// `limit`：Debug 记原文时截到多少字。
    static func info(_ message: String, content: String, limit: Int? = nil) {
        write("INFO ", message, content: LogPrivacy.content(content, limit: limit))
    }

    static func warn(_ message: String, content: String, limit: Int? = nil) {
        write("WARN ", message, content: LogPrivacy.content(content, limit: limit))
    }

    private static func write(_ level: String, _ message: String, content: String? = nil) {
        if let content {
            logger.log("\(level, privacy: .public) \(message, privacy: .public) \(content, privacy: .private)")
        } else {
            logger.log("\(level, privacy: .public) \(message, privacy: .public)")
        }
        let body = content.map { "\(message) \($0)" } ?? message
        let line = "\(formatter.string(from: Date())) \(level) \(body)\n"
        queue.async {
            guard let writer, let data = line.data(using: .utf8) else { return }
            writer.append(data)
        }
    }

    /// 每次启动切一刀，好认「这次运行」从哪开始。
    /// 紧跟一行「这是哪一份 App」（2026-12-07，`LaunchRecord`）：版本、构建号、服务模式、包路径（家目录写成 `~`）。
    static func startSession(_ note: String, mode: String? = nil, bundle: Bundle = .main) {
        write("INFO ", "──────── 启动 \(note) ────────")
        let info = bundle.infoDictionary
        write("INFO ", LaunchRecord.line(
            version: info?["CFBundleShortVersionString"] as? String ?? "",
            build: info?["CFBundleVersion"] as? String ?? "",
            mode: mode,
            bundlePath: bundle.bundlePath,
            home: NSHomeDirectory()
        ))
    }
}
