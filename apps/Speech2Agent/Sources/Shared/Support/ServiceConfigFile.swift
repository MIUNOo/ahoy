// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

/// 服务配置文件（`.env`）的读和写（2026-12-06，§1.1 `ServiceConfigStore` / §4.2 写的顺序）。
///
/// - **读只留要的键**（`DotEnv.values`）：文件里还躺着火山的 access token、SIP 密码，要什么拿什么，不写日志。
/// - **写只动要改的那几行**（`DotEnvEdit`），其余字节原样：注释、排版、没见过的键一个不碰。
/// - **原子写**：同一目录里开一个临时文件（`O_EXCL`，权限从一开始就是 0600）→ 写完 `fsync` → `rename`
///   盖过去。中途失败原文件不动，临时文件删掉。
/// - **权限保持原样**：原子写换了 inode，不手动还原的话 0600 会变成 umask 给的 0644。原来是什么就还是什么；
///   新建的文件一律 0600。
///
/// 只 import Foundation，编进单测（`ServiceConfigFileTests`）。
struct ServiceConfigFile: Sendable {
    let url: URL

    /// 新建文件 / 原文件权限读不到时用的权限。
    static let defaultMode: mode_t = 0o600
    /// 新建目录用的权限（§3.1：根目录 0700）。
    static let directoryMode: mode_t = 0o700

    /// 指定的几个键。文件不在 / 读不出来就是空字典（和以前的 `PairingSource.readEnv` 一样）。
    func read(_ keys: Set<String>) -> [String: String] {
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return [:] }
        return DotEnv.values(in: text, keys: keys)
    }

    /// 改几个键。文件必须已经在（仓库模式：`.env` 是用户照 README 建的，App 不替他建）。
    /// 改完和原文一样就不写（不换 inode、不动修改时间）。
    @discardableResult
    func write(_ changes: [String: String]) throws -> ConfigWriteResult {
        for (key, value) in changes {
            guard DotEnvEdit.isValidKey(key), DotEnvEdit.isWritable(value) else {
                throw ConfigWriteError.invalidValue(key)
            }
        }
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { throw ConfigWriteError.noFile }
        let updated = DotEnvEdit.setting(changes, in: text)
        guard updated != text else { return .unchanged }
        try Self.replaceAtomically(url, with: Data(updated.utf8), mode: Self.currentMode(of: url) ?? Self.defaultMode)
        return .written
    }

    /// 第一次启动生成配置（打包模式的首启，§3.1；仓库模式不用）。文件已经在就**不动它**，返回 false。
    /// 目录不在就建（0700）。
    @discardableResult
    func createIfMissing(_ text: String) throws -> Bool {
        let fm = FileManager.default
        guard !fm.fileExists(atPath: url.path) else { return false }
        let dir = url.deletingLastPathComponent()
        if !fm.fileExists(atPath: dir.path) {
            do {
                try fm.createDirectory(at: dir, withIntermediateDirectories: true,
                                       attributes: [.posixPermissions: NSNumber(value: Self.directoryMode)])
            } catch {
                throw ConfigWriteError.failed(error.localizedDescription)
            }
        }
        try Self.replaceAtomically(url, with: Data(text.utf8), mode: Self.defaultMode, exclusive: true)
        return true
    }

    /// 文件此刻的权限位（不在就是 nil）。
    static func currentMode(of url: URL) -> mode_t? {
        var info = stat()
        guard stat(url.path, &info) == 0 else { return nil }
        return info.st_mode & 0o7777
    }

    /// 临时文件放哪：**同一个目录**（`rename` 只在同一个文件系统里是原子的），名字带点前缀和随机串。
    static func temporaryURL(for url: URL) -> URL {
        url.deletingLastPathComponent()
            .appendingPathComponent(".\(url.lastPathComponent).ahoy-\(UUID().uuidString.prefix(8)).tmp")
    }

    /// 原子替换。`beforeRename` 只给单测用：临时文件写完、还没 rename 的那一刻看一眼。
    /// `exclusive`：目标已经在就失败（首启生成，不覆盖用户的文件）。
    static func replaceAtomically(_ url: URL, with data: Data, mode: mode_t, exclusive: Bool = false,
                                  beforeRename: ((URL) throws -> Void)? = nil) throws {
        let temp = temporaryURL(for: url)
        let fd = open(temp.path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw ConfigWriteError.posix(errno) }
        var renamed = false
        defer { if !renamed { unlink(temp.path) } }
        do {
            defer { close(fd) }
            try data.withUnsafeBytes { raw in
                var offset = 0
                while offset < raw.count {
                    let n = Darwin.write(fd, raw.baseAddress! + offset, raw.count - offset)
                    if n < 0 {
                        if errno == EINTR { continue }
                        throw ConfigWriteError.posix(errno)
                    }
                    offset += n
                }
            }
            // umask 管不到 fchmod：权限一定是要的那个。
            guard fchmod(fd, mode) == 0 else { throw ConfigWriteError.posix(errno) }
            guard fsync(fd) == 0 else { throw ConfigWriteError.posix(errno) }
        }
        try beforeRename?(temp)
        if exclusive {
            // link 在目标已存在时失败，不会盖掉；成功后删临时名。
            guard link(temp.path, url.path) == 0 else { throw ConfigWriteError.posix(errno) }
            unlink(temp.path)
        } else {
            guard rename(temp.path, url.path) == 0 else { throw ConfigWriteError.posix(errno) }
        }
        renamed = true
    }
}

enum ConfigWriteResult: Equatable, Sendable {
    case written
    /// 改完和原文一样，没写。
    case unchanged
}

enum ConfigWriteError: Error, Equatable, Sendable {
    /// 配置文件不在（仓库模式：`.env` 还没建）。
    case noFile
    /// 键名不合法，或者值里有换行。
    case invalidValue(String)
    case failed(String)

    static func posix(_ code: Int32) -> ConfigWriteError {
        .failed(String(cString: strerror(code)))
    }
}
#endif
