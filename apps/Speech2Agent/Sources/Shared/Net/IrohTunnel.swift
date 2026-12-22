// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation
import IrohLib
import Network

/// 手机经 iroh 连 Mac 的那条隧道（2026-10-30，`docs/2026-10-30-远程连接iroh.md`）。
///
/// **协议层一行不改**：手机本地开一个 `127.0.0.1:<随机端口>` 的 TCP 口，`GatewayClient` 照旧用
/// `URLSessionWebSocketTask` 连 `ws://127.0.0.1:<端口>`；每条接进来的 TCP 连接开一条 iroh
/// bi-stream，两边原样搬字节。Mac 那头的桥（`apps/IrohBridge`）把流接到网关。token、心跳、
/// 背压、重连全在 WS 那一层，这里不懂也不碰。
///
/// 三样东西的寿命不一样，这是这个类最要紧的地方：
/// - **endpoint 跟着 App 活**：它一释放，上面所有连接当场断（spike 踩过）。而且它记着
///   n0 发现服务查到的 Mac 中继和地址，留着下次重拨就快（只给 id 时首拨 3.6–4 秒）。
///   只有中继配置变了（重新扫了一个带自建中继的码）才重绑。
/// - **iroh 连接**按需拨、断了重拨：每次 `open` 看一眼它还活着没有。
/// - **本地监听口**起一次一直用：端口不变，`GatewayClient` 每次重连拿到的是同一个地址。
///
/// 只在 iOS 上编（iroh-ffi 只作为 iOS target 的依赖，见 `project.yml`）。Mac App 自己连
/// 127.0.0.1 的网关，用不着它。
actor IrohTunnel {
    static let alpn = Data("speech2agent/1".utf8)

    enum Failure: Error, CustomStringConvertible {
        case badEndpointID
        case timeout(TimeInterval)

        var description: String {
            switch self {
            case .badEndpointID: return String(localized: "配对码里的远程 id 不对")
            case .timeout(let seconds): return String(localized: "\(Int(seconds)) 秒没拨通")
            }
        }
    }

    /// 此刻走的路径（设置页「当前路径」用）。
    struct Snapshot: Equatable, Sendable {
        /// 选中的那条路径是不是中继。nil = 还没选定。
        var selectedIsRelay: Bool?
        /// 中继路径的地址（中继 URL）。
        var relayAddr: String?
        var rttMs: Int?
    }

    private var endpoint: Endpoint?
    /// endpoint 绑定时用的中继配置（"" = n0 公共中继）。
    private var endpointRelay: String?
    private var connection: Connection?
    private var connectedPeer: IrohPeer?
    private var listener: LoopbackListener?
    /// 正在进行的那一次 `open`。actor 在 `await` 处会放别的调用进来：上一次选路被取消、
    /// 新一次又进来时，不合并的话会同时拨两条，先拨通的那条没人引用、白白挂着。
    private var opening: Task<UInt16, Error>?

    /// 确保隧道通着，返回本地监听端口。`timeout`：拨号最多等多久（`TransportLadder.irohTimeout`）。
    func open(peer: IrohPeer, timeout: TimeInterval) async throws -> UInt16 {
        if let opening { return try await opening.value }
        let task = Task { try await self.openOnce(peer: peer, timeout: timeout) }
        opening = task
        defer { opening = nil }
        return try await task.value
    }

    private func openOnce(peer: IrohPeer, timeout: TimeInterval) async throws -> UInt16 {
        let relayKey = peer.relayURL ?? ""
        if endpoint == nil || endpoint?.isClosed() == true || endpointRelay != relayKey {
            if let old = endpoint {
                AppLog.info("iroh：中继配置变了 / endpoint 关了，重绑")
                connection = nil
                try? await old.close()
            }
            let relay = try peer.relayURL.map { try RelayMode.customFromUrls(urls: [$0]) } ?? RelayMode.defaultMode()
            let t0 = Date()
            // 手机这边不要固定身份：每次启动一个随机 key 就行，认人靠的是网关的 token。
            endpoint = try await Endpoint.bind(options: EndpointOptions(preset: presetN0(), alpns: [], relayMode: relay))
            endpointRelay = relayKey
            AppLog.info("iroh：endpoint 已绑定（\(Self.ms(since: t0))），中继：\(peer.relayURL.map(RelayAddress.host(of:)) ?? "n0 公共中继")")
        }
        guard let endpoint else { throw Failure.timeout(timeout) }

        if connection == nil || connection?.closeReason() != nil || connectedPeer != peer {
            if let reason = connection?.closeReason() { AppLog.info("iroh：上一条连接已断（\(reason)），重拨") }
            connection = nil
            guard let id = try? EndpointId.fromString(s: peer.endpointID) else { throw Failure.badEndpointID }
            let addr = EndpointAddr(id: id, relayUrl: peer.relayURL, addresses: [])
            let t0 = Date()
            let conn = try await Self.dial(endpoint, addr: addr, timeout: timeout)
            connection = conn
            connectedPeer = peer
            AppLog.info("iroh：已拨通 \(id.fmtShort())（\(Self.ms(since: t0))，\(Self.describe(conn))）")
        }

        // App 在后台挂久了，系统可能把监听口收掉（NWListener 会变成 failed）：换一个新口。
        if listener == nil || listener?.isDead == true {
            listener?.cancel()
            listener = try await LoopbackListener.start { [weak self] tcp in
                Task { await self?.serve(tcp) }
            }
            AppLog.info("iroh：本地口 127.0.0.1:\(listener?.port ?? 0)")
        }
        guard let port = listener?.port else { throw Failure.timeout(timeout) }
        return port
    }

    /// 丢掉当前的 iroh 连接，下次 `open` 重拨。WS 心跳判死一条经 iroh 的连接时调：那多半是
    /// iroh 这条卡住了（spike 里见过一次路径切换卡 ~45 秒），而它的 `closeReason()` 还是 nil，
    /// 不丢的话重连会接着往这条卡住的连接上开流。
    func dropConnection() {
        guard let connection else { return }
        try? connection.close(errorCode: 0, reason: Data("stalled".utf8))
        self.connection = nil
        AppLog.info("iroh：这条连接卡住了，丢掉，下次重拨")
    }

    /// 下次 `open` 之前先修（`TunnelRepair`，2026-12-22）。`.listener`：换一个本地监听口——
    /// App 被挂起过之后旧口可能已经被系统收走，而 `isDead` 不一定知道。`.everything`：iroh 连接
    /// 和 endpoint 也丢掉，下次 `open` 重绑重拨。
    func repair(_ repair: TunnelRepair) async {
        guard repair != .none else { return }
        if let listener {
            listener.cancel()
            self.listener = nil
            AppLog.info("iroh：本地口不要了，下次换一个新的")
        }
        guard repair == .everything else { return }
        if let connection {
            try? connection.close(errorCode: 0, reason: Data("reset".utf8))
            self.connection = nil
        }
        if let old = endpoint {
            endpoint = nil
            endpointRelay = nil
            try? await old.close()
            AppLog.info("iroh：隧道整条重来，下次重绑重拨")
        }
    }

    func snapshot() -> Snapshot? {
        guard let connection, connection.closeReason() == nil else { return nil }
        let paths = connection.paths()
        let selected = paths.first(where: \.isSelected)
        let rtt = connection.rtt().map { Int($0) }
        return Snapshot(
            selectedIsRelay: selected?.isRelay,
            relayAddr: (selected?.isRelay == true ? selected : paths.first(where: \.isRelay))?.remoteAddr,
            rttMs: rtt
        )
    }

    /// 一条本地 TCP 接进来（= `URLSessionWebSocketTask` 开了一条 WS）：开一条 bi-stream 接上。
    /// iroh 连接这时已经断了的话直接关掉这条 TCP——WS 那层会报错、走正常的退避重连，
    /// 重连时 `open` 会重拨。
    private func serve(_ tcp: LoopbackConn) async {
        guard let connection, connection.closeReason() == nil else {
            tcp.cancel()
            return
        }
        do {
            try await tcp.start()
            let bi = try await connection.openBi()
            await IrohPipe.run(tcp: tcp, bi: bi)
        } catch {
            AppLog.warn("iroh：开流失败：\(error)")
            tcp.cancel()
        }
    }

    /// 拨号 + 超时。**不用 TaskGroup 赛跑**：task group 退出前要等所有子任务结束，而 iroh
    /// 的 connect 不认 Swift 的取消，超时了还得干等它自己放弃。这里谁先到算谁，晚到的
    /// 连接直接关掉。
    private static func dial(_ endpoint: Endpoint, addr: EndpointAddr, timeout: TimeInterval) async throws -> Connection {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Connection, Error>) in
            let once = ResumeOnce()
            let task = Task {
                do {
                    let conn = try await endpoint.connect(addr: addr, alpn: alpn)
                    if once.claim() { cont.resume(returning: conn) } else { try? conn.close(errorCode: 0, reason: Data()) }
                } catch {
                    if once.claim() { cont.resume(throwing: error) }
                }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                if once.claim() {
                    task.cancel()
                    cont.resume(throwing: Failure.timeout(timeout))
                }
            }
        }
    }

    private static func describe(_ c: Connection) -> String {
        guard let p = c.paths().first(where: \.isSelected) else { return "路径未定" }
        return p.isRelay ? "中继 \(RelayAddress.host(of: p.remoteAddr))" : "直连 \(p.remoteAddr)"
    }

    private static func ms(since t0: Date) -> String {
        "\(Int(Date().timeIntervalSince(t0) * 1000)) ms"
    }
}

