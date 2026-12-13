// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
#if os(macOS)
import UniformTypeIdentifiers
#endif

/// 会话页 = 终端 + 通话。
///
/// 上半是 transcript（挂断只是收了音频，这里继续滚），下半是按住说话大按钮、
/// 字幕和热键排。同一个页面既是通话页也是进度页 —— 方案文档那句
/// 「挂断只是收起音频，终端继续滚」说的就是这个不分页。
struct SessionView: View {
    @EnvironmentObject private var model: AppModel
    /// 正在全屏看的那份 diff（2026-10-02）。
    @State private var openDiff: DiffTarget?
    /// 正在看的那张大图（2026-11-01）。
    @State private var openImage: ImageViewerTarget?
    /// 换模型那一页开着没有（2026-11-14）。带着打开那一刻的胶囊状态，那一页拿它当初值。
    @State private var modelPickerFor: ModelChipState?
    #if os(macOS)
    /// 有图拖到窗口上方（画一圈提示）。
    @State private var dropTargeted = false
    #endif
    #if DEBUG
    @State private var autoOpenedDiff = false
    #endif

    var body: some View {
        VStack(spacing: 0) {
            #if os(iOS)
            // 演示模式那一条一直挂着（2026-12-09）；「退出」回到没配对的列表页。
            if model.demoActive { DemoBar(onExit: { model.exitDemo() }) }
            #endif
            // 几条横幅都可能同时挂着（网关没连上 + 麦克风也没授权），
            // 叠着显示，都不打断下面的 transcript 和按钮。
            // 「没授权」和「授权了但采集没起来」互斥（见 `TalkGate`），
            // 同一时刻最多只出现其中一条。
            ConnectionBanner(
                status: model.connection,
                gatewayURL: model.settings.gatewayURL,
                failure: model.connectionFailure,
                selfInflicted: model.gatewayBannerNote
            )
            MicPermissionBanner(status: model.micAuthStatus)
            CaptureDeadBanner(
                authorized: model.micAuthStatus == .authorized,
                // 空闲时麦克风本来就没开；申请中也不算没启动（`MicAcquirePolicy`）。
                captureAlive: model.micBannerAlive,
                inCall: model.inCall,
                onRetry: { model.retryCapture() }
            )
            // 服务端的永久性故障（ASR 配额没了、鉴权不过）。会话页才是用户
            // 按住说话的地方——这条挂在列表页的状态栏里等于没有，他正盯着
            // 的是这一屏。
            ServerErrorBanner(message: model.serverError)
            // 建会话被 Mac 拒了（目录不在允许的文件夹里）：给「申请」，不是死胡同（2026-11-28）。
            ProjectDenialBanner(model: model, store: model.projectStore)
            LanguageSpeechBanner(message: model.languageSpeechNotice, canEnable: model.canEnableClientSpeech,
                                 onEnable: { model.enableClientSpeechForLanguage() })
            // Mac 没配云端语音（2026-11-30）：橙色提示，iPhone 上能开本机语音就带按钮，可以收起。
            LanguageSpeechBanner(message: model.cloudSpeechNotice, canEnable: model.canEnableClientSpeechForCloud,
                                 onEnable: { model.enableClientSpeechForCloudNotice() },
                                 icon: "speaker.slash", lineLimit: 6,
                                 onDismiss: { model.dismissCloudSpeechNotice() })
            // 换了模型 / 强度之后那一句（2026-11-14）：「下一句起用 …」或者没换成的原因。
            if let notice = model.modelNotice {
                Label(notice, systemImage: "cpu")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                    .padding(.horizontal, Theme.Space.l)
                    .padding(.vertical, Theme.Space.xs)
                    .background(.bar)
                    .transition(.opacity)
            }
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
        .navigationTitle(model.boundSession?.displayTitle ?? AgentSessionInfo.fallbackTitle)
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        // 会话页顶上的胶囊（2026-11-14）：`gpt-6.1-sol · 高 ▾`，点开换模型 / 强度，下一句起生效。
        // 老网关不报模型 = 不出。
        // 胶囊只是个按钮，点开是一页 sheet（2026-11-14）。原来是 `Menu`：通话时这一页一重画，
        // 工具栏和打开着的菜单就跟着重建、一直闪（拖着列表时最明显）——`.equatable()` 也拦不住。
        // sheet 的开关放在这一页的 @State 上（工具栏项被重建也不会把它关掉），里面那页自己管状态。
        .toolbar {
            if let session = model.boundSession, let chip = ModelChipState(session: session) {
                #if os(iOS)
                ToolbarItem(placement: .topBarTrailing) {
                    ModelChip(text: chip.chipText) { modelPickerFor = chip }
                }
                #else
                ToolbarItem(placement: .primaryAction) {
                    ModelChip(text: chip.chipText) { modelPickerFor = chip }
                }
                #endif
            }
        }
        .sheet(item: $modelPickerFor) { chip in
            ModelPickerSheet(seed: chip, store: model.modelStore, model: model)
                .equatable()
                #if os(iOS)
                .presentationDetents([.medium, .large])
                #endif
        }
        #if os(macOS)
        // Mac 上加图（2026-11-01）：拖进窗口、⌘V 粘贴（截图到剪贴板再粘贴最常见）。
        .onDrop(of: [.image, .fileURL], isTargeted: $dropTargeted) { providers in
            loadDropped(providers)
            return true
        }
        .overlay {
            if dropTargeted {
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 3, dash: [8]))
                    .overlay(Label("松手：图片跟下一句话一起发", systemImage: "photo.badge.plus")
                        .font(.headline)
                        .padding(.horizontal, Theme.Space.l).padding(.vertical, Theme.Space.m)
                        .background(.regularMaterial, in: Capsule()))
                    .padding(Theme.Space.s)
                    .allowsHitTesting(false)
            }
        }
        .modifier(PasteImageMonitor { model.addImages($0) })
        #endif
        .onDisappear { model.leaveSession() }
    }

    // ── 上半：终端 ──────────────────────────────────────

    private var transcript: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: Theme.Space.xs) {
                    if let session = model.boundSession, !session.workdir.isEmpty {
                        Label(session.workdir, systemImage: "folder")
                            .font(.caption2).foregroundStyle(.secondary)
                            .lineLimit(1).truncationMode(.head)
                            .padding(.bottom, Theme.Space.xs)
                            .accessibilityLabel("项目目录 \(session.workdir)")
                    }
                    ForEach(model.items) { item in
                        switch item {
                        case .line(let line):
                            TranscriptRowView(
                                line: line,
                                sessionID: model.boundSession?.id,
                                onOpenDiff: { openDiff = $0 },
                                onOpenImage: { openImage = $0 }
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
                    // 正在说的那句（2026-10-20）：灰字跟着识别结果长，定稿变黑，等那一行
                    // 「▶ 你：…」真的来了就让位。静音 / 挂断 / 网关不认时直接撤掉。
                    if let bubble = model.liveCaption.bubble {
                        LiveCaptionRow(bubble: bubble).id("live-caption")
                    }
                    // 锚点：新的一行到了就滚到底。直接滚 items.last 会在
                    // 折叠块展开时把视图顶走，滚一个零高度的锚点稳当些。
                    Color.clear.frame(height: 1).id("bottom")
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, Theme.Space.l)
                .padding(.vertical, Theme.Space.m)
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
        // 看大图（2026-11-01）。挂在 transcript 上而不是整页上：整页已经挂着 diff 的
        // cover / sheet，两个挂在同一个视图上的 item 弹层老版本系统上会互相吃掉。
        #if os(iOS)
        .fullScreenCover(item: $openImage) { target in ImageViewer(target: target) }
        #else
        .sheet(item: $openImage) { target in ImageViewer(target: target) }
        #endif
    }

    #if os(macOS)
    /// 拖进来的东西：图片文件（Finder）或图片数据（从浏览器 / 预览拖出来的）。
    private func loadDropped(_ providers: [NSItemProvider]) {
        Task {
            var datas: [Data] = []
            for provider in providers {
                if provider.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier),
                   let url = await loadFileURL(provider), let data = MacImageInput.imageFile(url) {
                    datas.append(data)
                } else if provider.hasItemConformingToTypeIdentifier(UTType.image.identifier),
                          let data = await loadImageData(provider) {
                    datas.append(data)
                }
            }
            await MainActor.run {
                if datas.isEmpty {
                    AppLog.info("拖进来的东西里没有图片")
                } else {
                    model.addImages(datas)
                }
            }
        }
    }

    private func loadFileURL(_ provider: NSItemProvider) async -> URL? {
        await withCheckedContinuation { continuation in
            _ = provider.loadObject(ofClass: URL.self) { url, _ in continuation.resume(returning: url) }
        }
    }

    private func loadImageData(_ provider: NSItemProvider) async -> Data? {
        await withCheckedContinuation { continuation in
            provider.loadDataRepresentation(forTypeIdentifier: UTType.image.identifier) { data, _ in
                continuation.resume(returning: data)
            }
        }
    }
    #endif

    /// 「待发」托盘（2026-11-01）：紧贴在按钮上面。会话绑上、网关认图片时才有。
    @ViewBuilder
    private var imageTray: some View {
        if let sessionID = model.boundSession?.id, !model.tray.isEmpty || model.tray.notice != nil {
            PendingTrayView(tray: model.tray, sessionID: sessionID) { model.removeTrayImage($0) }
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
        VStack(spacing: Theme.Space.m) {
            captions
            hotkeys
            // 麦克风上行的实时账（2026-09-28）：只在按住 / 通话时出现的一行灰色
            // 小字。「已送出 0 帧」或「峰值 全是 0」就是采集断了，不用翻日志。
            // 只有这一行盯着它（2026-11-14）：每 0.25 秒一变，别让整页跟着重画。
            // 2026-11-29：只在设置里开了「诊断信息」时出现（正式包默认关），开关也只有这一行盯。
            UplinkMeterLine(meter: model.uplinkMeter, settings: model.settings)
            imageTray
            #if os(iOS)
            // 演示里多出来的（2026-12-09）：让 agent 现在回拨、打字说一句。
            if model.demoActive { DemoSessionTools(model: model) }
            // 2026-09-28：两个同级按钮左右并排、一样大——「通话派活」和「按住说话」。
            // 通话中上方多一条状态栏，左边变红色「挂断」。
            // 2026-10-15：静音球住进这一排、两个大按钮中间（`CallControlRow`）。
            // 2026-11-01：加图的入口是最左边一个小圆「+」（网关认图片时才有），点开往上弹
            // 「相册 / 拍照」；选的图进上面的托盘，跟下一句话（按住说话或通话里说的都算）一起发出去。
            // 原来最右边那个宽的「图片」按钮撤了（用户确认过的线框）。
            if model.inCall { callBar }
            HStack(spacing: Theme.Space.m) {
                if attachMenu.visible {
                    AttachMenuButton(state: attachMenu) { model.addImages($0) }
                }
                CallControlRow(
                    inCall: model.inCall,
                    mute: model.callMute,
                    onToggleMute: { model.toggleCallMute() },
                    left: { callButton },
                    right: { talkButton }
                )
            }
            // 把这一排一起从底部那条系统手势带里挪出来。padding 加在两个按钮
            // 的 `.gesture` **之后**，多出来的这块空白不属于任何一个按钮、也不参与
            // 手势——它就是一条缓冲带。数值和理由见 `PttSafety.bottomGuard`。
            .padding(.bottom, PttSafety.bottomGuard)
            #else
            HStack(spacing: Theme.Space.m) {
                if attachMenu.visible {
                    AttachMenuButton(state: attachMenu) { model.addImages($0) }
                }
                talkButton
            }
            if model.imagesSupported, model.boundSession != nil, model.tray.isEmpty {
                Text("要给 agent 看图：点「+」、把图片拖进这个窗口，或者 ⌘V 粘贴截图")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            #endif
        }
        .padding(.horizontal, Theme.Space.l)
        .padding(.top, Theme.Space.m)
        .padding(.bottom, Theme.Space.s)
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

    /// 「+」该不该出现、能不能点（规则在 `AttachMenuState`）。
    private var attachMenu: AttachMenuState {
        AttachMenuState.make(
            imagesSupported: model.imagesSupported,
            sessionBound: model.boundSession != nil,
            connected: model.connection == .connected,
            remaining: model.tray.remaining,
            cameraAvailable: AttachMenuButton.cameraAvailable
        )
    }

    private var captions: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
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
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.s) {
                    Text("agent：\(model.agentSay)").font(.callout).foregroundStyle(.tint)
                        .lineLimit(3)
                    SpeakButton(id: "say", text: model.agentSay)
                }
            }
        }
        .frame(maxWidth: .infinity, minHeight: 40, alignment: .leading)
    }

    /// 热键排。大字号下一排放不下就横着滑（不折行、不截字）。
    private var hotkeys: some View {
        ViewThatFits(in: .horizontal) {
            hotkeyRow
            ScrollView(.horizontal, showsIndicators: false) { hotkeyRow }
        }
    }

    private var hotkeyRow: some View {
        HStack(spacing: Theme.Space.m) {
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
        .fixedSize()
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
        TalkGate.canTalk(authorized: model.micAuthStatus == .authorized, captureAlive: model.micUsable)
    }

    /// 右边那个按钮的全部样子（2026-09-28）：通话 / 不在通话 × 空闲 / 干活 / 等你，
    /// 规则表在 `CallButtons.talkButton`。agent 在干活时它是橙色「按住打断」。
    private var talkState: TalkButtonState { model.talkButton }

    /// 此刻能不能按。
    private var talkEnabled: Bool { talkState.enabled }

    /// 按钮上写什么。三种不能说话的原因要分得开，写同一句话等于没写。
    private var talkLabel: String { talkState.label }

    private var talkColor: Color { TalkButtonFace.color(talkState.tint) }

    #if os(iOS)
    // ── 通话派活（2026-09-28）──────────────────────────

    /// 通话中那条状态栏：「● 在听你说 · 03:12」。每秒刷一次时长。
    /// 静音时写「● 已静音 · 03:12」（红字，2026-10-15 起只是提示、不能点——主控件是
    /// 两个大按钮中间那个静音球）。
    private var callBar: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let started = model.callStartedAt ?? context.date
            let phase = CallPhase.shown(wire: model.callPhase, agent: model.agentActivity)
            let elapsed = Int(context.date.timeIntervalSince(started))
            HStack(spacing: Theme.Space.m) {
                if model.callMute.muted {
                    Text(CallMuteState.barText(elapsedSeconds: elapsed))
                        .font(.callout.monospacedDigit())
                        .foregroundStyle(.red)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                } else {
                    Text(CallBar.text(phase: phase, elapsedSeconds: elapsed))
                        .font(.callout.monospacedDigit())
                        .foregroundStyle(callBarColor(phase))
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                }
                // 自动批准开着：等批准时它会自己过（2026-09-28 晚）。
                if let badge = CallBar.autoBadge(model.callAutoApprove) {
                    Label(badge, systemImage: "checkmark.shield.fill")
                        .labelStyle(.titleAndIcon)
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, Theme.Space.s)
                        .padding(.vertical, Theme.Space.xxs)
                        .background(Color.purple.opacity(0.15), in: Capsule())
                        .foregroundStyle(Color.purple)
                        .lineLimit(1)
                }
                // 现在从哪出声（2026-10-06）：蓝牙耳机 / 扬声器 / 听筒。
                if let route = CallBar.routeBadge(model.callRoute) {
                    CallRouteLabel(text: route)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
        }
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
            CallButtonFace(inCall: model.inCall, enabled: callEnabled)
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
            .frame(maxWidth: .infinity, minHeight: Theme.Size.bigButton)
            .background(talkColor, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
            .foregroundStyle(.white)
            .opacity(talkEnabled ? 1 : 0.6)
            .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
            // 读屏：它是个按钮，念的是此刻按钮上的字（「按住说话」「按住打断」「已静音」…）。
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(talkLabel)
            .accessibilityAddTraits(.isButton)
            .accessibilityHint(talkEnabled ? "按住说话，松开发送" : "")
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
        TalkButtonFace.content(
            state: talkState, isTalking: model.isTalking, muted: model.inCall && model.callMute.muted
        )
        #else
        Text(talkLabel).font(.title3.weight(.semibold))
        #endif
    }
}

