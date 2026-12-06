// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 真推送（2026-12-05，WP5）运行时那几件事里能写成纯函数的部分：去中继登记的退避、该不该
// 重新登记、一轮铃的账（回执 `ringing`、来路、去重）、断线时攒着的「稍后」、`presence` 去重、
// 推送接听后两种提示音的波形。真去调 PushKit / CallKit / URLSession 的是 `PushRegistrar` /
// `AppModel`（iOS），这里只管「该做什么」，单测把每条规矩钉住。

/// 去中继登记失败后的重试间隔（设计 §3.7：2 秒、4 秒……封顶 5 分钟，只在进程活着时）。
enum RelayBackoff {
    static let firstSeconds = 2
    static let capSeconds = 300
    /// 中继说的 `retry_after` 最多信到这么久（再长就当它说错了）。
    static let maxRetryAfterSeconds = 3600

    /// - Parameters:
    ///   - attempt: 第几次重试（从 1 起）。
    ///   - retryAfter: 中继 429 / 503 带的秒数；比退避长就听它的。
    static func delay(attempt: Int, retryAfter: Int? = nil) -> Int {
        let n = max(1, attempt)
        let exp = n >= 9 ? capSeconds : min(capSeconds, firstSeconds << (n - 1))
        guard let retryAfter, retryAfter > 0 else { return exp }
        return max(exp, min(retryAfter, maxRetryAfterSeconds))
    }
}

/// 某一种 handle 这次要不要去中继（重新）登记（设计 §1.2 轮换、§3.7 触发条件）。
enum RelayRenewal {
    enum Decision: Equatable, Sendable {
        /// 手上的能用，不动。
        case keep
        /// 去登记。`reason` 只进日志。
        case register(reason: String)
        /// 该登记了，但这次启动系统还没给令牌：等令牌回调。
        case waitForToken(reason: String)
    }

    /// - Parameters:
    ///   - stored: 钥匙串里这一种的登记（nil = 没有，或钥匙串此刻读不出来）。
    ///   - token: 系统这次给的令牌（nil = 还没给）。
    ///   - forced: 网关说 `reregister`、换了配对（新 Mac 要新 handle）之类，不管手上的新不新都要重来。
    static func decide(
        stored: PushCredential?, token: Data?, env: ApsEnvironment, relay: URL, bundle: String,
        now: Int, forced: Bool
    ) -> Decision {
        let reason: String
        if forced {
            reason = "forced"
        } else if let stored {
            guard let why = stored.renewReason(token: token, env: env, relay: relay, bundle: bundle, now: now)
            else { return .keep }
            reason = "\(why)"
        } else {
            reason = "missing"
        }
        return token == nil ? .waitForToken(reason: reason) : .register(reason: reason)
    }
}

/// 这一轮一轮的铃（WS 来的和推送来的）的账：回执 `ringing` 发了没有、是不是推送叫醒的、
/// 同一轮的铃认不认得出来。
///
/// - WS `report` 带了 `ring_id`：立刻回执（网关 6 秒等不到就改推送，§2.3）。
/// - VoIP 推送叫醒：记下来，连上、看到 `push_v1` 后回执——网关据此把这条连接挂进这一轮、补发
///   `report`（手机这才知道标题），这一轮已经结束了就回 `report_taken {reason: "stale"}`。
/// - 断线重连：这一轮还在的，重新回执一次（网关要把新连接挂进来，收铃才送得到它）。
/// - 接听了、收铃了、拒了、本地超时了：`forget`，不再回执（接听之后再报到，网关会因为这一轮
///   已经被接走而回 stale，把正在念的那通掐掉）。
struct PushRingBook: Equatable, Sendable {
    struct Entry: Equatable, Sendable {
        var taskID: String
        var ringID: String?
        var origin: ReportHandoff.Origin
        /// 这条连接上回执过了。
        var acked: Bool
        /// 记账时刻（`ProcessInfo.systemUptime`，只用来清旧账）。
        var since: Double
    }

    /// 账最多留这么久（一轮铃网关等 60 秒；留富余，清掉没人收的）。
    static let maxAgeSeconds: Double = 180

    private(set) var entries: [String: Entry] = [:]

