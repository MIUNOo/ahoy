// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── Mac 网关控制台（2026-09-16）────────────────────────────────
//
// 方案见 `docs/2026-09-16-Mac控制台方案.md`，2026-09-24 按
// `docs/2026-09-24-面板重设计与自动配对方案.md` 加了大开关（`switchState`）、
// 菜单栏图标、按平台认手机。以前住在 `Models.swift` 里（那时工程不许新建
// 文件），前置条件解开后搬到这里。放在 Protocol 目录是为了编进单测 target：
// 帧的解码、时长的措辞、"我主动重启"和"它自己崩了"的区分、开关长什么样，
// 都是最该被测钉住的部分。

/// `status` 帧里的一条连接：谁连着、连了多久、绑在哪个会话上。
///
/// 字段照服务端 `AppClient.snapshot()`。**`peer` 是 `IP:port`，不是设备名。**
/// `platform` 是 `hello.platform`（2026-09-24 加）：`ios` / `macos`，老客户端
/// 没有这个字段就是 nil。只要平台不要名字——iOS 16 起 `UIDevice.current.name`
/// 只返回「iPhone」，要真名得申请 entitlement，名字字段拿不到有用的值。
struct GatewayPeer: Identifiable, Equatable, Sendable {
    var peer: String
    /// ios / macos / nil（老客户端，没报）。
    var platform: String?
    /// 这条连接此刻绑在哪个 agent 会话上。停在列表页时是空的。
    var agentSessionID: String
    var connectedSeconds: Int

    /// `IP:port` 里的端口每条连接都不同，拿它当 id 够唯一——**这一点是要紧
    /// 的**：一台设备可以同时开好几条连接（用户的 iPhone 真这么干过，同一台
    /// 手机两个 CallSession），用 IP 当 id 的话两行会撞成一行。
    var id: String { peer }

    init(json: [String: JSONValue]) {
        peer = json["peer"]?.stringValue ?? "unknown"
        let raw = json["platform"]?.stringValue ?? ""
        platform = raw.isEmpty ? nil : raw
        agentSessionID = json["agent_session_id"]?.stringValue ?? ""
        connectedSeconds = json["connected_seconds"]?.intValue ?? 0
    }

    init(peer: String, platform: String? = nil, agentSessionID: String = "", connectedSeconds: Int = 0) {
        self.peer = peer
        self.platform = platform
        self.agentSessionID = agentSessionID
        self.connectedSeconds = connectedSeconds
    }

    /// 「连了多久」。菜单栏面板一行就那么宽，精确到秒没人看——超过一分钟
    /// 就只报分钟，超过一小时就报小时+分钟。
    var durationLabel: String {
        let seconds = max(0, connectedSeconds)
        if seconds < 60 { return String(localized: "\(seconds) 秒") }
        if seconds < 3600 { return String(localized: "\(seconds / 60) 分") }
        return String(localized: "\(seconds / 3600) 小时 \(seconds % 3600 / 60) 分")
    }

    /// 对端是不是本机回环地址。`peer` 形如 `127.0.0.1:55123` / `::1:55123`。
    var isLoopback: Bool {
        peer.hasPrefix("127.") || peer.hasPrefix("::1") || peer.hasPrefix("[::1]")
            || peer.hasPrefix("localhost")
    }

    /// 这条连接是不是手机。**Mac app 自己不算**——它连的是 127.0.0.1，以前
    /// 「N 个客户端连着」把它也数进去，手机一台没连时照样说「1 个」。
    ///
    /// 报了平台就信平台；没报（老版本 App、`scripts/ws-client.py`）才退回
    /// 按地址猜：回环地址是本机，别的算手机。
    var isPhone: Bool {
        if let platform { return platform == "ios" }
        return !isLoopback
    }
}

/// `status` 帧里的 `asr`：这个网关进程上语音识别最近是好是坏（2026-09-24）。
///
/// 判据在服务端 `voice_gateway.asr.AsrHealth`：最近一次永久性错误（配额耗尽、
/// 鉴权失败）之后还没正常回过话就是 `error`；正常回过话就是 `ok`；网关启动后
/// 一次都没识别过就是 `unknown`——**不装成正常**。
struct AsrHealthReport: Equatable, Sendable {
    enum State: String, Sendable {
        case ok
        case error
        case unknown
    }

    var state: State
    /// 「豆包 2.0」这类标注。服务端从资源 ID 推不出来就是 nil，界面就不写。
    var provider: String?
    /// 永久错误的人话（服务端 `user_message_for` 给的），只在 `error` 时有。
    var error: String?
    /// 出错时刻（Unix 秒），只在 `error` 时有。
    var errorAt: Date?

