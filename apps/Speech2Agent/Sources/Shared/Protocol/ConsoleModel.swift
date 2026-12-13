// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── Mac 主窗口的控制台首页（2026-09-24 第二轮）──────────────────
//
// 上一轮把大开关、手机、配对码都塞进了菜单栏下拉，那是误解了用户的意思：
// 用户要的是 **Mac App 主窗口里一个专门的控制台**，打开 App 第一眼就是它
// （Mac 主要当服务器用，平时在手机上说话）。菜单栏只留一行状态和一个
// 「打开控制台」。
//
// 这里只放**纯判断**（编进单测 target）：侧栏有哪几项、时长怎么说、每一行
// 服务状态显示什么、手机那一节说什么、配对码什么时候收。视图只读结果。
// 状态本身仍是 `AppModel` 里那一份（`console` / `gatewayStatus` /
// `taskServerHealthy` / `phoneEverSeen`），菜单栏和控制台共用，不复制。

/// 主窗口左侧栏的两项。
enum ConsoleSection: String, CaseIterable, Identifiable, Sendable {
    case console
    case sessions

    /// 打开 App 默认选中控制台：这台 Mac 平时是当服务器用的。
    static let initial: ConsoleSection = .console

    var id: String { rawValue }

    var title: String {
        switch self {
        case .console: return String(localized: "控制台")
        case .sessions: return String(localized: "会话")
        }
    }

    var systemImage: String {
        switch self {
        case .console: return "switch.2"
        case .sessions: return "bubble.left.and.bubble.right"
        }
    }
}

enum ConsoleText {
    /// 「已运行 3 小时」「连了 12 分钟」里那个时长。精确到分钟就够，超过一天
    /// 就不再报分钟。
    static func duration(seconds: Int) -> String {
        let s = max(0, seconds)
        if s < 60 { return String(localized: "不到 1 分钟") }
        if s < 3600 { return String(localized: "\(s / 60) 分钟") }
        if s < 86_400 {
            let hours = s / 3600, minutes = s % 3600 / 60
            return minutes == 0 ? String(localized: "\(hours) 小时") : String(localized: "\(hours) 小时 \(minutes) 分钟")
        }
        let days = s / 86_400, hours = s % 86_400 / 3600
        return hours == 0 ? String(localized: "\(days) 天") : String(localized: "\(days) 天 \(hours) 小时")
    }

    /// 大开关下面那一行：状态 + 已运行多久。时长拿不到（老网关、Mac 自己那条
    /// WS 还没连上）就只说「运行中」，不编一个数。
    static func gatewayLine(_ state: GatewayConsole.SwitchState, uptimeSeconds: Int?) -> String {
        switch state {
        case .unknown: return String(localized: "查询中…")
        case .off: return String(localized: "已关闭")
        case .busy(let text): return text
        case .on:
            guard let uptimeSeconds else { return String(localized: "运行中") }
            return String(localized: "运行中 · 已运行 \(duration(seconds: uptimeSeconds))")
        }
    }

    /// 状态行下面那句小字：**把关掉的代价写在开关旁边**。
    static func gatewayCost(_ state: GatewayConsole.SwitchState) -> String? {
        switch state {
        case .on: return String(localized: "手机和干完活的回拨都靠它")
        case .off: return String(localized: "手机连不上，干完活也不会回拨")
        case .unknown, .busy: return nil
        }
    }

    /// 出错时刻：今天的只报几点几分，更早的带上日期。中文写死「M月d日 HH:mm」（老样子，
    /// 单测钉着）；英文按 en_US 的习惯排「Nov 28, 14:05」（2026-11-28）。
    static func clock(_ date: Date, now: Date, calendar: Calendar = .current, language: AppLanguage = .ui) -> String {
        let formatter = DateFormatter()
        formatter.calendar = calendar
        formatter.timeZone = calendar.timeZone
        formatter.locale = language.formattingLocale
        let today = calendar.isDate(date, inSameDayAs: now)
        switch language {
        case .zh:
            formatter.dateFormat = today ? "HH:mm" : "M月d日 HH:mm"
        case .en:
            // 12 小时制（2026-12-12）：en_US 的读者不看「14:05」。
            formatter.setLocalizedDateFormatFromTemplate(today ? "jmm" : "MMMd jmm")
        }
        return formatter.string(from: date)
    }