// ── 右边那个大按钮的脸（2026-10-15 拆出来：会话页和调试演示页共用）──────────

enum TalkButtonFace {
    static func color(_ tint: TalkButtonState.Tint) -> Color {
        switch tint {
        // 2026-11-28：藏青而不是强调色——琥珀强调色和下面「按住打断」的橙分不开。
        case .normal: return Theme.Brand.navy
        case .interrupt: return .orange
        case .talking: return .red
        case .off: return .gray
        }
    }

    static func icon(state: TalkButtonState, isTalking: Bool, muted: Bool) -> String {
        if muted && !isTalking { return "mic.slash.fill" }
        return state.interrupts && !isTalking ? "hand.raised.fill" : "mic.fill"
    }

    /// 图标 + 字，和左边「通话派活」同级。
    static func content(state: TalkButtonState, isTalking: Bool, muted: Bool) -> some View {
        VStack(spacing: 4) {
            Image(systemName: icon(state: state, isTalking: isTalking, muted: muted))
                .font(.title2)
                .contentTransition(.symbolEffect(.replace))
            Text(state.label).font(.headline)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
        }
    }
}

#if os(iOS)
// ── 通话那一排：左按钮 · 静音球 · 右按钮（2026-10-15，用户拍板的线框）──────────
//
//   不在通话：[ 通话派活 ][ 按住说话 ]
//   通话中：  [ 挂断 ] (🎙) [ 按住打断 / 通话中 ]
//   静音：    [ 挂断 ] (🎙̸ 红) [ 已静音（灰，按不动） ]
//
// 动画：点「通话派活」那一刻左按钮变成「挂断」，同时一个小球从左按钮右边缘分出来、
// 滑进中间的缝、长成静音球，两个大按钮跟着平滑变窄（`matchedGeometryEffect` +
// 弹簧）；挂断时球缩回左按钮。打开「减弱动态效果」时退成淡入淡出。

