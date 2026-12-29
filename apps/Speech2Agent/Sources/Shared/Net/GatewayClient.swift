// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 和 voice-gateway 的那一条 WebSocket。
///
/// 只用 `URLSessionWebSocketTask`，不引任何三方库 —— 协议就是「文本帧是 JSON、
/// 二进制帧是裸 PCM」，Starscream 那套能力一个都用不上。
///
/// **断线重连**：指数退避 1→2→4…，iOS 前台封顶 5 秒、后台 30 秒（Mac 一律
/// 30 秒，见 `isForeground`），重连后由 `onReady` 那一侧重发
/// `hello` + `session_open{after_seq}`。补齐游标不放在这里：这一层不该知道
/// 「transcript 收到哪了」，那是会话状态的事（见 `AppModel.resumeAfterConnect`）。
///
/// **token 不对就停手**（2026-09-24）：服务端回 `error {code: "unauthorized"}`
/// 再以 close code 4003 关连接，看到任一个就置 `.unauthorized`、不再自动重试
/// ——以前把那帧 error 当成「连上了」，退避清零，每秒重连一次永不停止。
/// 为什么断的归类在 `ConnectionFailure`（`lastFailure`）。
///
/// **走哪条路**（2026-10-30，`TransportLadder`）：配对码里有 Mac 的 iroh id 时（iOS），开连接
/// 之前先选路——直连地址探一下（2.5 秒），不通就经 iroh（`IrohTunnel`，手机本地开个
/// 127.0.0.1 口）。选完照旧 `URLSessionWebSocketTask` 连过去，只是地址可能换成了本地口；
/// hello、心跳、背压、重连一样不差。上次哪条通了下次先试哪条（`lastWorkedRoute`）。
@MainActor
final class GatewayClient: ObservableObject {
    enum Status: Equatable {
        case idle
        case connecting
        case connected
        /// 断了，正在等第 n 次重连。
        case waiting(attempt: Int, seconds: Int)
        case failed(String)
        /// token 不对，**已停止自动重试**。等重新配对（`connect`）或手动重试。
        case unauthorized

        /// 状态栏那行小字（也进日志）。默认是人话；重连倒计时和次数只在 `diagnosticLabel` 里
        /// （「诊断信息」打开时，2026-11-30）。
        var label: String {
            switch self {
            case .idle: return String(localized: "未连接")
            case .connecting: return String(localized: "连接中…")
            case .connected: return String(localized: "已连接")
            case .waiting: return String(localized: "未连接，正在重连…")
            case .failed(let message): return String(localized: "连接失败：\(message)")
            case .unauthorized: return String(localized: "配对已失效，已停止重试")
            }
        }

        /// 「诊断信息」打开时状态栏那行：带重连倒计时和第几次。
        var diagnosticLabel: String {
            if case .waiting(let attempt, let seconds) = self {
                return String(localized: "断线，\(seconds)s 后重连（第 \(attempt) 次）")
            }
            return label
        }
    }

    @Published private(set) var status: Status = .idle
    /// 最近一次断线的原因。连上了就清掉。状态卡片按它换文案。
    @Published private(set) var lastFailure: ConnectionFailure?
    /// 这条连接走的哪条路（连上了才有值；断了保留最后一次的，状态看 `status`）。
    @Published private(set) var route: TransportRoute?
    /// 最近一次心跳的往返（毫秒）。设置页「当前路径」直连时的延迟就是它。
    @Published private(set) var heartbeatRTTms: Int?

    /// 上次通的是哪条路，开连接时先试它。`AppModel` 从 UserDefaults 填进来、连上后经
    /// `onRouteConnected` 存回去。
    var lastWorkedRoute: TransportRoute?
    /// 经某条路真连上了（收到第一帧）。
    var onRouteConnected: ((TransportRoute) -> Void)?

    /// 在不在前台：决定退避封顶 5 秒还是 30 秒（`ReconnectBackoff`）。
    /// iOS 由 `AppModel` 跟着 scenePhase 改；Mac 上一直当后台——它连的是
    /// 127.0.0.1，网关被开关关掉之后每 5 秒撞一次、日志一天上万行不值当，
    /// 而打开开关时 `AppModel.controlGateway` 会每 0.5 秒催一次 `reconnectNow`
    /// 直到连上（`reconnectUntilGatewayListens`）。
    #if os(iOS)
    var isForeground = true {
        didSet {
            // 从后台回来：App 可能被挂起过，隧道的本地监听口信不过了，下次经 iroh 连之前换一个
            // （`TunnelRepair`，2026-12-22）。还连着的那条不受影响——只在下次开连接时才换。
            if isForeground, !oldValue { tunnelRepair = max(tunnelRepair, .listener) }
        }
    }
    #else
    var isForeground = false
    #endif