    init?(json: [String: JSONValue]?) {
        guard let json else { return nil }
        // 认不出的 state 一律当 unknown：宁可说「未知」，也不说「正常」。
        state = json["state"]?.stringValue.flatMap(State.init(rawValue:)) ?? .unknown
        provider = json["provider"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        error = json["error"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        errorAt = json["error_at"]?.intValue.map { Date(timeIntervalSince1970: TimeInterval($0)) }
    }

    init(state: State, provider: String? = nil, error: String? = nil, errorAt: Date? = nil) {
        self.state = state
        self.provider = provider
        self.error = error
        self.errorAt = errorAt
    }
}

/// `status` 帧里的 `cloud_speech`（2026-11-29）：这台 Mac 的 `.env` 里火山凭据配没配。
/// `missing` 是缺的那几个变量**名**（从不带值）。没配时网关照常干活，只有手机本机语音有声音。
struct CloudSpeechReport: Equatable, Sendable {
    var configured: Bool
    var missing: [String]

    init?(json: [String: JSONValue]?) {
        guard let json, let configured = json["configured"]?.boolValue else { return nil }
        self.configured = configured
        missing = (json["missing"]?.arrayValue ?? []).compactMap(\.stringValue)
    }

    init(configured: Bool, missing: [String] = []) {
        self.configured = configured
        self.missing = missing
    }
}

/// `status` 帧里的 `usage`：今天（网关所在 Mac 的本地自然日）在火山上用了多少、
/// 估算花了多少钱（2026-09-28）。计数和上限在服务端 `voice_gateway.usage`。
struct UsageReport: Equatable, Sendable {
    var asrSeconds: Int
    var ttsChars: Int
    var estimatedYuan: Double
    /// 上限，0 = 不设。
    var asrCapSeconds: Int
    var ttsCapChars: Int
    var nearCap: Bool
    var asrBlocked: Bool
    var ttsBlocked: Bool

    init?(json: [String: JSONValue]?) {
        guard let json else { return nil }
        asrSeconds = json["asr_seconds"]?.intValue ?? 0
        ttsChars = json["tts_chars"]?.intValue ?? 0
        estimatedYuan = json["estimated_yuan"]?.doubleValue ?? 0
        asrCapSeconds = json["asr_cap_seconds"]?.intValue ?? 0
        ttsCapChars = json["tts_cap_chars"]?.intValue ?? 0
        nearCap = json["near_cap"]?.boolValue ?? false
        asrBlocked = json["asr_blocked"]?.boolValue ?? false
        ttsBlocked = json["tts_blocked"]?.boolValue ?? false
    }

    init(
        asrSeconds: Int, ttsChars: Int, estimatedYuan: Double,
        asrCapSeconds: Int = 3600, ttsCapChars: Int = 20000,
        nearCap: Bool = false, asrBlocked: Bool = false, ttsBlocked: Bool = false
    ) {
        self.asrSeconds = asrSeconds
        self.ttsChars = ttsChars
        self.estimatedYuan = estimatedYuan
        self.asrCapSeconds = asrCapSeconds
        self.ttsCapChars = ttsCapChars
        self.nearCap = nearCap
        self.asrBlocked = asrBlocked
        self.ttsBlocked = ttsBlocked
    }
}

/// `status` 帧：这个网关进程上此刻谁连着；2026-09-24 起还带网关跑了多久、
/// 语音识别好不好（老网关不带这两样，对应字段就是 nil，控制台显示「未知」）。
struct GatewayStatus: Equatable, Sendable {
    var count: Int
    var clients: [GatewayPeer]
    /// 网关进程跑了多少秒。
    var uptimeSeconds: Int?
    var asr: AsrHealthReport?
    /// 语音合成好不好（2026-10-03）：和 `asr` 同一个形状，服务端 `voice_gateway.tts.TtsHealth`。
    /// 老网关不带就是 nil，控制台显示「未知」。
    var tts: AsrHealthReport?
    /// 今日花费（2026-09-28）。老网关不带就是 nil，控制台显示「未知」。
    var usage: UsageReport?
    /// 云端语音（火山）配没配（2026-11-29，`cloud_speech: {configured, missing}`）。老网关不带就是 nil，
    /// 控制台照旧。
    var cloudSpeech: CloudSpeechReport?

    init(json: [String: JSONValue]) {
        let rows = (json["clients"]?.arrayValue ?? []).compactMap(\.objectValue)
        clients = rows.map(GatewayPeer.init(json:))
        // 服务端给的 count 优先：它数的是自己手上那个集合，而 clients 数组
        // 将来可能被截断（连接多到一屏放不下时）。缺了才拿数组长度兜底。
        count = json["count"]?.intValue ?? clients.count
        uptimeSeconds = json["uptime_seconds"]?.intValue
        asr = AsrHealthReport(json: json["asr"]?.objectValue)
        tts = AsrHealthReport(json: json["tts"]?.objectValue)
        usage = UsageReport(json: json["usage"]?.objectValue)
        cloudSpeech = CloudSpeechReport(json: json["cloud_speech"]?.objectValue)
    }

    init(
        count: Int, clients: [GatewayPeer], uptimeSeconds: Int? = nil,
        asr: AsrHealthReport? = nil, tts: AsrHealthReport? = nil, usage: UsageReport? = nil,
        cloudSpeech: CloudSpeechReport? = nil
    ) {
        self.count = count
        self.clients = clients
        self.uptimeSeconds = uptimeSeconds
        self.asr = asr
        self.tts = tts
        self.usage = usage
        self.cloudSpeech = cloudSpeech
    }

    var summary: String {
        count == 0 ? String(localized: "没有客户端连着") : String(localized: "\(count) 个客户端连着")
    }

    /// 手机那几条连接。
    var phones: [GatewayPeer] { clients.filter(\.isPhone) }

    /// 面板「手机」一节那一句。**不出现数字**（和「等你处理」那几句的
    /// 「N 个……」撞了结构，扫一眼只记得住数字）：连着就说连了多久（取连得
    /// 最久的那条），没连就说没连。
    var phoneLine: String? {
        guard let longest = phones.max(by: { $0.connectedSeconds < $1.connectedSeconds }) else {
            return nil
        }
        return String(localized: "iPhone 已连上 · \(longest.durationLabel)")
    }
}

/// 面板「等你处理」一节。权限和播报**分开说**：用户要的是「有几件什么事」，
/// 不是一个总数（以前那句「N 个会话在等你」把两样混在一起）。
enum AttentionSummary {
    static func lines(for sessions: [AgentSessionInfo]) -> [String] {
        let live = sessions.filter { !$0.archived }
        let waiting = live.filter(\.needsDecision).count
        let unread = live.reduce(0) { $0 + max(0, $1.unreadReports) }
        var lines: [String] = []
        if waiting > 0 { lines.append(String(localized: "\(waiting) 个会话等你批准")) }
        // 「没听」→「没看」（2026-10-05）：会话页上看到文字也算读过了。
        if unread > 0 { lines.append(String(localized: "\(unread) 条汇报还没看")) }
        return lines
    }

    /// 侧栏「会话」那一项上的数字：**有几个会话有事找你**（等批准，或有没看
    /// 的汇报）。按会话数，不按事件数——点进去看到的是会话列表，数字要和
    /// 列表里亮着的行（橙点 + 蓝点）对得上。0 = 不挂。
    ///
    /// 汇报看过就灭（2026-10-05），所以把它算进来不会让数字赖着不走；只数等批准
    /// 的话，一条没看的汇报在侧栏上就完全看不出来。
    static func sessionsNeedingYou(_ sessions: [AgentSessionInfo]) -> Int {
        sessions.filter { !$0.archived && $0.needsAttention }.count
    }
}

/// 控制台上一条「没办成」（2026-11-30，开源前）：默认一句人话（什么没成、试什么）+「打开日志」按钮；
/// 退出码和脚本输出只在设置里打开「诊断信息」时出现。
///
/// 以前红字是「启动失败（退出码 1）：<脚本最后一行>。日志在 ~/Library/Logs/speech2agent/」——
/// 对用户来说两样都看不懂，路径还得自己去 Finder 里找。
struct ConsoleProblem: Equatable, Sendable {
    /// 「打开日志」打开哪份。文件名就是 LaunchAgent 的 label（`install-launchagents.sh` 定的）。
    enum Log: Equatable, Sendable {
        case gateway
        case taskServer
        case remote
        /// 没有对应的那份（比如脚本根本没跑起来）：打开日志文件夹。
        case folder

        /// 对应哪个服务（`.folder` 没有）。
        var service: ServiceID? {
            switch self {
            case .gateway: return .gateway
            case .taskServer: return .taskServer
            case .remote: return .remote
            case .folder: return nil
            }
        }

        /// 仓库模式的文件名（`<label>.log`）。
        var fileName: String? {
            service.map { ServiceLayout.label($0, mode: .repository) + ".log" }
        }

        /// 日志文件（或文件夹）在哪，按这个布局（2026-12-06：文件名跟 `ServiceLayout.label` 走）。
        func url(in layout: ServiceLayout) -> URL {
            service.map(layout.logFile) ?? layout.logDirectory
        }

        /// 仓库模式下的位置。`home` 是家目录（单测传临时目录）。
        func url(home: URL) -> URL {
            let dir = ServiceLayout.logDirectory(home: home)
            return fileName.map { dir.appendingPathComponent($0) } ?? dir
        }
    }

    /// 默认给人看的那一句。
    var text: String
    /// 「诊断信息」打开时接在后面的明细：退出码、脚本输出最后一行。
    var diagnostic: String?
    var log: Log

    /// `gatewayctl.sh` 根本没跑起来（`GatewayCtl.run` 起进程失败时给的退出码）：多半是仓库路径不对。
    static let scriptNotRunExitCode: Int32 = -1

    /// `detail` 是不是 `scripts/gatewayctl.sh` 自己打印的那一行（2026-12-15）。脚本在仓库里、只说中文，App 这边
    /// 翻不了它；别的情况下那一行都是 App 自己写的（打包模式的 `BundledControl`、「另一种模式占着」、脚本没起来），
    /// 已经跟着界面语言走。只有仓库模式（从源码跑、或选了「继续用仓库模式」的人）会走到这里。
    static func detailIsScriptOutput(exitCode: Int32, mode: ServiceMode, serviceDetail: ServiceDetail?) -> Bool {
        mode == .repository && serviceDetail == nil && exitCode != scriptNotRunExitCode
    }

    /// 一次 `gatewayctl.sh` 退了非 0。`exitText` 是带退出码的那句（进诊断明细），`detail` 是脚本输出最后一行。
    ///
    /// 2026-12-06（WP7）：`mode` 决定「控制命令没跑起来」那句怎么说（仓库模式和以前一字不差）；`serviceDetail`
    /// 是控制器给的具体原因（要在登录项里允许、位置不对、另一种模式占着……），有它就说它。
    static func scriptFailed(plain: String, exitText: String, exitCode: Int32, detail: String?, log: Log,
                             mode: ServiceMode = .repository, serviceDetail: ServiceDetail? = nil) -> ConsoleProblem {
        var diagnostic = exitText
        if let detail = detail?.trimmingCharacters(in: .whitespacesAndNewlines), !detail.isEmpty {
            if detailIsScriptOutput(exitCode: exitCode, mode: mode, serviceDetail: serviceDetail) {
                // `gatewayctl.sh` 的原话（中文，App 管不着）：中文界面照旧「：<那一行>」，英文界面标明这是脚本的原样输出。
                diagnostic += String(localized: "SCRIPT_OUTPUT_DETAIL", defaultValue: "：\(detail)")
            } else {
                diagnostic += String(localized: "：\(detail)")
            }
        }
        if let serviceDetail {
            return ConsoleProblem(text: serviceDetail.userText, diagnostic: diagnostic, log: serviceDetail.log ?? log)
        }
        if exitCode == scriptNotRunExitCode {
            return ConsoleProblem(
                text: ServiceTexts.controlNotRun(mode),
                diagnostic: diagnostic,
                log: .folder
            )
        }
        return ConsoleProblem(text: plain, diagnostic: diagnostic, log: log)
    }
}

/// Mac 控制台的状态机：网关这个常驻进程在不在跑，以及**我按下的那次启停
/// 走到哪了**。
///
/// 两件事必须分开，这是整块功能里最容易做错的一处：
///
/// 1. **「网关活不活」≠「我这条 WS 连接活不活」。** `GatewayClient.status ==
///    .connected` 只证明握手成功过一次；网关崩了之后 `URLSessionWebSocketTask`
///    要等 `receive()` 抛异常才感知得到，中间有几秒到十几秒的滞后。所以
///    `run` 的真值只能来自一次独立查询（`gatewayctl.sh status ws` 的**退出
///    码**），不能拿连接状态顶替。
/// 2. **自己重启自己会打断自己的连接。** 点「重启」，`launchctl kickstart -k`
///    杀掉进程再拉起，App 自己那条 WS 必然断一次、重连一次，会话页会闪一条
///    「未连接网关」的红横幅——和「网关自己崩了」长得一模一样。用户只能猜
///    是不是自己按坏了。`phase` 就是用来把这两种断线分开的：只要它不是
///    `.idle`，这次断线就是我按出来的，横幅换个说法（见 `note`）。
///
/// 只管状态和判断（能单测），真正的副作用——跑 `Process()`、发 `status`
/// 帧、起闹钟——都交给 `AppModel`。和 `ReportHandoff` 同一个套路。
struct GatewayConsole: Equatable {
    /// 控制台上那三个按钮。`rawValue` 直接就是 `gatewayctl.sh` 的动作名。
    enum Action: String, CaseIterable, Sendable {
        case start
        case stop
        case restart

        var label: String {
            switch self {
            case .start: return String(localized: "启动")
            case .stop: return String(localized: "停止")
            case .restart: return String(localized: "重启")
            }
        }

        /// 拼句子用的几句（2026-11-28）：英文的动词要跟着句子变形，整句各写一份，不拿 `label` 拼。
        /// 中文和以前逐字一样。2026-11-30 起这句带退出码的只进诊断明细（`ConsoleProblem.diagnostic`），
        /// 默认给人看的是 `failedPlain`。
        func failedText(exitCode: Int32) -> String {
            switch self {
            case .start: return String(localized: "启动失败（退出码 \(exitCode)）")
            case .stop: return String(localized: "停止失败（退出码 \(exitCode)）")
            case .restart: return String(localized: "重启失败（退出码 \(exitCode)）")
            }
        }

        /// 网关开关没办成时默认那一句：什么没成 + 试什么。
        var failedPlain: String {
            switch self {
            case .start: return String(localized: "网关没能打开。再拨一次开关试试，还不行就看看日志。")
            case .stop: return String(localized: "网关没能关掉。稍等再拨一次开关，还不行就看看日志。")
            case .restart: return String(localized: "网关没能重启。试试先关再开，还不行就看看日志。")
            }
        }

        /// 远程服务没办成时默认那一句。
        var remoteFailedPlain: String {
            switch self {
            case .start: return String(localized: "远程服务没能打开。在「…」菜单里再试一次，还不行就看看日志。")
            case .stop: return String(localized: "远程服务没能停下。在「…」菜单里再试一次，还不行就看看日志。")
            case .restart: return String(localized: "远程服务没能重启。在「…」菜单里先停止再启动，还不行就看看日志。")
            }
        }

        var actingNote: String {
            switch self {
            case .start: return String(localized: "网关启动中，稍等")
            case .stop: return String(localized: "网关停止中，稍等")
            case .restart: return String(localized: "网关重启中，稍等")
            }
        }

        var reconnectingNote: String {
            switch self {
            case .start: return String(localized: "网关已启动，正在重新连接…")
            case .stop: return String(localized: "网关已停止，正在重新连接…")
            case .restart: return String(localized: "网关已重启，正在重新连接…")
            }
        }

        var gaveUpText: String {
            switch self {
            case .start: return String(localized: "启动之后一直没能重新连上网关，检查设置页的地址和 token")
            case .stop: return String(localized: "停止之后一直没能重新连上网关，检查设置页的地址和 token")
            case .restart: return String(localized: "重启之后一直没能重新连上网关，检查设置页的地址和 token")
            }
        }

        /// 远程服务（iroh）那一行的失败说明（诊断明细里那句，带退出码）。
        func remoteFailedText(exitCode: Int32) -> String {
            switch self {
            case .start: return String(localized: "远程服务启动失败（退出码 \(exitCode)）")
            case .stop: return String(localized: "远程服务停止失败（退出码 \(exitCode)）")
            case .restart: return String(localized: "远程服务重启失败（退出码 \(exitCode)）")
            }
        }
    }

    /// 网关进程此刻在不在跑。**`unknown` 不等于 `stopped`**：还没查过就说
    /// 「已停止」，用户会以为自己的网关挂了，然后去按一下本来不必按的启动。
    enum Run: Equatable, Sendable {
        case unknown
        case running
        case stopped
    }

    /// 「我正在动它」走到哪了。
    enum Phase: Equatable, Sendable {
        case idle
        /// 脚本还在跑（`launchctl` 那一下要两三秒）。
        case acting(Action)
        /// 脚本跑完了，在等我自己那条 WS 重新连上来。
        ///
        /// 为什么要多这一档：脚本一退出就把状态清成 `.idle` 的话，接下来
        /// 那几秒重连期间横幅又变回「未连接网关」的红色——用户刚按完重启
        /// 就看见一条报错，正是这一档要避免的体验。
        case waitingForReconnect(Action)
        /// 停止脚本退 0 了，在等一次**脚本退出之后才发出**的状态查询确认「真停了」
        /// （2026-10-05，开关回弹）。
        ///
        /// 为什么不能退 0 就直接落到「已关闭」：落回 `.idle` 的那一刻起，任何一个
        /// 「在跑」的信号都会把开关拨回去——脚本跑之前就发出去、这时才回来的那次
        /// 状态查询，网关还在收尾那零点几秒里的一次查询，Mac 自己那条还没察觉断线
        /// 的 WS。真机日志里每一次「停止」之后几十毫秒都有一次只在 `run == .running`
        /// 时才会发生的静默重连，第二下「停止」就是这么来的。所以停止之后开关继续
        /// 转圈说「正在关…」，直到一次新鲜的查询说「没在跑」；一直说在跑，到
        /// `stopConfirmSeconds` 才算真没关掉，回滚并说原因。
        case confirmingStop
    }

    private(set) var run: Run = .unknown
    private(set) var phase: Phase = .idle
    /// 动作的「代」（2026-10-05）。按下按钮、脚本跑完各加一次。
    ///
    /// 一次状态查询要 fork 一个 bash，几十毫秒；一次停止脚本也就二十几毫秒。
    /// 查询发出去时记下当时的代（`token`），回来时代已经变了，就说明它看到的是
    /// 动作**之前**的世界——不算数。没有这一条的话，刷新循环里一次恰好在按下
    /// 之前发出的查询会在停止完成之后回来说「在跑」，把开关拨回去。
    private(set) var epoch = 0
    /// 进入 `.confirmingStop` 的时刻。
    private var confirmingSince: Date?
    /// 脚本还在跑的时候，我那条 WS 已经连上来了（2026-09-28 真机：`gatewayctl
    /// start` 两秒才退，网关第一秒就开始监听、Mac 的退避恰好那一刻重试成功）。
    /// 不记下来的话，脚本退出后就一直「等重连」——而重连早就发生过、不会再来，
    /// 30 秒后误报「启动之后一直没能重新连上网关」。
    private var reconnectedWhileActing = false

    /// 打开开关之后，每隔这么久催一次自己那条 WS，直到连上或者到 `connectBurstSeconds`。
    /// `gatewayctl start` 退出 0 只说明 launchd 把进程拉起来了；Python 进程
    /// import 完、绑上 8092 还要一两秒。这之前连必然被拒，而被拒一次退避就
    /// 往上翻（Mac 上封顶 30 秒）。
    static let connectBurstInterval: Double = 0.5
    static let connectBurstSeconds: Double = 15
    /// 停止之后最多等这么久让状态查询说「没在跑」。`gatewayctl stop` 自己会等进程
    /// 退干净（最多 10 秒）才退 0，这里只是兜住「脚本说停了、launchd 却还挂着它」。
    static let stopConfirmSeconds: Double = 8
    /// 确认停止期间多久查一次。
    static let stopConfirmInterval: Double = 0.3
    /// 上一次操作失败了的话，这里是给人看的那句话（+ 诊断明细、日志在哪，见 `ConsoleProblem`）。
    private(set) var failure: ConsoleProblem?

    /// 退出码 → 状态。**只看退出码**：`gatewayctl.sh` 打印的是
    /// 「运行中（launchd，登录自启）」这类给人读的中文，脚本改一个字，
    /// 任何字符串匹配都会**静默**失效（不报错，只是从此永远显示错的）。
    static func run(forExitCode code: Int32) -> Run {
        code == 0 ? .running : .stopped
    }

    /// 发一次状态查询之前取一下：回来时交给 `observed(exitCode:token:)`。
    var token: Int { epoch }

    /// 查到了一次状态。
    ///
    /// **我正在动它的时候，查到什么都不算数**：`restart` 中间必然有一小段
    /// 端口没人监听，这时的查询结果是「已停止」——照单全收的话，用户刚点
    /// 完重启就看见「网关：已停止」，然后手贱再点一次启动。
    ///
    /// **发出去之后动作有过进展的查询也不算数**（`token` 对不上，2026-10-05）：
    /// 它看到的是动作之前的世界。`token` 为 nil = 调用方不在乎（单测、一次性查询）。
    ///
    /// 停止之后的确认期（`.confirmingStop`）：说「没在跑」就落到「已关闭」；说
    /// 「在跑」先不理，过了 `stopConfirmSeconds` 还这么说才算真没关掉。
    @discardableResult
    mutating func observed(exitCode: Int32, token: Int? = nil, now: Date = Date()) -> Bool {
        if let token, token != epoch { return false }
        switch phase {
        case .idle:
            run = Self.run(forExitCode: exitCode)
            return true
        case .confirmingStop:
            if Self.run(forExitCode: exitCode) == .stopped {
                run = .stopped
                phase = .idle
                confirmingSince = nil
                return true
            }
            let since = confirmingSince ?? now
            guard now.timeIntervalSince(since) >= Self.stopConfirmSeconds else { return false }
            run = .running
            phase = .idle
            confirmingSince = nil
            epoch += 1
            failure = ConsoleProblem(
                text: String(localized: "关闭之后网关还在运行，没能关掉。再拨一次开关试试，还不行就看看日志。"),
                diagnostic: String(localized: "等了 \(String(Int(Self.stopConfirmSeconds))) 秒，状态查询仍说在运行"),
                log: .gateway
            )
            return true
        case .acting, .waitingForReconnect:
            return false
        }
    }

    /// 按下了一个按钮。返回 false = 上一个动作还没跑完，这一下不该再发。
    @discardableResult
    mutating func begin(_ action: Action) -> Bool {
        guard phase == .idle else { return false }
        phase = .acting(action)
        epoch += 1
        failure = nil
        reconnectedWhileActing = false
        return true
    }

    /// 脚本跑完了。`detail`：脚本输出的最后一行，失败时进诊断明细（不参与判断）。
    /// `mode` / `serviceDetail`（2026-12-06，WP7）：只影响失败时那句话怎么说，见 `ConsoleProblem.scriptFailed`。
    mutating func finished(exitCode: Int32, detail: String? = nil, mode: ServiceMode = .repository,
                           serviceDetail: ServiceDetail? = nil, now: Date = Date()) {
        guard case .acting(let action) = phase else { return }
        epoch += 1
        guard exitCode == 0 else {
            phase = .idle
            failure = ConsoleProblem.scriptFailed(
                plain: action.failedPlain,
                exitText: action.failedText(exitCode: exitCode),
                exitCode: exitCode,
                detail: detail,
                log: .gateway,
                mode: mode,
                serviceDetail: serviceDetail
            )
            return
        }
        failure = nil
        switch action {
        case .stop:
            // 乐观写一下，但开关继续转圈，等一次新鲜的查询确认（见 `.confirmingStop`）。
            run = .stopped
            phase = .confirmingStop
            confirmingSince = now
        case .start, .restart:
            // 乐观写一下：`gatewayctl.sh start` 自己会先确认 launchd 起来了
            // 才退 0。不过这个值只顶到下一次 `observed()`，那才是权威的。
            run = .running
            // 脚本跑着的时候就已经连回来了：没什么可等的。
            phase = reconnectedWhileActing ? .idle : .waitingForReconnect(action)
        }
        reconnectedWhileActing = false
    }

    /// 我那条 WS 连回来了。脚本还没跑完就连上的也记着（见 `reconnectedWhileActing`）。
    mutating func reconnected() {
        switch phase {
        case .waitingForReconnect:
            phase = .idle
        case .acting(let action) where action != .stop:
            reconnectedWhileActing = true
        default:
            break
        }
    }

    /// 网关在跑、我那条 WS 却躺在退避里：该催它立刻连一次。
    ///
    /// 覆盖「网关不是从这个开关起来的」——终端里 `gatewayctl.sh start`、
    /// 登录时 launchd 自己拉起、崩了被 KeepAlive 拉回来。这些时候没人喊
    /// `reconnectNow`，Mac 上的退避最长要等 30 秒，控制台这 30 秒里一直说
    /// 看不到手机，而手机其实早连上了。
    static func shouldKick(run: Run, link: ConsoleLink) -> Bool {
        run == .running && link == .waiting
    }

    /// 同上，再加一条：**正在动它的时候不催**（停止的确认期里尤其不能催——
    /// 催出去的那次重连可能恰好撞上还没收尾的网关，Mac 那条连接一连上，
    /// 「连着 = 在跑」就会把开关拨回去）。
    func shouldKick(link: ConsoleLink) -> Bool {
        isIdle && Self.shouldKick(run: run, link: link)
    }

    /// 等太久了还没连回来。**不把 run 改成 stopped**：网关可能好好地跑着，
    /// 连不上的原因在别处（地址改了、token 不对）。只说清楚"没连回来"。
    ///
    /// `serviceDetail`（2026-12-07）：控制器查出了具体原因（打包模式：网关的端口被别的进程占着，自己这份没在跑）
    /// 就说它，不说「检查设置页的地址和 token」——那时地址和 token 都没错。
    mutating func gaveUpWaiting(serviceDetail: ServiceDetail? = nil) {
        guard case .waitingForReconnect(let action) = phase else { return }
        phase = .idle
        if let serviceDetail {
            failure = ConsoleProblem(text: serviceDetail.userText, diagnostic: action.gaveUpText,
                                     log: serviceDetail.log ?? .gateway)
        } else {
            failure = ConsoleProblem(text: action.gaveUpText, diagnostic: nil, log: .gateway)
        }
    }

    var isIdle: Bool { phase == .idle }

    var isWaitingForReconnect: Bool {
        if case .waitingForReconnect = phase { return true }
        return false
    }

    var isConfirmingStop: Bool { phase == .confirmingStop }

    /// 断线横幅那句话。**只有我自己按出来的那次断线才有值**——网关自己崩了
    /// 照旧走原来那条红的（见 `ConnectionBanner`）。
    var note: String? {
        switch phase {
        case .idle: return nil
        case .acting(let action): return action.actingNote
        case .waitingForReconnect(let action): return action.reconnectingNote
        case .confirmingStop: return String(localized: "网关停止中，稍等")
        }
    }

    /// 菜单栏面板上那一行。
    var statusLabel: String {
        if let note { return note }
        switch run {
        case .unknown: return String(localized: "网关：查询中…")
        case .running: return String(localized: "网关：运行中")
        case .stopped: return String(localized: "网关：已停止")
        }
    }

    /// 已经在跑了就没必要按「启动」；正在忙的时候三个都不给按。
    var canStart: Bool { isIdle && run != .running }
    var canStop: Bool { isIdle && run != .stopped }

    // ── 大开关（2026-09-24）──────────────────────────────

    /// 面板顶上那个大开关长什么样。视图只读它，不自己判断。
    ///
    /// 按下去之后开关**原地换成转圈 + 一句话**，不提前跳到目标位置：脚本
    /// 要跑两三秒，开关先跳过去再因为失败跳回来，用户会以为自己没按上。
    enum SwitchState: Equatable, Sendable {
        case unknown
        case on
        case off
        case busy(String)
    }

    var switchState: SwitchState {
        switch phase {
        case .acting(let action):
            switch action {
            case .start: return .busy(String(localized: "正在开…"))
            case .stop: return .busy(String(localized: "正在关…"))
            case .restart: return .busy(String(localized: "重启中…"))
            }
        case .waitingForReconnect:
            return .busy(String(localized: "已开，正在连上…"))
        case .confirmingStop:
            return .busy(String(localized: "正在关…"))
        case .idle:
            switch run {
            case .unknown: return .unknown
            case .running: return .on
            case .stopped: return .off
            }
        }
    }

    /// 开关旁边那句人话。**把关掉的代价写在开关旁边。**
    var switchSentence: String {
        switch switchState {
        case .unknown: return String(localized: "查询中…")
        case .on: return String(localized: "运行中 · 手机和回拨都靠它")
        case .off: return String(localized: "已关闭 · 手机连不上，干完活也不会回拨")
        case .busy(let text): return text
        }
    }

    /// Mac 自己那条 WS 连着 = 网关肯定在跑，不用再 fork 一个 bash 去查。
    /// 面板关着时图标全靠这一条和一个 30 秒的慢查询保持新鲜。
    ///
    /// `token`：这条连接是在哪一代连上的（2026-10-05）。停止之前就连着、还没
    /// 察觉断线的连接说明不了停止之后的事，不算数。nil = 刚刚才连上（新鲜）。
    @discardableResult
    mutating func observedOwnConnection(token: Int? = nil) -> Bool {
        guard phase == .idle else { return false }
        if let token, token != epoch { return false }
        run = .running
        return true
    }
}

/// 菜单栏图标。**跟开关走，不跟 Mac 自己那条 WS 走**——后者是代理指标，
/// 和「网关活不活」不是一回事（控制台方案风险 1）。
enum MenuBarIcon {
    static func name(ringing: Bool, switchState: GatewayConsole.SwitchState) -> String {
        if ringing { return "bell.badge.fill" }
        switch switchState {
        case .on: return "waveform.circle.fill"
        case .off: return "waveform.slash"
        case .unknown, .busy: return "waveform.circle"
        }
    }
}