/// 左边那个按钮的脸：平时绿色「通话派活」，通话中红色「挂断」。
struct CallButtonFace: View {
    let inCall: Bool
    let enabled: Bool

    var body: some View {
        VStack(spacing: 4) {
            Image(systemName: inCall ? "phone.down.fill" : "phone.fill")
                .font(.title2)
                .contentTransition(.symbolEffect(.replace))
            Text(CallButtons.callLabel(inCall: inCall))
                .font(.headline)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
                .contentTransition(.opacity)
        }
        .frame(maxWidth: .infinity, minHeight: Theme.Size.bigButton)
        .background(
            inCall ? Color.red : (enabled ? Color.green : Color.gray),
            in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
        )
        .foregroundStyle(.white)
        .opacity(enabled ? 1 : 0.6)
    }
}

/// 通话那一排的布局和动画。两个大按钮由调用方给（会话页的按钮带着手势和闸）。
struct CallControlRow<Left: View, Right: View>: View {
    let inCall: Bool
    let mute: CallMuteState
    let onToggleMute: () -> Void
    @ViewBuilder let left: () -> Left
    @ViewBuilder let right: () -> Right

    @Namespace private var space
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    /// 静音球的直径。iPhone SE（320pt 宽）上两边按钮也还剩 ~110pt，装得下「按住打断」。
    static var ballSize: CGFloat { 56 }
    private static var ballID: String { "mute-ball" }

