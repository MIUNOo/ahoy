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