    /// 有没有一条已经开出去的 socket。
    ///
    /// 判据不是「连上了」而是「hello 发出去了没」—— `openSocket()` 一建好
    /// task 就同步发 hello，所以 socket 非空就意味着这条连接的 hello 已经
    /// 在路上了，冷启动那个 `open_report` 字段再改也来不及（M6 验收时踩到：
    /// URL 到得比 hello 晚 28 毫秒，播报就此石沉大海）。
    var isOpen: Bool { socket != nil || demoSink != nil }

    /// 收到一帧文本。
    var onFrame: ((ServerFrame) -> Void)?
    /// 收到一帧下行 PCM（8k/16bit/mono，长度不保证是 320 的整数倍）。
    var onAudio: ((Data) -> Void)?
    /// 握手帧已发出、可以发 `session_open` 了。重连时也会再调一次 ——
    /// 补齐逻辑挂在这里，而不是散在各处的 `if 重连了`。
    var onReady: (() -> Void)?
    /// `hello.asr` 带什么（2026-10-20）：返回 `"client"` = 想用手机本机识别。每次开连接
    /// 都现问一次（引擎可能是连上之后才就绪的，那种由 `asr_mode` 帧补）。
    var helloASR: (() -> String?)?
    /// `hello.tts` 带什么（2026-10-21）：返回 `"client"` = 想用手机本机播报。每次开连接都现问一次。
    var helloTTS: (() -> String?)?
    /// `hello.lang` 带什么（2026-11-28）：`"zh"` / `"en"`。每次开连接都现问一次（设置页可能刚换过）。
    var helloLang: (() -> String?)?
    /// `hello.device_id` / `hello.presence`（2026-12-05 真推送，iOS）：每次开连接都现问一次。nil = 不带
    /// （Mac、以及没接线时，帧和以前一字不差）。老网关不认 hello 里多出来的键，带了也安全。
    var helloDeviceID: (() -> String?)?
    var helloPresence: (() -> PushPresence?)?
    /// `open_report` 带不带 `hold`（见 `ClientFrame.reportAccept`）。
    var helloHoldsReport: (() -> Bool)?

    private var url: URL?
    private var token: String = ""
    /// 配对码里 Mac 的 iroh 身份。nil = 只走直连（和 2026-10-30 之前一模一样）。
    private var iroh: IrohPeer?
    /// 正在选路（探直连 / 拨 iroh）。这段时间 socket 还没开，但连接「在路上」了。
    private var routeTask: Task<Void, Never>?
    /// 这一发 socket 走的路，连上时转正成 `route`。
    private var pendingRoute: TransportRoute = .direct
    #if os(iOS)
    /// 跟着 client 活（= 跟着 App 活），理由见 `IrohTunnel` 的注释。
    private let tunnel = IrohTunnel()
    #endif
    /// 下次经 iroh 开连接之前，隧道要先修多少（`TunnelRepair`）。
    private var tunnelRepair: TunnelRepair = .none
    /// 经 iroh 连续几次没连上（连上一次清零）。
    private var tunnelStrikes = 0
    /// 冷启动直达 / 接听时连接是断的：下一发 `hello` 要带上「我是来听这条
    /// 播报的」。
    ///
    /// **清掉的时机是「连接真的建起来了」，不是「hello 发出去了」**（M7 改）。
    /// `URLSessionWebSocketTask.resume()` 对一个还没起来的服务端照样"成功"，
    /// hello 的 send 几毫秒之后才回一句 `Could not connect to the server`——
    /// 原来在发完就清的话，那一发 hello 连同它捎带的播报一起石沉大海，后面
    /// 重连成功的那一发不带 open_report，服务端永远不知道用户按过接听。
    /// 模拟器上复现过：网关晚 5 秒起来，接听就此丢失。
    /// 现在留到 `receiveLoop` 收到第一帧（= 服务端确实答话了）才清。
    var openReportTask: String?
    private var socket: URLSessionWebSocketTask?
    private var receiveTask: Task<Void, Never>?
    private var reconnectTask: Task<Void, Never>?
    /// 心跳（2026-10-06，B1「连接卡顿」）：见 `startHeartbeat`。
    private var heartbeatTask: Task<Void, Never>?
    /// 隔多久问一次「还活着吗」、多久不回算断。
    ///
    /// 超时从 6 秒放宽到 15 秒（2026-10-19，远程连接不稳）：手机不在家、走
    /// Tailscale DERP 中继时 RTT 实测 330ms–1.3s，TCP 套 TCP 偶尔一抖就是好几秒，
    /// 6 秒会把一条只是慢、并没断的连接判死。以前 pong 还得排在积压的几秒音频
    /// 后面，现在上行有了背压（`AudioBackpressure`，在途最多 ~0.5 秒），pong
    /// 不再被音频堵住，15 秒不回就真是卡死了。
    static let heartbeatInterval: Duration = .seconds(10)
    static let heartbeatTimeout: TimeInterval = 15
    private var attempt = 0
    /// 用户主动断开（退出会话）时置位，防止 `disconnect()` 触发重连。
    private var stopped = false

