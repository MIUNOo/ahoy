// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 主线程卡顿检测（2026-10-06，B1「连接卡顿时 App 卡死，退不出会话」）。
///
/// **为什么要它**：真机两次卡死（10-05 19:54、10-06 12:13）日志的形状一模一样——
/// 按「通话派活」之后主线程上的日志戛然而止，半分钟后用户只能杀进程重开；网关
/// 那边却一直收到手机送的帧（全 0），连接是好的。主线程停在哪一行，日志里没有
/// 任何直接证据，只能靠「哪几行该出现而没出现」反推。有了它，下次卡住时日志里
/// 会多两行：卡住了（以及卡住前主线程最后在做什么）、恢复了（卡了多久）。
///
/// 做法：后台一个 0.5 秒的计时器往主队列投一次「心跳」，主队列执行到它就记一笔；
/// 计时器发现心跳超过 `threshold` 没回来就报一次「卡住」，回来时报一次「恢复」。
/// 同一时刻最多只有一个心跳在主队列里排着——主线程卡住时不会越堆越多。
///
/// 只 import Foundation，判断部分（`MainThreadStallMeter`）进单测。
struct MainThreadStallMeter: Equatable {
    enum Event: Equatable {
        case none
        /// 主线程已经 `seconds` 秒没回心跳（只报一次，直到恢复）。
        case stalled(seconds: Double)
        /// 卡住之后心跳又回来了，一共卡了 `seconds` 秒。
        case recovered(seconds: Double)
    }

    /// 多久没心跳算卡住。
    let threshold: TimeInterval
    /// 计时器自己两次巡查隔了这么久 = 进程被挂起过（切后台没保活、锁屏）。那段时间
    /// 主线程当然也没跑，不算卡顿：从醒来那一刻重新计时。
    let suspendGap: TimeInterval
    private(set) var lastBeat: TimeInterval
    private(set) var lastCheck: TimeInterval
    /// 正在报着的那次卡顿是从哪一次心跳之后开始的。
    private(set) var stalledSince: TimeInterval?

    init(threshold: TimeInterval = 2, suspendGap: TimeInterval = 5, now: TimeInterval) {
        self.threshold = threshold
        self.suspendGap = suspendGap
        lastBeat = now
        lastCheck = now
    }

    /// 主线程上跑到了一次心跳。
    mutating func beat(at now: TimeInterval) -> Event {
        defer { lastBeat = now }
        guard let since = stalledSince else { return .none }
        stalledSince = nil
        return .recovered(seconds: now - since)
    }

    /// 后台计时器巡查一次。
    mutating func check(at now: TimeInterval) -> Event {
        defer { lastCheck = now }
        if now - lastCheck > suspendGap {
            // 进程刚从挂起里醒来：不是卡顿，重新计时。
            lastBeat = now
            stalledSince = nil
            return .none
        }
        guard stalledSince == nil, now - lastBeat >= threshold else { return .none }
        stalledSince = lastBeat
        return .stalled(seconds: now - lastBeat)
    }
}

/// `MainThreadStallMeter` 的运行时外壳：计时器、心跳、「主线程最后在做什么」的记号。
final class MainThreadWatchdog: @unchecked Sendable {
    static let shared = MainThreadWatchdog()

    private let lock = NSLock()
    private var meter = MainThreadStallMeter(now: ProcessInfo.processInfo.systemUptime)
    private var beatInFlight = false
    private var breadcrumb = "（还没有记号）"
    private var breadcrumbAt: TimeInterval = 0
    private var timer: DispatchSourceTimer?
    private let queue = DispatchQueue(label: "main-thread-watchdog", qos: .utility)
    private var log: ((String) -> Void)?

