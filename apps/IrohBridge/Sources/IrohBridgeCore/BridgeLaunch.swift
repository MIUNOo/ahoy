// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 桥这次跑起来读哪个 `.env`、用哪把私钥、状态写哪、日志写哪（2026-12-06，
/// `docs/2026-12-06-Mac下载即用设计.md` §0 / §2.3 / §2.6）。纯函数，单测直接测。
///
/// 三种跑法：
/// - **什么都不带**（`install-launchagents.sh iroh` 装的 `com.speech2agent.irohbridge`）：和以前一字不差——
///   `.env` 在当前目录（LaunchAgent 的工作目录是仓库根），私钥和状态文件在
///   `~/Library/Application Support/speech2agent/`，日志照旧写 stderr（launchd 接到文件里）。
/// - **`--root <目录>`**：`<root>/.env`、`<root>/iroh/iroh.key`、`<root>/iroh/iroh-status.json`。日志不动。
/// - **`--bundled`**（Ahoy.app 包里的 `com.speech2agent.app.irohbridge`）：root 是 `--root` 给的，没给就是
///   环境变量 `SPEECH2AGENT_ROOT`，再没有就是 `~/Library/Application Support/Ahoy`；并且自己把
///   stdout / stderr 接到 `~/Library/Logs/speech2agent/com.speech2agent.app.irohbridge.log`
///   ——包里的 plist 是静态的，写不了 `~`，launchd 替不了我们。
///
/// `--env` / `--key` / `--status` / `--log` 单独给了的永远优先（本机联调换一份，不碰正在用的那份）。
public struct BridgeLaunch: Equatable {
    public var envFile: URL
    public var keyFile: URL
    public var statusFile: URL
    /// nil = 不重定向，日志照旧写 stderr。
    public var logFile: URL?

    public static let bundledLabel = "com.speech2agent.app.irohbridge"

    public init(envFile: URL, keyFile: URL, statusFile: URL, logFile: URL? = nil) {
        self.envFile = envFile
        self.keyFile = keyFile
        self.statusFile = statusFile
        self.logFile = logFile
    }

    /// `~/Library/Application Support/Ahoy`：打包版的配置和数据都在这。
    public static func bundledRoot(home: URL) -> URL {
        home.appendingPathComponent("Library/Application Support/Ahoy", isDirectory: true)
    }

    public static func logDirectory(home: URL) -> URL {
        home.appendingPathComponent("Library/Logs/speech2agent", isDirectory: true)
    }

    public static func resolve(arguments: [String], environment: [String: String], home: URL,
                               currentDirectory: String) -> BridgeLaunch {
        func path(_ raw: String) -> URL {
            // 只展开开头的 `~`：plist 里写的参数不经过 shell。
            if raw == "~" { return home }
            if raw.hasPrefix("~/") { return home.appendingPathComponent(String(raw.dropFirst(2))) }
            return URL(fileURLWithPath: raw)
        }
        let bundled = arguments.contains("--bundled")
        var root: URL? = option("--root", in: arguments).map(path)
        if root == nil, bundled {
            if let env = environment["SPEECH2AGENT_ROOT"], !env.isEmpty {
                root = path(env)
            } else {
                root = bundledRoot(home: home)
            }
        }

        var launch: BridgeLaunch
        if let root {
            let iroh = root.appendingPathComponent("iroh", isDirectory: true)
            launch = BridgeLaunch(envFile: root.appendingPathComponent(".env"),
                                  keyFile: iroh.appendingPathComponent("iroh.key"),
                                  statusFile: iroh.appendingPathComponent("iroh-status.json"))
        } else {
            launch = BridgeLaunch(envFile: URL(fileURLWithPath: currentDirectory).appendingPathComponent(".env"),
                                  keyFile: BridgePaths.keyFile(home: home),
                                  statusFile: BridgePaths.statusFile(home: home))
        }
        if bundled {
            launch.logFile = logDirectory(home: home).appendingPathComponent("\(bundledLabel).log")
        }
        if let env = option("--env", in: arguments) { launch.envFile = path(env) }
        if let key = option("--key", in: arguments) { launch.keyFile = path(key) }
        if let status = option("--status", in: arguments) { launch.statusFile = path(status) }
        if let log = option("--log", in: arguments) { launch.logFile = path(log) }
        return launch
    }

    /// `--name value`。没有或者后面没跟值 = nil。
    public static func option(_ name: String, in arguments: [String]) -> String? {
        guard let i = arguments.firstIndex(of: name), i + 1 < arguments.count else { return nil }
        return arguments[i + 1]
    }
}

/// 桥自己写的日志文件：按大小轮转（和 Python 服务的 `servicelog.py` 同一套：10 MB、留 3 份，`.1` 最新）。
public enum BridgeLogFile {
    public static let defaultMaxBytes: UInt64 = 10 * 1024 * 1024
    public static let keep = 3

    /// 超了 `maxBytes` 就 `log` → `log.1` → … → `log.<keep>`，最老的扔掉。返回轮转没有。
    @discardableResult
    public static func rotateIfNeeded(_ url: URL, maxBytes: UInt64 = defaultMaxBytes, keep: Int = keep) -> Bool {
        let fm = FileManager.default
        guard let size = (try? fm.attributesOfItem(atPath: url.path))?[.size] as? NSNumber,
              size.uint64Value > maxBytes else { return false }
        func numbered(_ i: Int) -> URL { url.deletingLastPathComponent().appendingPathComponent("\(url.lastPathComponent).\(i)") }
        try? fm.removeItem(at: numbered(keep))
        if keep > 1 {
            for i in stride(from: keep - 1, through: 1, by: -1) where fm.fileExists(atPath: numbered(i).path) {
                try? fm.moveItem(at: numbered(i), to: numbered(i + 1))
            }
        }
        try? fm.moveItem(at: url, to: numbered(1))
        return true
    }

    /// 把 fd 1 / 2 接到这个文件（追加、0600，目录 0700）。失败抛错，调用方决定要不要照旧写 stderr。
    public static func redirectStandardStreams(to url: URL) throws {
        try BridgePaths.ensureDirectory(url.deletingLastPathComponent())
        fflush(stdout)
        fflush(stderr)
        let fd = open(url.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        defer { close(fd) }
        guard dup2(fd, STDOUT_FILENO) >= 0, dup2(fd, STDERR_FILENO) >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
    }
}
