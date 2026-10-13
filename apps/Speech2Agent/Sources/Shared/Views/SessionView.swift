import SwiftUI

/// 会话页 = 终端 + 通话。
///
/// 上半是 transcript（挂断只是收了音频，这里继续滚），下半是按住说话大按钮、
/// 字幕和热键排。同一个页面既是通话页也是进度页 —— 方案文档那句
/// 「挂断只是收起音频，终端继续滚」说的就是这个不分页。
struct SessionView: View {
    @EnvironmentObject private var model: AppModel
    /// 正在全屏看的那份 diff（2026-10-02）。
    @State private var openDiff: DiffTarget?
    #if DEBUG
    @State private var autoOpenedDiff = false
    #endif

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
                inCall: model.inCall,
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
        // 全屏 diff 页用 cover / sheet 盖上来，**不 push**：push 会触发这一页的
        // onDisappear → leaveSession，看个 diff 回来会话就解绑了。
        #if os(iOS)
        .fullScreenCover(item: $openDiff) { target in
            DiffScreen(target: target, model: model)
        }
        #else
        .sheet(item: $openDiff) { target in
            DiffScreen(target: target, model: model)
        }
        #endif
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
                            TranscriptRowView(
                                line: line,
                                sessionID: model.boundSession?.id,
                                onOpenDiff: { openDiff = $0 }
                            )
                            .id(item.id)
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
                #if DEBUG
                autoOpenDiffIfAsked()
                #endif
            }
        }
    }

    #if DEBUG
    /// `-autoOpenDiff`（见 `DiffDebug`）：截图 / CLI 验收时不点屏幕也能打开全屏 diff。
    private func autoOpenDiffIfAsked() {
        guard !autoOpenedDiff, let wanted = DiffDebug.openTarget else { return }
        for case .line(let line) in model.items {
            guard let diff = line.diff, diff.hasFull else { continue }
            if wanted == "first" || wanted == diff.name || wanted == diff.diffID {
                autoOpenedDiff = true
                openDiff = DiffTarget(diffID: diff.diffID, path: diff.path, name: diff.name,
                                      dir: diff.dir, added: diff.added, removed: diff.removed,
                                      sessionID: model.boundSession?.id)
                return
            }
        }
    }
    #endif

    // ── 下半：通话 ──────────────────────────────────────

    private var controls: some View {
        VStack(spacing: 10) {
            captions
            hotkeys
            // 麦克风上行的实时账（2026-09-28）：只在按住 / 通话时出现的一行灰色
            // 小字。「已送出 0 帧」或「峰值 全是 0」就是采集断了，不用翻日志。
            if !model.uplinkMeter.isEmpty {
                Text(model.uplinkMeter)
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            #if os(iOS)
            // 2026-09-28：两个同级按钮左右并排、一样大——「通话派活」和「按住说话」。
            // 通话中上方多一条状态栏，左边变红色「挂断」，右边灰掉。
            if model.inCall {
                callBar
                // 临时静音（2026-10-13）：两个大按钮正上方居中一个圆按钮，只在通话中出现，
                // 不在通话时这一排根本不存在，两个大按钮的布局不变。
                muteButton
            }
            HStack(spacing: 10) {
                callButton
                talkButton
            }
            // 把两个按钮一起从底部那条系统手势带里挪出来。padding 加在两个按钮
            // 的 `.gesture` **之后**，多出来的这块空白不属于任何一个按钮、也不参与
            // 手势——它就是一条缓冲带。数值和理由见 `PttSafety.bottomGuard`。
            .padding(.bottom, PttSafety.bottomGuard)
            #else
            talkButton
            #endif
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
                if key == .auto {
                    autoToggle
                } else {
                    Button(key.label) { model.sendDigit(key.rawValue) }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                }
            }
        }
    }

    /// 「自动」是个切换按钮（2026-09-30，用户要的）：自动批准开着时一直画成按下的
    /// 样子（实心紫），关着时弹起。样子**始终等于服务端的真实状态**
    /// （`AutoApproveToggle`）——按下去那一小会儿先按用户的意思画，回执一到以
    /// 服务端为准，没切成就弹回去并挂横幅。
    private var autoToggle: some View {
        let on = model.autoApprove.isOn
        return Toggle(isOn: Binding(
            get: { on },
            set: { _ in model.toggleAutoApprove() }
        )) {
            Label(on ? "自动 · 开" : "自动", systemImage: on ? "checkmark.shield.fill" : "shield")
                .labelStyle(.titleAndIcon)
        }
        .toggleStyle(.button)
        .buttonStyle(.bordered)
        .tint(on ? .purple : nil)
        .controlSize(.small)
        .disabled(model.autoApprove.isBusy)
        .accessibilityLabel(on ? "自动批准，已开" : "自动批准，已关")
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

    /// 右边那个按钮的全部样子（2026-09-28）：通话 / 不在通话 × 空闲 / 干活 / 等你，
    /// 规则表在 `CallButtons.talkButton`。agent 在干活时它是橙色「按住打断」。
    private var talkState: TalkButtonState { model.talkButton }

    /// 此刻能不能按。
    private var talkEnabled: Bool { talkState.enabled }

    /// 按钮上写什么。三种不能说话的原因要分得开，写同一句话等于没写。
    private var talkLabel: String { talkState.label }

    private var talkColor: Color {
        switch talkState.tint {
        case .normal: return .accentColor
        case .interrupt: return .orange
        case .talking: return .red
        case .off: return .gray
        }
    }

    #if os(iOS)
    // ── 通话派活（2026-09-28）──────────────────────────

    /// 通话中那条状态栏：「● 在听你说 · 03:12」。每秒刷一次时长。
    /// 静音时（2026-10-13）写「● 已静音 · 点击恢复 · 03:12」，红色，点它就恢复。
    private var callBar: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let started = model.callStartedAt ?? context.date
            let phase = CallPhase.shown(wire: model.callPhase, agent: model.agentActivity)
            let elapsed = Int(context.date.timeIntervalSince(started))
            HStack(spacing: 8) {
                if model.callMute.muted {
                    Button {
                        model.setCallMuted(false)
                    } label: {
                        Text(CallMuteState.barText(elapsedSeconds: elapsed))
                            .font(.callout.monospacedDigit())
                            .foregroundStyle(.red)
                            .lineLimit(1)
                            .minimumScaleFactor(0.8)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("已静音")
                    .accessibilityHint("点一下恢复麦克风")
                } else {
                    Text(CallBar.text(phase: phase, elapsedSeconds: elapsed))
                        .font(.callout.monospacedDigit())
                        .foregroundStyle(callBarColor(phase))
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                }
                // 自动批准开着：等批准时它会自己过（2026-09-28 晚）。
                if let badge = CallBar.autoBadge(model.callAutoApprove) {
                    Text(badge)
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(Color.purple.opacity(0.15), in: Capsule())
                        .foregroundStyle(Color.purple)
                }
                // 现在从哪出声（2026-10-06）：蓝牙耳机 / 扬声器 / 听筒。
                if let route = CallBar.routeBadge(model.callRoute) {
                    Text(route)
                        .font(.caption2)
                        .lineLimit(1)
                        .truncationMode(.tail)
                        .foregroundStyle(.secondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    /// 通话里的静音圆按钮（2026-10-13）。点一下请 CallKit 改静音，系统通话界面上的
    /// 静音键跟着变；那边按的也会反映到这里（同一份 `model.callMute`）。
    private var muteButton: some View {
        let mute = model.callMute
        return Button {
            model.toggleCallMute()
        } label: {
            Image(systemName: mute.iconName)
                .font(.title3.weight(.semibold))
                .foregroundStyle(mute.muted ? Color.red : Color.primary)
                .frame(width: 52, height: 52)
                .background(
                    mute.muted ? Color.red.opacity(0.15) : Color.secondary.opacity(0.15),
                    in: Circle()
                )
                .overlay(Circle().stroke(mute.muted ? Color.red : Color.clear, lineWidth: 1.5))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .frame(maxWidth: .infinity)
        .accessibilityLabel(mute.accessibilityLabel)
        .accessibilityValue(mute.accessibilityValue)
        .accessibilityHint(mute.muted ? "恢复后 Mac 能听到你说话" : "静音后不送麦克风音频，按住说话照样能说")
    }

    private func callBarColor(_ phase: CallPhase) -> Color {
        switch phase {
        case .speaking: return .blue
        case .working, .waiting: return .orange
        case .listening, .thinking: return .green
        case .connecting: return .secondary
        }
    }

    private var callEnabled: Bool {
        CallButtons.callEnabled(
            inCall: model.inCall, connected: model.connection == .connected,
            canTalk: canTalk, isTalking: model.isTalking
        )
    }

    /// 左边那个：平时「通话派活」（点一下打给 Mac），通话中红色「挂断」。
    private var callButton: some View {
        Button {
            if model.inCall {
                model.hangUpCall(why: "用户按了挂断")
            } else {
                model.startCall()
            }
        } label: {
            VStack(spacing: 4) {
                Image(systemName: model.inCall ? "phone.down.fill" : "phone.fill")
                    .font(.title2)
                Text(CallButtons.callLabel(inCall: model.inCall))
                    .font(.headline)
            }
            .frame(maxWidth: .infinity, minHeight: 64)
            .background(
                model.inCall ? Color.red : (callEnabled ? Color.green : Color.gray),
                in: RoundedRectangle(cornerRadius: 14)
            )
            .foregroundStyle(.white)
            .opacity(callEnabled ? 1 : 0.6)
        }
        .buttonStyle(.plain)
        .disabled(!callEnabled)
    }
    #endif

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
        talkFace
            .frame(maxWidth: .infinity, minHeight: 64)
            .background(talkColor, in: RoundedRectangle(cornerRadius: 14))
            .foregroundStyle(.white)
            .opacity(talkEnabled ? 1 : 0.6)
            .contentShape(RoundedRectangle(cornerRadius: 14))
            // `.disabled()` 对着一个手搓手势的纯 Text 未必管用（它主要认
            // 控件的 isEnabled 环境值），直接掐掉 hit-test 才是真的按不动。
            // 通话中也按不动（2026-09-28）：挂断之后才能用。
            .allowsHitTesting(talkEnabled)
            .gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { _ in model.startTalking() }
                    .onEnded { _ in model.stopTalking() }
            )
            // iOS 上的底部安全边距（`PttSafety.bottomGuard`）挪到了装着两个按钮
            // 的那一排上（见 `controls`），效果一样：缓冲带在手势之外。
    }

    /// 按钮上的字。iOS 上和左边「通话派活」一样是图标 + 字，两个按钮长得同级。
    @ViewBuilder
    private var talkFace: some View {
        #if os(iOS)
        VStack(spacing: 4) {
            Image(systemName: talkState.interrupts && !model.isTalking ? "hand.raised.fill" : "mic.fill")
                .font(.title2)
            Text(talkLabel).font(.headline)
        }
        #else
        Text(talkLabel).font(.title3.weight(.semibold))
        #endif
    }
}