    /// WS `report` 来了。返回这一轮是不是已经在响了（同一个 task 已有账：VoIP 推送先到、或同一轮重发）。
    @discardableResult
    mutating func noteReport(taskID: String, ringID: String?, now: Double) -> Bool {
        if var existing = entries[taskID] {
            if let ringID { existing.ringID = ringID }
            entries[taskID] = existing
            return true
        }
        entries[taskID] = Entry(taskID: taskID, ringID: ringID, origin: .ws, acked: false, since: now)
        return false
    }

    /// VoIP 推送叫醒了一轮铃。
    mutating func notePush(taskID: String, ringID: String, now: Double) {
        if var existing = entries[taskID] {
            existing.ringID = ringID
            existing.origin = .push
            entries[taskID] = existing
            return
        }
        entries[taskID] = Entry(taskID: taskID, ringID: ringID, origin: .push, acked: false, since: now)
    }

    /// 点开的是一条远程推送通知（alert 推送）：之后的接听按推送来路算（多等一会儿）。不回执（没有 ring id）。
    mutating func notePushTap(taskID: String, now: Double) {
        if var existing = entries[taskID] {
            existing.origin = .push
            entries[taskID] = existing
            return
        }
        entries[taskID] = Entry(taskID: taskID, ringID: nil, origin: .push, acked: true, since: now)
    }

    func origin(of taskID: String) -> ReportHandoff.Origin { entries[taskID]?.origin ?? .ws }

    func has(_ taskID: String) -> Bool { entries[taskID] != nil }

    /// 此刻该发的 `ringing`（连接开着、网关报了 `push_v1` 时调），取出即算发过。
    /// - Parameter answering: 正在接听的那一条（`ReportHandoff.taskID`），不报到。
    mutating func takeAcks(answering: String?) -> [(taskID: String, ringID: String)] {
        var out: [(taskID: String, ringID: String)] = []
        for (task, entry) in entries.sorted(by: { $0.value.since < $1.value.since }) {
            guard !entry.acked, let ring = entry.ringID, task != answering else { continue }
            entries[task]?.acked = true
            out.append((task, ring))
        }
        return out
    }

    /// 新连接：还在账上的都要重新报到。
    mutating func connectionReset() {
        for key in entries.keys { entries[key]?.acked = false }
    }

    mutating func forget(_ taskID: String) { entries[taskID] = nil }

    mutating func prune(now: Double) {
        entries = entries.filter { now - $0.value.since <= Self.maxAgeSeconds }
    }
}

/// 断线时按下的「稍后」（设计 §3.4 第 5 步）：攒着，下一次连上后补发 `report_decline`。
/// 攒不住也无害（网关超时后照样按「这次没接」处理），所以只留新近的几条。
///
/// **只留 60 秒**：一轮铃网关等 60 秒，下一轮在冷却 120 秒之后——攒得再久，补发的「稍后」就可能落到
/// 下一轮头上，把用户还没见过的那一轮也拒掉。推送叫醒后连 Mac 通常几秒内就连上了。
struct PendingDeclines: Equatable, Sendable {
    static let maxCount = 8
    static let maxAgeSeconds: Double = 60

    private(set) var items: [(taskID: String, at: Double)] = []

    static func == (lhs: PendingDeclines, rhs: PendingDeclines) -> Bool {
        lhs.items.map { $0.taskID } == rhs.items.map { $0.taskID } && lhs.items.map { $0.at } == rhs.items.map { $0.at }
    }

    var isEmpty: Bool { items.isEmpty }

    mutating func add(_ taskID: String, now: Double) {
        guard !taskID.isEmpty else { return }
        items.removeAll { $0.taskID == taskID }
        items.append((taskID, now))
        if items.count > Self.maxCount { items.removeFirst(items.count - Self.maxCount) }
    }

    /// 这条后来又被接听了：不补发「稍后」。
    mutating func remove(_ taskID: String) { items.removeAll { $0.taskID == taskID } }

    /// 取出该补发的（太旧的丢掉）。
    mutating func drain(now: Double) -> [String] {
        let fresh = items.filter { now - $0.at <= Self.maxAgeSeconds }.map { $0.taskID }
        items.removeAll()
        return fresh
    }
}

/// `presence` 只在变了的时候发（`hello` 里已经带过一次，新连接从那一份算起）。
struct PresenceSync: Equatable, Sendable {
    private(set) var lastSent: PushPresence?

    /// 新连接的 hello 带的是这一份。
    mutating func helloSent(_ presence: PushPresence) { lastSent = presence }