    /// 音频帧要从 AVAudioEngine 的实时线程直接发出去，不能等 MainActor
    /// 排队（20ms 一帧，排一次队就是一次抖动）。`URLSessionWebSocketTask`
    /// 本身是线程安全的，所以在这里存一份非隔离的引用，加锁只为读写这个
    /// 指针本身。
    private let socketBox = SocketBox()

    private final class SocketBox: @unchecked Sendable {
        private let lock = NSLock()
        private var task: URLSessionWebSocketTask?
        /// 上行音频的在途计数（2026-10-19，远程连接不稳）。跟着 socket 走：
        /// 换 socket 的唯一入口就是 `set`，在这里清零就不会漏掉哪条重连路径。
        let audio = AudioBackpressure()

        func set(_ task: URLSessionWebSocketTask?) {
            lock.lock(); defer { lock.unlock() }
            if self.task !== task { audio.reset() }
            self.task = task
        }

        func get() -> URLSessionWebSocketTask? {
            lock.lock(); defer { lock.unlock() }
            return task
        }
    }

    // ── 演示模式（2026-12-09）──────────────────────────────
    //
    // 没有 Mac 也能把 App 走一遍（App Review 2.1 / 4.2）：`AppModel` 照常调 `send`、照常从 `onFrame`
    // 收帧，只是对面不是网关，而是手机里的一份脚本（`Protocol/DemoBackend.swift`，由
    // `Support/DemoDriver.swift` 驱动）。**这是整个 App 里唯一的接缝**：上行在 `send` 里拐给
    // `demoSink`，下行经 `deliverDemo` 走同一个 `onFrame`。演示期间这个类不开任何连接——
    // `connect` / `openSocket` / `reconnectNow` 第一行就返回，没有 WebSocket、不绑 iroh；
    // `sendAudio` 因为 `socketBox` 是空的本来就丢。

    /// 非 nil = 演示模式：发出去的帧交给它，而不是 socket。
    private var demoSink: ((ClientFrame) -> Void)?

    var isDemo: Bool { demoSink != nil }

    /// 进演示：断开真连接（不该有，演示只在没配对时给进），状态直接是「已连接」，
    /// 照真连接那样发一帧 hello（各个 `hello*` 回调照常问一遍，App 这头的握手状态因此是干净的）、
    /// 调 `onReady`。
    func enterDemo(sink: @escaping (ClientFrame) -> Void) {
        if socket != nil || reconnectTask != nil || routeTask != nil { disconnect(sendBye: false) }
        stopped = true
        lastFailure = nil
        route = nil
        heartbeatRTTms = nil
        demoSink = sink
        status = .connected
        AppLog.info("演示模式：不连任何 Mac，帧交给手机里的脚本")
        send(.hello(
            token: nil,
            deviceToken: nil,
            openReport: nil,
            platform: ClientPlatform.current,
            asr: helloASR?(),
            tts: helloTTS?(),
            lang: helloLang?(),
            deviceID: nil,
            presence: nil,
            app: AppVersionInfo.current()
        ))
        onReady?()
    }

    /// 出演示：回到「未连接」。之后要连真 Mac 走 `connect`。
    func exitDemo() {
        guard demoSink != nil else { return }
        demoSink = nil
        status = .idle
        AppLog.info("演示模式结束")
    }

    /// 演示脚本发来的一帧：和真连接收到的帧走同一个 `onFrame`。不在演示里就丢掉
    /// （退出演示之后还在路上的那几帧）。
    func deliverDemo(_ frame: ServerFrame) {
        guard demoSink != nil else { return }
        onFrame?(frame)
    }