    var body: some View {
        HStack(spacing: 10) {
            left()
                // 球的出生地：左按钮右边缘一个看不见的小点。通话一开始，球从这里
                // 「分出来」；挂断时缩回这里。
                .overlay(alignment: .trailing) {
                    if !inCall && !reduceMotion {
                        Circle()
                            .fill(Color.white.opacity(0.001))
                            .frame(width: 14, height: 14)
                            .matchedGeometryEffect(id: Self.ballID, in: space)
                            .allowsHitTesting(false)
                            .accessibilityHidden(true)
                    }
                }
            if inCall {
                MuteBall(mute: mute, reduceMotion: reduceMotion, action: onToggleMute)
                    .modifier(MatchedBall(enabled: !reduceMotion, id: Self.ballID, space: space))
                    .transition(reduceMotion ? .opacity : .ballReveal)
                    .zIndex(1)
            }
            right()
        }
        .animation(
            reduceMotion ? .easeInOut(duration: 0.2) : .spring(response: 0.42, dampingFraction: 0.8),
            value: inCall
        )
    }
}

/// 减弱动态效果时不挂 `matchedGeometryEffect`（球原地淡入淡出）。
private struct MatchedBall: ViewModifier {
    let enabled: Bool
    let id: String
    let space: Namespace.ID

