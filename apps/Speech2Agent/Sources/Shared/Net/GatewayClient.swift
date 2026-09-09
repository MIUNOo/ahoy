import Foundation

/// 和 voice-gateway 的那一条 WebSocket。
///
/// 只用 `URLSessionWebSocketTask`，不引任何三方库 —— 协议就是「文本帧是 JSON、
/// 二进制帧是裸 PCM」，Starscream 那套能力一个都用不上。
///
/// **断线重连**：指数退避 1→2→4…封顶 30 秒，重连后由 `onReady` 那一侧重发
/// `hello` + `session_open{after_seq}`。补齐游标不放在这里：这一层不该知道
/// 「transcript 收到哪了」，那是会话状态的事（见 `AppModel.resumeAfterConnect`）。
@MainActor
final class GatewayClient: ObservableObject {
    enum Status: Equatable {
        case idle
        case connecting
        case connected
        /// 断了，正在等第 n 次重连。
        case waiting(attempt: Int, seconds: Int)
        case failed(String)

        var label: String {
            switch self {
            case .idle: return "未连接"
            case .connecting: return "连接中…"
            case .connected: return "已连接"
            case .waiting(let attempt, let seconds): return "断线，\(seconds)s 后重连（第 \(attempt) 次）"
            case .failed(let message): return "连接失败：\(message)"
            }
        }
    }

    @Published private(set) var status: Status = .idle

    /// 有没有一条已经开出去的 socket。
    ///
    /// 判据不是「连上了」而是「hello 发出去了没」—— `openSocket()` 一建好
    /// task 就同步发 hello，所以 socket 非空就意味着这条连接的 hello 已经
    /// 在路上了，冷启动那个 `open_report` 字段再改也来不及（M6 验收时踩到：
    /// URL 到得比 hello 晚 28 毫秒，播报就此石沉大海）。
    var isOpen: Bool { socket != nil }

    /// 收到一帧文本。
    var onFrame: ((ServerFrame) -> Void)?
    /// 收到一帧下行 PCM（8k/16bit/mono，长度不保证是 320 的整数倍）。
    var onAudio: ((Data) -> Void)?
    /// 握手帧已发出、可以发 `session_open` 了。重连时也会再调一次 ——
    /// 补齐逻辑挂在这里，而不是散在各处的 `if 重连了`。
    var onReady: (() -> Void)?

    private var url: URL?
    private var token: String = ""
    /// 冷启动直达：Bark 通知点开或 URL scheme 唤起时，下一发 `hello` 要带上
    /// 「我是来听这条播报的」。发出去就清掉——重连时再带一次，服务端会去
    /// 队列里重新取，那条早已销账的播报会被当成"没有稿子"，日志里一句
    /// 莫名其妙的警告。
    var openReportTask: String?
    private var socket: URLSessionWebSocketTask?
    private var receiveTask: Task<Void, Never>?
    private var reconnectTask: Task<Void, Never>?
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

        func set(_ task: URLSessionWebSocketTask?) {
            lock.lock(); defer { lock.unlock() }
            self.task = task
        }