    /// 会话列表一行里的「最后活动时间」（2026-12-12）。`last_active_at` 是 task-server 给的 ISO 串，**UTC**
    /// （`2026-12-12T06:05:33.123456+00:00`）；以前直接截字符串显示成「12-12 06:05」，是 UTC 的钟点，
    /// 不是用户这里的。现在换到本地时区，按界面语言排（和 `clock` 同一套）。
    /// 串里不带时区（演示模式的假数据）按本地时间算；认不出来的原样显示。
    static func sessionTime(_ iso: String, now: Date = Date(), calendar: Calendar = .current, language: AppLanguage = .ui) -> String {
        guard !iso.isEmpty else { return "" }
        guard let date = parseISO(iso, calendar: calendar) else { return iso }
        return clock(date, now: now, calendar: calendar, language: language)
    }

    static func parseISO(_ iso: String, calendar: Calendar = .current) -> Date? {
        let pattern = #"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$"#
        guard let re = try? NSRegularExpression(pattern: pattern),
              let m = re.firstMatch(in: iso, range: NSRange(iso.startIndex..., in: iso)) else { return nil }
        func part(_ i: Int) -> String? {
            Range(m.range(at: i), in: iso).map { String(iso[$0]) }
        }
        var c = DateComponents()
        c.year = part(1).flatMap(Int.init)
        c.month = part(2).flatMap(Int.init)
        c.day = part(3).flatMap(Int.init)
        c.hour = part(4).flatMap(Int.init)
        c.minute = part(5).flatMap(Int.init)
        c.second = part(6).flatMap(Int.init) ?? 0
        var gregorian = Calendar(identifier: .gregorian)
        if let zone = part(7) {
            if zone == "Z" {
                gregorian.timeZone = TimeZone(secondsFromGMT: 0)!
            } else {
                let digits = zone.dropFirst().replacingOccurrences(of: ":", with: "")
                guard digits.count == 4, let hh = Int(digits.prefix(2)), let mm = Int(digits.suffix(2)),
                      let tz = TimeZone(secondsFromGMT: (zone.hasPrefix("-") ? -1 : 1) * (hh * 3600 + mm * 60)) else { return nil }
                gregorian.timeZone = tz
            }
        } else {
            gregorian.timeZone = calendar.timeZone
        }
        return gregorian.date(from: c)
    }
}

/// 「服务状态」里的一行。**拿不到就是「未知」，绝不显示成「正常」。**
struct ServiceHealth: Equatable, Sendable {
    enum Tone: Equatable, Sendable {
        case ok
        case bad
        case unknown
    }

    var tone: Tone
    /// 「正常」「异常」「未知」。
    var label: String
    /// 跟在后面的补充（服务商、原因）。
    var detail: String?

    /// task-server：`GET /health`。nil = 还没查过。
    static func taskServer(healthy: Bool?) -> ServiceHealth {
        switch healthy {
        case true?: return ServiceHealth(tone: .ok, label: String(localized: "正常"))
        case false?: return ServiceHealth(tone: .bad, label: String(localized: "异常"), detail: String(localized: "没在跑，网关开着也派不了活"))
        case nil: return ServiceHealth(tone: .unknown, label: String(localized: "未知"))
        }
    }

    /// 语音识别：看网关 `status` 帧里的 `asr`。网关没开 / Mac 这边没连上 /
    /// 老网关不报——都是「未知」。
    ///
    /// `cloudSpeech`（2026-11-30）：网关说火山凭据没配（`configured == false`）时，这一行是灰的
    /// 「未配置（可选）」+ 一句「iPhone 本机语音不用它」，不说「未知 · 网关启动后还没识别过」——
    /// 那句让人以为是坏了。老网关不报（nil）照旧。
    static func asr(
        _ report: AsrHealthReport?,
        gateway: GatewayConsole.SwitchState,
        cloudSpeech: CloudSpeechReport? = nil,
        now: Date = Date(),
        calendar: Calendar = .current
    ) -> ServiceHealth {
        if let off = notConfigured(cloudSpeech, gateway: gateway) { return off }
        return speech(report, gateway: gateway, idle: String(localized: "网关启动后还没识别过"), fallbackError: String(localized: "最近一次识别出了永久性错误"), now: now, calendar: calendar)
    }

    /// 语音合成（2026-10-03）：看网关 `status` 帧里的 `tts`，判法和语音识别一样。
    static func tts(
        _ report: AsrHealthReport?,
        gateway: GatewayConsole.SwitchState,
        cloudSpeech: CloudSpeechReport? = nil,
        now: Date = Date(),
        calendar: Calendar = .current
    ) -> ServiceHealth {
        if let off = notConfigured(cloudSpeech, gateway: gateway) { return off }
        return speech(report, gateway: gateway, idle: String(localized: "网关启动后还没合成过"), fallbackError: String(localized: "最近一次合成出了永久性错误"), now: now, calendar: calendar)
    }