    func body(content: Content) -> some View {
        if enabled {
            content.matchedGeometryEffect(id: id, in: space)
        } else {
            content
        }
    }
}

private struct BallRevealModifier: ViewModifier {
    let shown: Bool
    func body(content: Content) -> some View {
        // 不从全透明开始：球是「分出来」的，第一帧就该看得见一个小点。
        content.opacity(shown ? 1 : 0.35)
    }
}

extension AnyTransition {
    fileprivate static var ballReveal: AnyTransition {
        .modifier(active: BallRevealModifier(shown: false), identity: BallRevealModifier(shown: true))
    }
}

/// 静音球：白底黑麦克风 ⇄ 红底白 `mic.slash.fill`。点一下切换，带轻触感（微信语音
/// 通话那种手感）。**乐观的**：`AppModel.setCallMuted` 当场落地，不等 CallKit。
struct MuteBall: View {
    let mute: CallMuteState
    let reduceMotion: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: mute.iconName)
                .font(.title2.weight(.semibold))
                .contentTransition(reduceMotion ? .opacity : .symbolEffect(.replace.downUp))
                .foregroundStyle(mute.muted ? Color.white : Color.black)
                .frame(width: CallControlRow<EmptyView, EmptyView>.ballSize,
                       height: CallControlRow<EmptyView, EmptyView>.ballSize)
                .background(mute.muted ? Color.red : Color.white, in: Circle())
                .overlay(Circle().strokeBorder(Color.black.opacity(mute.muted ? 0 : 0.12), lineWidth: 1))
                .shadow(color: .black.opacity(0.15), radius: 4, y: 1)
                .contentShape(Circle())
        }
        .buttonStyle(MuteBallPressStyle(reduceMotion: reduceMotion))
        .animation(reduceMotion ? .easeInOut(duration: 0.15) : .snappy(duration: 0.2), value: mute.muted)
        .sensoryFeedback(.impact(weight: .light), trigger: mute.muted)
        .accessibilityLabel(mute.accessibilityLabel)
        .accessibilityValue(mute.accessibilityValue)
        .accessibilityHint(mute.muted ? "恢复后 Mac 能听到你说话" : "静音后不送麦克风音频")
    }
}

