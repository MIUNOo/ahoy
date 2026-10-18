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

    static func info(_ message: String) { write("INFO ", message) }
    static func warn(_ message: String) { write("WARN ", message) }
    static func error(_ message: String) { write("ERROR", message) }

    private static func write(_ level: String, _ message: String) {
        logger.log("\(level, privacy: .public) \(message, privacy: .public)")
        let line = "\(formatter.string(from: Date())) \(level) \(message)\n"
        queue.async {
            guard let url = fileURL, let data = line.data(using: .utf8) else { return }
            if let handle = try? FileHandle(forWritingTo: url) {
                defer { try? handle.close() }
                _ = try? handle.seekToEnd()
                try? handle.write(contentsOf: data)
            } else {
                try? data.write(to: url)
            }
        }
    }

    /// 每次启动切一刀，好认「这次运行」从哪开始。不做轮转：自用 App，
    /// 文件长到碍事的时候手删一次比写一套轮转逻辑划算。
    static func startSession(_ note: String) {
        write("INFO ", "──────── 启动 \(note) ────────")
    }
}