/// continuation 只许 resume 一次。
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

/// 本地 127.0.0.1 上的一条 TCP（`URLSessionWebSocketTask` 那一头）。
final class LoopbackConn: @unchecked Sendable {
    let nw: NWConnection
    init(_ nw: NWConnection) { self.nw = nw }

    func start() async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            let once = ResumeOnce()
            nw.stateUpdateHandler = { state in
                switch state {
                case .ready: if once.claim() { cont.resume() }
                case .failed(let e), .waiting(let e): if once.claim() { cont.resume(throwing: e) }
                case .cancelled: if once.claim() { cont.resume(throwing: CancellationError()) }
                default: break
                }
            }
            nw.start(queue: .global(qos: .userInitiated))
        }
    }

    /// nil = EOF。
    func receive() async throws -> Data? {
        try await withCheckedThrowingContinuation { cont in
            nw.receive(minimumIncompleteLength: 1, maximumLength: 64 * 1024) { data, _, isComplete, err in
                if let err { cont.resume(throwing: err); return }
                if let data, !data.isEmpty { cont.resume(returning: data); return }
                if isComplete { cont.resume(returning: nil); return }
                cont.resume(returning: Data())
            }
        }
    }

    func send(_ d: Data) async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            nw.send(content: d, completion: .contentProcessed { e in
                if let e { cont.resume(throwing: e) } else { cont.resume() }
            })
        }
    }

    func sendEOF() {
        nw.send(content: nil, contentContext: .finalMessage, isComplete: true, completion: .idempotent)
    }

    func cancel() { nw.cancel() }
}