/// 按下去缩一点、松开弹回来。减弱动态效果时不缩。
private struct MuteBallPressStyle: ButtonStyle {
    let reduceMotion: Bool
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .scaleEffect(configuration.isPressed && !reduceMotion ? 0.9 : 1)
            .animation(.snappy(duration: 0.15), value: configuration.isPressed)
    }
}

#if DEBUG
// ── 调试演示页（只在 DEBUG 包里）──────────────────────────────
//
// `-callRowDemo YES`：开 App 直接是一页「通话那一排」的演示，三种状态各一份，外加一排
// 每 1.6 秒自动走一遍「不在通话 → 通话中 → 静音 → 取消静音 → 挂断」的，给模拟器截图 /
// 看动画用。不连网关、不碰音频。`-callRowDemoState idle|call|muted` 让会动的那一排停在
// 某个状态。Release 包里没有这页。
enum CallRowDemo {
    static var enabled: Bool { UserDefaults.standard.bool(forKey: "callRowDemo") }
    static var pinned: String? { UserDefaults.standard.string(forKey: "callRowDemoState") }
}

struct CallRowDemoView: View {
    @State private var step = 0
    private let timer = Timer.publish(every: 1.6, on: .main, in: .common).autoconnect()

    private static let steps: [(inCall: Bool, muted: Bool)] = [
        (false, false), (true, false), (true, true), (true, false), (false, false),
    ]

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    section(String(localized: "不在通话"), inCall: false, muted: false)
                    section(String(localized: "通话中"), inCall: true, muted: false)
                    section(String(localized: "静音"), inCall: true, muted: true)
                    Divider()
                    let pinned = Self.pinnedStep
                    let current = Self.steps[pinned ?? step % Self.steps.count]
                    section(pinned == nil ? String(localized: "动画（自动循环）") : String(localized: "动画（停住）"),
                            inCall: current.inCall, muted: current.muted)
                }
                .padding(16)
            }
            .navigationTitle("通话按钮")
        }
        .onReceive(timer) { _ in if Self.pinnedStep == nil { step += 1 } }
    }

    private static var pinnedStep: Int? {
        switch CallRowDemo.pinned {
        case "idle": return 0
        case "call": return 1
        case "muted": return 2
        default: return nil
        }
    }

    private func section(_ title: String, inCall: Bool, muted: Bool) -> some View {
        var mute = CallMuteState()
        mute.setMuted(muted)
        let talk = CallButtons.talkButton(
            inCall: inCall, agent: inCall ? .working : .idle, isTalking: false, canTalk: true,
            authorized: true, muted: muted
        )
        return VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            if inCall {
                Text(muted ? CallMuteState.barText(elapsedSeconds: 72) : CallBar.text(phase: .working, elapsedSeconds: 72))
                    .font(.callout.monospacedDigit())
                    .foregroundStyle(muted ? Color.red : Color.orange)
            }
            CallControlRow(
                inCall: inCall, mute: mute, onToggleMute: {},
                left: { CallButtonFace(inCall: inCall, enabled: true) },
                right: {
                    TalkButtonFace.content(state: talk, isTalking: false, muted: muted)
                        .frame(maxWidth: .infinity, minHeight: Theme.Size.bigButton)
                        .background(TalkButtonFace.color(talk.tint),
                                    in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
                        .foregroundStyle(.white)
                        .opacity(talk.enabled ? 1 : 0.6)
                }
            )
        }
    }
}
#endif
#endif

#if os(iOS)
/// 通话状态栏上「从哪出声」那一小段（2026-11-28）。字来自 `AudioRoutePolicy.label`（有单测钉着，
/// 耳机那一种前面带个 🎧 字符）：这里把那个字符换成 SF Symbol，别的几种也配上图标。
struct CallRouteLabel: View {
    let text: String