    /// 开始盯。重复调用无副作用。`log` 在后台队列上调（`AppLog` 本身线程安全）。
    func start(log: @escaping (String) -> Void) {
        lock.lock()
        defer { lock.unlock() }
        guard timer == nil else { return }
        self.log = log
        meter = MainThreadStallMeter(now: ProcessInfo.processInfo.systemUptime)
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 0.5, repeating: 0.5, leeway: .milliseconds(100))
        timer.setEventHandler { [weak self] in self?.tick() }
        timer.resume()
        self.timer = timer
    }

    /// 主线程上调：记下「此刻在做什么」。卡住时这一句会跟着「卡住了」一起打出来。
    /// 很便宜（一把锁、一次赋值），可以放在每一帧的入口。
    func mark(_ what: String) {
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        breadcrumb = what
        breadcrumbAt = now
        lock.unlock()
    }

    private func tick() {
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        let event = meter.check(at: now)
        let crumb = breadcrumb
        let crumbAge = now - breadcrumbAt
        let sendBeat = !beatInFlight
        if sendBeat { beatInFlight = true }
        let log = self.log
        lock.unlock()
        if case .stalled(let seconds) = event {
            log?(
                "主线程卡住了：\(String(format: "%.1f", seconds)) 秒没回心跳（界面此刻点不动）；"
                + "主线程最后一个记号「\(crumb)」在 \(String(format: "%.1f", crumbAge)) 秒前"
            )
        }
        guard sendBeat else { return }
        DispatchQueue.main.async { [weak self] in self?.beat() }
    }

    private func beat() {
        let now = ProcessInfo.processInfo.systemUptime
        lock.lock()
        beatInFlight = false
        let event = meter.beat(at: now)
        let crumb = breadcrumb
        let log = self.log
        lock.unlock()
        if case .recovered(let seconds) = event {
            log?("主线程恢复了：一共卡了 \(String(format: "%.1f", seconds)) 秒（卡住前最后一个记号「\(crumb)」）")
        }
    }
}

// ── 日志里的用户内容与日志文件轮转（2026-11-30，开源前）──────────────
//
// 和看门狗放在一个文件里：都是「日志该写什么」的纯判断，只 import Foundation、要进单测
// （工程由 XcodeGen 生成，加新文件就得重新生成工程，所以不单开文件）。写日志的是
// `Support/AppLog.swift`，它只经过这里的两样东西：`LogPrivacy`（写什么）和 `LogFileWriter`（写到哪、何时换文件）。

/// 日志里的用户内容怎么记。
///
/// `app.log` 是纯文本（报问题时整份附上），OSLog 在 Console.app 里谁都能看。以前 info 级别就写着
/// 说的话、transcript 前 60 字、念的稿子、会话标题和文件夹、网关地址。现在：
///
/// - **对话内容**（用户说的话、transcript、念的稿子、会话 / 播报标题、解不出来的帧）：
///   Release 只记长度（`<hidden, 42 chars>`），Debug 记原文。调用方不直接拼进句子，交给
///   `AppLog.info(_:content:)`——那里替它过这一道，OSLog 里还标 `.private`。
/// - **项目文件夹**：Release 只记最后一段（`…/my-app`），`path(_:)`。
/// - **网关地址 / 主机**：Release 只记是哪一类（`<LAN>` / `<Tailscale>` / `<loopback>`），`address(_:)`。
///
/// 往日志里加一行带用户内容的话，**走这三样之一**，别自己写 `#if DEBUG`。
enum LogPrivacy {
    #if DEBUG
    static let includesContent = true
    #else
    static let includesContent = false
    #endif

    /// 对话内容。`limit`：记原文时折成一行、截到这么多字（nil = 原样）。
    static func content(_ text: String, limit: Int? = nil, include: Bool = includesContent) -> String {
        guard include else { return "<hidden, \(text.count) chars>" }
        guard let limit else { return text }
        let flat = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard flat.count > limit else { return flat }
        return String(flat.prefix(limit)) + "…"
    }

    /// 项目文件夹：Release 只留最后一段。
    static func path(_ path: String, include: Bool = includesContent) -> String {
        guard !include else { return path }
        let trimmed = path.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
        guard let last = trimmed.split(separator: "/").last else { return path.isEmpty ? "" : "/" }
        return "…/" + last
    }

    /// 网关地址（`ws://host:port`）或主机名：Release 只说是哪一类。
    static func address(_ raw: String, include: Bool = includesContent) -> String {
        guard !include else { return raw }
        return "<\(hostKind(of: raw))>"
    }