    /// 云端语音没配：中性的灰点，不是故障。网关没开时照旧说「未知 · 网关关着」（那时这份报告是旧的）。
    private static func notConfigured(_ cloudSpeech: CloudSpeechReport?, gateway: GatewayConsole.SwitchState) -> ServiceHealth? {
        guard gateway == .on, let cloudSpeech, !cloudSpeech.configured else { return nil }
        return ServiceHealth(
            tone: .unknown,
            label: String(localized: "未配置（可选）"),
            detail: String(localized: "云端语音没配，iPhone 的本机识别和本机播报不用它")
        )
    }

    private static func speech(
        _ report: AsrHealthReport?,
        gateway: GatewayConsole.SwitchState,
        idle: String,
        fallbackError: String,
        now: Date,
        calendar: Calendar
    ) -> ServiceHealth {
        guard gateway == .on else {
            return ServiceHealth(tone: .unknown, label: String(localized: "未知"), detail: gateway == .off ? String(localized: "网关关着") : nil)
        }
        guard let report else { return ServiceHealth(tone: .unknown, label: String(localized: "未知")) }
        let provider = report.provider
        switch report.state {
        case .ok:
            return ServiceHealth(tone: .ok, label: String(localized: "正常"), detail: provider)
        case .unknown:
            return ServiceHealth(
                tone: .unknown,
                label: String(localized: "未知"),
                detail: [provider, idle].compactMap { $0 }.joined(separator: " · ")
            )
        case .error:
            var why = report.error ?? fallbackError
            if let at = report.errorAt {
                why += String(localized: "（\(ConsoleText.clock(at, now: now, calendar: calendar))）")
            }
            return ServiceHealth(
                tone: .bad,
                label: String(localized: "异常"),
                detail: [provider, why].compactMap { $0 }.joined(separator: " · ")
            )
        }
    }
}

extension ServiceHealth {
    /// 今日花费：「≈ ¥0.42」+「识别 3 分 12 秒 · 合成 1840 字」（2026-09-28）。
    ///
    /// 接近上限（服务端 `near_cap`，默认 80%）时整行变红并说清是哪一项快到了；
    /// 到了上限说「已停用」。网关没开 / 老网关不报 → 「未知」，不编一个 ¥0。
    static func spend(_ usage: UsageReport?, gateway: GatewayConsole.SwitchState) -> ServiceHealth {
        guard gateway == .on else {
            return ServiceHealth(tone: .unknown, label: String(localized: "未知"), detail: gateway == .off ? String(localized: "网关关着") : nil)
        }
        guard let usage else { return ServiceHealth(tone: .unknown, label: String(localized: "未知")) }
        let label = String(localized: "今日 ≈ ¥\(String(format: "%.2f", usage.estimatedYuan))")
        var parts = [
            String(localized: "识别 \(ConsoleText.speechDuration(seconds: usage.asrSeconds))"),
            String(localized: "合成 \(String(usage.ttsChars)) 字"),
        ]
        if usage.asrBlocked || usage.ttsBlocked {
            switch (usage.asrBlocked, usage.ttsBlocked) {
            case (true, true): parts.append(String(localized: "识别、合成已到今日上限，已停用，明天自动恢复"))
            case (true, false): parts.append(String(localized: "识别已到今日上限，已停用，明天自动恢复"))
            default: parts.append(String(localized: "合成已到今日上限，已停用，明天自动恢复"))
            }
            return ServiceHealth(tone: .bad, label: label, detail: parts.joined(separator: " · "))
        }
        if usage.nearCap {
            parts.append(String(localized: "接近今日上限（识别 \(ConsoleText.speechDuration(seconds: usage.asrCapSeconds)) / 合成 \(String(usage.ttsCapChars)) 字）"))
            return ServiceHealth(tone: .bad, label: label, detail: parts.joined(separator: " · "))
        }
        return ServiceHealth(tone: .ok, label: label, detail: parts.joined(separator: " · "))
    }
}

extension ConsoleText {
    /// 「3 分 12 秒」「45 秒」「1 小时 5 分」。花费那一行按秒计价，比 `duration`
    /// 精确到秒。
    static func speechDuration(seconds: Int) -> String {
        let s = max(0, seconds)
        if s < 60 { return String(localized: "\(s) 秒") }
        if s < 3600 {
            let m = s / 60, r = s % 60
            return r == 0 ? String(localized: "\(m) 分") : String(localized: "\(m) 分 \(r) 秒")
        }
        let h = s / 3600, m = s % 3600 / 60
        return m == 0 ? String(localized: "\(h) 小时") : String(localized: "\(h) 小时 \(m) 分")
    }
}

