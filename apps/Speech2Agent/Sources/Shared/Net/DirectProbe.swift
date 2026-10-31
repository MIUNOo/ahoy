// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import Network

/// 梯子第一级：配对码里的地址此刻通不通（2026-10-30，`TransportLadder`）。
///
/// 只做一次 TCP 握手，通了马上关。**为什么不直接开 WebSocket 试**：`URLSessionWebSocketTask`
/// 对一个连不上的地址照样 `resume()` 成功，要等收第一帧失败才知道，而 `.local` 名字在别的
/// 网络下解析会一直挂着——没有一个干净的「多久算不通」。TCP 握手有：`.ready` 就是通，
/// `.waiting`（解析不出、没路由、被拒）就是此刻不通，再加一个 `timeout` 兜底。
///
/// 代价：通的时候网关会看到一条只握了 TCP、没发 HTTP 的连接（websockets 记一行握手失败）。
enum DirectProbe {
    static func reachable(host: String, port: Int, timeout: TimeInterval) async -> Bool {
        guard !host.isEmpty, let nwPort = NWEndpoint.Port(rawValue: UInt16(clamping: port)) else { return false }
        let connection = NWConnection(host: NWEndpoint.Host(host), port: nwPort, using: .tcp)
        let result = await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
            let once = ProbeOnce()
            connection.stateUpdateHandler = { state in
                switch state {
                case .ready: if once.claim() { cont.resume(returning: true) }
                case .failed, .waiting, .cancelled: if once.claim() { cont.resume(returning: false) }
                default: break
                }
            }
            connection.start(queue: .global(qos: .userInitiated))
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) {
                if once.claim() { cont.resume(returning: false) }
            }
        }
        connection.cancel()
        return result
    }
}

private final class ProbeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func claim() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if done { return false }
        done = true
        return true
    }
}