    var body: some View {
        Label(shownName, systemImage: symbol)
            .labelStyle(.titleAndIcon)
            .font(.caption2)
            .lineLimit(1)
            .truncationMode(.tail)
            .foregroundStyle(.secondary)
            .accessibilityLabel("声音从\(shownName)出")
    }

    private static let headsetPrefix = "🎧 "

    private var name: String {
        text.hasPrefix(Self.headsetPrefix) ? String(text.dropFirst(Self.headsetPrefix.count)) : text
    }

    /// 「扬声器」「听筒」是 `AudioRoutePolicy.label` 给的中文原文（上面 `symbol` 拿它比较），
    /// 显示时才换成界面语言（2026-11-28）；设备名原样。
    private var shownName: String {
        switch name {
        case "扬声器": return String(localized: "扬声器")
        case "听筒": return String(localized: "听筒")
        case "没有输出": return String(localized: "没有输出")
        default: return name
        }
    }

    private var symbol: String {
        if text.hasPrefix(Self.headsetPrefix) { return "headphones" }
        switch text {
        case "扬声器": return "speaker.wave.2.fill"
        case "听筒": return "iphone"
        default: return "speaker.wave.1"
        }
    }
}
#endif

/// 会话页那行麦克风小字（2026-09-28；2026-11-14 拆成单独的小视图）。只有它盯 `UplinkMeterText`，
/// 通话时每 0.25 秒一变也只重画这一行。
struct UplinkMeterLine: View {
    @ObservedObject var meter: UplinkMeterText
    /// 「诊断信息」开关（`AppSettings.showDiagnostics`）。关着时这一行不出现。
    @ObservedObject var settings: AppSettings

