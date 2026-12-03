// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI

/// 手机的访问申请：Mac 上弹提示（2026-11-28，`docs/2026-11-28-选项目.md`）。
///
/// **怎么拿到新申请**：轮询 `GET /projects/access-requests`（本机、要口令），每 3 秒一次。
/// 没订 SSE `/events`——那条是整个 task-server 的事件总线（transcript 一类每秒十几条），
/// 为一个几分钟才来一回的申请开一条长连接、再做断线补齐不划算；轮询天然就是「启动 / 回前台补拉」。
/// 任务服务没起 / 旧版 / 口令读不到时放慢到 15 秒，不刷屏。
///
/// **窗口关了怎么办**：它挂在 `AppModel` 上（App 一启动就跑），不依赖任何窗口。来了新申请就弹一个
/// 悬浮小窗（`AccessRequestPanel`）；菜单栏下拉里也有同样的卡片。没有「默认按钮」：Return 不会批准任何东西，
/// Esc = 拒绝，批准要明确点「允许一次」或「加入名单」。过期的（5 分钟）自动收掉。
@MainActor
final class AccessRequestWatcher: ObservableObject {
    @Published private(set) var pending: [AccessRequest] = []
    /// 某条申请点了按钮没成（比如「加入名单」被硬拒绝）：服务端的原话。
    @Published private(set) var errors: [String: String] = [:]
    /// 正在发的那几条（按钮置灰）。
    @Published private(set) var resolving: Set<String> = []

    private var queue = AccessRequestQueue()
    private var api: (() -> ConsoleAPI?)?
    private var poller: Task<Void, Never>?
    private let panel = AccessRequestPanel()

    func start(api: @escaping () -> ConsoleAPI?) {
        self.api = api
        guard poller == nil else { return }
        poller = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                let healthy = await self.poll()
                try? await Task.sleep(nanoseconds: healthy ? 3_000_000_000 : 15_000_000_000)
            }
        }
    }

    /// 一次轮询。返回 false = 这次没问成（放慢）。
    @discardableResult
    func poll() async -> Bool {
        guard let api = api?() else { return false }
        let outcome = await api.request("GET", "projects/access-requests", timeout: 4)
        guard case .ok(let data) = outcome, let fetched = AccessRequest.list(body: data) else { return false }
        apply(fetched)
        return true
    }

    private func apply(_ fetched: [AccessRequest]) {
        let fresh = queue.update(with: fetched, now: Date())
        publish()
        if !fresh.isEmpty {
            AppLog.info("手机申请访问一个项目（\(fresh.count) 条新的）")
            panel.show(watcher: self)
        }
        if queue.pending.isEmpty { panel.hide() }
    }

    private func publish() {
        if queue.pending != pending { pending = queue.pending }
        errors = errors.filter { key, _ in queue.pending.contains { $0.id == key } }
    }

    /// 点了三个按钮之一。
    func resolve(_ request: AccessRequest, _ decision: AccessDecision) async {
        guard let api = api?(), !resolving.contains(request.id) else { return }
        resolving.insert(request.id)
        defer { resolving.remove(request.id) }
        errors[request.id] = nil
        let outcome = await api.request("POST", "projects/access-requests/\(request.id)/resolve",
                                        body: ["decision": .string(decision.rawValue)])
        switch outcome {
        case .ok:
            AppLog.info("访问申请：处理了（\(decision.rawValue)）")
            // 「加入名单」改了名单：告诉开着的「允许的文件夹」页马上重拉。
            NotificationCenter.default.post(name: .allowedDirsChanged, object: nil)
            queue.remove(request.id)
            publish()
            if queue.pending.isEmpty { panel.hide() }
            await poll()
        case .failed(let failure):
            // 「加入名单」被硬拒绝之类：原话显示在卡片上，申请还留着（可以改点「允许一次」或「拒绝」）。
            errors[request.id] = failure.text
            if failure.status == 404 || failure.code == "request_unknown" {
                queue.remove(request.id)
                publish()
            }
        case .unreachable: errors[request.id] = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: errors[request.id] = String(localized: "读不到本机口令（data/console_token）")
        }
    }

    /// 本地时钟到点了就收（不等下一次轮询）。面板里的倒计时视图调它。
    func expireStale() {
        let before = queue.pending
        queue.expire(now: Date())
        if queue.pending != before { publish() }
        if queue.pending.isEmpty { panel.hide() }
    }
}