    // ── 连接 ────────────────────────────────────────────

    func connect(url: URL, token: String, iroh: IrohPeer? = nil) {
        guard demoSink == nil else {
            AppLog.info("演示模式里不连 Mac")
            return
        }
        self.url = url
        self.token = token
        self.iroh = iroh
        stopped = false
        attempt = 0
        lastFailure = nil
        reconnectTask?.cancel()
        reconnectTask = nil
        routeTask?.cancel()
        routeTask = nil
        if let old = socket {
            // 换了地址 / token（重新配对）：旧连接不要了，别让它的断线回调
            // 再排一次重连（`receiveLoop` 靠 `socket === task` 认这一点）。
            socket = nil
            receiveTask?.cancel()
            old.cancel(with: .goingAway, reason: nil)
        }
        openSocket()
    }

    func disconnect(sendBye: Bool = true) {
        // 演示里没有连接可断；状态留给 `exitDemo` 收。
        guard demoSink == nil else { return }
        stopped = true
        reconnectTask?.cancel()
        reconnectTask = nil
        routeTask?.cancel()
        routeTask = nil
        if sendBye { send(.bye) }
        receiveTask?.cancel()
        receiveTask = nil
        heartbeatTask?.cancel()
        heartbeatTask = nil
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        socketBox.set(nil)
        status = .idle
        AppLog.info("WS 已断开（主动）")
    }

    /// 开一条连接：先选路（有 iroh 时），再开 socket。
    private func openSocket() {
        guard demoSink == nil, let url else { return }
        #if os(iOS)
        if let iroh {
            status = .connecting
            routeTask?.cancel()
            let order = TransportLadder.order(hasIroh: true, lastWorked: lastWorkedRoute)
            routeTask = Task { @MainActor [weak self] in
                guard let self else { return }
                let (target, route) = await self.pickRoute(url: url, peer: iroh, order: order)
                guard !Task.isCancelled, !self.stopped, self.socket == nil else { return }
                self.routeTask = nil
                self.openSocket(to: target, route: route)
            }
            return
        }
        #endif
        openSocket(to: url, route: .direct)
    }

    #if os(iOS)
    /// 按顺序试，第一条通的就用。都不通：照旧直连那个地址——让原来那套失败归类
    /// （「Tailscale 没开」「Mac 离线」…）和退避重连接手，用户看到的还是熟悉的那几句。
    private func pickRoute(url: URL, peer: IrohPeer, order: [TransportRoute]) async -> (URL, TransportRoute) {
        let host = url.host ?? ""
        for route in order {
            guard !Task.isCancelled else { break }
            let timeout = TransportLadder.timeout(for: route)
            switch route {
            case .direct:
                if await DirectProbe.reachable(host: host, port: url.port ?? 80, timeout: timeout) {
                    return (url, .direct)
                }
                AppLog.info("直连 \(LogPrivacy.address(host)) 此刻不通，试下一条")
            case .iroh:
                do {
                    let repair = tunnelRepair
                    tunnelRepair = .none
                    await tunnel.repair(repair)
                    let port = try await tunnel.open(peer: peer, timeout: timeout)
                    var local = URLComponents(url: url, resolvingAgainstBaseURL: false)
                    local?.host = "127.0.0.1"
                    local?.port = Int(port)
                    if let target = local?.url { return (target, .iroh) }
                } catch {
                    AppLog.warn("iroh 连不上 Mac（\(error)），试下一条")
                }
            }
        }
        return (url, .direct)
    }
    #endif

    /// 设置页「当前路径」那一行要的：哪条路 + 延迟。没连上就是 (nil, nil)。现查（iroh 的路径
    /// 会从中继升级成直连，延迟也在变），设置页开着时每两秒问一次。
    func currentPath() async -> (TransportPath?, Int?) {
        guard status == .connected, let route else { return (nil, nil) }
        switch route {
        case .direct:
            return (.direct(host: url?.host ?? ""), heartbeatRTTms)
        case .iroh:
            #if os(iOS)
            if let snap = await tunnel.snapshot() {
                return (.iroh(selectedIsRelay: snap.selectedIsRelay, relayAddr: snap.relayAddr ?? iroh?.relayURL),
                        snap.rttMs ?? heartbeatRTTms)
            }
            #endif
            return (.iroh(selectedIsRelay: nil, relayAddr: iroh?.relayURL), heartbeatRTTms)
        }
    }

