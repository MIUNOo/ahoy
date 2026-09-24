#if os(macOS)
import AppKit
import SwiftUI

/// 菜单栏那个下拉 = **网关控制台**（2026-09-16 起，2026-09-24 按
/// `docs/2026-09-24-面板重设计与自动配对方案.md` 重排）。
///
/// 从上到下的顺序就是信息层级，**开关的位置永远不变**（肌肉记忆）：
///
/// 1. 大开关 + 一句人话（只管 WS 网关，不连带 task-server 和 SIP 网关）
/// 1½. 正在响的播报（只有响铃时才插进来，插在开关下面，不把开关挤走）
/// 2. 手机连没连上（状态句，不是「N 个客户端」）
/// 3. 有没有事等你（权限和播报分开说）
/// 4. 次要操作：显示配对码、打开主窗口、更多（重启 / 连接明细）、退出
///
/// 按「显示配对码」时，二维码占掉 2、3 两节的位置。
struct MenuBarPanel: View {
    @EnvironmentObject private var settings: AppSettings
    @EnvironmentObject private var model: AppModel
    @Environment(\.openWindow) private var openWindow
    /// 配对卡片。nil = 没在显示。**面板一关就清掉**（`onDisappear` + 窗口失焦），
    /// 码不会在屏幕上一直挂着。
    @State private var pairing: PairingCard.Phase?
    /// 面板所在的窗口，用来认它自己的失焦通知。
    @State private var window: NSWindow?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            if let report = model.incomingReport {
                Divider()
                ringCard(report)
            }
            Divider()
            if let pairing {
                PairingCard(phase: pairing, onDismiss: { self.pairing = nil })
            } else {
                phoneSection
                Divider()
                attentionSection
            }
            Divider()
            actions
        }
        .padding(14)
        .frame(width: 320)
        .background(WindowReader(window: $window))
        // **只在面板开着的时候查。** 每查一次就是 fork 一个 bash 出去跑
        // launchctl/lsof，没人看的时候按秒烧这个纯属浪费。`.task` 随面板
        // 关闭一起取消，所以这个循环的生命周期正好就是"用户在看"。面板关着
        // 时图标靠 `AppModel.watchGatewayInBackground` 那个 30 秒的慢查询。
        .task {
            while !Task.isCancelled {
                await model.refreshGateway()
                try? await Task.sleep(nanoseconds: 3_000_000_000)
            }
        }
        .onDisappear { pairing = nil }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { note in
            // `MenuBarExtra` 的面板一失焦就收起；码跟着收，别等 2 分钟。
            if let window, (note.object as? NSWindow) === window { pairing = nil }
        }
    }

    // ── 1. 开关 ──────────────────────────────────────────

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .center) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Speech2Agent 网关").font(.headline)
                    HStack(spacing: 5) {
                        Circle().fill(dotColor).frame(width: 7, height: 7)
                        Text(model.console.switchSentence)
                            .font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 8)
                switchControl
            }
            if let failure = model.console.failure {
                Text(failure).font(.caption2).foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if model.console.switchState == .on, model.taskServerHealthy == false {
                Label("task-server 没在跑：网关开着也派不了活", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption2).foregroundStyle(.orange)
            }
        }
    }

    /// 开关本体。按下去之后**原地换成转圈**，脚本跑完、连接回来之后才换回开关
    /// （状态全在 `GatewayConsole.switchState`，单测钉着）。
    @ViewBuilder
    private var switchControl: some View {
        switch model.console.switchState {
        case .busy:
            ProgressView().controlSize(.small).frame(width: 44)
        case .unknown, .on, .off:
            Toggle("网关开关", isOn: Binding(
                get: { model.console.switchState == .on },
                // setter 只做一件事。
                set: { model.controlGateway($0 ? .start : .stop) }
            ))
            .toggleStyle(.switch)
            .controlSize(.large)
            .labelsHidden()
            .disabled(model.console.switchState == .unknown)
        }
    }

    private var dotColor: Color {
        switch model.console.switchState {
        case .on: return .green
        case .off: return .secondary
        case .unknown, .busy: return .orange
        }
    }

    // ── 1½. 响铃 ─────────────────────────────────────────

    private func ringCard(_ report: IncomingReport) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(report.title, systemImage: "bell.badge.fill").font(.callout.weight(.semibold))
            Text(report.preview).font(.caption).lineLimit(3)
            HStack {
                Button("接听") { model.acceptReport(taskID: report.taskID) }
                    .buttonStyle(.borderedProminent)
                Button("稍后") { model.declineReport(taskID: report.taskID) }
            }
        }
    }

    // ── 2. 手机 ──────────────────────────────────────────

    private var phoneSection: some View {
        VStack(alignment: .leading, spacing: 4) {
            sectionTitle("手机")
            switch model.console.switchState {
            case .off:
                Text("网关关着，手机连不上").font(.callout).foregroundStyle(.secondary)
            case .unknown, .busy:
                Text("查询中…").font(.callout).foregroundStyle(.secondary)
            case .on:
                if let status = model.gatewayStatus {
                    if let line = status.phoneLine {
                        Label(line, systemImage: "iphone").font(.callout)
                    } else {
                        Label("手机没连上", systemImage: "iphone.slash").font(.callout)
                        if !model.phoneEverSeen {
                            Text("还没配过对？点下面「显示配对码」")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                } else {
                    // 自己那条 WS 还没连上，问不了网关「谁连着」。
                    Text("Mac 这边还没连上网关，看不到手机").font(.callout).foregroundStyle(.secondary)
                }
            }
        }
    }

    // ── 3. 等你处理 ──────────────────────────────────────

    private var attentionSection: some View {
        VStack(alignment: .leading, spacing: 4) {
            sectionTitle("等你处理")
            if model.console.switchState == .off {
                // 会话数据是走 WS 来的，网关关了手上的就是旧的。
                Text("网关关着，看不到最新状态").font(.callout).foregroundStyle(.secondary)
            } else {
                let lines = AttentionSummary.lines(for: model.sessions)
                if lines.isEmpty {
                    Text("没有等你的事").font(.callout).foregroundStyle(.secondary)
                } else {
                    ForEach(lines, id: \.self) { line in
                        Text("· \(line)").font(.callout)
                    }
                    HStack {
                        Spacer()
                        Button("打开 ›") { openMainWindow() }.controlSize(.small)
                    }
                }
            }
        }
    }

    // ── 4. 次要操作 ──────────────────────────────────────

    private var actions: some View {
        VStack(alignment: .leading, spacing: 6) {
            if pairing == nil {
                Button("显示配对码…") { showPairing() }
            }
            Button("打开主窗口") { openMainWindow() }
                .buttonStyle(.plain)
            Menu("更多") {
                Button("重启网关") { model.controlGateway(.restart) }
                    .disabled(!model.console.isIdle || model.console.run != .running)
                Divider()
                // 原来那串 `IP:port 连了多久` 挪到这里，给排查用。**逐条列，
                // 不按设备去重**：一台设备可以同时开好几条连接。
                Section("连接明细") {
                    if let status = model.gatewayStatus, !status.clients.isEmpty {
                        ForEach(status.clients) { row in
                            Text("\(platformLabel(row)) \(row.peer)　连了 \(row.durationLabel)")
                        }
                    } else {
                        Text("没有连接")
                    }
                }
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            // 说清楚退出 ≠ 关网关：网关由 launchd 托管，App 退了它照样跑。
            Button(model.console.switchState == .on ? "退出 Speech2Agent（网关照常运行）" : "退出 Speech2Agent") {
                NSApp.terminate(nil)
            }
            .buttonStyle(.plain)
        }
    }

    private func sectionTitle(_ text: String) -> some View {
        Text(text).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
    }

    private func platformLabel(_ row: GatewayPeer) -> String {
        switch row.platform {
        case "ios": return "iPhone"
        case "macos": return "Mac"
        default: return row.isLoopback ? "本机" : "?"
        }
    }

    private func openMainWindow() {
        NSApp.activate(ignoringOtherApps: true)
        openWindow(id: "main")
    }

    private func showPairing() {
        pairing = .loading
        Task { @MainActor in
            let offer = await model.pairingOffer()
            // 等 Tailscale 的那半秒里面板可能已经关了 / 用户点了收起。
            guard pairing == .loading else { return }
            pairing = .offer(offer)
        }
    }
}

/// 拿到 SwiftUI 视图所在的 `NSWindow`。只为认出「是这个面板失焦了」。
private struct WindowReader: NSViewRepresentable {
    @Binding var window: NSWindow?

    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async { window = view.window }
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        if nsView.window !== window {
            DispatchQueue.main.async { window = nsView.window }
        }
    }
}
#endif