/// Mac 自己那条 WS 此刻怎么样，控制台只分这几档。
///
/// 为什么要分：`gatewayStatus` 是 nil 的时候，以前一律说「Mac 这边还没连上
/// 网关，看不到手机」——可网关刚打开那几秒 Mac 只是**还在连**，用户看见
/// 「没连上」以为坏了（2026-09-28）。过渡期要说「正在连接」，真连不上
/// （token 不对、地址错）才说连不上。
enum ConsoleLink: Equatable, Sendable {
    case connected
    /// 正在握手。
    case connecting
    /// 断着，躺在退避里等下一次重连。
    case waiting
    /// 连不上而且不会自己好：token 不对，或者地址根本不对。
    case broken
    /// 还没开始连（没配置）。
    case idle
    // 从 `GatewayClient.Status` 换过来的那一下在 GatewayClient.swift 里
    // （`ConsoleLink.from`）：单测 bundle 只编 Protocol 这一层，不带网络层。
}

/// 控制台「手机」一节的头两行。
struct PhoneSummary: Equatable, Sendable {
    enum Tone: Equatable, Sendable {
        case connected
        case disconnected
        case unknown
    }

    var tone: Tone
    var headline: String
    var hint: String?

    static func make(
        gateway: GatewayConsole.SwitchState,
        status: GatewayStatus?,
        phoneEverSeen: Bool,
        link: ConsoleLink = .connected
    ) -> PhoneSummary {
        switch gateway {
        case .off:
            return PhoneSummary(tone: .disconnected, headline: String(localized: "网关关着，手机连不上"), hint: String(localized: "把上面的开关打开"))
        case .unknown, .busy:
            return PhoneSummary(tone: .unknown, headline: String(localized: "查询中…"))
        case .on:
            break
        }
        guard let status else {
            // 还没拿到网关的「谁连着」。分清是在路上还是真连不上。
            switch link {
            case .connected:
                // 连上了，`status` 那一帧还没回来（下一轮刷新就有）。
                return PhoneSummary(tone: .unknown, headline: String(localized: "正在问网关谁连着…"))
            case .connecting, .waiting, .idle:
                return PhoneSummary(tone: .unknown, headline: String(localized: "正在连接网关…"))
            case .broken:
                return PhoneSummary(
                    tone: .unknown,
                    headline: String(localized: "Mac 这边连不上网关，看不到手机"),
                    hint: String(localized: "检查设置页的地址和 token")
                )
            }
        }
        if let longest = status.phones.max(by: { $0.connectedSeconds < $1.connectedSeconds }) {
            return PhoneSummary(
                tone: .connected,
                headline: String(localized: "iPhone 已连上 · \(ConsoleText.duration(seconds: longest.connectedSeconds))")
            )
        }
        if phoneEverSeen {
            return PhoneSummary(
                tone: .disconnected,
                headline: String(localized: "已配对，但现在没连上"),
                hint: String(localized: "在手机上打开 Ahoy 就会自己连上")
            )
        }
        return PhoneSummary(
            tone: .disconnected,
            headline: String(localized: "还没配过对"),
            hint: String(localized: "点「显示配对码」，用 iPhone 相机扫")
        )
    }
}

/// 配对码什么时候收。码里就是能给 Claude Code 派活的凭据，**宁可多收**。
enum PairingCodeGuard {
    enum Event: Equatable, Sendable {
        /// 侧栏切了一项。
        case sectionChanged(to: ConsoleSection)
        /// 主窗口失去焦点（切到别的 App、点了菜单栏）。
        case windowResignedKey
        /// 控制台这一页不在屏幕上了（窗口关了、页面换了）。
        case disappeared
        /// 2 分钟到了。
        case expired
        /// 用户点了「收起」。
        case dismissed
    }

    /// 自动收起的时限（秒）。
    static let lifetime: UInt64 = 120

    /// 这件事发生之后码还能不能挂着。只有「切回的还是控制台」这一种可以。
    static func keepsShowing(after event: Event) -> Bool {
        if case .sectionChanged(to: .console) = event { return true }
        return false
    }
}

/// 菜单栏精简版那一行。开关状态 + 手机连没连上，**不带任何数字**。
enum MenuBarSummary {
    static func line(gateway: GatewayConsole.SwitchState, status: GatewayStatus?, link: ConsoleLink = .connected) -> String {
        switch gateway {
        case .unknown: return String(localized: "网关 · 查询中…")
        case .off: return String(localized: "网关已关闭")
        case .busy(let text): return String(localized: "网关 · \(text)")
        case .on:
            guard let status else {
                switch link {
                case .connected: return String(localized: "网关运行中 · 手机状态未知")
                case .connecting, .waiting, .idle: return String(localized: "网关运行中 · 正在连接…")
                case .broken: return String(localized: "网关运行中 · Mac 连不上")
                }
            }
            return status.phones.isEmpty ? String(localized: "网关运行中 · 手机没连上") : String(localized: "网关运行中 · iPhone 已连上")
        }
    }
}