    /// 该不该发这一份；该发就记成已发。
    mutating func shouldSend(_ presence: PushPresence) -> Bool {
        guard presence != lastSent else { return false }
        lastSent = presence
        return true
    }

    mutating func reset() { lastSent = nil }
}

extension ReportHandoff {
    /// 推送叫醒后接听、一直没等到开口、此刻也没连上 Mac：算「Mac 连不上」——放一段下降的提示音、
    /// 发一条本地通知「连不上你的 Mac」（设计 §3.4 第 4 步）。WS 来的铃照旧只收线。
    static func isUnreachable(_ close: Close, origin: Origin, connected: Bool) -> Bool {
        guard origin == .push, !connected, case .neverSpoke = close else { return false }
        return true
    }
}

/// 推送接听后的两段提示音（设计 §3.4 第 2、4 步）：纯正弦、没有字，所以不用本地化。
///
/// 生成 16 位单声道 PCM 的 WAV（`AVAudioPlayer` 直接吃），首尾各 10 毫秒淡入淡出免得「咔」一声。
enum CueTone {
    struct Note: Equatable, Sendable {
        var hz: Double
        var ms: Int
    }

    /// 「在连 Mac 了，稍等」：一对轻的上行短音。接通后 1.5 秒还没开口才放，之后每 2 秒一次。
    static let connecting: [Note] = [Note(hz: 660, ms: 110), Note(hz: 880, ms: 110)]
    /// 「连不上」：三个下行音。
    static let unreachable: [Note] = [Note(hz: 660, ms: 170), Note(hz: 494, ms: 170), Note(hz: 330, ms: 260)]

    static let sampleRate = 16_000
    static let gapMS = 70
    static let amplitude = 0.16
    /// 接通后等多久没开口才放「在连」。
    static let connectingDelaySeconds = 1.5
    /// 「在连」多久放一次。
    static let connectingIntervalSeconds = 2.0

    static func wav(_ notes: [Note], sampleRate: Int = sampleRate, gapMS: Int = gapMS, amplitude: Double = amplitude) -> Data {
        var samples: [Int16] = []
        let fade = max(1, sampleRate / 100)
        for (i, note) in notes.enumerated() {
            let count = max(0, sampleRate * note.ms / 1000)
            for n in 0..<count {
                var env = 1.0
                if n < fade { env = Double(n) / Double(fade) }
                if count - n < fade { env = min(env, Double(count - n) / Double(fade)) }
                let v = sin(2 * Double.pi * note.hz * Double(n) / Double(sampleRate)) * amplitude * env
                samples.append(Int16(max(-1, min(1, v)) * Double(Int16.max)))
            }
            if i < notes.count - 1 {
                samples.append(contentsOf: repeatElement(0, count: sampleRate * gapMS / 1000))
            }
        }
        var data = Data()
        func put32(_ v: UInt32) { withUnsafeBytes(of: v.littleEndian) { data.append(contentsOf: $0) } }
        func put16(_ v: UInt16) { withUnsafeBytes(of: v.littleEndian) { data.append(contentsOf: $0) } }
        let payload = UInt32(samples.count * 2)
        data.append(contentsOf: Array("RIFF".utf8)); put32(36 + payload)
        data.append(contentsOf: Array("WAVE".utf8))
        data.append(contentsOf: Array("fmt ".utf8)); put32(16); put16(1); put16(1)
        put32(UInt32(sampleRate)); put32(UInt32(sampleRate * 2)); put16(2); put16(16)
        data.append(contentsOf: Array("data".utf8)); put32(payload)
        for s in samples { withUnsafeBytes(of: s.littleEndian) { data.append(contentsOf: $0) } }
        return data
    }
}

/// CallKit 来电上显示的名字（设计 §3.3）：推送叫醒时还不知道是哪件事，先写「Ahoy!」；连上 Mac、
/// 拿到 `report` 之后换成「Ahoy · 标题」（和 WS 来的铃一样）。
enum PushCallerName {
    static let generic = "Ahoy!"

    static func named(_ title: String?) -> String {
        guard let title, !title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return generic }
        return "Ahoy · \(title)"
    }
}

/// 推送叫醒后本地响铃的上限（设计 §1.4 取消响铃第 2 条：收到后 55 秒没人接就以「未接」收掉）。
extension VoipPushDecision {
    static let localRingTimeoutSeconds = 55
}
