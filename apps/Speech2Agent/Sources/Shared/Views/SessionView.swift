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
            // 几条横幅都可能同时挂着（网关没连上 + 麦克风也没授权），
            // 叠着显示，都不打断下面的 transcript 和按钮。
            // 「没授权」和「授权了但采集没起来」互斥（见 `TalkGate`），
            // 同一时刻最多只出现其中一条。
            ConnectionBanner(
                status: model.connection,
                gatewayURL: model.settings.gatewayURL,
                selfInflicted: model.gatewayBannerNote
            )
            MicPermissionBanner(status: model.micAuthStatus)
            CaptureDeadBanner(
                authorized: model.micAuthStatus == .authorized,
                captureAlive: model.captureAlive,
                onRetry: { model.retryCapture() }
            )
            // 服务端的永久性故障（ASR 配额没了、鉴权不过）。会话页才是用户
            // 按住说话的地方——这条挂在列表页的状态栏里等于没有，他正盯着
            // 的是这一屏。
            ServerErrorBanner(message: model.serverError)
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
            // 盯的是 `scrollTick` 不是 `items.count`：后者在补齐历史时一帧里
            // 要变十几次，SwiftUI 会刷一行 `onChange(of: Int) action tried to
            // update multiple times per frame`，滚动也被打断成一跳一跳的。
            // 合并在源头做（见 `AppModel.scrollTick`）——视图这头去抖是没用的，
            // 警告骂的是「被观察的值一帧里变了好几次」，不是 action 干了什么。
            .onChange(of: model.scrollTick) {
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
                // 播报稿/回复的那一行也挂一个喇叭：这正是「刚才那句没听清」
                // 最常发生的地方（M7 用户反馈「只有文字没有声音」时的救生索）。
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Text("agent：\(model.agentSay)").font(.callout).foregroundStyle(.blue)
                        .lineLimit(3)
                    SpeakButton(id: "say", text: model.agentSay)
                }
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

    /// 麦克风没有系统授权、**或者采集根本没起来**时按钮就该按不动——不然
    /// 用户以为按下去就在录，实际上 `AudioIO` 那边一帧都发不出去。
    /// 真正的闸在 `AppModel.startTalking()` 里（macOS 的空格键不经过按钮的
    /// hit-test），这里的置灰只是把闸的存在画出来。
    ///
    /// M7 补上 `captureAlive` 这一半：只看授权的话，tap 装不上时按钮是亮的、
    /// 按得动、什么也不发生——iPhone 15 上「派活收不到输入」就是这个形状。
    private var canTalk: Bool {
        TalkGate.canTalk(authorized: model.micAuthStatus == .authorized, captureAlive: model.captureAlive)
    }

    /// 按钮上写什么。三种不能说话的原因要分得开，写同一句话等于没写。
    private var talkLabel: String {
        if model.isTalking { return "松开结束" }
        if canTalk { return "按住说话" }
        return model.micAuthStatus == .authorized ? "麦克风未启动" : "麦克风未授权"
    }

    private var talkButton: some View {
        // DragGesture(minimumDistance: 0) 在两个平台上都等于「按下 / 抬起」：
        // macOS 上是鼠标按下与松开，iOS 上是手指按下与抬起。用 Button 拿不到
        // 「还按着」这个状态，它只在抬起时才触发。
        //
        // **`onEnded` 不是一定会来的**，这是上一版在这儿判断错的地方。当时
        // 看到真机日志里那行 `Gesture: System gesture gate timed out.`（我们
        // 的手势和底部 Home 条抢同一次触摸）成对出现过「按住说话 / 松开」，
        // 就当它无害、不为它改逻辑。但 SwiftUI 的手势**没有被取消这一相**：
        // 抢输的那一次手势是被取消掉的，而取消不走 `onEnded`，什么回调都没有。
        // 于是 `isTalking` 卡在 true、麦克风继续发帧、`talk_end` 永远不发
        // ——用户从底部上滑退出 App 时蹭到这个按钮，就是「已经退出了它还在录」。
        //
        // 现在两头都堵：收尾另有 `AppModel.sceneChanged` 和那个看门狗兜着
        // （见 `PttSafety`），按钮本身也往上挪开了那条手势带（下面的 bottomGuard）。
        Text(talkLabel)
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
            #if os(iOS)
            // 把按钮从底部那条系统手势带里挪出来。padding 加在 `.gesture`
            // **之后**，所以多出来的这块空白不属于按钮、也不参与手势——它就是
            // 一条缓冲带。数值和理由见 `PttSafety.bottomGuard`。
            //
            // 这轮只做这一点位置上的调整，不动面板的其它布局：重构是另一件事。
            .padding(.bottom, PttSafety.bottomGuard)
            #endif
    }
}
