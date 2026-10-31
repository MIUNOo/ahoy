// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import IrohLib
import Network

// ── TCP ↔ iroh bi-stream 双向管道（从 spikes/iroh 的 Kit.swift 搬来，2026-10-30）──
//
// iPhone 那边有一份同样思路的（`apps/Speech2Agent/Sources/Shared/Net/IrohTunnel.swift`）。
// 没抽成共享库：这个包和 App 工程各自链 iroh-ffi，为几十行 Network.framework 代码再加一个
// 本地包依赖，xcodegen 和 swift build 两边都要多一层配置，不值当。

final class TCPConn: @unchecked Sendable {
    let nw: NWConnection
    init(_ nw: NWConnection) { self.nw = nw }

    static func connect(host: String, port: UInt16, timeout: TimeInterval = 5) async throws -> TCPConn {
        let c = NWConnection(host: NWEndpoint.Host(host), port: NWEndpoint.Port(rawValue: port)!, using: .tcp)
        let t = TCPConn(c)
        try await t.start(timeout: timeout)
        return t
    }

    /// 等到 ready。`.waiting`（端口没人听、网络不通）当失败：网关没开时要马上回绝，不是挂着等。
    func start(timeout: TimeInterval) async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            let once = Once()
            nw.stateUpdateHandler = { st in
                switch st {
                case .ready: if once.claim() { cont.resume() }
                case .failed(let e), .waiting(let e): if once.claim() { cont.resume(throwing: e) }
                case .cancelled: if once.claim() { cont.resume(throwing: CancellationError()) }
                default: break
                }
            }
            nw.start(queue: .global())
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [nw] in
                if once.claim() {
                    nw.cancel()
                    cont.resume(throwing: NWError.posix(.ETIMEDOUT))
                }
            }
        }
    }

    /// nil = 对端关了写方向（EOF）。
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
}

/// continuation 只许 resume 一次。
final class Once: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func claim() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if done { return false }
        done = true
        return true
    }
}

enum StreamPipe {
    /// 双向搬运，直到两个方向都结束。只记字节数，**不记内容**（里面是 hello 帧，带 token）。
    static func run(tcp: TCPConn, bi: BiStream, tag: String) async {
        let send = bi.send(), recv = bi.recv()
        await withTaskGroup(of: Void.self) { g in
            g.addTask { // TCP（网关）→ iroh（手机）
                do {
                    while let d = try await tcp.receive() {
                        if d.isEmpty { continue }
                        try await send.writeAll(buf: d)
                    }
                    try? await send.finish()
                } catch { try? await send.reset(errorCode: 1) }
            }
            g.addTask { // iroh（手机）→ TCP（网关）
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
        tcp.nw.cancel()
        log("[\(tag)] 一条流结束")
    }
}

func log(_ s: String) {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    FileHandle.standardError.write(Data("\(f.string(from: Date())) \(s)\n".utf8))
}

/// 本机 TCP 监听（`dial` 自测用）。
final class TCPListener: @unchecked Sendable {
    let l: NWListener
    init(port: UInt16, onConn: @escaping @Sendable (TCPConn) -> Void) throws {
        let p = NWParameters.tcp
        p.requiredLocalEndpoint = NWEndpoint.hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: port)!)
        l = try NWListener(using: p)
        l.newConnectionHandler = { c in onConn(TCPConn(c)) }
    }
    func start() { l.start(queue: .global()) }
    func cancel() { l.cancel() }
}