    private func openSocket(to target: URL, route: TransportRoute) {
        status = .connecting
        pendingRoute = route
        // iroh 那条路的地址是本地口，日志里写清楚是经 iroh，别让人以为连的是手机自己。
        AppLog.info("WS 连接 \(LogPrivacy.address(target.absoluteString))\(route == .iroh ? "（经 iroh 到 \(LogPrivacy.address(url?.host ?? ""))）" : "")")
        let task = URLSession.shared.webSocketTask(with: target)
        // 单帧上限（2026-11-01，发图片）：系统默认收 1 MiB，点开看大图那一帧（原图 base64）
        // 能到 2–3 MiB，超了 URLSession 直接把连接掐断（错误是一句「Message too long」）。
        // 放到 8 MiB，和网关那头的上限（6 MiB）留出余量。
        task.maximumMessageSize = 8 * 1024 * 1024
        socket = task
        socketBox.set(task)
        task.resume()

        // 握手帧必须是第一帧，服务端 5 秒不见就踢（HANDSHAKE_TIMEOUT）。
        // 不等任何「连上了」的回调：URLSession 会把发送排在握手完成之后。
        send(.hello(
            token: token.isEmpty ? nil : token,
            deviceToken: nil,
            openReport: openReportTask,
            platform: ClientPlatform.current,
            asr: helloASR?(),
            tts: helloTTS?(),
            lang: helloLang?(),
            deviceID: helloDeviceID?(),
            presence: helloPresence?(),
            app: AppVersionInfo.current(),
            openReportHold: helloHoldsReport?() ?? false
        ))
        if let task = openReportTask {
            // **不在这里清**，理由见 `openReportTask` 的注释。
            AppLog.info("hello 带上 open_report \(task)")
        }
        onReady?()
        // 这里**不**置 .connected、**不**清 attempt。webSocketTask.resume()
        // 只是「开始尝试」，服务端没起来时它照样成功返回，于是每次重连都被
        // 当成连上了、退避从头数 —— 表现是网关关着时 App 每秒重试一次，
        // 永远退不上去。真的连上了要等第一帧回来（见 receiveLoop）。
        receiveTask = Task { [weak self] in await self?.receiveLoop(task) }
        startHeartbeat(task)
    }