/// TCP ↔ iroh bi-stream 双向搬运，直到两个方向都结束。和 Mac 那边的 `StreamPipe` 一个样子。
/// **不记内容**：第一帧就是带 token 的 hello。
private enum IrohPipe {
    static func run(tcp: LoopbackConn, bi: BiStream) async {
        let send = bi.send(), recv = bi.recv()
        await withTaskGroup(of: Void.self) { group in
            group.addTask { // App → Mac
                do {
                    while let d = try await tcp.receive() {
                        if d.isEmpty { continue }
                        try await send.writeAll(buf: d)
                    }
                    try? await send.finish()
                } catch { try? await send.reset(errorCode: 1) }
            }
            group.addTask { // Mac → App
                do {
                    while true {
                        let d = try await recv.read(sizeLimit: 64 * 1024)
                        if d.isEmpty { break }
                        try await tcp.send(d)
                    }
                } catch {}
                tcp.sendEOF()
            }
        }
        tcp.cancel()
    }
}

/// 127.0.0.1 上的随机端口监听。只收本机回环：别的设备连不进来。
final class LoopbackListener: @unchecked Sendable {
    private let listener: NWListener
    private(set) var port: UInt16 = 0
    private let lock = NSLock()
    private var dead = false
    /// 起来之后又 failed / cancelled 了（后台被系统收掉）。
    var isDead: Bool {
        lock.lock(); defer { lock.unlock() }
        return dead
    }
    fileprivate func markDead() {
        lock.lock(); dead = true; lock.unlock()
    }

    private init(_ listener: NWListener) { self.listener = listener }

    static func start(onConnection: @escaping @Sendable (LoopbackConn) -> Void) async throws -> LoopbackListener {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = NWEndpoint.hostPort(host: "127.0.0.1", port: .any)
        let nw = try NWListener(using: params)
        let box = LoopbackListener(nw)
        nw.newConnectionHandler = { onConnection(LoopbackConn($0)) }
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            let once = ResumeOnce()
            nw.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    box.port = nw.port?.rawValue ?? 0
                    if once.claim() { cont.resume() }
                case .failed(let e), .waiting(let e):
                    box.markDead()
                    if once.claim() { cont.resume(throwing: e) }
                case .cancelled:
                    box.markDead()
                    if once.claim() { cont.resume(throwing: CancellationError()) }
                default: break
                }
            }
            nw.start(queue: .global(qos: .userInitiated))
        }
        return box
    }

    func cancel() { listener.cancel() }
}
#endif