    /// `address` 用的那个分类。`raw` 可以是整条 URL、`host:port` 或光一个主机名。
    static func hostKind(of raw: String) -> String {
        let text = raw.trimmingCharacters(in: .whitespaces)
        var host = text
        if text.contains("://"), let parsed = URL(string: text)?.host {
            host = parsed
        } else if text.hasPrefix("[") {
            host = String(text.dropFirst().prefix { $0 != "]" })
        } else if text.filter({ $0 == ":" }).count == 1, let head = text.split(separator: ":").first {
            host = String(head)
        }
        host = host.lowercased()
        if host.isEmpty { return "no host" }
        if host == "localhost" || host.hasPrefix("127.") || host == "::1" { return "loopback" }
        switch PairingLink.hostKind(host) {
        case .tailnet?: return "Tailscale"
        case .lan?: return "LAN"
        case nil: return "other host"
        }
    }
}

/// 启动时记的「这是哪一份 App」那一行（2026-12-07）：版本、构建号、服务模式、App 包在哪。
///
/// 真机上丢过一个小时：同一个 bundle id 的另一份 App 被系统叫了起来，日志里看不出跑的是哪一份。
/// **不含任何配置值和口令**；包路径里的家目录换成 `~`（日志里不留用户名）。
enum LaunchRecord {
    /// `/Users/me/Applications/Ahoy.app` → `~/Applications/Ahoy.app`；不在家目录里的原样。
    static func tildePath(_ path: String, home: String) -> String {
        var home = home
        while home.count > 1, home.hasSuffix("/") { home.removeLast() }
        guard !home.isEmpty, home != "/" else { return path }
        if path == home { return "~" }
        if path.hasPrefix(home + "/") { return "~" + path.dropFirst(home.count) }
        return path
    }

    /// `mode`：`bundled` / `repository`（iOS 没有服务模式，给 nil 就不写这一段）。
    static func line(version: String, build: String, mode: String?, bundlePath: String, home: String) -> String {
        var parts = ["版本 \(version.isEmpty ? "?" : version)（\(build.isEmpty ? "?" : build)）"]
        if let mode { parts.append("服务模式 \(mode)") }
        parts.append("位置 \(tildePath(bundlePath, home: home))")
        return parts.joined(separator: " · ")
    }
}

/// `app.log` 的写入和轮转：超过 `limit` 就把当前文件挪成 `app.log.1`（顶掉更早的那份），
/// 再从空文件写起。**只有一个写入点**：`AppLog` 那条串行队列上的这一个实例，所以挪文件和
/// 追加之间不会有别人插进来。以前不轮转，「长到碍事手删一次」——开源以后不能指望每个用户手删。
final class LogFileWriter {
    /// 5 MB：一天的密集调试大约 1–2 MB，留几天的量；两份加起来最多 10 MB。
    static let defaultLimit: UInt64 = 5 * 1024 * 1024

    let url: URL
    let limit: UInt64
    private let fileManager: FileManager
    /// 当前文件多大。nil = 还没看过（第一次写之前读一次文件属性，之后自己累加）。
    private var size: UInt64?

    init(url: URL, limit: UInt64 = LogFileWriter.defaultLimit, fileManager: FileManager = .default) {
        self.url = url
        self.limit = limit
        self.fileManager = fileManager
    }

    /// 上一份的位置：`app.log` → `app.log.1`。
    static func previousURL(for url: URL) -> URL {
        url.deletingLastPathComponent().appendingPathComponent(url.lastPathComponent + ".1")
    }

    /// 这一行写下去会不会超：空文件永远不换（一行就超过上限也照写，不然永远写不进去）。
    static func needsRotation(currentSize: UInt64, adding: Int, limit: UInt64) -> Bool {
        currentSize > 0 && currentSize + UInt64(max(0, adding)) > limit
    }

    /// 追加一行。必要时先轮转。
    func append(_ data: Data) {
        var current = size ?? currentFileSize()
        if Self.needsRotation(currentSize: current, adding: data.count, limit: limit) {
            rotate()
            current = 0
        }
        if let handle = try? FileHandle(forWritingTo: url) {
            defer { try? handle.close() }
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: data)
        } else {
            try? data.write(to: url)
        }
        size = current + UInt64(data.count)
    }

    private func currentFileSize() -> UInt64 {
        (try? fileManager.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.uint64Value ?? 0
    }

    private func rotate() {
        let previous = Self.previousURL(for: url)
        try? fileManager.removeItem(at: previous)
        if (try? fileManager.moveItem(at: url, to: previous)) == nil {
            // 挪不动（权限、文件被占）：至少别让它无限长下去，清空重来。
            try? Data().write(to: url)
        }
    }
}