/// 悬浮小窗：Mac 的主窗口关着时，申请也看得见、点得到。
@MainActor
final class AccessRequestPanel {
    private var window: NSPanel?
    private var host: NSHostingController<AccessRequestPrompt>?

    func show(watcher: AccessRequestWatcher) {
        if window == nil {
            let host = NSHostingController(rootView: AccessRequestPrompt(watcher: watcher))
            // 不让 SwiftUI 自己驱动窗口尺寸（2026-11-28 真机崩溃）：`.preferredContentSize`
            // 配上带标题栏的 NSPanel，会在一次布局里反复要求「再来一遍 Update Constraints」，
            // AppKit 直接抛 NSGenericException。尺寸改成每次显示时量一次、手动设。
            host.sizingOptions = []
            self.host = host
            let panel = NSPanel(contentViewController: host)
            panel.styleMask = [.titled, .closable, .fullSizeContentView]
            panel.title = "Ahoy!"
            panel.titleVisibility = .hidden
            panel.titlebarAppearsTransparent = true
            panel.level = .floating
            panel.hidesOnDeactivate = false
            panel.isReleasedWhenClosed = false
            panel.isMovableByWindowBackground = true
            panel.center()
            window = panel
        }
        // 不抢键盘焦点太久：激活 App 让按钮能点，窗口置前。
        fitToContent()
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    /// 按内容量一次尺寸再设给窗口（条数变了、文案长短变了都重新量）。
    private func fitToContent() {
        guard let window, let host else { return }
        let size = host.view.fittingSize
        guard size.width > 0, size.height > 0 else { return }
        window.setContentSize(size)
    }

    func hide() {
        window?.orderOut(nil)
    }
}

/// 悬浮小窗的内容：第一条申请大卡片，后面还有几条的话说一声。
struct AccessRequestPrompt: View {
    @ObservedObject var watcher: AccessRequestWatcher

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            if let first = watcher.pending.first {
                AccessRequestCard(request: first, watcher: watcher)
                if watcher.pending.count > 1 {
                    Text("还有 \(watcher.pending.count - 1) 条等着处理")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .padding(Theme.Space.xl)
        .frame(width: 380)
        .fixedSize(horizontal: false, vertical: true)
    }
}

/// 一条申请：说清楚谁要在哪干活，三个按钮。
/// **没有默认按钮**（Return 不批准任何东西）；Esc = 拒绝；「加入名单」是长期放行，写明白。
struct AccessRequestCard: View {
    let request: AccessRequest
    @ObservedObject var watcher: AccessRequestWatcher
    private let ticker = Timer.publish(every: 15, on: .main, in: .common).autoconnect()

    var body: some View {
        let busy = watcher.resolving.contains(request.id)
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            Label(request.prompt, systemImage: "iphone.and.arrow.forward")
                .font(.headline)
                .fixedSize(horizontal: false, vertical: true)
            Text("它现在不在允许的文件夹里。「允许一次」只管这一个会话（10 分钟内）；「加入名单」以后都不用再问。")
                .font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if let error = watcher.errors[request.id] {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.callout).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
            }
            // 窄了就换行，不截断（英文按钮更长）。拒绝在最左（取消），批准的在右。
            ViewThatFits(in: .horizontal) {
                HStack(spacing: Theme.Space.m) {
                    denyButton(busy: busy)
                    Spacer(minLength: Theme.Space.s)
                    allowButtons(busy: busy)
                }
                VStack(alignment: .leading, spacing: Theme.Space.m) {
                    allowButtons(busy: busy)
                    denyButton(busy: busy)
                }
            }
        }
        .padding(Theme.Space.l)
        .cardBackground()
        .onReceive(ticker) { _ in watcher.expireStale() }
    }

    private func denyButton(busy: Bool) -> some View {
        Button("拒绝", role: .cancel) { act(.deny) }
            .keyboardShortcut(.cancelAction)
            .disabled(busy)
    }

    @ViewBuilder private func allowButtons(busy: Bool) -> some View {
        Button("允许一次") { act(.allowOnce) }
            .disabled(busy)
        Button("加入名单") { act(.addToList) }
            .disabled(busy)
    }

    private func act(_ decision: AccessDecision) {
        Task { await watcher.resolve(request, decision) }
    }
}


extension Notification.Name {
    /// 允许的文件夹名单变了（申请小窗里点了「加入名单」）。
    static let allowedDirsChanged = Notification.Name("ahoy.allowedDirsChanged")
}
#endif