    /// 心跳（2026-10-06，B1）。**为什么要它**：连接「卡住」而不是「断开」时——
    /// Wi-Fi / 蜂窝切换、Tailscale 掉线、Mac 睡着——TCP 不会报错，`receive()`
    /// 就一直挂着，状态卡片照写「已连接」，通话里说什么都石沉大海，要等系统几分钟后
    /// 才认输。现在每 10 秒发一个 WebSocket ping（网关那头的 websockets 库自动回 pong），
    /// `heartbeatTimeout`（15 秒）没回就当这条连接死了：掐掉、走正常的退避重连（持续通话会因此照常收线，
    /// 见 `AppModel.connectionChanged`）。全程不碰主线程以外的东西，也不阻塞它：
    /// 等 pong 是 `await`，不是同步等待。
    private func startHeartbeat(_ task: URLSessionWebSocketTask) {
        heartbeatTask?.cancel()
        heartbeatTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: Self.heartbeatInterval)
                guard !Task.isCancelled, let self, self.socket === task else { return }
                // 还没真连上（等第一帧）时不催：握手超时有 URLSession 自己管。
                guard self.status == .connected else { continue }
                let sentAt = Date()
                let alive = await Self.ping(task, timeout: Self.heartbeatTimeout)
                guard !Task.isCancelled, self.socket === task else { return }
                if alive {
                    // 顺手记下往返：设置页「当前路径」的延迟（2026-10-30）。
                    self.heartbeatRTTms = Int(Date().timeIntervalSince(sentAt) * 1000)
                } else {
                    self.heartbeatLost(task)
                    return
                }
            }
        }
    }

    /// 发一个 ping，`timeout` 秒内回了 pong 就是活的。
    private nonisolated static func ping(_ task: URLSessionWebSocketTask, timeout: TimeInterval) async -> Bool {
        await withCheckedContinuation { continuation in
            let once = ResumeOnce()
            task.sendPing { error in
                if once.claim() { continuation.resume(returning: error == nil) }
            }
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + timeout) {
                if once.claim() { continuation.resume(returning: false) }
            }
        }
    }

    /// `withCheckedContinuation` 只许 resume 一次：pong 和超时谁先到算谁。
    private final class ResumeOnce: @unchecked Sendable {
        private let lock = NSLock()
        private var done = false
        func claim() -> Bool {
            lock.lock(); defer { lock.unlock() }
            if done { return false }
            done = true
            return true
        }
    }

    /// 心跳没回：这条连接当它断了。
    private func heartbeatLost(_ task: URLSessionWebSocketTask) {
        AppLog.warn("WS 心跳 \(Int(Self.heartbeatTimeout)) 秒没回，连接卡住了，当它断了重连")
        // 局域网码离开那个 Wi-Fi 时心跳也是这样断的，别说成「Tailscale 没开」（2026-10-25，D9）。
        lastFailure = ConnectionFailure.unresponsive(host: url?.host ?? "")
        #if os(iOS)
        // 经 iroh 的这条卡住了：iroh 连接本身多半也卡着（它自己还没察觉），丢掉让重连重拨。
        if pendingRoute == .iroh {
            let tunnel = self.tunnel
            Task { await tunnel.dropConnection() }
        }
        #endif
        // 先把 socket 摘掉，receiveLoop 被 cancel 唤醒时就认得「不是我这条了」，不会再排一次重连。
        socket = nil
        socketBox.set(nil)
        receiveTask?.cancel()
        task.cancel(with: .goingAway, reason: nil)
        scheduleReconnect()
    }

    private func receiveLoop(_ task: URLSessionWebSocketTask) async {
        // 这条连接上收到过「token 不对」。那一帧**不算连上**：以前的判据是
        // 「收到第一帧」，而鉴权失败时服务端回的第一帧恰恰就是它。
        var sawUnauthorized = false
        while !Task.isCancelled {
            do {
                let message = try await task.receive()
                if case .string(let text) = message, case .unauthorized? = ServerFrame.decode(text) {
                    sawUnauthorized = true
                    handle(text: text)
                    continue
                }
                if status != .connected {
                    // 收到第一帧才算真连上：服务端答话了，握手也就过了。
                    status = .connected
                    attempt = 0
                    tunnelStrikes = 0
                    lastFailure = nil
                    if route != pendingRoute { heartbeatRTTms = nil }
                    route = pendingRoute
                    lastWorkedRoute = pendingRoute
                    onRouteConnected?(pendingRoute)
                    AppLog.info("WS 已连接（\(pendingRoute == .iroh ? "经 iroh" : "直连")）")
                    if let delivered = openReportTask {
                        // 这一刻才敢说"捎带的播报确实送到了"。不清的话每次
                        // 重连都会再带一次，服务端会去队列里取一条早已销账的
                        // 播报，日志里留一句莫名其妙的「这条播报没有稿子」。
                        AppLog.info("open_report \(delivered) 已随 hello 送达，不再重带")
                        openReportTask = nil
                    }
                }
                switch message {
                case .data(let data):
                    onAudio?(data)
                case .string(let text):
                    handle(text: text)
                @unknown default:
                    AppLog.warn("WS 收到未知消息类型")
                }
            } catch {
                guard !Task.isCancelled, socket === task else { return }
                let route = pendingRoute
                let failure = Self.classify(
                    error, task: task, sawUnauthorized: sawUnauthorized, host: url?.host ?? "", viaTunnel: route == .iroh)
                guard failure.retriesAutomatically else {
                    lastFailure = failure
                    AppLog.warn("WS 断开：\(error.localizedDescription)（归类：\(failure.title)）")
                    stopRetryingOnUnauthorized()
                    return
                }
                // 经 iroh 时连的是手机本地的隧道口：被拒 = 隧道口没了（App 被挂起过），不是 Mac 的
                // 网关关着。修隧道、照常退避重连；头一次先不换界面上那句原因（`TunnelRepair`）。
                let ns = error as NSError
                let refused = ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCannotConnectToHost
                if route == .iroh { tunnelStrikes += 1 }
                let repair = TunnelRepair.afterFailure(route: route, refused: refused, strikes: tunnelStrikes)
                tunnelRepair = max(tunnelRepair, repair)
                if TunnelRepair.showsFailure(route: route, refused: refused, strikes: tunnelStrikes) {
                    lastFailure = failure
                }
                AppLog.warn("WS 断开：\(error.localizedDescription)（归类：\(failure.title)）"
                    + (route == .iroh ? "，经 iroh 第 \(tunnelStrikes) 次没连上\(refused ? "，本地口被拒" : "")\(repair == .none ? "" : "，重连前先修隧道")" : ""))
                scheduleReconnect()
                return
            }
        }
    }

    private static func classify(
        _ error: Error,
        task: URLSessionWebSocketTask,
        sawUnauthorized: Bool,
        host: String,
        viaTunnel: Bool
    ) -> ConnectionFailure {
        let ns = error as NSError
        let close = task.closeCode.rawValue
        return ConnectionFailure.classify(
            urlErrorCode: ns.domain == NSURLErrorDomain ? ns.code : nil,
            closeCode: close == 0 ? nil : close,
            sawUnauthorizedFrame: sawUnauthorized,
            host: host,
            fallback: error.localizedDescription,
            viaTunnel: viaTunnel
        )
    }

    /// 鉴权失败：收摊，不排重连。
    private func stopRetryingOnUnauthorized() {
        socket = nil
        socketBox.set(nil)
        reconnectTask?.cancel()
        reconnectTask = nil
        status = .unauthorized
        AppLog.warn("WS 鉴权失败（token 不对），停止自动重试，等重新配对或手动重试")
    }

    private func handle(text: String) {
        guard let frame = ServerFrame.decode(text) else {
            // 大帧多半是图片（base64），一个字都不进日志（2026-11-01），只记长度。帧里可能是
            // transcript：Release 一律只记长度（`LogPrivacy`，2026-11-30）。
            if text.count > 2000 {
                AppLog.warn("WS 文本帧解不出来：（\(text.count) 字符，略）")
            } else {
                AppLog.warn("WS 文本帧解不出来：", content: String(text.prefix(120)))
            }
            return
        }
        if case .unknown(let type) = frame {
            // 不当错误：M6 会加 report 帧，那时旧版 App 就该是这个表现。
            AppLog.info("WS 未知帧类型 \(type)，忽略")
        }
        onFrame?(frame)
    }

    private func scheduleReconnect() {
        guard !stopped else { return }
        socket = nil
        socketBox.set(nil)
        heartbeatTask?.cancel()
        heartbeatTask = nil
        attempt += 1
        // 1、2、4、5、5……（前台）/ 1、2、4、8、16、30、30……（后台）。
        let delay = ReconnectBackoff.delay(attempt: attempt, foreground: isForeground)
        status = .waiting(attempt: attempt, seconds: delay)
        AppLog.info("WS 第 \(attempt) 次重连，\(delay)s 后")
        reconnectTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.openSocket()
        }
    }

    // ── 发送 ────────────────────────────────────────────

    /// 发一帧。**返回它到底有没有交给 socket**。
    ///
    /// **为什么要返回值**：以前这里是 `guard let socket else { return }` ——
    /// 一句静默的丢弃。锁屏/后台待久了连接断掉时，用户按下"接听"，这一帧
    /// `report_accept` 就这么没了，服务端那边零日志，App 这边零日志，表现是
    /// 「接了电话什么也没说」。M7 真机报的那条 bug 有一半在这。现在丢弃必须
    /// 是响的，而且调用方拿得到这个真值去补救（见 `AppModel.acceptReport`
    /// 的重连重发）。
    @discardableResult
    func send(_ frame: ClientFrame) -> Bool {
        if let demoSink {
            demoSink(frame)
            return true
        }
        guard let socket else {
            AppLog.warn("WS 没有连接，这一帧发不出去：\(frame.kindForLog)（状态 \(status.label)）")
            return false
        }
        do {
            let text = try frame.jsonString()
            socket.send(.string(text)) { error in
                if let error {
                    AppLog.warn("WS 发帧失败：\(error.localizedDescription)")
                }
            }
            return true
        } catch {
            AppLog.error("WS 帧编码失败：\(error)")
            return false
        }
    }

    /// 立刻重连，不等退避。
    ///
    /// **为什么要这个口子**：退避最长 30 秒，而"用户刚按了接听"是这条链路上
    /// 最不能等的一刻——等 30 秒的话他早就把手机放下了。接听那条路发现连接
    /// 断了就催一次，`openReportTask` 会让下一发 hello 把这条播报带上去
    /// （服务端把 hello 里的 `open_report` 当成一次 `report_accept`）。
    /// `quiet`：连续催的时候（打开网关开关后每 0.5 秒一次）只让第一次记日志。
    func reconnectNow(reason: String, quiet: Bool = false) {
        guard demoSink == nil else { return }
        guard !stopped else {
            if !quiet { AppLog.info("已主动断开，不重连（\(reason)）") }
            return
        }
        guard socket == nil else {
            if !quiet { AppLog.info("连接还在，不用重连（\(reason)）") }
            return
        }
        // 正在选路（探直连 / 拨 iroh）：连接已经在路上了，再起一次只会把它掐掉重来。
        guard routeTask == nil else {
            if !quiet { AppLog.info("正在选路，不用重连（\(reason)）") }
            return
        }
        if !quiet { AppLog.info("立刻重连（\(reason)），不等退避") }
        reconnectTask?.cancel()
        reconnectTask = nil
        openSocket()
    }

    /// **自动**触发的立即重连：回到前台、网络变化。和 `reconnectNow` 的区别
    /// 只有一条——token 不对时不动（那要用户重新配对或手动点重试）。
    func reconnectSoon(reason: String) {
        guard status != .unauthorized else {
            AppLog.info("token 不对，不自动重连（\(reason)）")
            return
        }
        reconnectNow(reason: reason)
    }

    /// 上行 PCM。可以从任何线程调（音频回调直接调这条）。
    ///
    /// **有背压**（2026-10-19，远程连接不稳）：在途超过 ~0.5 秒的帧就丢掉这一帧，
    /// 不再无限往 socket 里排——理由见 `AudioBackpressure`。这里跑在实时音频线程上：
    /// 不跳 MainActor，只做一次加锁计数；告警限流到几秒一条。
    nonisolated func sendAudio(_ data: Data) {
        guard let task = socketBox.get() else { return }
        let gate = socketBox.audio
        switch gate.admit() {
        case .send(let generation):
            task.send(.data(data)) { _ in
                // 失败不记日志：一帧 20ms，连接刚断的那一刻会连着失败几十次，
                // 日志会被刷爆，而「断了」这件事 receiveLoop 已经报过一次了。
                gate.completed(generation: generation)
            }
        case .drop(let report):
            if let report {
                AppLog.warn("WS 上行积压超过 \(AudioBackpressure.maxInFlight) 帧（≈0.5 秒），链路太慢，丢掉 \(report) 帧音频")
            }
        }
    }
}

