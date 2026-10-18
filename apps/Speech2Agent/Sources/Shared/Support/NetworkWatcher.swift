// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import Network

/// 网络路径变了就喊一声（2026-09-24）。
///
/// 用途只有一个：`AppModel` 收到后 `client.reconnectSoon`，不等退避。切 Wi-Fi、
/// 从没网到有网、**打开 Tailscale**（它是一个 VPN 接口，开关它会触发路径变化）
/// 都会走到这里——「Tailscale 没开」那张卡片说的「打开之后这里会自己接上」
/// 靠的就是这个。
///
/// 不判断「变好了还是变坏了」：变坏了重连一次也只是多撞一次墙，而判断本身
/// （哪个接口算"好"）比多撞一次复杂得多。
@MainActor
final class NetworkWatcher {
    var onChange: (() -> Void)?
    private var monitor: NWPathMonitor?
    private var lastSignature: String?

    func start() {
        guard monitor == nil else { return }
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self] path in
            // 回调在 monitor 自己的队列上；碰 MainActor 上的东西之前跳回去。
            let signature = Self.signature(of: path)
            let satisfied = path.status == .satisfied
            MainThread.run { self?.pathChanged(signature: signature, satisfied: satisfied) }
        }
        monitor.start(queue: DispatchQueue(label: "speech2agent.network-watcher"))
        self.monitor = monitor
    }

    private func pathChanged(signature: String, satisfied: Bool) {
        // 第一次回调是「现在的样子」，不是变化；同一个样子重复报的也不算。
        defer { lastSignature = signature }
        guard let last = lastSignature, last != signature else { return }
        AppLog.info("网络变了（\(satisfied ? "可用" : "不可用")），立刻重连一次")
        guard satisfied else { return }
        onChange?()
    }

    /// 路径的"样子"：状态 + 用着哪些接口。Tailscale 开关会让接口列表变。
    private nonisolated static func signature(of path: NWPath) -> String {
        let interfaces = path.availableInterfaces.map { "\($0.name)" }.sorted().joined(separator: ",")
        return "\(path.status)|\(interfaces)"
    }
}