    var body: some View {
        if settings.showDiagnostics, !meter.value.isEmpty {
            Text(meter.value)
                .font(.caption2.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// 会话页顶上那颗胶囊（2026-11-14，选模型和强度）：`gpt-6.1-sol · 高 ▾`。只是个按钮，
/// 点开 `ModelPickerSheet`。iPhone 上窄：字太长就截中间，最多 150pt。
///
/// 原来点开是 `Menu`：通话时会话页一重画，工具栏项和打开着的菜单就被重建，看着一直闪
/// （拖着模型列表时最明显），胶囊套 `.equatable()` 也拦不住。改成 sheet：那一页不在工具栏里，
/// 状态归它自己。
struct ModelChip: View {
    let text: String
    let open: () -> Void

    var body: some View {
        Button(action: open) {
            HStack(spacing: Theme.Space.xs) {
                Text(text)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Image(systemName: "chevron.down").font(.caption2)
                    .accessibilityHidden(true)
            }
            .font(.caption.monospaced())
            .chipStyle()
            .frame(maxWidth: 150)
        }
        .buttonStyle(.plain)
        .fixedSize(horizontal: false, vertical: true)
        .help("换模型 / 强度，下一句起生效")
        .accessibilityLabel("模型：\(text)")
        .accessibilityHint("换模型和强度，下一句起生效")
    }
}

/// 换模型 / 强度那一页（2026-11-14）。外面这层只吃值、`==` 只认「哪个会话 + 哪两个对象」，
/// 套 `.equatable()`：会话页怎么重画都不碰里面。里面那层（`ModelPickerForm`）自己管选中的东西，
/// 模型列表只盯 `ModelMenuStore`，不盯 `AppModel`。
struct ModelPickerSheet: View, Equatable {
    let seed: ModelChipState
    let store: ModelMenuStore
    let model: AppModel

    nonisolated static func == (lhs: ModelPickerSheet, rhs: ModelPickerSheet) -> Bool {
        lhs.seed.sessionID == rhs.seed.sessionID && lhs.store === rhs.store && lhs.model === rhs.model
    }

    var body: some View {
        ModelPickerForm(seed: seed, store: store, model: model)
    }
}

/// 上半「模型」（列表 + 自定义…），下半「强度」（这个模型有的那几档，分段选）。
/// 点「完成」才发 `session_model`（没改就不发），服务端确认了胶囊才变，下一句起生效。
private struct ModelPickerForm: View {
    let seed: ModelChipState
    @ObservedObject var store: ModelMenuStore
    let model: AppModel
    @Environment(\.dismiss) private var dismiss
    /// 选中的模型 id；`ModelMenu.customTag` = 自定义（名字在 `customName`）。
    @State private var selection: String
    @State private var customName: String
    /// 选的档；nil = 默认。
    @State private var effort: String?

    init(seed: ModelChipState, store: ModelMenuStore, model: AppModel) {
        self.seed = seed
        self.store = store
        self.model = model
        _selection = State(initialValue: seed.model)
        _customName = State(initialValue: seed.modelCustom ? seed.model : "")
        _effort = State(initialValue: seed.effort)
    }

    private var menu: ModelMenu? { store.menus[seed.provider] }
    private var modelID: String {
        selection == ModelMenu.customTag ? customName.trimmingCharacters(in: .whitespacesAndNewlines) : selection
    }
    private var efforts: [EffortChoice] { menu?.efforts(for: modelID) ?? [] }

    var body: some View {
        NavigationStack {
            Form {
                Section("模型") {
                    if menu == nil {
                        HStack(spacing: Theme.Space.m) {
                            ProgressView().controlSize(.small)
                            Text("正在取模型列表…").foregroundStyle(.secondary)
                        }
                    }
                    ForEach(menu?.models ?? []) { choice in
                        row(choice.id == menu?.defaultModel ? String(localized: "\(choice.name)（默认）") : choice.name,
                            checked: selection == choice.id) { choose(choice.id) }
                    }
                    row(String(localized: "自定义…"), checked: selection == ModelMenu.customTag) { choose(ModelMenu.customTag) }
                    if selection == ModelMenu.customTag {
                        TextField(seed.providerName.map { String(localized: "\($0) 的模型名") } ?? String(localized: "这家的模型名"), text: $customName)
                            .font(.body.monospaced())
                            #if os(iOS)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            #endif
                    }
                }
                if seed.effortSupported, !efforts.isEmpty {
                    Section("强度") {
                        Picker("强度", selection: shownEffort) {
                            if menu?.offersDefaultEffort(for: modelID) == true {
                                Text("默认").tag(String?.none)
                            }
                            ForEach(efforts) { option in
                                Text(option.label).tag(String?.some(option.id))
                            }
                        }
                        .labelsHidden()
                        .pickerStyle(.segmented)
                    }
                }
                if seed.modelCustom || seed.effort != nil {
                    Section {
                        Button("恢复默认") {
                            model.changeModel(sessionID: seed.sessionID, model: nil, effort: nil)
                            dismiss()
                        }
                    }
                }
            }
            .formStyle(.grouped)
            .navigationTitle("模型和强度")
            #if os(iOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { commit() }.disabled(modelID.isEmpty)
                }
            }
        }
        #if os(macOS)
        .frame(minWidth: 380, minHeight: 440)
        #endif
        // 每次打开问一次；问不问还要过 `AppModel` 里那道闸（10 分钟缓存、正在问的不重问）。
        .task { model.requestModels(provider: seed.provider) }
        .onAppear { settleCustom() }
        .onChange(of: menu) { _, _ in settleCustom() }
    }

    private func row(_ title: String, checked: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Text(title).foregroundStyle(.primary)
                Spacer()
                if checked { Image(systemName: "checkmark").foregroundStyle(.tint) }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    /// 当前用的模型不在列表里（会话里敲过自定义名）= 勾在「自定义…」上、名字填好。
    private func settleCustom() {
        guard let menu, selection != ModelMenu.customTag, menu.model(selection) == nil else { return }
        customName = selection
        selection = ModelMenu.customTag
    }

    /// 换模型：原来选的那档新模型也有就留着，没有就回默认。
    private func choose(_ id: String) {
        selection = id
        if let effort, !efforts.contains(where: { $0.id == effort }) { self.effort = nil }
    }

    /// 分段上显示的那档：选的是「默认」、可这个模型没有「默认」这一项 → 显示它的默认档。
    private var shownEffort: Binding<String?> {
        Binding(get: { shown(effort, for: modelID) }, set: { effort = $0 })
    }

    private func shown(_ effort: String?, for id: String) -> String? {
        if effort == nil, menu?.offersDefaultEffort(for: id) == false { return menu?.initialEffort(for: id) }
        return effort
    }

    private func commit() {
        let modelChanged = modelID != seed.model
        let effortChanged = shown(effort, for: modelID) != shown(seed.effort, for: seed.model)
        defer { dismiss() }
        guard modelChanged || effortChanged else { return }
        let chosen: String? = modelChanged
            ? (modelID == menu?.defaultModel ? nil : modelID)
            : (seed.modelCustom ? seed.model : nil)
        let keepEffort = effort.flatMap { id in efforts.contains { $0.id == id } ? id : nil }
        model.changeModel(sessionID: seed.sessionID, model: chosen, effort: keepEffort)
    }
}