        func get() -> URLSessionWebSocketTask? {
            lock.lock(); defer { lock.unlock() }
            return task
        }
    }

    // ── 连接 ────────────────────────────────────────────

    func connect(url: URL, token: String) {
        self.url = url
        self.token = token
        stopped = false
        attempt = 0
        openSocket()
    }

    func disconnect(sendBye: Bool = true) {
        stopped = true
        reconnectTask?.cancel()
        reconnectTask = nil
        if sendBye { send(.bye) }
        receiveTask?.cancel()
        receiveTask = nil
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        socketBox.set(nil)
        status = .idle
        AppLog.info("WS 已断开（主动）")
    }

    private func openSocket() {
        guard let url else { return }
        status = .connecting
        AppLog.info("WS 连接 \(url.absoluteString)")
        let task = URLSession.shared.webSocketTask(with: url)
        socket = task
        socketBox.set(task)
        task.resume()

        // 握手帧必须是第一帧，服务端 5 秒不见就踢（HANDSHAKE_TIMEOUT）。
        // 不等任何「连上了」的回调：URLSession 会把发送排在握手完成之后。
        send(.hello(
            token: token.isEmpty ? nil : token,
            deviceToken: nil,
            openReport: openReportTask
        ))
        if let task = openReportTask {
            AppLog.info("hello 带上 open_report \(task)")
            openReportTask = nil
        }
        onReady?()
        // 这里**不**置 .connected、**不**清 attempt。webSocketTask.resume()
        // 只是「开始尝试」，服务端没起来时它照样成功返回，于是每次重连都被
        // 当成连上了、退避从头数 —— 表现是网关关着时 App 每秒重试一次，
        // 永远退不上去。真的连上了要等第一帧回来（见 receiveLoop）。
        receiveTask = Task { [weak self] in await self?.receiveLoop(task) }
    }

    private func receiveLoop(_ task: URLSessionWebSocketTask) async {
        while !Task.isCancelled {
            do {
                let message = try await task.receive()
                if status != .connected {
                    // 收到第一帧才算真连上：服务端答话了，握手也就过了。
                    status = .connected
                    attempt = 0
                    AppLog.info("WS 已连接")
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
                AppLog.warn("WS 断开：\(error.localizedDescription)")
                scheduleReconnect()
                return
            }
        }
    }

    private func handle(text: String) {
        guard let frame = ServerFrame.decode(text) else {
            AppLog.warn("WS 文本帧解不出来：\(text.prefix(120))")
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
        attempt += 1
        // 1、2、4、8、16、30、30…… 封顶 30 秒：再久用户就该以为 App 挂了。
        let delay = min(30, Int(pow(2.0, Double(min(attempt - 1, 5)))))
        status = .waiting(attempt: attempt, seconds: delay)
        AppLog.info("WS 第 \(attempt) 次重连，\(delay)s 后")
        reconnectTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.openSocket()
        }
    }

    // ── 发送 ────────────────────────────────────────────

    func send(_ frame: ClientFrame) {
        guard let socket else { return }
        do {
            let text = try frame.jsonString()
            socket.send(.string(text)) { error in
                if let error {
                    AppLog.warn("WS 发帧失败：\(error.localizedDescription)")
                }
            }
        } catch {
            AppLog.error("WS 帧编码失败：\(error)")
        }
    }

    /// 上行 PCM。可以从任何线程调（音频回调直接调这条）。
    nonisolated func sendAudio(_ data: Data) {
        socketBox.get()?.send(.data(data)) { _ in
            // 失败不记日志：一帧 20ms，连接刚断的那一刻会连着失败几十次，
            // 日志会被刷爆，而「断了」这件事 receiveLoop 已经报过一次了。
        }
    }
}

extension GatewayClient.Status {
    /// 列表页、会话页顶部那条横幅的文案。已连接时是 nil——调用方拿 nil
    /// 当「不显示」的信号，不用在每个视图里再重复一遍 `== .connected` 的
    /// 判断。
    ///
    /// 和 `label` 分开写：`label` 给状态栏那个小字用，字号小、容易被忽略；
    /// 这里要把网关地址钉在文案里——M4 验收那次网关没起来，用户看着空空
    /// 的列表页以为是「没有历史会话」，压根没往「连的是哪个地址、连没连上」
    /// 那个方向想。
    func banner(gatewayURL: String) -> String? {
        switch self {
        case .connected:
            return nil
        case .idle, .connecting:
            return "未连接网关 \(gatewayURL)"
        case .waiting(let attempt, _):
            return "未连接网关 \(gatewayURL)，第 \(attempt) 次重连"
        case .failed(let message):
            return "未连接网关 \(gatewayURL)：\(message)"
        }
    }
}