extension GatewayClient.Status {
    /// 状态卡片（`ConnectionCard`）要的那两个布尔。
    var isConnected: Bool { self == .connected }
    var isUnauthorized: Bool { self == .unauthorized }

    /// 列表页、会话页顶部那条横幅的文案。已连接时是 nil——调用方拿 nil
    /// 当「不显示」的信号，不用在每个视图里再重复一遍 `== .connected` 的
    /// 判断。
    ///
    /// 和 `label` 分开写：`label` 给状态栏那个小字用，字号小、容易被忽略；
    /// 这里要把「没连上哪台、为什么」钉在文案里——M4 验收那次网关没起来，用户看着空空
    /// 的列表页以为是「没有历史会话」，压根没往「连没连上」那个方向想。
    /// 以前钉的是网关地址；2026-11-30 起默认是 Mac 的名字 + 原因，地址和重连次数在
    /// `bannerDetail` 里（「诊断信息」打开才显示）。字怎么写见 `ConnectionBannerText`。
    func banner(gatewayURL: String, failure: ConnectionFailure?) -> String? {
        guard let phase = bannerPhase else { return nil }
        return ConnectionBannerText.plain(phase, target: ConnectionBannerText.target(gatewayURL: gatewayURL), failure: failure)
    }

    /// 横幅第二行（「诊断信息」打开时）：地址、第几次重连。已连接时是 nil。
    func bannerDetail(gatewayURL: String, failure: ConnectionFailure?) -> String? {
        guard let phase = bannerPhase else { return nil }
        return ConnectionBannerText.diagnostic(phase, gatewayURL: gatewayURL, failure: failure)
    }

    private var bannerPhase: ConnectionBannerText.Phase? {
        switch self {
        case .connected: return nil
        case .idle: return .idle
        case .connecting: return .connecting
        case .waiting(let attempt, let seconds): return .retrying(attempt: attempt, seconds: seconds)
        case .failed(let message): return .failed(message)
        case .unauthorized: return .unauthorized
        }
    }
}

extension ConsoleLink {
    /// 控制台只关心的那几档（见 `ConsoleLink`）。
    static func from(_ status: GatewayClient.Status) -> ConsoleLink {
        switch status {
        case .connected: return .connected
        case .connecting: return .connecting
        case .waiting: return .waiting
        case .failed, .unauthorized: return .broken
        case .idle: return .idle
        }
    }
}
