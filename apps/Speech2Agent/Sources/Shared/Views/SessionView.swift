import SwiftUI

/// 会话页 = 终端 + 通话。
///
/// 上半是 transcript（挂断只是收了音频，这里继续滚），下半是按住说话大按钮、
/// 字幕和热键排。同一个页面既是通话页也是进度页 —— 方案文档那句
/// 「挂断只是收起音频，终端继续滚」说的就是这个不分页。
struct SessionView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            // 两条横幅都可能同时挂着（网关没连上 + 麦克风也没授权），
            // 叠着显示，都不打断下面的 transcript 和按钮。
            ConnectionBanner(status: model.connection, gatewayURL: model.settings.gatewayURL)
            MicPermissionBanner(status: model.micAuthStatus)
            transcript
            Divider()
            controls
        }
        .navigationTitle(model.boundSession?.displayTitle ?? "会话")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .onDisappear { model.leaveSession() }
    }

    // ── 上半：终端 ──────────────────────────────────────

    private var transcript: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 2) {
                    if let session = model.boundSession {
                        Text(session.workdir)
                            .font(.caption2).foregroundStyle(.secondary)
                            .padding(.bottom, 4)
                    }
                    ForEach(model.items) { item in
                        switch item {
                        case .line(let line):
                            TranscriptRowView(line: line).id(item.id)
                        case .permission(let request):
                            PermissionRowView(
                                request: request,
                                answered: model.answered.contains(request.requestID),
                                onDecide: { model.answer(request, $0) },
                                onChoose: { model.choose(request, index: $0) }
                            )
                            .id(item.id)
                        }
                    }
                    // 锚点：新的一行到了就滚到底。直接滚 items.last 会在
                    // 折叠块展开时把视图顶走，滚一个零高度的锚点稳当些。
                    Color.clear.frame(height: 1).id("bottom")
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(12)
            }
            .onChange(of: model.items.count) {
                withAnimation { proxy.scrollTo("bottom", anchor: .bottom) }
            }
        }
    }

    // ── 下半：通话 ──────────────────────────────────────

    private var controls: some View {
        VStack(spacing: 10) {
            captions
            hotkeys
            talkButton
        }
        .padding(12)
        #if os(macOS)
        // 空格键 = 按住说话，和 scripts/ws-client.py 的键位一致。
        // macOS 14 起 onKeyPress 能拿到按下/抬起两相，这才是真「按住」。
        .focusable()
        .focusEffectDisabled()
        .onKeyPress(.space, phases: [.down, .up]) { press in
            if press.phase == .down { model.startTalking() } else { model.stopTalking() }
            return .handled
        }
        #endif
    }

    private var captions: some View {
        VStack(alignment: .leading, spacing: 4) {
            // partial 灰、final 黑：说到一半和说完了要一眼分得出，不然
            // 用户不知道该不该松手。
            if !model.asrPartial.isEmpty {
                Text(model.asrPartial).font(.callout).foregroundStyle(.secondary)
            } else if !model.asrFinal.isEmpty {
                Text("你说：\(model.asrFinal)").font(.callout).foregroundStyle(.primary)
            }
            if !model.agentSay.isEmpty {
                Text("agent：\(model.agentSay)").font(.callout).foregroundStyle(.blue)
                    .lineLimit(3)
            }
        }
        .frame(maxWidth: .infinity, minHeight: 40, alignment: .leading)
    }

    private var hotkeys: some View {
        HStack(spacing: 8) {
            ForEach(Hotkey.allCases, id: \.rawValue) { key in
                Button(key.label) { model.sendDigit(key.rawValue) }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
        }
    }

    /// 麦克风没有系统授权时按钮就该按不动——不然用户以为按下去就在录，
    /// 实际上 `AudioIO` 那边一帧都发不出去（`installInputIfPossible()` 的
    /// 授权判断直接短路返回）。真正的闸在 `AppModel.startTalking()` 里，
    /// 这里的置灰只是把闸的存在画出来。
    private var canTalk: Bool { model.micAuthStatus == .authorized }

    private var talkButton: some View {
        // DragGesture(minimumDistance: 0) 在两个平台上都等于「按下 / 抬起」：
        // macOS 上是鼠标按下与松开，iOS 上是手指按下与抬起。用 Button 拿不到
        // 「还按着」这个状态，它只在抬起时才触发。
        Text(model.isTalking ? "松开结束" : (canTalk ? "按住说话" : "麦克风未授权"))
            .font(.title3.weight(.semibold))
            .frame(maxWidth: .infinity, minHeight: 64)
            .background(model.isTalking ? Color.red : (canTalk ? Color.accentColor : Color.gray),
                        in: RoundedRectangle(cornerRadius: 14))
            .foregroundStyle(.white)
            .opacity(canTalk ? 1 : 0.6)
            .contentShape(RoundedRectangle(cornerRadius: 14))
            // `.disabled()` 对着一个手搓手势的纯 Text 未必管用（它主要认
            // 控件的 isEnabled 环境值），直接掐掉 hit-test 才是真的按不动。
            .allowsHitTesting(canTalk)
            .gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { _ in model.startTalking() }
                    .onEnded { _ in model.stopTalking() }
            )
    }
}
