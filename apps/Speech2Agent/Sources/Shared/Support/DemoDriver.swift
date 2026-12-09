// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 演示模式的驱动（2026-12-09）：把 `DemoBackend`（纯逻辑）接到真的时间上。
///
/// 它只做三件事：把 App 发出来的帧交给脚本；脚本要发的帧按顺序、**下一轮主队列**再送回 App
/// （App 是在 `client.send(...)` 里面把帧交过来的，当场回送会重入 `AppModel.handle`）；
/// 脚本要的闹钟到点了叫它一声。不碰网络、不碰磁盘。
@MainActor
final class DemoDriver {
    private var backend: DemoBackend
    private let deliver: (ServerFrame) -> Void
    private var timers: [DemoTimer: Task<Void, Never>] = [:]
    private var outbox: [ServerFrame] = []
    private var draining = false
    private var stopped = false
    private var callbackPending = false

    /// 有没有回拨排着（`callback` 闹钟）。`AppModel` 据此向系统要一点后台时间。
    var onCallbackPending: ((Bool) -> Void)?

    init(language: AppLanguage, timing: DemoTiming = DemoTiming(), deliver: @escaping (ServerFrame) -> Void) {
        backend = DemoBackend(language: language, now: Date(), timing: timing)
        self.deliver = deliver
    }

    /// App 发出来的一帧。
    func receive(_ frame: ClientFrame) {
        guard !stopped else { return }
        run(backend.handle(frame, now: Date()))
    }

    func callNow(sessionID: String?) {
        guard !stopped else { return }
        run(backend.callNow(sessionID: sessionID, now: Date()))
    }

    /// 退出演示：闹钟全撤，还没送的帧不送了。
    func stop() {
        stopped = true
        for task in timers.values { task.cancel() }
        timers.removeAll()
        outbox.removeAll()
        notifyCallbackPending()
    }

    private func run(_ effects: [DemoEffect]) {
        for effect in effects {
            switch effect {
            case .frame(let json):
                guard let type = json["type"]?.stringValue else { continue }
                outbox.append(ServerFrame.decode(type: type, root: json))
            case .timer(let timer, let after):
                timers[timer]?.cancel()
                timers[timer] = Task { @MainActor [weak self] in
                    try? await Task.sleep(for: .seconds(after))
                    guard !Task.isCancelled, let self, !self.stopped else { return }
                    self.timers[timer] = nil
                    self.run(self.backend.fire(timer, now: Date()))
                }
            case .cancel(let timer):
                timers[timer]?.cancel()
                timers[timer] = nil
            }
        }
        notifyCallbackPending()
        drainSoon()
    }

    private func drainSoon() {
        guard !draining, !outbox.isEmpty else { return }
        draining = true
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.draining = false
                let frames = self.outbox
                self.outbox.removeAll()
                guard !self.stopped else { return }
                for frame in frames { self.deliver(frame) }
                // 送帧的过程中 App 又发了帧、脚本又回了帧：再排一轮。
                self.drainSoon()
            }
        }
    }

    private func notifyCallbackPending() {
        let pending = timers.keys.contains { if case .callback = $0 { return true } else { return false } }
        guard pending != callbackPending else { return }
        callbackPending = pending
        onCallbackPending?(pending)
    }
}
