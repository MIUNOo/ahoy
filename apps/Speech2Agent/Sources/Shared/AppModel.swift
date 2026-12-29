// SPDX-License-Identifier: AGPL-3.0-only
import AVFoundation
import Combine
import Foundation
import SwiftUI
#if os(iOS)
import UIKit
#else
import AppKit
#endif

/// 会话页上滚的一行：要么是 transcript 的一条，要么是一条等按钮的权限请求。
///
/// 混在一个数组里而不是「终端 + 底下一个权限条」，是因为方案文档里那句
/// 「权限请求就是终端里的一行，按钮内联」—— 请求发生在哪一步，按钮就该在
/// 哪一行，脱离上下文的按钮等于让人盲批。
enum TranscriptItem: Identifiable, Equatable {
    case line(TerminalLine)
    case permission(PermissionRequest)

    var id: String {
        switch self {
        case .line(let line): return "line-\(line.id)"
        case .permission(let request): return "req-\(request.requestID)"
        }
    }
}

/// App 的全部状态。一个连接、一个当前会话、一屏终端。
///
/// 行为的事实来源是 `scripts/ws-client.py` 的 `Terminal` —— 那个已经跑通过
/// M3 验收，这里是它的 SwiftUI 版，规则一条不改。
@MainActor
final class AppModel: ObservableObject {
    let settings: AppSettings
    let client = GatewayClient()
    /// 网络路径变化 → 立刻重连一次（见 `start()`）。
    let network = NetworkWatcher()
    let audio = AudioIO()
    /// **主线程不碰播放引擎**（2026-10-06，B1「连接卡顿时 App 卡死，退不出会话」）。
    ///
    /// 下行音频、`say_start` / `say_end` / `say_abort`、按下说话时清播放缓冲——这几样
    /// 以前都在主线程上直接调 `AudioIO`，而它们会当场去问 `AVAudioEngine.isRunning`、
    /// `AVAudioPlayerNode.isPlaying`、`scheduleBuffer`、`player.stop()`。这些调用要拿
    /// 引擎内部那把锁；`AudioIO` 自己的队列一旦卡在引擎 / 采集栈的某个同步调用里
    /// （真机两次卡死都是这个形状，见决策记录 B1），主线程跟着排在那把锁后面——
    /// 整个界面冻住，返回键、挂断键都点不动，只能杀进程。
    ///
    /// 现在这几样排到这一条串行队列上：顺序和以前一样（帧序、`say_abort` 在
    /// `say_end` 之前……全由同一条队列保证），卡住的也只是这条队列——声音没了，
    /// 界面还活着，退出 / 挂断照样立即生效。
    ///
    /// 这条队列归 `AudioIO` 所有（`downlinkLane`，2026-10-19）：抖动缓冲的死线闹钟
    /// 也得排在它上面，和下行音频同序。
    private var playbackLane: DispatchQueue { audio.downlinkLane }
    /// 终端里每条文字右边那个小喇叭（M7，用户明确要的）。走设备本地的
    /// `AVSpeechSynthesizer`，不碰 WS 协议、不走服务端 TTS —— 取舍写在
    /// `LocalSpeech` 的文件头里。
    let speech = LocalSpeech()

    // ── 会话列表 ────────────────────────────────────────
    /// 全部会话（含已归档的）+ 还没答复的置顶 / 归档操作（2026-10-05，`SessionBook`）。
    @Published private(set) var book = SessionBook()
    /// 全部会话，含已归档的。要列表顺序用 `activeSessions` / `archivedSessions`。
    var sessions: [AgentSessionInfo] { book.sessions }
    /// 列表页那一屏：没归档的，置顶在前（`SessionOrdering`）。
    var activeSessions: [AgentSessionInfo] { book.active }
    var archivedSessions: [AgentSessionInfo] { book.archived }
    /// 底部「已归档 · 撤销」条（约 5 秒）。
    @Published private(set) var archiveUndo: ArchiveUndo?
    /// 置顶 / 归档没成功时底部那一句（几秒后自己消失）。
    @Published private(set) var sessionOpNotice: String?
    private var archiveUndoTimer: Task<Void, Never>?
    private var sessionOpNoticeTimer: Task<Void, Never>?
    /// 持续通话是在哪个会话里开始的。退回列表页时 `boundSession` 已经清了，通话却
    /// 可能还在——归档这个会话要先挂断（`ArchiveGuard`）。
    private(set) var callSessionID: String?

    // ── 当前会话 ────────────────────────────────────────
    @Published var boundSession: AgentSessionInfo?
    @Published var items: [TranscriptItem] = []
    @Published var isTalking = false
    @Published var asrPartial = ""
    @Published var asrFinal = ""

    // ── 手机本机识别（2026-10-20，`docs/2026-10-20-手机本机识别.md`）──────
    /// 识别器 + 一句话的状态机。只有 iOS 26+ 真的起得来；Mac 上一直是「不可用：Mac 上只用火山」。
    let recognition = ClientRecognition()
    /// 本机识别引擎的状态（检查 / 下载 xx% / 就绪 / 不可用）。设置页那一行照它写。
    @Published private(set) var onDeviceStatus: OnDeviceASRStatus = .idle
    /// 这条连接此刻在用本机识别（网关回了 `asr_mode client`）：手机不送音频，送字。
    @Published private(set) var clientASRActive = false
    /// 网关握手后报的能力（`capabilities` 帧）。nil = 还没报（老网关不报）。
    @Published private(set) var gatewayCapabilities: Set<String>? {
        didSet {
            // 选项目（2026-11-28）：网关报了才显示选择器。只在「报过」时更新，断线（nil）不动它，
            // 免得重连的几秒里新会话页在选择器和文本框之间来回跳。
            if let supported = GatewayProjectsCapability.supports(gatewayCapabilities) {
                projectStore.mutate { $0.supported = supported }
            }
        }
    }
    /// 握手后协议版本对不对得上（2026-12-06，§6.2；`capabilities.server`）。nil = 这条连接还没报。
    /// 横幅 / 卡片放哪还要主人定，现在只有状态和日志（`noteServerVersion`）。
    @Published private(set) var protocolCompatibility: ProtocolCompatibility?
    /// 网关报的版本（同上）。
    @Published private(set) var serverVersion: ServerVersionInfo?
    /// 会话页终端末尾那个「正在说」的气泡。
    @Published private(set) var liveCaption = LiveCaption()
    /// 音频线程读：本机识别时 8k 帧不发给网关（采集照跑——识别器、电平、5 秒体检都要它）。
    private let uplinkTextMode = LockedFlag(false)
    /// 这条连接上已经请求过切本机识别（hello 里带了、或者发过 `asr_mode client`）。
    private var clientASRRequested = false
    /// 告诉过识别器的「通话里在听」。
    private var recognitionListening = false
    /// 本机识别的延迟样本：挂断 / 退出会话页时打一行 p50 / p90。
    private var asrLatency = LatencyStats()
    private var captionExpiry: Task<Void, Never>?

    // ── 手机本机播报（2026-10-21，`docs/2026-10-21-手机本机播报.md`）──────
    /// 合成器 + 一句话的状态机。iPhone 上才真的用（Mac 一直让网关合成）。
    let clientSpeech = ClientSpeech()
    /// 火山直连的 App ID / Access Token 在钥匙串里（不进 UserDefaults、不进日志）。
    let secrets: SecretStore = KeychainSecretStore()
    /// 这条连接此刻在用本机播报（网关回了 `tts_mode client`）：网关只送字，手机合成。
    @Published private(set) var clientTTSActive = false
    /// 这条连接上已经请求过切本机播报（hello 里带了、或者发过 `tts_mode client`）。
    private var clientTTSRequested = false
    /// 装着的中文系统语音（设置页列表）。
    @Published private(set) var systemVoices: [SystemVoiceInfo] = []
    /// 最近一句没用上火山直连的原因（设置页那一行）。
    @Published private(set) var lastSpeechFallback: SpeechFallback?
    /// 钥匙串里有没有完整的火山 key（设置页显示「已保存」，不显示 key 本身）。
    @Published private(set) var hasCloudKey = false
    /// 正在本机合成 / 播放（本机识别的半双工也看它）。
    private var localSpeechActive = false
    /// 这一句（`say_start` 起）是手机自己合成的：`say_end` 时不再封口（念完那一下已经封过）。
    private var currentSayIsLocal = false
    /// 本机播报的首包延迟：挂断 / 退出会话页时打一行 p50 / p90。
    private var speechLatency = SpeechLatencyStats()
    private var previewCount = 0
    @Published var agentSay = ""
    @Published var serverError: String?
    /// 「英文要手机本机识别和播报」那条横幅（2026-11-28，网关 `error {code: lang_needs_client_speech}`）。
    /// 和 `serverError` 分开：它带一个「开启本机语音」的按钮，本机识别 + 播报都用上之后自己撤。
    @Published var languageSpeechNotice: String?
    /// 「这台 Mac 没配云端语音」那条橙色提示（2026-11-30，网关 `error {code: cloud_speech_unavailable}`）。
    /// 和英文那条同一个摆法（`CloudSpeechNotice`）；用户点「×」收起后这条连接里不再挂。
    @Published private(set) var cloudSpeechNotice: String?
    /// 这条连接里用户收起过云端语音提示。断线清掉（网关下一条连接会再提示一次）。
    private var cloudSpeechNoticeDismissed = false
    /// 网关确认过的这条连接的语言（`language` 帧）。nil = 还没确认（老网关永远不确认）。
    @Published private(set) var gatewayLanguage: AppLanguage?
    /// `client.status` 的镜像。嵌套的 ObservableObject 变了不会让外层重发
    /// objectWillChange —— 视图直接读 `model.client.status` 是不会刷新的，
    /// 这个坑很安静。转发一份出来。
    @Published var connection: GatewayClient.Status = .idle
    /// 这一次按住是通话里的「按住打断」（松开时不能去关上行那道闸）。
    private var talkIsCallInterrupt = false
    /// 打开网关开关之后「每 0.5 秒催一次重连」的那个循环（仅 Mac）。
    private var gatewayConnectBurst: Task<Void, Never>?
    /// `client.lastFailure` 的镜像（同上一条的理由）：最近一次为什么没连上。
    @Published private(set) var connectionFailure: ConnectionFailure?
    /// 连接 Mac 之前的同意页是为谁弹的（iOS，2026-12-09，`AIConsent`）。扫码唤起的配对链接也在这里等：
    /// **不静默改地址**——`speech2agent://` 谁都能调，同意页写明要连哪台 Mac，点了「同意并连接」才换。
    @Published var consentRequest: ConsentRequest?
    /// 存着的同意记录（哪一版、什么时候）。nil = 没同意过 / 撤回了。
    @Published private(set) var aiConsent: AIConsent.Record? = AIConsent.load(from: .standard)
    /// 演示模式（2026-12-09）：没有 Mac，对面是手机里的一份脚本（`DemoBackend`）。逻辑在本文件末尾。
    @Published private(set) var demoActive = false
    /// 点了「让 agent 现在回拨」、电话还没打过来的那几秒。
    @Published private(set) var demoCallPending = false
    private var demoDriver: DemoDriver?
    private var demoTypedCount = 0
    #if os(iOS)
    /// 演示里等回拨的那点后台时间（刚退到后台时电话照样打得回来）。
    private var demoBackgroundTask: UIBackgroundTaskIdentifier = .invalid
    #endif
    /// 扫到的码不合格（白名单外的地址、缺字段）时给用户看的那句话。
    @Published var pairingError: String?
    /// 别的会话在等授权 —— 列表页上那个红点。
    @Published var attentionSessions: Set<String> = []
    /// 「终端该滚到底了」的节拍。会话页盯着它滚，不再盯 `items.count`。
    ///
    /// **为什么要多这么一个值**：补齐历史时十几条 transcript 是在**同一轮
    /// runloop 里**一条条 append 进去的，`items.count` 于是在同一帧里变十几次。
    /// 直接 `onChange(of: items.count)` 的话 SwiftUI 会刷一行
    /// `onChange(of: Int) action tried to update multiple times per frame`
    /// ——注意它骂的是「被观察的值一帧里变了好几次」，不是「action 里干了什么」，
    /// 所以在视图那头怎么去抖都没用（试过：把 scrollTo 挪进 Task 去抖，警告照旧）。
    /// 只能在源头合并：这个计数**每轮 runloop 最多加一次**，一波补齐只滚一次。
    @Published private(set) var scrollTick = 0
    /// 麦克风的系统授权状态。会话页顶部的横幅、说话按钮能不能按都看它。
    ///
    /// 不在这里问权限（那是 `AudioIO.requestMicrophoneAccess()` 的事），
    /// 只读状态。刷新时机是「App 回到前台」——用户很可能是去系统设置里把
    /// 权限改了，这一步才是这条状态真正会变的地方（见 `RootView` 里挂的
    /// `scenePhase` 回调）。初始值先查一次，不然刚启动那一瞬间是过期的
    /// `.notDetermined`，哪怕上次已经被拒过。
    @Published var micAuthStatus: AVAuthorizationStatus = AudioIO.microphoneAuthorization
    /// 麦克风采集**此刻是不是真的活着**（`AudioIO.hasInput` 的镜像）。
    ///
    /// **和 `micAuthStatus` 是两回事，缺了它就是静默失败**：授权是用户点的，
    /// 这个是音频图的实况。iPhone 15 上翻车的形状正是「授权好好的、tap 没
    /// 装上」——旧代码只看授权，于是按钮照亮、`talk_start` 照发、音频一帧
    /// 没有，界面上零迹象，只有控制台里一闪而过的一行警告。现在它驱动
    /// 会话页顶部那条横幅和说话按钮的置灰。
    ///
    /// 初值是 false：App 刚起来时 tap 确实还没装。**空闲时它恒为 false 是正常的**
    /// （2026-11-28 起麦克风按住才租），界面看 `micUsable` / `micBannerAlive`，别直接看它。
    @Published var captureAlive = false

    // ── 麦克风是按住才租的（2026-11-28，空闲不占音频）──────────
    /// 按下按住说话、麦克风还没就绪：按钮写「准备中」。就绪后才发 `talk_start`，
    /// 不会对着一只还没通电的麦克风说话；还没就绪就松手 = 这次按下作废，什么都不发。
    @Published private(set) var talkPreparing = false
    /// 「重试」按钮触发的探测：租一下麦克风，活了就还，让横幅消掉。
    @Published private(set) var micProbing = false
    /// 申请麦克风超时（`MicAcquirePolicy.timeout`）：保持「麦克风未启动」横幅，直到点重试 / 再按一次。
    @Published private(set) var micAcquireFailed = false
    /// 持续通话拨出去之前在等麦克风（通话里不许装 tap，所以先等它就绪再报来电）。
    @Published private(set) var callMicPreparing = false
    private var micAcquireStartedAt: Date?
    private var micAcquireTimeout: Task<Void, Never>?
    private var callMicTask: Task<Void, Never>?

    /// 此刻有没有人（按住 / 通话 / 准备中 / 探测）要麦克风。空闲 = 没人要 = `captureAlive` 为假是正常的。
    var micWanted: Bool { talkPreparing || isTalking || inCall || micProbing || callMicPreparing }
    /// 按钮 / 通话入口看的「麦克风可用」：空闲时按下去才申请，所以空闲算可用。
    var micUsable: Bool {
        MicAcquirePolicy.usable(captureAlive: captureAlive, micWanted: micWanted, failed: micAcquireFailed)
    }
    /// 横幅看的：申请进行中不算没启动。
    var micBannerAlive: Bool {
        MicAcquirePolicy.bannerAlive(usable: micUsable, preparing: talkPreparing || micProbing || callMicPreparing)
    }

    // ── Mac 网关控制台（2026-09-16）─────────────────────
    /// 网关这个常驻进程在不在跑，以及我按下的那次启停走到哪了。
    ///
    /// **和 `connection` 是两回事，不能合并**——理由（以及"我主动重启"和
    /// "它自己崩了"怎么分）都写在 `GatewayConsole` 的类型注释里。
    @Published private(set) var console = GatewayConsole()
    /// `status` 帧的最近一份快照：谁连着、连了多久。
    ///
    /// 两个平台共用一个字段，iOS 上只是没人读它——加 `#if` 的话 `handle(_:)`
    /// 里那个 case 也得跟着分叉，为一个纯数据字段不值当。
    @Published private(set) var gatewayStatus: GatewayStatus?
    /// 「按完重启之后一直没连回来」的那个闹钟。
    private var gatewayReconnectTimeout: Task<Void, Never>?
    /// task-server 健不健康（`GET :8091/health`）。nil = 还没查过。面板只在
    /// 它是 false 时多一行警告（方案决策 3：开关不管它，但它不在时要说一声）。
    ///
    /// 2026-09-28 晚起存整份 `/health` 的解读：看得出「旧版，需要重启才能用打断」、
    /// 以及此刻重启会不会打断正在跑的任务。
    @Published private(set) var taskServerProbe: TaskServerProbe?
    var taskServerHealthy: Bool? { taskServerProbe?.reachable }
    /// 「重启任务服务」正在跑（脚本那一下要一两秒）。
    @Published private(set) var taskServerRestarting = false
    /// 远程服务（iroh 桥，2026-10-30）：最近一次现查的结果。nil = 还没查过。只在 Mac 上有值。
    @Published private(set) var irohRemote: IrohRemote?
    /// `.env` 里此刻配的中继（空 = 公共中继）。
    @Published private(set) var irohRelayConfigured = ""
    /// 启停 / 重启远程服务的脚本还在跑。
    @Published private(set) var irohBusy = false
    /// 上一次启停远程服务失败的话，给人看的那句话。
    @Published private(set) var irohProblem: ConsoleProblem?
    /// 上一次重启任务服务的结果（给人看的那句话）。
    @Published private(set) var taskServerRestartNote: String?
    /// 重启任务服务没成（2026-11-30）：一句人话 +「打开日志」，退出码只在诊断明细里。
    @Published private(set) var taskServerRestartProblem: ConsoleProblem?
    /// 见过手机连上来没有（持久化）。面板「手机没连上」下面那句「还没配过对？」
    /// 只在从没见过手机时出现——配过对的人看见它只会觉得啰嗦。
    @Published private(set) var phoneEverSeen = UserDefaults.standard.bool(forKey: "phoneEverSeen")
    #if os(macOS)
    /// 面板关着时让菜单栏图标别过时的慢查询（见 `watchGatewayInBackground`）。
    private var gatewayWatch: Task<Void, Never>?
    /// 手机的访问申请（2026-11-28，选项目）：App 开着就一直在查（窗口关了也查，菜单栏 App），
    /// 来了就在 Mac 上弹提示。自己是个小盒子，不挤 `AppModel` 的 `@Published`。
    let accessWatcher = AccessRequestWatcher()
    /// Mac 自己那条 WS 是在控制台状态机的哪一代连上的（断着是 nil）。
    private var ownConnectionToken: Int?
    /// 停止之后「等一次新鲜的查询说没在跑」的那个循环（`GatewayConsole.confirmingStop`）。
    private var gatewayStopConfirm: Task<Void, Never>?
    /// 见 `serviceHome`。按（仓库路径、模式覆盖）缓存，任何一样变了就重建；`.env` 里的 TASK_SERVER_URL
    /// 也在里面按根目录缓存（面板开着时每 3 秒查一次健康，不值得每次都去读那个装着凭据的文件）。
    /// 是个 `let` 引用：读 `serviceHome` 不改 `AppModel` 自己的任何存储（视图 body 里读也没有副作用）。
    private let serviceHomes = ServiceHomeCache { repoRoot, override in
        ServiceHomes.make(repoRoot: repoRoot, override: override)
    }
    /// 打包模式的首启 / 启动检查走到哪了（2026-12-06，WP7；`SetupProgress` 的事实在 `facts` 里）。仓库模式恒为 nil。
    /// **还没有界面**（引导放哪要主人定，WP9）：现在只进日志，控制台失败那一处说原因。
    @Published private(set) var bundledSetup: BundledSetupReport?
    /// 任务服务版本和包里的不一样、但有任务没做完：等着问的那句（`TaskServerRestart.confirmation`）。
    /// 控制台「任务服务」那一行显示「会在当前任务结束后更新」+「现在重启」（WP9，2026-12-06）。
    @Published private(set) var pendingTaskServerUpdate: String?
    /// 首启清单要的、`bundledSetup` 里没有的几样（AI 接口、允许的文件夹；`SetupActions.swift` 问 task-server 得来）。
    /// 只在打包模式有值；只由 `refreshSetupFacts` 写。
    @Published var setupLive: SetupLiveFacts?
    /// 「导入 / 全新开始 / 切回去」进行到哪（`SetupActions.swift`）。nil = 没在搬。
    @Published var migrationRun: MigrationRunState?
    /// `<根>/migration.json`：搬过一次之后，等用户点「一切正常」或切回去（`SetupActions.swift`）。
    @Published var migrationRecord: MigrationRecord?
    /// 「高级设置…」改了口令 / 端口、正在重启网关（WP10）：等重启那一下跑完再用新地址和口令连，
    /// 不然新口令先撞上还没重启的旧网关，被判「配对已失效」就不再重试了。
    var pendingOwnReconnect = false
    /// 这次 App 进程里已经因为版本不一致重启过的服务（`ServiceVersionCheck`：不反复重启）。
    private var versionRestarted: Set<ServiceID> = []
    private var versionCheckRunning = false
    /// 检查跑着的时候又来了一次（比如网关刚报了版本）：跑完再来一遍，别把那次丢了。
    private var versionCheckAgain = false
    /// 上一轮版本检查里有服务该换新、但当时换不了（网关正在通话；控制台 / 远程服务正忙）。后台巡查每 30 秒
    /// 补查一次，直到换上——不然通话结束之后没有任何事件会再触发检查，旧网关能一直跑到下次把 App 切到前台
    /// （2026-12-07，自动更新之后尤其容易撞上）。
    private var versionRecheckPending = false
    private var bundledPrepareRunning = false
    /// 任务服务的端口被别人占了没有、这次启动换过端口没有（`TaskPortRepair`，打包模式）。
    private var taskPortTracker = TaskPortRepair.Tracker()
    private var taskPortCheckRunning = false
    private var taskPortLastCheck: Date?
    private var taskPortRecheck: Task<Void, Never>?
    /// 上一次记进日志的结论（同一个结论不重复记）。
    private var taskPortLastStep = TaskPortRepair.Step.none
    #endif

    /// 断线横幅该不该改口。只有我自己按出来的那次断线才有值（见
    /// `GatewayConsole.note`），网关自己崩了照旧是那条红的。
    var gatewayBannerNote: String? { console.note }

    // ── 回拨播报（M6）──────────────────────────────────
    /// 正响着的那条播报。App 内那条「接听 / 稍后」横幅看它。
    @Published var incomingReport: IncomingReport?
    /// 系统通知：Mac 上回拨的主力（窗口多半关着，App 内横幅没人看得见）。
    let alerts = ReportAlerts()
    #if os(iOS)
    /// iOS 走 CallKit 报来电：锁屏全屏 UI、可穿透静音。
    /// 中国大陆店面不用 CallKit（`callKitGate`，2026-12-03）：改用 LiveCommunicationKit，`CXProvider` 都不建。
    let calls = CallProvider()
    /// 按 App Store 店面判断用不用 CallKit。不拖启动：先按缓存 / 设备地区判，StoreKit 答了再改判。
    let callKitGate = CallKitRegionGate()
    /// 回拨来电此刻该用哪个后端报（设置页的说明看它）。跟着 `callKitGate.decision` 走。
    @Published private(set) var systemCallBackend = SystemCallBackend.callKit
    /// 通话内发声自检（第七轮，**默认关**）。开着的时候接听后只跑三条发声
    /// 探针，不念播报、不挂电话；关着的时候一行都不会被执行。见 `CallSelfTest`。
    let selfTest = CallSelfTestRunner()

    // ── 真推送（2026-12-05，WP5，docs/2026-12-05-真推送设计.md §3）────────
    // 逻辑在本文件末尾的 `extension AppModel`（「真推送」那一段）。
    /// 向系统要令牌、去中继换 handle、收 VoIP 推送。**只在编进了推送的包里有**（`AppRuntime` 建）；
    /// nil = 默认的包：没有 PushKit、不找中继、不发 `push_register`。
    private(set) var pushRegistrar: PushRegistrar?
    /// 这一轮一轮铃的账：`ringing` 回执、来路（推送 / WS）、去重。
    private var pushRings = PushRingBook()
    /// 断线时按的「稍后」，连上后补发。
    private var pendingDeclines = PendingDeclines()
    /// `presence` 只在变了时发。
    private var presenceSync = PresenceSync()
    /// 推送叫醒的来电，55 秒没人接就收掉（按 task）。
    private var pushRingTimeouts: [String: Task<Void, Never>] = [:]
    /// 推送叫醒后连 Mac 期间要的那点后台时间（设计 §7.16）。
    private var pushBackgroundTask: UIBackgroundTaskIdentifier = .invalid
    /// 推送接听后「在连 Mac」的提示音（每 2 秒一次，开口就停）。
    private var connectingCueTask: Task<Void, Never>?
    private let cues = CuePlayer()
    /// 被推送叫醒、没有界面时只起了一半（`startCore`）：界面出来时补上另一半。
    private var startedWithoutUI = false
    /// 一台手机一个的设备 id（`hello.device_id`），重装不变。
    private lazy var deviceID = DeviceIdentity.loadOrCreate(
        in: .standard, secrets: KeychainSecretStore(service: PushCredential.keychainService))
    /// 哪些播报留着「未接」通知（2026-12-29）。
    private var missedReports = MissedReportBook()
    /// 上一通「报完就结束」的来电的时刻（`VoipPushDecision.retryDelay`）。
    private var lastThrowawayCall: Double?
    /// 网关最近一次 `push_state`（设置页状态行用）。新连接清掉。
    @Published private(set) var pushGatewayState: PushState?
    /// 设置页「发一条试试」的结果（`push_test` 回帧）。
    @Published private(set) var pushTestResult: PushTestResult?
    /// 设置页状态行的依据（WP6 照它出字）：没编进包 / 没中继 / 关了 / Mac 太老 / 中继连不上 /
    /// 要通知权限 / 走系统来电 / 走时效性通知 / 只发通知。
    @Published private(set) var pushAvailability: PushRegistrationPolicy.Availability = .notInBuild
    /// 最近一次连上的网关认不认 `push_v1`（断线时不清，设置页别在重连那几秒里跳成「Mac 太老」）。
    private var lastGatewaySupportsPush: Bool?
    #endif

    // ── 持续通话（iOS「通话派活」，2026-09-28）──────────
    /// 在不在持续通话里。按下「通话派活」、或者接听回拨（设置开着时）那一刻就置上，
    /// 挂断时收回。「按住说话」通话中灰掉看的就是它。
    @Published private(set) var inCall = false
    /// 状态栏「现在谁在说」，照服务端 `call_state` 帧。
    @Published private(set) var callPhase: CallPhase = .listening
    /// 自动批准开关（2026-09-30 起通话内外同一份）：会话页「自动」切换按钮的样子、
    /// 通话状态栏「自动批准已开」小标记，都读它。真值来自服务端的 `auto_state`
    /// 帧（连上时、按 5 之后、谁切了开关时），通话里的 `call_state.auto_approve`
    /// 也顺手对一次表。规则见 `AutoApproveToggle`。
    @Published private(set) var autoApprove = AutoApproveToggle()
    /// 等「自动」按钮回执的那个闹钟。
    private var autoApproveTimeout: Task<Void, Never>?
    /// 通话状态栏小标记用的值（和按钮同源）。nil = 服务端还没说过。
    var callAutoApprove: Bool? { autoApprove.badgeValue }
    /// 状态栏上那个通话时长从什么时候数起。
    @Published private(set) var callStartedAt: Date?
    /// 通话里的临时静音（2026-10-13）。规则在 `CallMuteState`；挂断 / 新通话回到不静音。
    /// 麦克风帧发不发的那道闸在 `AudioIO.uplinkMute`（2026-10-15 挪过去的），跟着
    /// `callMute.sendsAudio` 走。
    @Published private(set) var callMute = CallMuteState()
    /// 这通电话里跟上行有关、挂在 `serverError` 上的那条横幅（App 自己的 5 秒体检、
    /// 网关 `error {code: no_audio}`）。取消静音时撤掉它（`MuteAlarm`，2026-10-15）。
    private var callUplinkAlarm: String?
    /// 通话中断线时挂上的那条横幅。连接回来时撤掉它（`DisconnectBanner`，2026-10-19）。
    /// 不跟着通话清：断线那一刻电话就挂了，重连在通话结束之后才来。
    private var disconnectBanner: String?
    /// 这通电话的 5 秒上行体检过了没有。静音时体检暂停，取消静音时没过的从头再数。
    private var callCaptureVerified = false
    /// 这一通电话里网关报过的通话能力（`call_state.capabilities`）。nil = 还没听它说过。
    private var callCapabilities: Set<String>?
    /// `call_start` 发出去了没有（等 `didActivate` 才发）。挂断时据此决定要不要发 `call_end`。
    private var callStartSent = false
    /// 这通电话的 `call_end` 已经发出去了（B1：按下挂断就先发，不等 CallKit 回话）。
    private var callEndSent = false
    /// `call_start` 真的交到 socket 上了没有（2026-12-06，`CallStartDelivery`）：没连上时发不出去，
    /// 连上补发。`callStartSent` 管的是「本地这通电话开始送麦克风了」，两件事分开记。
    private var callStartDelivery = CallStartDelivery()
    /// 接听回拨时麦克风没授权、只念了汇报（`ReportCallContinuation.reportOnlyMicUnavailable`）：
    /// 念完发一条本地通知说为什么没接着通话。值是那条播报的 task_id。
    private var micNoticeTaskID: String?
    /// 我们请求挂断之后，CallKit 迟迟不回话时在本地收尾的那个闹钟（B1）。
    private var hangUpFallback: Task<Void, Never>?
    /// 通话状态栏上的当前音频路由：「🎧 Bose QC Headphones」「扬声器」「听筒」（2026-10-06）。
    /// 空 = 还不知道。来自 `AudioIO.onRouteChanged`，接通时先读一次。
    @Published private(set) var callRoute = ""
    /// 这次 `call_start` 要不要让服务端先应一声（外呼要，接听回拨转过来的不要）。
    private var callGreet = true
    /// 空闲自动挂断的时钟和巡查任务。
    private var callIdle: CallIdleClock?
    private var callIdleTask: Task<Void, Never>?
    /// 外呼发出去之后等 `didActivate` 的闹钟；以及发出 call_start 之后查麦克风有没有声音的闹钟。
    private var callActivationTimeout: Task<Void, Never>?
    private var callCaptureCheck: Task<Void, Never>?
    /// 刚挂断就重拨时，等上一通音频收干净的那个循环（`CallRedialPolicy`）。
    private var redialWait: Task<Void, Never>?

    /// 已收到的最大 transcript seq。断线重连时带回去补齐（`session_open.after_seq`）。
    private(set) var lastSeq = 0
    /// 收到过的所有权限请求，按 request_id 存着。
    ///
    /// 为什么要存：服务端在**握手之后**就把挂着的请求补过来了（`send_pending_permissions`），
    /// 而那一刻我们还没收到 session_open 的答复，不知道自己绑在哪个会话上 ——
    /// 于是本会话的请求会被当成「别的会话的」丢掉，屏上一个按钮都没有。
    /// 存下来，绑定之后再认领一次。
    private var requests: [String: PermissionRequest] = [:]
    private var shown: Set<String> = []
    /// 已经答过的，按钮换成结果文字。
    @Published private(set) var answered: Set<String> = []
    /// 全屏 diff 页取到的完整 diff（2026-10-02），按 diff_id。换会话时清掉。
    @Published private(set) var diffLoads: [String: DiffLoad] = [:]

    // ── 发图片（2026-11-01，`docs/2026-11-01-发图片.md`）──────
    /// 图片字节的取用和缓存。transcript 里的缩略图、看大图都找它（单独注入成环境对象）。
    let images = ImageStore()
    /// 会话页底部的「待发」托盘：服务端的整份真相 + 本机还在传的几张（`PendingTray`）。
    @Published private(set) var tray = PendingTray()
    /// 传着的图的字节（upload_id → 处理好的 JPEG）：回执到了把它 seed 进 `images`，自己的图不用再取。
    private var uploadsInFlight: [String: ImagePrep.Prepared] = [:]
    private var trayNoticeTask: Task<Void, Never>?
    private var trayExpiryTask: Task<Void, Never>?
    /// 网关认不认图片（握手后的 `capabilities` 里有 `images`）。老网关不显示「图片」按钮。
    var imagesSupported: Bool { gatewayCapabilities?.contains("images") == true }
    private let renderer = TerminalRenderer()
    /// 想进的会话。`session_open` 发出去到 `bound` 回来之间用它顶着。
    private var desiredSessionID: String?
    private var desiredWorkdir: String?
    /// 新会话钉哪家 AI 接口（2026-11-05）。只在 `desiredSessionID == "new"` 时有意义；
    /// 绑上了就清（重连时不会再拿它建一个）。
    private var desiredProvider: String?
    /// 新建会话页能选哪几家 AI 接口（网关 `providers` 帧）。nil = 还没问到 / 老网关不回。
    @Published private(set) var providerMenu: ProviderMenu?
    /// 新会话选的模型 / 强度（2026-11-14）。和 `desiredProvider` 一样，绑上了就清。
    private var desiredModel: String?
    private var desiredEffort: String?
    /// 每家的模型列表（网关 `models` 帧，按 provider id 存）。没有 = 还没问到 / 老网关不回。
    /// 装在自己的小盒子里（2026-11-14）：换模型那一页只盯它，不盯 `AppModel`。
    let modelStore = ModelMenuStore()
    /// 新会话页选项目的状态（2026-11-28）：盒子单拎，页面只盯它。
    let projectStore = ProjectStore()
    private var desiredProjectID: String?
    var modelMenus: [String: ModelMenu] { modelStore.menus }
    private var modelFetchGate = ModelFetchGate()
    /// 会话页胶囊下面那一句（「下一句起用 …」/ 换失败的原因），几秒后自己消失。
    @Published private(set) var modelNotice: String?
    private var modelNoticeTimer: Task<Void, Never>?
    /// 记过「第一个下行音频帧」那一行没有。
    private var loggedFirstAudio = false
    /// 「接听 → 服务端念稿 → 出声 → 收线」这条路走到哪了（M7）。
    /// 规则和三个坑都写在 `ReportHandoff` 的类型注释里。
    private var handoff = ReportHandoff()
    /// 接听之后等服务端开口的那个闹钟。开口了（`say_start`）就撤掉。
    private var reportVoiceTimeout: Task<Void, Never>?
    /// 念完之后收线的那个延时。
    private var reportHangUpTask: Task<Void, Never>?
    /// 接听之后等多久还没听到 `say_start` 就认输收线。
    ///
    /// **20 秒不是拍脑袋**：这条路上最慢的一段是服务端取任务 + 火山 TTS 首包，
    /// 正常两三秒；网关刚重启、ASR/TTS 还在握手的话能到十几秒。给到 20 秒，
    /// 再久用户已经把手机从耳边拿下来了——那时让它明确收线并留一行日志，
    /// 比举着一部安静的手机强。
    private static let reportVoiceTimeoutSeconds = 20
    /// 念完到收线之间的缓冲。
    ///
    /// **为什么不能念完就挂**：`say_end` 说的是"服务端把最后一帧**发出去**了"，
    /// 而手机这头还在按实时节奏播队列里剩下的那点音频。立刻挂断 = 系统收回
    /// 音频会话 = 最后一两句被切掉，正好是「汇报完毕」那句。
    private static let reportHangUpGraceSeconds = 2.0
    /// Combine 订阅的存放处（连接状态那一条）。
    private var cancellables = Set<AnyCancellable>()
    /// 红点「显示过就算读过」（2026-10-05，`ReadReceipts`）：告诉网关我正在前台看哪个
    /// 会话、哪些汇报的文字已经显示了。
    private var receipts = ReadReceipts()
    /// 这个会话的 transcript 里出现过的任务：看过了就把它们的通知撤掉。
    private var shownTaskIDs: Set<String> = []
    /// 发 `reports_seen` 的节流闹钟（最多每 0.3 秒一次）。
    private var seenCheck: Task<Void, Never>?
    /// App 在不在前台。iOS 跟 scenePhase（`.inactive` 不算数，理由见 `ScenePhasePolicy`），
    /// Mac 跟 NSApplication 的激活——窗口开着但人在别的 App 里，不算在看。
    private var appIsActive: Bool = {
        #if os(iOS)
        return UIApplication.shared.applicationState != .background
        #else
        return NSApplication.shared.isActive
        #endif
    }()
    /// 会话页上那行小字：按住说话时 / 通话中，麦克风此刻已经送出多少帧、峰值多少
    /// （2026-09-28）。空串 = 不显示。只在按住或通话时刷新，其余时间不占地方。
    /// 每 0.25 秒变一次，**不能**挂在 `AppModel` 的 `@Published` 上（2026-11-14）：那样整个会话页
    /// 连同工具栏、打开着的菜单每秒重建 4 次（「通话时点开换模型一直闪」）。只有那一行小字盯它。
    let uplinkMeter = UplinkMeterText()
    private var uplinkMeterTask: Task<Void, Never>?
    /// 这一次按住说话是什么时候按下的。松开时用它算出「按了多少毫秒」，
    /// 和 `audio.talkTally` 一起打成一行可核对的账（见 `stopTalking()`）。
    private var talkStartedAt: Date?
    /// 「按住了却一直没松开」的那个闹钟。松开时撤掉。
    ///
    /// 手势被系统抢走时 SwiftUI 不给任何回调（见 `PttSafety`），所以除了
    /// 时间没有别的东西能拆穿「其实早就没人按着了」。
    private var talkWatchdog: Task<Void, Never>?
    /// `start()` 跑过没有。见那里的注释。
    private var hasStarted = false
    #if DEBUG
    /// `-autoTalk` 已经跑过没有（见 `scheduleAutoTalkIfNeeded()`）。
    private var autoTalkFired = false
    #endif
    /// 见 `scrollTick`。
    private var scrollTickScheduled = false

    /// 请求「滚到底」。一个窗口期里调多少次都只出一个节拍。
    ///
    /// **50 毫秒不是拍脑袋**：只 `Task { @MainActor }` 排到下一轮 runloop 是
    /// **不够**的——实测补齐 15 条时警告照旧。因为每条 transcript 是 WS 读循环
    /// 上一次独立的 await 续体，我们排的那个 Task 会**插在它们中间**跑掉，一帧
    /// （约 16ms）里还是加了好几次节拍。所以要按真实时间去抖：50ms ≈ 三帧，
    /// 一波补齐稳稳落进同一个窗口，只出一个节拍；持续刷屏时也就是每 50ms
    /// 滚一次，人眼看不出来。
    private func requestScrollToBottom() {
        guard !scrollTickScheduled else { return }
        scrollTickScheduled = true
        Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 50_000_000)
            guard let self else { return }
            self.scrollTickScheduled = false
            self.scrollTick &+= 1
        }
    }

    init(settings: AppSettings) {
        self.settings = settings
        // 主线程卡住超过 2 秒就记一行（B1）：下次再卡死，日志里直接写着卡在哪之后。
        MainThreadWatchdog.shared.start { AppLog.warn($0) }
        client.$status.assign(to: &$connection)
        client.$lastFailure.assign(to: &$connectionFailure)
        client.onFrame = { [weak self] frame in self?.handle(frame) }
        images.send = { [weak self] frame in self?.client.send(frame) ?? false }
        client.onAudio = { [weak self] data in
            guard let self else { return }
            // 只记第一帧。没有这一行的时候，「服务端根本没说」和「说了但我们
            // 没放」在日志上长得一模一样 —— M4 验收时问候语失踪就卡在这。
            let first = !loggedFirstAudio
            loggedFirstAudio = true
            let audio = self.audio
            // 播放引擎只在 `playbackLane` 上碰（B1，理由见它的注释）。
            playbackLane.async {
                if first {
                    // 打的是 `AVAudioEngine.isRunning` 的真值。以前这里打的是
                    // 我们自己维护的一个 Bool，它说「就绪=true」的同时控制台在刷
                    // `Engine is not running` —— 日志骗了人，排查绕了一大圈。
                    AppLog.info("收到第一个下行音频帧 \(data.count) 字节，引擎在跑=\(audio.isEngineRunning)")
                }
                audio.play(data)
            }
        }
        client.onReady = { [weak self] in self?.resumeAfterConnect() }
        // 记下这次通的是哪条路（2026-10-30），下次开连接先试它。
        client.onRouteConnected = { [weak self] route in
            guard let self, self.settings.lastRoute != route else { return }
            AppLog.info("这次经\(route == .iroh ? " iroh " : "直连")连上，下次先试它")
            self.settings.lastRoute = route
        }
        // 采集活没活着要一路捅到界面上。回调在 AudioIO 自己的队列上来，
        // 跳回 MainActor 再改 @Published —— 不跳的话 SwiftUI 会在后台线程
        // 上收到 objectWillChange，运行时紫色警告起步、偶发崩溃收尾。
        audio.onCaptureAliveChanged = { [weak self] alive in
            MainThread.run {
                self?.captureAlive = alive
                if alive { self?.micBecameAlive() }
            }
        }
        // 音频路由变了（连上 / 断开耳机）：通话状态栏跟着写当前从哪出声（2026-10-06）。
        // 回调在 AudioIO 自己的队列上来，跳回主线程再改 @Published。
        audio.onRouteChanged = { [weak self] label in
            MainThread.run { self?.callRoute = label }
        }
        let textMode = uplinkTextMode
        audio.onFrame = { [weak self] frame in
            // 音频实时线程直接进 WS，不绕 MainActor：20ms 一帧，排一次队
            // 就是一次抖动。`sendAudio` 是 nonisolated 的就为这个。
            // 通话静音的闸在 `AudioIO.capture()` 里（2026-10-15），到这儿的都是该发的。
            // 手机本机识别时（2026-10-20）音频不上网关：识别在手机上做，只送字。
            guard !textMode.isOn else { return }
            self?.client.sendAudio(frame)
        }
        // 本机识别吃原样的 PCM（采集线程上直接喂，不绕主线程；该不该听它自己判）。
        let recognition = self.recognition
        audio.onCapturePCM = { buffer, peak in recognition.feed(buffer, peak: peak) }
        recognition.onOutput = { [weak self] output in self?.handleRecognition(output) }
        recognition.onStatus = { [weak self] status in self?.onDeviceStatusChanged(status) }
        recognition.onFailure = { [weak self] why in self?.clientASRFailed(why) }
        // 每次开连接：hello 里要不要带 `asr: client`。新连接，网关的能力和确认都要重新听。
        client.helloASR = { [weak self] in
            guard let self else { return nil }
            self.gatewayCapabilities = nil
            self.setClientASRActive(false)
            let ask = RecognitionSelector.asksForClientASR(choice: self.settings.recognition, status: self.onDeviceStatus)
            self.clientASRRequested = ask
            return ask ? "client" : nil
        }
        settings.$recognition
            .dropFirst()
            .removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] choice in self?.recognitionChoiceChanged(choice) }
            .store(in: &cancellables)
        // 语言（2026-11-28）：每次开连接都在 hello 里报（老网关不认这个字段，照旧中文）。
        client.helloLang = { [weak self] in
            guard let self else { return nil }
            self.gatewayLanguage = nil
            return self.settings.voiceLanguage.wire
        }
        speech.language = settings.voiceLanguage
        VoiceLanguageHint.current = settings.voiceLanguage
        settings.$languagePreference
            .dropFirst()
            .removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.voiceLanguageChanged() }
            .store(in: &cancellables)
        wireClientSpeech()
        // 系统通知和 CallKit 是同一件事的两个外壳：接听 = report_accept，
        // 拒接 = report_decline。两条路打到同一对方法，行为不许分叉。
        client.helloHoldsReport = { [weak self] in self.map { !$0.inCall } ?? false }
        alerts.onAccept = { [weak self] taskID in self?.acceptReport(taskID: taskID) }
        alerts.onDecline = { [weak self] taskID in self?.declineReport(taskID: taskID) }
        #if os(iOS)
        // CallKit 开不开（中国大陆店面不开）：先按缓存 / 设备地区定一次，StoreKit 答了再改。
        // 回调都在下面接好；后端是 `setBackend` 时才建的，建之前没有任何系统回调。
        applyCallKitDecision(callKitGate.decision)
        callKitGate.$decision
            .dropFirst()
            .removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] decision in self?.applyCallKitDecision(decision) }
            .store(in: &cancellables)
        callKitGate.start()
        wirePush()
        calls.onAccept = { [weak self] taskID in self?.acceptReport(taskID: taskID) }
        calls.onDecline = { [weak self] taskID in self?.declineReport(taskID: taskID) }
        calls.onVanished = { [weak self] taskID in self?.declineReport(taskID: taskID, bySystem: true) }
        // CallKit 换过路由，复查一遍引擎——**不是**在这里才第一次起引擎。
        // 引擎在 App 启动时就跑着了，不然不在通话里的普通使用永远等不到
        // 这个回调（首次真机验收怀疑过就是卡在这条 gate 上）。
        calls.onAudioSessionActivated = { [weak self] in
            guard let self else { return }
            self.audio.handleCallKitActivation()
            // 持续通话：系统交出音频会话这一刻才发 call_start、开始一直送麦克风
            // ——早了的话服务端应的那一声「在呢」没地方放（通话专用播放引擎
            // 是这一刻才 new 出来的），收音也还是系统没交出来的会话。
            self.sendCallStartIfNeeded(trigger: "didActivate")
            // 推送叫醒后接听的：1.5 秒还没开口就放「在连 Mac」的提示音（真推送 §3.4）。
            self.startConnectingCueIfNeeded()
            // 自检模式（默认关，第九轮起留着当唯一能在真机上快速验音频通路的
            // 手段）：`handleCallKitActivation()` 跑完之后才开探针。
            // **顺序不能反**——那一句里定输出路由、建通话专用播放引擎，探针要
            // 测的正是这之后的现场；抢在它前面跑，测的就不是同一样东西了。
            guard CallSelfTest.isOn else { return }
            self.selfTest.run(using: self.audio)
        }
        // 系统把会话收回去了。**绝不 setActive(false)**，只把"就绪"的账改回去，
        // 让下一次 activateSession 真的去激活一次（见 AudioIO 那边的注释）。
        calls.onAudioSessionDeactivated = { [weak self] in self?.audio.handleCallKitDeactivation() }
        calls.onContinuousEnded = { [weak self] why in self?.continuousEnded(why: why) }
        // App 里按的接听、系统没接成：收掉那通，按没有系统来电时那样直接念。
        calls.onAnswerFailed = { [weak self] taskID in
            guard let self else { return }
            self.calls.end(taskID: taskID, why: "App 里按了接听，系统没接起来")
            self.endCallKitOwnership(why: "系统没接起来，改普通播放")
            self.acceptReport(taskID: taskID)
        }
        calls.onOutgoingFailed = { [weak self] why in
            guard let self else { return }
            self.serverError = String(localized: "打给 Mac 没打出去：\(why)")
            self.continuousEnded(why: "外呼失败：\(why)")
        }
        calls.onDigits = { [weak self] digits in self?.handleDtmf(digits) }
        // 静音只有这一个落地点（App 圆按钮和系统通话界面的静音键都汇到这里，2026-10-13）。
        calls.onMuteChanged = { [weak self] muted in self?.applyCallMute(muted, source: "系统") }
        // 通话内播放判定失败（1.5 秒硬件一帧都没播出）：把这一通电话结束掉，
        // `AudioIO` 那边会自己收回会话并从头重放整句。
        //
        // **只结束这一通，不关掉 CallKit**：下一条播报照样报来电、照样走锁屏
        // 全屏 UI。这里也**不调 `endCallKitOwnership`**——`AudioIO` 在发出这条
        // 回调时就已经把自己那套归属标记清掉了，再调一次只会白跑一趟 `repair`。
        audio.onCallKitPlaybackFailed = { [weak self] why in
            // 回调在 AudioIO 自己的队列上来，碰 CallProvider（@MainActor）
            // 之前必须跳回主线程。
            MainThread.run {
                guard let self else { return }
                guard let taskID = self.handoff.taskID else {
                    // 持续通话里一句回话没播出来：`AudioIO` 已经把会话归属收回、
                    // 改用普通播放重放这一句了，这通电话留着也出不了声，挂掉。
                    if self.inCall {
                        AppLog.warn("持续通话里播不出声（\(why)），挂断改用普通播放")
                        self.serverError = String(localized: "通话里播不出声，已挂断。可以先用「按住说话」。")
                        self.hangUpCall(why: "通话内播放失败：\(why)")
                    }
                    return
                }
                AppLog.warn("播报 \(taskID)：\(why)，结束 CallKit 通话改用普通播放")
                self.calls.end(taskID: taskID, why: why)
            }
        }
        #endif
        // 连接断了要把还挂着的那通"电话"收掉：后面的音频不会再来了，
        // 留一通永远不说话的通话在锁屏上是最差的结果。
        client.$status
            .sink { [weak self] status in self?.connectionChanged(to: status) }
            .store(in: &cancellables)
        // 「正在看哪个会话」跟着会话页和通话走（2026-10-05）。`@Published` 在 willSet 里
        // 发，跳一下主队列再读，读到的才是新值。
        Publishers.CombineLatest($boundSession.map { $0?.id }.removeDuplicates(), $inCall.removeDuplicates())
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _, _ in self?.updateViewing() }
            .store(in: &cancellables)
        #if os(macOS)
        NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
            .merge(with: NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification))
            .receive(on: DispatchQueue.main)
            .sink { [weak self] note in
                self?.appIsActive = note.name == NSApplication.didBecomeActiveNotification
                self?.updateViewing()
                // 打包模式：回到前台时再看一眼（登录项里被关了 / 又打开了、App 刚更新完要换新服务，§2.5 / §6.3）。
                if note.name == NSApplication.didBecomeActiveNotification, self?.hasStarted == true {
                    self?.refreshBundledServices(reason: "回到前台")
                }
            }
            .store(in: &cancellables)
        #endif
    }

    /// 连接状态变了。两件事：我按下的那次重启有没有把连接带回来；正在等
    /// 播报的时候断了没有。
    private func connectionChanged(to status: GatewayClient.Status) {
        // Mac 自己那条 WS 连着 = 网关肯定在跑。菜单栏图标靠这一条保持新鲜，
        // 不用为此 fork bash。
        //
        // 记下这条连接是在哪一代连上的：30 秒的后台巡查拿「连着」当「在跑」时，
        // 停止之前就连着、还没察觉断线的那条不算数（`GatewayConsole.epoch`）。
        if status == .connected { console.observedOwnConnection() }
        #if os(macOS)
        ownConnectionToken = status == .connected ? console.token : nil
        #endif
        // 断线了：按下去还在等的那次回执不会来了，按钮弹回最后一次听到的真值
        // （重连之后服务端会再发一帧 `auto_state`）。
        switch status {
        case .waiting, .failed, .unauthorized:
            if autoApprove.isBusy {
                autoApprove.connectionLost()
                autoApproveTimeout?.cancel()
            }
            // 本机识别是「这条连接」上谈好的（2026-10-20）：断了就作废，重连时 hello 再谈。
            gatewayCapabilities = nil
            protocolCompatibility = nil
            clientASRRequested = false
            setClientASRActive(false)
            // 英文提示是这条连接上的事：重连时 hello 再报语言，网关要提示会再发一次。
            languageSpeechNotice = nil
            // 云端语音提示同理（网关一条连接最多发一次）。
            cloudSpeechNotice = nil
            cloudSpeechNoticeDismissed = false
        case .connected, .connecting, .idle:
            break
        }
        // 「我按的那次启停，连接回来了」——横幅改回常态，闹钟撤掉，再查一遍
        // 网关的真值（`finished` 那一下是按退出码乐观写进去的，不权威）。
        if status == .connected, !console.isWaitingForReconnect {
            // 脚本还在跑就已经连上了：记下来，脚本退出时不再干等（见
            // `GatewayConsole.reconnectedWhileActing`）。
            console.reconnected()
        }
        if status == .connected, console.isWaitingForReconnect {
            console.reconnected()
            gatewayConnectBurst?.cancel()
            gatewayConnectBurst = nil
            gatewayReconnectTimeout?.cancel()
            gatewayReconnectTimeout = nil
            AppLog.info("网关重启后连接已恢复")
            Task { @MainActor [weak self] in await self?.refreshGateway() }
        }
        // 连接回来了：断线时挂的那条「通话已挂断」撤掉，不然它一直挂在会话页和
        // 列表页顶上，看着像现在还断着。只撤那一条（2026-10-19）。
        if status == .connected {
            // 新网关握手后紧跟着报能力（`capabilities` 帧）；3 秒还没报就是老网关（2026-10-20）：
            // 本机识别用不了，设置页写「网关是旧版本」，别一直挂着「等连上网关」。
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(3))
                guard let self, self.connection == .connected, self.gatewayCapabilities == nil else { return }
                AppLog.info("网关没报能力（老版本）：本机识别用不了，走火山")
                self.gatewayCapabilities = []
                #if os(iOS)
                self.pushCapabilitiesArrived([])
                #endif
            }
            #if os(iOS)
            flushPendingDeclines()
            #endif
            if DisconnectBanner.clearsOnReconnect(serverError: serverError, raised: disconnectBanner) {
                AppLog.info("连接已恢复，撤掉断线横幅：\(serverError ?? "")")
                serverError = nil
            }
            disconnectBanner = nil
        }
        #if os(iOS)
        if inCall {
            switch status {
            case .waiting, .failed, .unauthorized:
                // 网关压根还不知道这通电话（call_start 欠着 / 还在等汇报开口，2026-12-06）：
                // 不挂，连上补发；等不到开口由 `ReportHandoff` 那个闹钟收线。
                guard callStartDelivery.hangsUpOnDisconnect(awaitingReport: handoff.taskID != nil) else {
                    AppLog.info("通话里连接断了（\(status.label)），网关还不知道这通电话：不挂，等重连")
                    break
                }
                // 服务端那头的通话状态随连接一起没了，重连上来是一条全新的会话。
                // 留着一通永远不会有人应的电话在状态栏上是最差的结果。
                serverError = DisconnectBanner.callDropped
                disconnectBanner = DisconnectBanner.callDropped
                hangUpCall(why: "WS 连接断了（\(status.label)）")
            case .connected:
                if callStartSent, !callEndSent, callStartDelivery.resendOnConnect {
                    let delivered = client.send(.callStart(greet: callGreet))
                    callStartDelivery.attempted(sent: delivered)
                    AppLog.info("连上 Mac 了，补发欠着的 call_start（\(delivered ? "发出去了" : "还是没发出去")）")
                    if delivered, callMute.muted { sendMuteFrame(true) }
                }
            case .connecting, .idle:
                break
            }
        }
        #endif
        guard handoff.taskID != nil else { return }
        switch status {
        case .connected, .connecting, .idle:
            return
        case .waiting, .failed, .unauthorized:
            guard let close = handoff.connectionLost() else { return }
            finish(close)
        }
    }

    // ── 连接 ────────────────────────────────────────────

    func start() {
        // 幂等。macOS 上开第二个窗口（`open speech2agent://…` 就会）会让
        // RootView 再 onAppear 一次，而那个 @State 的 started 是**每个窗口
        // 一份**的 —— 不挡在这儿就会开出第二条 WS，服务端那边是两路会话、
        // 两个 ASR 连接。
        guard !hasStarted else {
            #if os(iOS)
            // 被推送叫醒时只起了一半（`startCore`，没有界面）：界面这会儿出来了，补上音频、本机识别、通知权限。
            if startedWithoutUI {
                startedWithoutUI = false
                AppLog.info("界面出来了：补起推送叫醒时跳过的音频、本机识别、通知权限")
                audio.start()
                prepareRecognitionIfWanted()
                alerts.requestAuthorization()
                return
            }
            #endif
            AppLog.info("已经起过了，这次 start() 跳过")
            return
        }
        hasStarted = true
        // 联调用的后门：`open Ahoy.app --args -autoOpenSession <id>`
        // 一启动就进那个会话。UserDefaults 自己会解析 `-key value` 形式的
        // 启动参数，不用自己 parse argv。
        //
        // 为什么值得留着：没有鼠标的场景（CLI 验收、将来 M6 的回拨冷启动
        // 直达会话页）都要「不点屏幕也能进会话」这条路。
        //
        // 2026-11-29（开源前）：只在 DEBUG 包里认，和 `-autoTalk` 那几个后门一样
        // （`apps/Speech2Agent/README.md`「DEBUG 启动参数」本来就是这么写的）。
        #if DEBUG
        if let target = UserDefaults.standard.string(forKey: "autoOpenSession"), !target.isEmpty {
            AppLog.info("启动参数指定会话 \(target)")
            desiredSessionID = target
        }
        #endif
        // 先连网关。音频起不来（没权限、没设备）也该能看会话列表和 transcript，
        // 而 `audio.start()` 是异步的，不会拖住这一步。
        //
        // `audio.start()` 2026-11-28 起**什么都不占**：只装观察者、问麦克风授权。
        // 服务端在用户还停在列表页时推下来的音频，由 `AudioIO.play()` 自己租播放、先进 stash
        // 再补播，不丢；麦克风按住说话才租，见 `startTalking`。
        //
        // 音频先起：`-autoOpenSession` 会让 connect() 同步走到 session_open，
        // 那条路上也要 startInput()，而它和这里共用一条串行队列 —— 反过来
        // 的话装麦克风会排在 attach(player) 前面，动的是一张还没接好的图。
        audio.start()
        // 本机识别：查支持、装中文模型（第一次要下载）、把识别器起好（2026-10-20）。
        // 不等它：连上之后才就绪的，用 `asr_mode` 帧补切。
        prepareRecognitionIfWanted()
        // 通知权限首启问一次。回拨的整条链路都指望那声铃，被拒时会话列表
        // 顶上会挂一条横幅说明（NotificationPermissionBanner）——沉默地
        // 不响是最坏的结果。
        #if DEBUG
        // `-skipNotificationPrompt YES`（仅 DEBUG）：不弹通知授权框——模拟器上没法点掉它，截图时挡着界面。
        if !UserDefaults.standard.bool(forKey: "skipNotificationPrompt") { alerts.requestAuthorization() }
        #else
        alerts.requestAuthorization()
        #endif
        #if os(macOS)
        // 打包模式：Mac 自己的地址和口令以配置文件为准（§1.3 H），连之前先同步。仓库模式什么都不做。
        syncOwnConnectionFromConfig()
        #endif
        connect()
        // 网络一变（切 Wi-Fi、打开 Tailscale——它是个 VPN 接口）就立刻重连一次，
        // 「Tailscale 没开」那张卡片的「打开之后这里自己接上」靠的就是这个。
        network.onChange = { [weak self] in self?.client.reconnectSoon(reason: "网络变化") }
        network.start()
        #if os(macOS)
        // 打包模式的首启（生成配置、注册服务）和版本检查（§3.1 / §6.3）。仓库模式什么都不做。
        refreshBundledServices(reason: "启动")
        watchGatewayInBackground()
        accessWatcher.start { [weak self] in
            guard let self else { return nil }
            return self.consoleAPI()
        }
        #endif
        #if DEBUG
        scheduleAutoAcceptIfNeeded()
        #endif
    }

    #if DEBUG
    /// 联调后门（仅 DEBUG）：`-autoAcceptReport <task_id>` = 连上之后自动接听
    /// 一条播报，等同用户在锁屏上按了绿键。
    ///
    /// **为什么需要它**：模拟器上没法用脚本点屏幕，而「接听 → 服务端念稿 →
    /// 出声」正是 M7 翻车的那条路。`simctl openurl` 那条路会被系统弹一个
    /// 「在 Speech2Agent 中打开？」的确认框挡住（要手点"打开"），CallKit 的
    /// 来电 UI 在模拟器上更是起不来（报成功一秒多就被 SpringBoard 掐掉）。
    /// 没有这个后门，这条路在本机一次都验不到——而它是这一版的核心场景。
    ///
    /// 和 `-autoOpenSession` / `-autoTalk` 同一个理由、同一种做法，
    /// Release 包里整个消失。
    private func scheduleAutoAcceptIfNeeded() {
        let task = UserDefaults.standard.string(forKey: "autoAcceptReport") ?? ""
        guard !task.isEmpty else { return }
        AppLog.info("启动参数 -autoAcceptReport \(task)：连上之后自动接听这条播报")
        Task { @MainActor [weak self] in
            // 等握手和 session_list 落定，和真人从锁屏上滑到接听的耗时差不多。
            try? await Task.sleep(for: .seconds(2))
            self?.acceptReport(taskID: task)
        }
    }
    #endif

    func connect() {
        // 演示模式里对面是手机里的脚本，不连任何 Mac。
        guard !demoActive else { return }
        guard !settings.gatewayURL.isEmpty else {
            // 还没配对（iOS 首启）。不是错误，状态卡片会说「还没和 Mac 配对」。
            AppLog.info("没有网关地址，先不连")
            return
        }
        // 连之前要有这一版的同意（iOS，`AIConsent`）：没有就不开连接，弹同意页。
        // **所有开连接的路都从这里过**（启动、手填保存、重试、被推送叫醒）。
        guard connectionAllowed else {
            AppLog.info("还没同意把内容交给 Mac 上的 agent 和 AI 服务（同意页第 \(AIConsent.currentVersion) 版），先不连")
            if consentRequest == nil { consentRequest = .existing(gatewayURL: settings.gatewayURL) }
            return
        }
        guard let url = settings.url else {
            AppLog.error("网关地址不合法：\(LogPrivacy.address(settings.gatewayURL))")
            return
        }
        client.lastWorkedRoute = settings.lastRoute
        client.connect(url: url, token: settings.token, iroh: settings.irohPeer)
    }

    /// 设置改了 / 刚配好对：起过了就按新设置重连，没起过就起。
    ///
    /// 两条路合成一个口子，是因为「有没有起过」只有这里说得准——`RootView`
    /// 自己那个 `started` 是视图状态，扫码配对可以绕过它先把 App 起起来。
    func startOrReconnect() {
        if hasStarted { connect() } else { start() }
    }

    // ── 配对（iOS，2026-09-24）──────────────────────────

    // ── 连接前的同意（iOS，2026-12-09，`AIConsent`）──────────

    /// 现在能不能开到 Mac 的连接（也管能不能去推送中继登记）。Mac App 永远能。
    var connectionAllowed: Bool {
        AIConsent.allowsConnection(stored: aiConsent, demo: demoActive)
    }

    /// 已经有地址、但还没同意：列表页那张卡片据此写「连接前需要你确认」。
    var consentMissing: Bool {
        AIConsent.requiredOnThisPlatform && AIConsent.needsConsent(stored: aiConsent)
    }

    /// 同意页上点了「同意并连接」。
    func agreeToConsent(_ request: ConsentRequest) {
        consentRequest = nil
        // 演示里扫了真的配对码：先退出演示，再连真的。
        if demoActive { exitDemo() }
        aiConsent = AIConsent.grant(in: .standard)
        AppLog.info("已同意（第 \(AIConsent.currentVersion) 版）")
        switch request {
        case .pairing(let link):
            confirmPairing(link)
        case .existing:
            startOrReconnect()
        }
        #if os(iOS)
        applyPushPolicy(why: "同意了")
        #endif
    }

    /// 同意页上点了「取消」：不连，地址原样留着（列表页有「查看并同意」把这一页叫回来）。
    func declineConsent() {
        consentRequest = nil
        AppLog.info("没同意，先不连")
    }

    /// 把同意页叫回来（列表页卡片上的按钮）。
    func reviewConsent() {
        guard !settings.gatewayURL.isEmpty else { return }
        consentRequest = .existing(gatewayURL: settings.gatewayURL)
    }

    /// 设置页「撤回同意」：断开、删掉同意记录、不再去推送中继登记。**配对不删**（地址和密钥留着），
    /// 再点一次「同意并连接」就接着用。
    func withdrawConsent() {
        guard aiConsent != nil else { return }
        #if os(iOS)
        pushPairingChanged(why: "撤回同意")
        #endif
        client.disconnect()
        AIConsent.withdraw(in: .standard)
        aiConsent = nil
        AppLog.info("已撤回同意，已断开")
        #if os(iOS)
        applyPushPolicy(why: "撤回同意")
        #endif
    }

    /// 同意页上点了「同意并连接」（扫码那条路，经 `agreeToConsent`）。
    func confirmPairing(_ link: PairingLink) {
        consentRequest = nil
        #if os(iOS)
        if link.gatewayURL != settings.gatewayURL || link.token != settings.token {
            pushPairingChanged(why: "换了一台 Mac")
        }
        #endif
        settings.gatewayURL = link.gatewayURL
        settings.token = link.token
        // 远程连接（2026-10-30）：新码里有就换上，没有就清掉——老 Mac 出的码不该留着上一台的 id。
        settings.irohID = link.irohID ?? ""
        settings.irohRelay = link.relayURL ?? ""
        // 换了一台 Mac / 换了中继：上次哪条路通的记录作废，从直连开始试。
        settings.lastRoute = nil
        settings.configured = true
        let remote = link.irohID.map { "，远程 id \(IrohEndpointID.short($0))" } ?? "，码里没有远程"
        AppLog.info("已配对 \(LogPrivacy.address(link.host)):\(link.port)（token 不记）\(remote)")
        startOrReconnect()
    }

    func cancelPairing() {
        consentRequest = nil
        AppLog.info("用户取消了配对")
    }

    /// 设置页「取消配对」：忘掉地址和 token，断开。
    func unpair() {
        #if os(iOS)
        pushPairingChanged(why: "取消配对")
        #endif
        client.disconnect()
        settings.gatewayURL = ""
        settings.token = ""
        settings.irohID = ""
        settings.irohRelay = ""
        settings.lastRoute = nil
        settings.configured = false
        AppLog.info("已取消配对")
    }

    /// 状态卡片的「立即重试」：手动的，token 不对时也试（用户可能刚在 Mac 上
    /// 把 token 改回来了）。
    func retryConnection() {
        guard hasStarted else { start(); return }
        guard !client.isOpen else {
            AppLog.info("连接还在，不用重试")
            return
        }
        AppLog.info("用户点了立即重试")
        connect()
    }

    // ── Mac 网关控制台（2026-09-16）─────────────────────

    /// 查一遍网关的真实状态。菜单栏面板开着时每几秒调一次，按完启停也调一次。
    func refreshGateway() async {
        #if os(macOS)
        // 「网关活不活」**必须独立查**，不能拿 `connection` 顶替：那个字段
        // 只证明握手成功过一次，网关崩了之后它要滞后十几秒才翻脸。只看
        // `gatewayctl.sh status ws` 的退出码，不碰它打印的中文。
        await queryGatewayStatus(reason: "刷新")
        taskServerProbe = await probeTaskServer()
        // 打包模式：顺带看一眼任务端口是不是被别人占了（几秒内看过就不再看；仓库模式第一行就返回）。
        if serviceHome.mode == .bundled {
            Task { @MainActor [weak self] in await self?.checkTaskPort(reason: "刷新") }
        }
        // 打包模式：任务服务等着更新、任务刚做完了，现在换新（§6.3；仓库模式 `pendingTaskServerUpdate` 恒为 nil）。
        if pendingTaskServerUpdate != nil, TaskServerRestart.confirmation(for: taskServerProbe) == nil {
            Task { @MainActor [weak self] in await self?.checkServiceVersions(reason: "任务做完了") }
        }
        #endif
        // 「谁连着」只有网关自己知道，走已经在那儿的这条 WS 问一帧。
        //
        // 连接不在就别问：`send` 会记一行警告，而面板开着时每几秒一次会把
        // 日志刷成一片。而且这时候「几个客户端连着」本来就无从谈起——上一份
        // 快照要清掉，不然网关已经停了，面板还理直气壮地显示「2 个客户端连着」。
        if client.isOpen {
            client.send(.status)
        } else {
            gatewayStatus = nil
        }
        #if os(macOS)
        // 网关在跑、自己却躺在退避里（网关是从终端 / launchd 起来的，没人喊
        // 过 reconnectNow）：催一下，别让控制台干等最长 30 秒。
        if console.shouldKick(link: ConsoleLink.from(connection)) {
            client.reconnectNow(reason: "网关在跑，Mac 这条还在退避里", quiet: true)
        }
        #endif
    }

    /// 菜单栏上那三个按钮。
    ///
    /// **这是「我没在用」的表达方式**：网关由 launchd 常驻，关窗口、甚至退出
    /// App 都不影响它接电话；要它真的闭嘴，就是按这里的停止——把原来那个
    /// 隐性的常驻变成一次显式决定。
    func controlGateway(_ action: GatewayConsole.Action) {
        #if os(macOS)
        guard console.begin(action) else {
            AppLog.info("网关\(action.label)：上一个动作还没跑完，这一下忽略")
            return
        }
        AppLog.info("控制台：\(action.label)网关")
        Task { @MainActor [weak self] in
            guard let self else { return }
            let outcome = await self.serviceHome.perform(ServiceAction(action), .gateway)
            let tail = outcome.output.trimmingCharacters(in: .whitespacesAndNewlines)
            AppLog.info("gatewayctl \(action.rawValue) ws 退出码 \(outcome.exitCode)：\(tail)")
            let lastLine = tail.split(separator: "\n").last.map(String.init)
            self.console.finished(exitCode: outcome.exitCode, detail: lastLine,
                                  mode: self.serviceHome.mode, serviceDetail: outcome.detail)
            if self.pendingOwnReconnect {
                // 设置刚改了 Mac 自己的地址 / 口令：网关已经按新设置重启，现在换上新的（WP10）。
                self.pendingOwnReconnect = false
                self.connect()
            }
            self.armGatewayReconnectTimeout()
            if self.console.isConfirmingStop {
                // 停止退 0 了：开关继续转「正在关…」，直到一次脚本退出之后才发出的
                // 查询说「没在跑」（见 `GatewayConsole.confirmingStop`）。
                self.confirmGatewayStopped()
                return
            }
            if self.console.isWaitingForReconnect {
                // 刚打开：别让自己那条 WS 还躺在退避里等（最长 30 秒）。
                // **不能只催一次**：脚本退 0 时 Python 进程多半还没绑上端口，
                // 那一次必然被拒，被拒之后退避又翻上去——上一版就是这样没生效。
                // 每 0.5 秒催一次，直到真连上（网关真开始监听了）。
                self.reconnectUntilGatewayListens(reason: "网关已\(action.label)")
            }
            await self.refreshGateway()
        }
        #endif
    }

    /// 「…」菜单里的「重启任务服务」（2026-09-28 晚）：`gatewayctl.sh restart task`，
    /// 即 `launchctl kickstart -k gui/<uid>/com.speech2agent.taskserver`。
    ///
    /// 拉了新代码之后常驻的 task-server 不会自己换新（真机上按住打断一路 404
    /// 就是这么来的），这是用户自己让新代码生效的那个按钮。有任务在跑时要不要
    /// 先确认，由界面看 `TaskServerRestart.confirmation(for:)` 决定。
    func restartTaskServer() {
        #if os(macOS)
        guard !taskServerRestarting else {
            AppLog.info("重启任务服务：上一次还没跑完，这一下忽略")
            return
        }
        taskServerRestarting = true
        taskServerRestartNote = nil
        taskServerRestartProblem = nil
        AppLog.info("控制台：重启任务服务（此刻未完成任务 \(taskServerProbe?.active ?? 0) 个）")
        Task { @MainActor [weak self] in
            guard let self else { return }
            let outcome = await self.serviceHome.perform(.restart, .taskServer)
            let tail = outcome.output.trimmingCharacters(in: .whitespacesAndNewlines)
            AppLog.info("gatewayctl restart task 退出码 \(outcome.exitCode)：\(tail)")
            // uvicorn 起来、绑上 8091 要一两秒；等一下再查，免得刚重启完就显示「异常」。
            if outcome.exitCode == 0 {
                try? await Task.sleep(for: .seconds(2))
            }
            self.taskServerRestarting = false
            self.taskServerRestartNote = TaskServerRestart.outcome(exitCode: outcome.exitCode)
            self.taskServerRestartProblem = TaskServerRestart.problem(
                exitCode: outcome.exitCode, detail: tail.split(separator: "\n").last.map(String.init),
                mode: self.serviceHome.mode, serviceDetail: outcome.detail
            )
            if outcome.exitCode == 0 { self.pendingTaskServerUpdate = nil }
            await self.refreshGateway()
        }
        #endif
    }

    #if os(macOS)
    /// 跑一次 `gatewayctl.sh status ws` 交给状态机。发出去之前取 `token`：回来时
    /// 状态机已经换了一代（中途有人按了开关、脚本跑完了），这次结果就作废。
    /// 结果真把开关拨动了才记日志——面板开着时 3 秒一次，平时不吭声。
    private func queryGatewayStatus(reason: String) async {
        let token = console.token
        let before = console.switchState
        let outcome = await serviceHome.perform(.status, .gateway)
        let applied = console.observed(exitCode: outcome.exitCode, token: token)
        if !applied, token != console.token {
            AppLog.info("网关状态查询（\(reason)）回来时开关已经动过，作废（退出码 \(outcome.exitCode)）")
        } else if console.switchState != before {
            AppLog.info("网关状态查询（\(reason)）：退出码 \(outcome.exitCode)，开关 \(before) → \(console.switchState)")
        }
    }

    /// 停止之后的确认：每 `stopConfirmInterval` 秒查一次，查到「没在跑」或者
    /// 状态机自己判定「到点了还在跑 = 没关掉」为止。
    private func confirmGatewayStopped() {
        gatewayStopConfirm?.cancel()
        gatewayStopConfirm = Task { @MainActor [weak self] in
            let started = Date()
            while !Task.isCancelled, let self, self.console.isConfirmingStop {
                await self.queryGatewayStatus(reason: "确认停止")
                guard self.console.isConfirmingStop else { break }
                // 状态机按 `now` 判超时；万一查询一直没回来，这里也别无限转圈。
                if Date().timeIntervalSince(started) > GatewayConsole.stopConfirmSeconds + 5 {
                    AppLog.warn("确认停止：查了 \(Int(GatewayConsole.stopConfirmSeconds + 5)) 秒还没结论")
                    break
                }
                try? await Task.sleep(for: .seconds(GatewayConsole.stopConfirmInterval))
            }
            guard let self else { return }
            if let failure = self.console.failure {
                AppLog.warn("停止网关没生效：\(failure.text)（\(failure.diagnostic ?? "-")）")
            } else if self.console.run == .stopped {
                AppLog.info("网关已确认停止")
            }
            await self.refreshGateway()
        }
    }

    /// 打开/重启开关之后的「连续催」：每 `connectBurstInterval` 秒喊一次
    /// `reconnectNow`，连上了或者到 `connectBurstSeconds` 就停。`reconnectNow`
    /// 自己是幂等的（正在握手就不动），所以催得勤也不会叠出两条连接。
    private func reconnectUntilGatewayListens(reason: String) {
        gatewayConnectBurst?.cancel()
        gatewayConnectBurst = Task { @MainActor [weak self] in
            let started = Date()
            var tries = 0
            while !Task.isCancelled, let self,
                  Date().timeIntervalSince(started) < GatewayConsole.connectBurstSeconds {
                if self.connection == .connected { return }
                self.client.reconnectNow(reason: reason, quiet: tries > 0)
                tries += 1
                try? await Task.sleep(for: .seconds(GatewayConsole.connectBurstInterval))
            }
            if let self, self.connection != .connected, !Task.isCancelled {
                AppLog.warn("\(reason)：催了 \(tries) 次（\(Int(GatewayConsole.connectBurstSeconds)) 秒）还没连上，交回正常退避")
            }
        }
    }
    #endif

    #if os(macOS)
    /// 面板关着时菜单栏图标也要跟着开关走。**只在自己那条 WS 断着时**每 30 秒
    /// 跑一次 `gatewayctl.sh status ws`，区分「关了」和「崩了/正在起」；连着的
    /// 时候不用查（连着 = 在跑，见 `connectionChanged`）。
    private func watchGatewayInBackground() {
        gatewayWatch?.cancel()
        gatewayWatch = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                if self.connection == .connected, let token = self.ownConnectionToken {
                    self.console.observedOwnConnection(token: token)
                } else {
                    await self.queryGatewayStatus(reason: "后台巡查")
                }
                // 打包模式：上次有服务该换新没换成（`versionRecheckPending`），补查。先问一帧「谁连着」，
                // 「手机还在不在会话里」才是新的（回帧在下面检查的几次 await 之间就到了）。
                if self.versionRecheckPending {
                    if self.client.isOpen { self.client.send(.status) }
                    await self.checkServiceVersions(reason: "补查")
                }
                try? await Task.sleep(nanoseconds: 30_000_000_000)
            }
        }
    }

    /// 控制台「AI 接口」那一页直连 task-server 用（2026-11-05）。
    func taskServerBaseURL() -> String { taskServerURL() }

    #if os(macOS)
    /// 控制台「允许的文件夹」和访问申请直连 task-server 用（要 `X-Console-Token`，见 `ConsoleAPI`）。
    /// 口令文件每个请求现问 `ServiceHome`（`TASK_DB_PATH` 改了跟得上）。
    func consoleAPI() -> ConsoleAPI {
        let home = serviceHome
        return ConsoleAPI(
            baseURL: taskServerURL(), tokenFile: { home.consoleTokenFile() }, mode: home.mode,
            // 只在任务服务不认口令时才问一次（`ConsoleRejection`）：只读的状态查询，不启停任何东西。
            ownServiceRunning: { [weak self] in
                let outcome = await home.perform(.status, .taskServer)
                if outcome.exitCode == ConsoleProblem.scriptNotRunExitCode { return nil }
                if outcome.exitCode != 0 {
                    // 被拒、自己这份又没在跑：多半是端口被别人占了。打包模式会自己换端口（`TaskPortRepair`）。
                    Task { @MainActor [weak self] in await self?.checkTaskPort(reason: "本机管理接口被拒", force: true) }
                }
                return outcome.exitCode == 0
            }
        )
    }
    #endif

    /// 后台服务的家（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1）：配置、数据目录、日志、
    /// 本机口令、启停服务都经它。「仓库路径」或模式覆盖变了就重建（建一个很便宜，不碰文件）。
    var serviceHome: any ServiceHome {
        serviceHomes.home(repoRoot: settings.repoRoot, override: ServiceHomes.modeOverride())
    }

    private func taskServerURL() -> String {
        serviceHomes.taskServerURL(of: serviceHome)
    }

    #if os(macOS)
    /// 设置文件刚改过 `TASK_SERVER_URL`（「高级设置…」改了端口，WP10）：缓存作废，下次现读。
    func invalidateTaskServerURLCache() {
        serviceHomes.invalidateTaskServerURL()
    }

    /// 选了「继续用仓库模式」/ 切回之前的安装：打包模式那份结论作废（清单不再出现）。
    func clearBundledSetup() {
        bundledSetup = nil
        pendingTaskServerUpdate = nil
        setupLive = nil
    }
    #endif

    /// 「显示配对码」按下去：看网卡（连着 tailnet 才问 Tailscale）、读 `.env`，决定出不出码。
    /// 日志里只记结论和主机名，**不记 token**。
    func pairingOffer() async -> (PairingOffer, IrohRemote) {
        let (offer, iroh) = await PairingSource.offer(home: serviceHome, appToken: settings.token)
        irohRemote = iroh
        switch offer {
        case .ready(let link, let notes):
            let remote = link.irohID.map { "，远程 id \(IrohEndpointID.short($0))\(link.relayURL == nil ? "" : "（自建中继）")" } ?? "，不带远程"
            AppLog.info("显示配对码：\(LogPrivacy.address(link.host)):\(link.port)（token 不记）\(remote)，提醒 \(notes.count) 条")
        case .blocked(let title, _):
            AppLog.info("配对码不出：\(title)")
        }
        return (offer, iroh)
    }

    // ── 远程服务（iroh 桥，2026-10-30）──────────────────────

    /// 现查一次远程服务的状态（读状态文件，微秒级）。「…」菜单打开、按完启停、改完中继时调。
    func refreshIrohRemote() {
        let home = serviceHome
        irohRemote = PairingSource.irohRemote(statusFile: home.layout.irohStatusFile)
        irohRelayConfigured = PairingSource.configuredRelay(home: home)
    }

    /// 「…」菜单里的「启动 / 停止远程服务」：`gatewayctl.sh start|stop iroh`。
    func controlIroh(_ action: GatewayConsole.Action) {
        guard !irohBusy else { return }
        irohBusy = true
        irohProblem = nil
        AppLog.info("控制台：远程服务 \(action.rawValue)")
        Task { @MainActor [weak self] in
            guard let self else { return }
            let outcome = await self.serviceHome.perform(ServiceAction(action), .remote)
            let tail = outcome.output.trimmingCharacters(in: .whitespacesAndNewlines)
            AppLog.info("gatewayctl \(action.rawValue) iroh 退出码 \(outcome.exitCode)：\(tail)")
            if outcome.exitCode != 0 {
                self.irohProblem = ConsoleProblem.scriptFailed(
                    plain: action.remoteFailedPlain,
                    exitText: action.remoteFailedText(exitCode: outcome.exitCode),
                    exitCode: outcome.exitCode,
                    detail: tail.split(separator: "\n").last.map(String.init),
                    log: .remote,
                    mode: self.serviceHome.mode,
                    serviceDetail: outcome.detail
                )
            } else if action != .stop {
                // 上线（拿到中继）要 1–4 秒：等一下再读状态，免得刚启动就显示「正在上线」。
                try? await Task.sleep(for: .seconds(4))
            }
            self.irohBusy = false
            self.refreshIrohRemote()
        }
    }

    /// 「中转地址」保存：写 `.env` 里的 `IROH_RELAY_URL`（只这一行），远程服务在跑就重启它
    /// 让它重读。返回给人看的那句话（成功也说一句：要重扫配对码）。
    func saveRelay(_ raw: String) async -> (ok: Bool, message: String) {
        switch PairingSource.writeRelay(raw, home: serviceHome) {
        case .failure(let why):
            AppLog.warn("中转地址没存：\(why.message)")
            return (false, why.message(serviceHome.mode))
        case .success(let value):
            AppLog.info("中转地址已写入 .env：\(value.isEmpty ? "公共中继" : RelayAddress.host(of: value))")
            // 改过配置：打包模式里 Mac 自己的地址 / 口令跟着配置文件走（§1.3 H；中转地址不影响它们，同步是空操作）。
            if syncOwnConnectionFromConfig() { connect() }
            refreshIrohRemote()
            var message = String(localized: "已保存。改完要用手机重新扫一次配对码。")
            // 只在它跑着时重启；没在跑就不偷偷打开它，下次启动自然读新值。
            let running: Bool
            switch PairingSource.irohRemote(statusFile: serviceHome.layout.irohStatusFile) {
            case .starting, .online: running = true
            case .absent, .down: running = false
            }
            if running {
                irohBusy = true
                let outcome = await serviceHome.perform(.restart, .remote)
                AppLog.info("gatewayctl restart iroh 退出码 \(outcome.exitCode)")
                if outcome.exitCode == 0 {
                    try? await Task.sleep(for: .seconds(4))
                } else {
                    // 退出码进日志（上面那行），不进界面（2026-11-30）。
                    message = String(localized: "已保存，但远程服务没能重启，在「…」菜单里停止再启动一次。")
                }
                irohBusy = false
                refreshIrohRemote()
            }
            return (true, message)
        }
    }
    #endif

    /// 「按完启动/重启，等自己那条 WS 连回来」的兜底闹钟。
    ///
    /// 没有它的话，连接要是再也回不来（地址改了、token 不对、网关起来就崩），
    /// 横幅会永远停在「正在重新连接…」——一个永远不结束的进度条比一条错误
    /// 消息还糟。
    private func armGatewayReconnectTimeout() {
        gatewayReconnectTimeout?.cancel()
        gatewayReconnectTimeout = nil
        guard console.isWaitingForReconnect else { return }
        gatewayReconnectTimeout = Task { @MainActor [weak self] in
            // 30 秒是照着 `GatewayClient` 的退避封顶给的：比它短的话，会在
            // 一次**正常**的退避等待中间误报「没连回来」。
            try? await Task.sleep(nanoseconds: 30_000_000_000)
            guard let self, !Task.isCancelled else { return }
            // 打包模式：先看是不是网关的端口被别人占着（自己这份起不来，连上的是别人的网关）。是的话照实说，
            // 别叫人去「检查设置页的地址和 token」。**不自动换**：这个端口在配对码里。
            var portTaken: Int?
            #if os(macOS)
            if let home = self.serviceHome as? BundledServiceHome {
                portTaken = await home.portConflict(.gateway)
                guard !Task.isCancelled else { return }
            }
            #endif
            self.console.gaveUpWaiting(serviceDetail: portTaken.map { .portTaken($0) })
            AppLog.warn("网关启停后 30 秒没能重连上" + (portTaken.map { "：端口 \($0) 被别的进程占着，自己这份网关没在跑" } ?? ""))
            await self.refreshGateway()
        }
    }

    /// App 回到前台时调一次。见 `micAuthStatus` 上的注释：这是它唯一会变的
    /// 时机，用户去系统设置里点了开关之后要回到这个 App 才看得出来。
    func refreshMicAuthStatus() {
        micAuthStatus = AudioIO.microphoneAuthorization
    }

    /// 回到前台：把权限状态和整条音频链路一起复查。
    ///
    /// **为什么音频也要在这里捅一下**：后台待过之后会话可能被系统收走、引擎
    /// 可能被停掉，而 iOS 不保证一定给你一条 interruption 通知。回前台是唯一
    /// 一个「用户马上要用它了」的确定时机，`resumeForeground()` 里全是幂等
    /// 操作，多调不亏。
    func enterForeground() {
        refreshMicAuthStatus()
        // 采集状态也对一次表。回调只在「变化时」响，而 App 待在后台期间
        // 音频图可能被系统收拾过又自己恢复了，回前台这一刻直接读真值最稳。
        captureAlive = audio.isCapturing
        alerts.refreshAuthorization()
        audio.resumeForeground()
        // 「打开 App 就连上」的关键：没有这一下，用户打开 App 可能恰好撞上
        // 一段 30 秒的后台退避。幂等——连着就不动。
        if hasStarted { client.reconnectSoon(reason: "回到前台") }
    }

    /// 连上（或重连上）之后：如果已经在某个会话里，带 after_seq 重新绑一次。
    ///
    /// 不带 after_seq 重绑的话服务端会把整段 transcript 重推一遍 ——
    /// 一个跑久了的会话有上千行，屏上会看到全部内容重来一次。
    private func resumeAfterConnect() {
        // 网关那头是一条新连接：「正在看哪个会话」要重新说一次。
        receipts.connectionReset()
        updateViewing()
        // 老网关不认这一帧，不回——选择器就不出来，新会话照旧用默认那家。
        client.send(.providersFetch)
        guard let sessionID = desiredSessionID else { return }
        // after_seq 头一次连是 0（整段拉下来），重连时是手上的最大 seq
        // （只补漏掉的那几条）。
        AppLog.info("绑定会话 \(sessionID)，after_seq=\(lastSeq)")
        // 重连、以及 `-autoOpenSession` 冷启动直达会话，都从这里进会话页。
        // （2026-11-28：不再在这里预装麦克风——进会话页不占麦克风，按住说话才申请。）
        let isNew = sessionID == "new"
        client.send(.sessionOpen(sessionID: sessionID, afterSeq: lastSeq, workdir: desiredWorkdir,
                                 provider: isNew ? desiredProvider : nil,
                                 model: isNew ? desiredModel : nil, effort: isNew ? desiredEffort : nil,
                                 projectID: isNew ? desiredProjectID : nil))
    }

    /// 问一次新建会话页能选哪几家 AI 接口（2026-11-05）。连上时问一次、打开「新会话」时再问一次
    /// （Mac 上刚填了 Key 的话，手机这边立刻看得到）。没连上就不问，`providerMenu` 留着上一份。
    func requestProviders() {
        guard client.isOpen else { return }
        client.send(.providersFetch)
    }

    /// 问一次这家有哪些模型（2026-11-14）。新建会话页换了 AI、会话页胶囊出来时问。
    /// 过 `modelFetchGate`：正在问的不重问，10 分钟内问到过的不再问（新建会话页点「+」时
    /// `force`，Mac 上可能刚改了默认模型）。
    func requestModels(provider: String, force: Bool = false) {
        guard client.isOpen, !provider.isEmpty,
              modelFetchGate.shouldSend(provider: provider, now: ProcessInfo.processInfo.systemUptime, force: force)
        else { return }
        client.send(.modelsFetch(provider: provider))
    }

    /// 会话里换模型 / 强度（2026-11-14）。**整份**：nil = 回到默认。正在跑的那一轮不受影响。
    func changeModel(sessionID: String, model: String?, effort: String?) {
        guard connection == .connected, client.send(.sessionModel(sessionID: sessionID, model: model, effort: effort)) else {
            showModelNotice(String(localized: "没连上 Mac，换不了"))
            return
        }
        AppLog.info("会话 \(sessionID) 换模型 / 强度：\(model ?? "默认") / \(effort ?? "默认")")
    }

    private func showModelNotice(_ text: String) {
        modelNotice = text
        modelNoticeTimer?.cancel()
        modelNoticeTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(4))
            guard !Task.isCancelled else { return }
            self?.modelNotice = nil
        }
    }

    // ── 进出会话 ────────────────────────────────────────

    func open(sessionID: String) {
        enterSession(id: sessionID, workdir: nil, resetTranscript: true)
    }

    /// 新建会话。`workdir` 留空 = 服务端自己选（它的当前项目目录）。
    /// `provider`（2026-11-05）：钉哪家 AI 接口；nil = 服务端的默认那家。
    /// `model` / `effort`（2026-11-14）：选的模型和强度；nil = 那家的默认。
    /// `projectID`（2026-11-28，选项目）：选的项目，优先于 `workdir`。手输的路径**原样发**——
    /// `~` 是那台 Mac 的主目录，由服务端展开，手机不再自己展开。
    func openNew(workdir: String, projectID: String? = nil, provider: String? = nil, model: String? = nil,
                 effort: String? = nil) {
        let dir = workdir.trimmingCharacters(in: .whitespaces)
        enterSession(id: "new", workdir: dir.isEmpty ? nil : dir,
                     resetTranscript: true, provider: provider, model: model, effort: effort, projectID: projectID)
    }

    private func enterSession(id: String, workdir: String?, resetTranscript: Bool, provider: String? = nil,
                              model: String? = nil, effort: String? = nil, projectID: String? = nil) {
        if resetTranscript {
            items.removeAll()
            renderer.reset()
            lastSeq = 0
            shownTaskIDs = []
            shown.removeAll()
            asrPartial = ""; asrFinal = ""; agentSay = ""
        }
        desiredSessionID = id
        desiredWorkdir = workdir
        desiredProvider = id == "new" ? provider : nil
        desiredModel = id == "new" ? model : nil
        desiredEffort = id == "new" ? effort : nil
        desiredProjectID = id == "new" ? projectID : nil
        projectStore.mutate { $0.denial = nil }
        // （2026-11-28：以前这里先 `audio.startInput()` 预装麦克风 tap，进会话页就橙点常亮；
        // 现在进会话页不占麦克风，按住说话才申请，见 `startTalking`。）
        client.send(.sessionOpen(sessionID: id, afterSeq: lastSeq, workdir: workdir, provider: desiredProvider,
                                 model: desiredModel, effort: desiredEffort, projectID: desiredProjectID))
    }

    // ── 选项目（2026-11-28）──

    /// 问一次项目列表。`refresh` = 强制重扫（下拉刷新）。老网关不认，不问。
    func requestProjects(refresh: Bool = false) {
        guard client.isOpen, projectStore.state.supported != false else { return }
        client.send(.projectsFetch(refresh: refresh))
    }

    /// 打开新会话页：选上默认（上次用的）、拉一份新的列表。
    func prepareProjectPicker() {
        projectStore.mutate { $0.prepareForNewSession() }
        requestProjects()
    }

    func toggleProjectFavorite(id: String, on: Bool) {
        projectStore.mutate { $0.setFavoriteLocally(id, on: on) }
        client.send(.projectFavorite(id: id, on: on))
    }

    /// 「申请在 Mac 上允许」。手机只能申请；批不批在 Mac 上点。
    func requestProjectAccess(id: String) {
        guard client.isOpen else {
            projectStore.mutate { state in
                _ = state.access.begin(projectID: id)
                state.access.fail(String(localized: "没连上 Mac，连上之后再申请"))
            }
            return
        }
        var begun = false
        projectStore.mutate { begun = $0.access.begin(projectID: id) }
        guard begun else { return }
        AppLog.info("申请在 Mac 上允许一个项目")
        client.send(.projectAccessRequest(id: id, path: nil))
    }

    /// 建会话被拒之后申请到了：自动再发一次 `session_open`（还停在「新会话」上才发）。
    private func retryNewSessionIfPending() {
        guard desiredSessionID == "new" else { return }
        AppLog.info("申请通过，重新建会话")
        client.send(.sessionOpen(sessionID: "new", afterSeq: lastSeq, workdir: desiredWorkdir,
                                 provider: desiredProvider, model: desiredModel, effort: desiredEffort,
                                 projectID: desiredProjectID))
    }

    private func handle(projects list: ProjectList) {
        projectStore.mutate { $0.receive(list: list) }
        AppLog.info("项目列表：\(list.items.count) 个")
    }

    private func handle(projectAccess access: ProjectAccess) {
        let retry = projectStore.state.denial?.projectID == access.projectID
        projectStore.mutate { $0.receive(access: access) }
        AppLog.info("申请结果：\(access.state?.rawValue ?? "?")")
        if retry, case .granted = projectStore.state.access.phase { retryNewSessionIfPending() }
    }

    private func handle(projectError error: ProjectError) {
        projectStore.mutate { $0.receive(error: error) }
        AppLog.warn("目录没过：\(error.code)")
        // 列表过期了（服务端不认这个 id）：重拉一份。
        if error.code == ProjectError.unknownProject { requestProjects(refresh: true) }
    }

    /// 退出会话页。**不断连接**：连接是 App 级的，断了就收不到别的会话的
    /// 状态变化，列表页会停在过期的快照上。（通话中回到列表要挂断，那一下由列表页的
    /// 导航状态判，见 `SessionPageExit` / `leftSessionPageInCall`。）
    /// 全屏 diff 页要完整 diff（2026-10-02）。取过的不再取；没连上就直接说。
    ///
    /// 回帧（`diff`）落进 `diffLoads`，全屏页盯着它。15 秒还没回来就算失败——
    /// 不然断线时那一页会一直转圈。
    func loadDiff(_ diffID: String, sessionID: String?) {
        if case .loaded = diffLoads[diffID] { return }
        guard connection == .connected else {
            diffLoads[diffID] = .failed(String(localized: "没连上 Mac，连上之后再点一次"))
            return
        }
        diffLoads[diffID] = .loading
        client.send(.diffFetch(diffID: diffID, sessionID: sessionID ?? boundSession?.id))
        Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 15_000_000_000)
            guard let self, self.diffLoads[diffID] == .loading else { return }
            self.diffLoads[diffID] = .failed(String(localized: "等了 15 秒没取到，稍后再试"))
        }
    }

    func leaveSession() {
        stopTalking()
        liveCaption.drop()
        logASRLatencySummary(when: "退出会话页")
        logTTSLatencySummary(when: "退出会话页")
        // 告诉服务端别再推这个会话的 transcript（M5）。不发这一帧的话，
        // 它照推不误、我们收到再丢掉 —— 一个跑得正欢的会话每秒十几条。
        if boundSession != nil {
            client.send(.sessionClose)
        }
        boundSession = nil
        desiredSessionID = nil
        desiredWorkdir = nil
        desiredProvider = nil
        desiredModel = nil
        desiredEffort = nil
        desiredProjectID = nil
        projectStore.mutate { $0.denial = nil }
        modelNotice = nil
        // 托盘只在会话页上有意义；待发的图还在服务端挂着，回来时 `image_pending` 会再带回来。
        tray.bind(nil)
        uploadsInFlight.removeAll()
        images.trimMemory()
    }

    // ── 发图片（2026-11-01）─────────────────────────────

    /// 挑好的图（相册 / 拖进来 / 粘贴的原始字节，HEIC、PNG 都行）：本机处理完立刻传。
    ///
    /// 处理（解码、缩放、转 JPEG、去元数据）放后台；每张一处理完就传，不等别的。超过托盘
    /// 剩余格数的那几张不要（相册选择器本来就限了张数，拖拽 / 粘贴靠这里挡）。
    func addImages(_ items: [Data]) {
        guard let sessionID = boundSession?.id else { return }
        guard imagesSupported else {
            showTrayNotice(String(localized: "Mac 上的网关版本旧，不认图片：在 Mac 控制台重启一下网关"))
            return
        }
        let room = tray.remaining
        if items.count > room { showTrayNotice(String(localized: "一次最多带 \(PendingTray.limit) 张图")) }
        for raw in items.prefix(room) {
            Task.detached(priority: .userInitiated) { [weak self] in
                let result: Result<ImagePrep.Prepared, ImagePrep.Failure>
                do { result = .success(try ImagePrep.prepare(raw)) } catch let failure as ImagePrep.Failure {
                    result = .failure(failure)
                } catch { result = .failure(.unreadable) }
                let b64 = (try? result.get()).map { ($0.full.base64EncodedString(), $0.thumb.base64EncodedString()) }
                await MainActor.run { self?.upload(result, base64: b64, sessionID: sessionID) }
            }
        }
    }

    private func upload(_ result: Result<ImagePrep.Prepared, ImagePrep.Failure>, base64: (String, String)?,
                        sessionID: String) {
        guard boundSession?.id == sessionID else { return }  // 处理期间离开了会话页
        let prepared: ImagePrep.Prepared
        switch result {
        case .failure(let failure):
            AppLog.warn("图片处理失败：\(failure.message)")
            showTrayNotice(failure.message)
            return
        case .success(let value):
            prepared = value
        }
        guard let base64 else { return }
        let uploadID = "up-" + UUID().uuidString.prefix(8).lowercased()
        let now = ProcessInfo.processInfo.systemUptime
        guard tray.beginUpload(uploadID: uploadID, width: prepared.width, height: prepared.height,
                               thumb: prepared.thumb, now: now)
        else {
            trayNoticeChanged()
            return
        }
        // 日志只有尺寸和字节数，没有内容。
        AppLog.info("传图片 \(uploadID)：\(prepared.width)×\(prepared.height)，\(prepared.full.count / 1024) KB（缩略图 \(prepared.thumb.count / 1024) KB）")
        let sent = client.send(.imageUpload(
            uploadID: uploadID, sessionID: sessionID, data: base64.0, thumb: base64.1,
            width: prepared.width, height: prepared.height
        ))
        guard sent else {
            tray.fail(uploadID: uploadID, message: String(localized: "没连上 Mac，图片没传出去"))
            trayNoticeChanged()
            return
        }
        uploadsInFlight[uploadID] = prepared
        scheduleTrayExpiry()
    }

    /// 托盘上点 ✕。
    func removeTrayImage(_ entryID: String) {
        guard let sessionID = boundSession?.id else { return }
        uploadsInFlight[entryID] = nil
        if let imageID = tray.remove(entryID: entryID) {
            AppLog.info("删掉待发图片 \(imageID)")
            client.send(.imageDiscard(sessionID: sessionID, imageID: imageID))
        }
    }

    private func handleImageAck(uploadID: String, sessionID: String, ok: Bool, image: ImageRef?, message: String?) {
        let prepared = uploadsInFlight.removeValue(forKey: uploadID)
        guard ok, let image else {
            AppLog.warn("图片 \(uploadID) 没传上去：\(message ?? "")")
            tray.fail(uploadID: uploadID, message: message ?? String(localized: "图片没传上去"))
            trayNoticeChanged()
            return
        }
        AppLog.info("图片 \(uploadID) 已挂到会话上待发：\(image.id)")
        if let prepared, !sessionID.isEmpty {
            images.seed(sessionID: sessionID, imageID: image.id, thumb: prepared.thumb, full: prepared.full)
        }
        tray.ack(uploadID: uploadID, image: image)
    }

    private func showTrayNotice(_ message: String) {
        tray.notice = message
        trayNoticeChanged()
    }

    /// 托盘那句提示挂几秒自己消失。
    private func trayNoticeChanged() {
        trayNoticeTask?.cancel()
        guard tray.notice != nil else { return }
        trayNoticeTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(5))
            guard !Task.isCancelled else { return }
            self?.tray.notice = nil
        }
    }

    /// 传着的图隔一会儿查一次超时（连接半路断了，回执不会来了）。
    private func scheduleTrayExpiry() {
        guard trayExpiryTask == nil else { return }
        trayExpiryTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                guard let self else { return }
                let dropped = self.tray.expire(now: ProcessInfo.processInfo.systemUptime)
                if !dropped.isEmpty {
                    AppLog.warn("图片传了太久没回执，撤掉：\(dropped.joined(separator: ", "))")
                    dropped.forEach { self.uploadsInFlight[$0] = nil }
                    self.trayNoticeChanged()
                }
                if self.tray.uploadingCount == 0 { break }
            }
            self?.trayExpiryTask = nil
        }
    }

    // ── 置顶 / 归档 / 恢复（2026-10-05）──────────────────

    func togglePin(_ session: AgentSessionInfo) {
        perform(session.pinned ? .unpin : .pin, on: session.id)
    }

    /// 归档前要不要先问一句（忙着的、正在通话的要问）。
    func archiveDecision(for session: AgentSessionInfo) -> ArchiveGuard.Decision {
        ArchiveGuard.decide(
            session,
            localDecision: attentionSessions.contains(session.id),
            callSessionID: inCall ? callSessionID : nil
        )
    }

    /// 真的归档：先改本地（行立刻消失），亮撤销条。`hangUp`：先挂断这个会话的通话。
    func archive(_ session: AgentSessionInfo, stop: Bool, hangUp: Bool = false) {
        if hangUp { hangUpCall(why: "归档这个会话") }
        guard perform(.archive(stop: stop), on: session.id) else { return }
        showArchiveUndo(ArchiveUndo(
            sessionID: session.id, title: session.displayTitle, stoppedTasks: stop, shownAt: Date()
        ))
    }

    func unarchive(_ session: AgentSessionInfo) {
        perform(.unarchive, on: session.id)
    }

    /// 撤销条上的「撤销」。
    func undoArchive() {
        guard let undo = archiveUndo else { return }
        clearArchiveUndo()
        perform(.unarchive, on: undo.sessionID)
    }

    /// 乐观更新 + 发帧。帧没发出去就当场回滚。
    @discardableResult
    private func perform(_ op: SessionOp, on sessionID: String) -> Bool {
        guard book.begin(op, sessionID: sessionID) else { return false }
        refreshAttention()
        let sent = connection == .connected && client.send(.sessionOp(op, sessionID: sessionID))
        AppLog.info("会话操作 \(op.wire) \(sessionID)（发出去了=\(sent)）")
        if !sent, let notice = book.finish(op: op.wire, sessionID: sessionID, ok: false, message: String(localized: "没连上 Mac")) {
            rolledBack(op: op.wire, sessionID: sessionID, notice: notice)
            refreshAttention()
            return false
        }
        return true
    }

    private func rolledBack(op: String, sessionID: String, notice: String) {
        // 归档没成：撤销条说的事不成立了，收掉。
        if op == "archive", archiveUndo?.sessionID == sessionID { clearArchiveUndo() }
        sessionOpNotice = notice
        sessionOpNoticeTimer?.cancel()
        sessionOpNoticeTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(4))
            guard !Task.isCancelled else { return }
            self?.sessionOpNotice = nil
        }
    }

    private func showArchiveUndo(_ undo: ArchiveUndo) {
        archiveUndo = undo
        archiveUndoTimer?.cancel()
        archiveUndoTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(ArchiveUndo.duration))
            guard !Task.isCancelled, let self, self.archiveUndo == undo else { return }
            self.archiveUndo = nil
        }
    }

    private func clearArchiveUndo() {
        archiveUndoTimer?.cancel()
        archiveUndoTimer = nil
        archiveUndo = nil
    }

    // ── 按住说话 ────────────────────────────────────────

    /// 绑着的会话此刻在干什么（2026-09-28）：决定右边按钮是「按住说话」还是
    /// 「按住打断」、通话状态栏写不写「agent 在干活 · 语音已关」。
    /// 以列表里那一份为准（`session_event` 全量推，列表总是最新的）。
    var agentActivity: AgentActivity {
        guard let id = boundSession?.id else { return .idle }
        let status = sessions.first(where: { $0.id == id })?.status ?? boundSession?.status
        return AgentActivity(sessionStatus: status)
    }

    /// 右边那个按钮此刻的样子。视图和 `startTalking` 读的是同一份。
    var talkButton: TalkButtonState {
        CallButtons.talkButton(
            inCall: inCall, agent: agentActivity, isTalking: isTalking,
            canTalk: TalkGate.canTalk(authorized: micAuthStatus == .authorized, captureAlive: micUsable),
            authorized: micAuthStatus == .authorized,
            muted: inCall && callMute.muted,
            preparing: talkPreparing
        )
    }

    func startTalking() {
        // 光靠视图把按钮置灰不够：macOS 上空格键走的是 `onKeyPress`，直接
        // 调到这里，不经过按钮的 hit-test。真正的闸得摆在这儿。
        //
        // **闸有两半，M7 补上了第二半**：授权拿到了不等于 tap 装上了。
        // 只看授权的话，tap 没装上时按钮照按、日志照打「按住说话」、
        // `talk_start` 照发到服务端，音频一帧没有——服务端等一段永远不来的
        // 音频，用户看到的是「派活收不到输入」，两边日志都「正常」。
        // 准备中（麦克风还在申请）时手指还按着，`onChanged` / 键盘重复会再进来，别重复申请。
        guard !isTalking, !talkPreparing else { return }
        // 通话中平时是灰的（见 `CallButtons.talkButton`）；只有 agent 在干活时
        // 变成「按住打断」。macOS 的空格键不经过按钮，这里再挡一道。
        if inCall {
            startCallInterrupt()
            return
        }
        // 没授权不吭声：横幅和置灰的按钮已经在说为什么了，每按一次刷一行日志只是噪音。
        guard micAuthStatus == .authorized else { return }
        // **麦克风是按下才租的**（2026-11-28，空闲不占音频）。按下这一刻就租，并马上让路：
        // 本地朗读闭嘴、播放缓冲清掉——这两件不依赖麦克风，不必等它就绪。
        // 上一次松开不到 0.3 秒又按下时麦克风还没放（`AudioLease.releaseDelay`），
        // `captureAlive` 仍为真，下面直接开口；否则进「准备中」，就绪（`micBecameAlive`）再开口。
        micAcquireFailed = false
        micAcquireStartedAt = Date()
        audio.acquire(.talk, reason: "按住说话")
        guard captureAlive else {
            talkPreparing = true
            speech.stop()
            flushPlaybackSoon(inCall: false)
            AppLog.info("按住说话：麦克风还没通电，先申请（准备中）；就绪前不发 talk_start")
            armMicAcquireTimeout()
            return
        }
        beginTalking()
    }

    /// 麦克风申请等太久（`MicAcquirePolicy.timeout`）：认输，把租约还了，横幅挂着让用户点重试。
    /// 失败必须是响的——这条路的前身就是「按钮亮着、`talk_start` 发了、音频一帧没有」。
    private func armMicAcquireTimeout() {
        micAcquireTimeout?.cancel()
        micAcquireTimeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(MicAcquirePolicy.timeout))
            guard !Task.isCancelled, let self, self.talkPreparing || self.micProbing else { return }
            AppLog.warn("麦克风申请了 \(Int(MicAcquirePolicy.timeout)) 秒还没就绪，放弃这次（\(self.audio.isCapturing ? "其实活了" : "采集没活着")）")
            self.talkPreparing = false
            self.micProbing = false
            self.micAcquireFailed = true
            self.audio.release(.talk, reason: "申请超时")
        }
    }

    /// 采集活过来了（`AudioIO.onCaptureAliveChanged(true)`，已在主线程）：
    /// 等着开口的按住说话就此开口；等着探测的「重试」就此收工。
    private func micBecameAlive() {
        micAcquireTimeout?.cancel()
        micAcquireTimeout = nil
        micAcquireFailed = false
        let ms = micAcquireStartedAt.map { Int(Date().timeIntervalSince($0) * 1000) } ?? 0
        if talkPreparing {
            talkPreparing = false
            AppLog.info("麦克风就绪：按下到可以开口 \(ms) 毫秒")
            beginTalking()
        } else if micProbing {
            micProbing = false
            AppLog.info("麦克风探测成功（\(ms) 毫秒），横幅撤掉，租约还回去")
            audio.release(.talk, reason: "探测完成")
        }
    }

    /// 麦克风已经通电，真正开口：`talk_start` 在这一行之后才发。
    private func beginTalking() {
        talkStartedAt = Date()
        isTalking = true
        // 本地朗读也得闭嘴：一边念一边收音，念的那句会被自己的麦克风录回去。
        speech.stop()
        // 顺序要紧：先清本地播放缓冲再发 talk_start。反过来的话，服务端打断
        // 之后那几百毫秒的余音还会响，听起来像「我开口了它还在说」。
        // 清缓冲排在播放那条队列上（B1：主线程不碰播放引擎），和已经到的音频同序。
        flushPlaybackSoon(inCall: false)
        audio.isTalking = true
        asrPartial = ""
        // agent 在干活 / 在等你批准时这一下是「按住打断」（2026-09-28；等你那档
        // 是晚上加的）：服务端先停掉当前任务（等批准的就判拒绝），再开始录。
        // 闲着时就是普通的按住说话，不发取消。和按钮的样子同一份规则。
        if talkButton.interrupts {
            client.send(.talkInterrupt)
            AppLog.info("按住打断：停掉 agent 当前任务，开始录新指令")
        } else {
            client.send(.talkStart)
            AppLog.info("按住说话")
        }
        // 新的一句：上一句的字幕气泡收起（火山那条路的也一样）。本机识别时这一句由
        // 手机识别（`utterance_start` 随后从 `handleRecognition` 发出，排在 talk_start 后面）。
        liveCaption.drop()
        if clientASRActive { recognition.press() }
        armTalkWatchdog()
        startUplinkMeter()
    }

    /// 通话里按下「按住打断」。麦克风本来就一直在送（`audio.isTalking` 在通话
    /// 开始时就打开了），所以这里只发一帧 `talk_interrupt`、清掉通话里正在念的；
    /// **不碰上行那道闸、不动主 rig**（通话中的音频铁律）。
    ///
    /// 静音时按不动（2026-10-15）：按钮灰色「已静音」，`talkButton.enabled` 是假。
    private func startCallInterrupt() {
        let button = talkButton
        guard button.enabled, button.interrupts else { return }
        talkStartedAt = Date()
        isTalking = true
        talkIsCallInterrupt = true
        flushPlaybackSoon(inCall: true)
        asrPartial = ""
        client.send(.talkInterrupt)
        AppLog.info("通话中按住打断：停掉 agent 当前任务，开始录新指令")
        liveCaption.drop()
        if clientASRActive { recognition.press() }
        updateRecognitionGate()
        noteCallActivity()
        armTalkWatchdog()
    }

    /// 清播放缓冲，排在 `playbackLane` 上（和下行音频同序；主线程不碰播放引擎，B1）。
    private func flushPlaybackSoon(inCall: Bool) {
        // 手机本机播报（2026-10-21）：先同步掐断还在合成 / 排队的块，再清播放缓冲。
        // 不看 `localSpeechActive`：它是异步跳回主线程的，刚收到 `say` 的那一瞬还没置上。没在念时是空操作。
        clientSpeech.abort(id: nil, reason: "清播放（按住说话 / 挂断）")
        let audio = self.audio
        playbackLane.async { audio.flushPlayback(inCall: inCall) }
    }

    func stopTalking(_ release: TalkRelease = .user) {
        // 麦克风还没就绪就松手了：这次按下作废，没发过 `talk_start`，什么都不用收尾，把租约还掉。
        if talkPreparing {
            talkPreparing = false
            micAcquireTimeout?.cancel()
            micAcquireTimeout = nil
            audio.release(.talk, reason: "没等到麦克风就松手了")
            AppLog.info("按住说话：麦克风还没就绪就松手了，这次作废")
            return
        }
        guard isTalking else { return }
        talkWatchdog?.cancel()
        talkWatchdog = nil
        isTalking = false
        if release.discards {
            // 没松手 = 没说完（2026-10-01）：网关丢掉这句，字幕上那半句也别留着。
            asrPartial = ""
        }
        if talkIsCallInterrupt {
            // 通话里松开「按住打断」：只告诉服务端这一句说完了。上行那道闸
            // 和帧账都属于这通电话，接着送、接着数。
            talkIsCallInterrupt = false
            talkStartedAt = nil
            client.send(release.frame)
            releaseClientUtterance(release)
            updateRecognitionGate()
            AppLog.info(release.discards ? "通话中按住打断被强制松开，这句丢掉不派" : "通话中松开按住打断，新指令发出")
            return
        }
        audio.isTalking = false
        client.send(release.frame)
        releaseClientUtterance(release)
        if release.discards {
            AppLog.info("按住说话被强制松开，这句丢掉不派")
        }
        // **这一行是为了下一次排查**：以前松开只打「松开」两个字，于是
        // 「一帧都没发出去」和「发了但服务端没识别」在日志上完全一样，
        // 只能猜。现在按下清零、松开报数，N=0 就是采集断了的铁证。
        let ms = talkStartedAt.map { Int(Date().timeIntervalSince($0) * 1000) } ?? 0
        talkStartedAt = nil
        AppLog.info(audio.talkTally.summary(milliseconds: ms)
            + (clientASRActive ? "（本机识别：帧只在手机上识别，没发给网关）" : ""))
        stopUplinkMeter()
        maybeRequestClientASR()
        // 话说完了，麦克风还回去（0.3 秒缓冲后橙点熄灭）。回复的播放另算，自己租输出。
        audio.release(.talk, reason: "松开，这句发完了")
    }

    /// 按住 / 通话期间每 0.25 秒把 `audio.talkTally` 的「此刻音量」抄到 `uplinkMeter` 上。
    private func startUplinkMeter() {
        uplinkMeterTask?.cancel()
        uplinkMeter.text = audio.talkTally.liveMeterText(now: ProcessInfo.processInfo.systemUptime)
        uplinkMeterTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .milliseconds(250))
                guard !Task.isCancelled, let self else { return }
                // 显示「此刻」的音量（最近 300ms 的峰值），不是整段最大值——
                // 后者大声说过一句就卡住不动，见 `TalkTally.peak`。
                // 静音时不显示 dB（2026-10-13）：那是麦克风还在采的音量，不是在送的。
                self.uplinkMeter.text = self.callMute.meter(
                    live: self.audio.talkTally.liveMeterText(now: ProcessInfo.processInfo.systemUptime)
                )
            }
        }
    }

    private func stopUplinkMeter() {
        uplinkMeterTask?.cancel()
        uplinkMeterTask = nil
        uplinkMeter.text = ""
    }

    /// 手势之外的那条收尾路径：不是用户抬的手，是我们替他松的。
    ///
    /// **为什么必须有第二条路**：按钮那个 `DragGesture` 被系统手势抢走时
    /// 是被「取消」的，而 SwiftUI 的手势没有取消回调，`onEnded` 压根不来
    /// （整套理由在 `PttSafety`）。只靠 `onEnded` 的话，用户从底部上滑退出
    /// App 那一下如果蹭到了按钮，麦克风就再也关不上了——iOS 上还开着
    /// `audio` 后台模式，进程不死、WS 不断，于是「已经退出了还在录」。
    ///
    /// 每一次强行松开都记一行 warn：这条路走到了就说明有个手势没收住，
    /// 沉默地修好等于把下一个 bug 也一起藏了。
    func forceStopTalking(why: String, release: TalkRelease) {
        guard isTalking || talkPreparing else { return }
        AppLog.warn("替用户松开「按住说话」：\(why)")
        stopTalking(release)
    }

    /// 场景相位变了。**只管麦克风这一件事**，值班保活那条规则在
    /// `ScenePhasePolicy` 里，两者故意分开——它们对 `.inactive` 的取舍正好
    /// 相反，理由写在 `PttSafety.releaseReason` 上。
    func sceneChanged(to phase: ScenePhase) {
        #if os(iOS)
        // 「正在看」（红点，2026-10-05）：前台才算；`.inactive`（下拉通知中心、来电横幅）不动。
        switch phase {
        case .active: appIsActive = true; updateViewing()
        case .background: appIsActive = false; updateViewing()
        default: break
        }
        #endif
        #if os(iOS)
        // 前台 5 秒、后台 30 秒的退避封顶（`ReconnectBackoff`）。`.inactive`
        // 不算数（下拉通知中心也会 inactive 一下）。
        switch phase {
        case .active: client.isForeground = true
        case .background: client.isForeground = false
        default: break
        }
        // 前后台变了：告诉网关（`presence`，真推送）。退到后台那一下要趁这几秒发出去。
        presenceMayHaveChanged()
        #endif
        guard let why = PttSafety.releaseReason(on: phase) else { return }
        // 离开前台时替他松的手：没松手 = 没说完，这句丢（2026-10-01）。
        forceStopTalking(why: why, release: .leftForeground)
    }

    /// 按下就上闹钟：按够 `PttSafety.maxHoldSeconds` 还没松，当作手势丢了。
    ///
    /// 这是「手势被吞」之外那些想不到的路的兜底（App 卡住、按钮被别的视图
    /// 盖住、以后谁改坏了 `onEnded`）。真人按着说话不会超过这个数。
    private func armTalkWatchdog() {
        talkWatchdog?.cancel()
        let armedAt = Date()
        talkWatchdog = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(PttSafety.maxHoldSeconds))
            guard !Task.isCancelled, let self, self.isTalking else { return }
            let held = Date().timeIntervalSince(armedAt)
            guard PttSafety.heldTooLong(held) else { return }
            self.forceStopTalking(why: "按住 \(Int(held)) 秒还没松开，手势多半已经被系统吞了", release: .watchdog)
        }
    }

    /// 重新给麦克风采集一轮机会。横幅上那个「重试」按钮，以及
    /// 「按住说话时发现采集没活着」都走这里。
    ///
    /// `startInput()` 是幂等的，并且每调一次就把上一轮的「放弃」清掉重开
    /// 5 秒窗口（见那边的注释）——所以这里不需要任何自己的状态。
    func retryCapture() {
        AppLog.info("重试麦克风（已授权=\(micAuthStatus == .authorized)，采集当前=\(captureAlive)，在要=\(micWanted)）")
        guard micAuthStatus == .authorized else { return }
        if micWanted {
            // 通话里 / 按住中采集没活：租约在手，只重开一轮。
            audio.startInput()
            return
        }
        // 空闲：租一下探测，活了就还（`micBecameAlive`）；不活由超时认输，横幅继续挂着。
        micAcquireFailed = false
        micProbing = true
        micAcquireStartedAt = Date()
        audio.acquire(.talk, reason: "重试探测")
        armMicAcquireTimeout()
    }

    // ── 按钮 ────────────────────────────────────────────

    func answer(_ request: PermissionRequest, _ decision: PermissionDecision) {
        guard !request.isChoice else { return }
        answered.insert(request.requestID)
        client.send(.permission(requestID: request.requestID, decision: decision))
        AppLog.info("权限按钮 \(decision.rawValue) → \(request.requestID)")
    }

    func choose(_ request: PermissionRequest, index: Int) {
        answered.insert(request.requestID)
        // 选项从 1 开始数，和电话上按 1/2/3 一致（ws-client 的 digit_frame）。
        client.send(.answer(requestID: request.requestID, choice: .number(Double(index))))
        AppLog.info("岔路口选 \(index) → \(request.requestID)")
    }

    /// 数字键：岔路口挂着时是选项，否则还是老热键。
    ///
    /// 和电话上的规则一致（`dialog.hotkeys_for`）：choice 挂着的那个窗口里
    /// 「批准/否决」本来就无事可批，1234 临时变成选项不算抢了什么。
    func sendDigit(_ digit: String) {
        guard let key = Hotkey(rawValue: digit) else { return }
        // 屏幕按钮写着字：「进度」「重听」永远是进度和重听（2026-10-01，ScreenHotkey）。
        switch ScreenHotkey.route(key, choiceOptions: pendingChoice?.options.count ?? 0) {
        case .choice(let index):
            if let request = pendingChoice { choose(request, index: index) }
        case .hotkey(.auto):
            toggleAutoApprove()
        case .hotkey(let key):
            client.send(.hotkey(key: key.rawValue))
            AppLog.info("热键 \(key.rawValue)（\(key.label)）")
        case .ignored:
            break
        }
    }

    // ── 自动批准切换按钮（2026-09-30）──────────────────

    /// 会话页「自动」按钮被按了。发的还是那一帧 `hotkey 5`（和通话里按 5 同一条路），
    /// 按钮先画成用户要的样子，等服务端 `auto_state` 回执定稿。
    func toggleAutoApprove() {
        let now = ProcessInfo.processInfo.systemUptime
        switch autoApprove.press(now: now) {
        case .send:
            client.send(.hotkey(key: Hotkey.auto.rawValue))
            AppLog.info("热键 5（自动批准切换：\(autoApprove.truth.map { $0 ? "开" : "关" } ?? "不知道") → \(autoApprove.isOn ? "开" : "关")）")
            armAutoApproveTimeout()
        default:
            AppLog.info("自动批准切换还在等回执，这一下不发")
        }
    }

    private func applyAutoApprove(_ enabled: Bool, resolvesPress: Bool) {
        let outcome = autoApprove.serverSays(enabled, resolvesPress: resolvesPress)
        switch outcome {
        case .confirmed(let on):
            autoApproveTimeout?.cancel()
            AppLog.info("自动批准切换成功：现在\(on ? "开着" : "关着")")
        case .failed(let message):
            autoApproveTimeout?.cancel()
            serverError = message
            AppLog.warn(message)
        case .none, .send:
            break
        }
    }

    private func armAutoApproveTimeout() {
        autoApproveTimeout?.cancel()
        autoApproveTimeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(AutoApproveToggle.replyTimeout + 0.1))
            guard !Task.isCancelled, let self else { return }
            if case .failed(let message) = self.autoApprove.tick(now: ProcessInfo.processInfo.systemUptime) {
                self.serverError = message
                AppLog.warn(message)
            }
        }
    }

    var pendingChoice: PermissionRequest? {
        for case .permission(let request) in items.reversed()
        where request.isChoice && !answered.contains(request.requestID) {
            return request
        }
        return nil
    }

    // ── 持续通话（iOS「通话派活」，2026-09-28）──────────

    /// 「通话派活」：打一通系统电话给 Mac。
    func startCall() {
        #if os(iOS)
        MainThread.assertOnMain("startCall")
        guard !inCall else { return }
        let canTalk = TalkGate.canTalk(authorized: micAuthStatus == .authorized, captureAlive: micUsable)
        guard CallButtons.callEnabled(
            inCall: false, connected: connection == .connected, canTalk: canTalk, isTalking: isTalking
        ) else {
            AppLog.warn("通话派活被挡下（连接=\(connection.label) 麦克风可用=\(canTalk) 按住中=\(isTalking)）")
            return
        }
        speech.stop()
        beginCallState(greet: true)
        // 新通话从干净状态开始（2026-09-30 问题 2）：主 rig 上还在放的上一通的尾巴、
        // stash 里压着的，一律清掉；下一句开念之前不播。
        audio.prepareForNewCall()
        let busy = audio.callAudioBusy
        guard busy else {
            dialWhenMicReady()
            return
        }
        // 刚挂断就重拨：等上一通的音频彻底收干净（系统收回会话）再打。
        AppLog.info("通话派活：上一通电话的音频还没收干净，等它收完再拨（最多 \(CallRedialPolicy.maxWait) 秒）")
        redialWait?.cancel()
        redialWait = Task { @MainActor [weak self] in
            var waited: TimeInterval = 0
            while !Task.isCancelled {
                guard let self, self.inCall, !self.callStartSent else { return }
                switch CallRedialPolicy.decide(previousCallAudioBusy: self.audio.callAudioBusy, waited: waited) {
                case .dialNow:
                    AppLog.info("上一通电话的音频收干净了（等了 \(Int(waited * 1000)) 毫秒），开始拨")
                    self.dialWhenMicReady()
                    return
                case .dialAnyway:
                    AppLog.warn("等了 \(CallRedialPolicy.maxWait) 秒上一通的音频还没收干净（系统没给 didDeactivate），照样拨")
                    self.dialWhenMicReady()
                    return
                case .wait:
                    try? await Task.sleep(for: .milliseconds(Int(CallRedialPolicy.pollInterval * 1000)))
                    waited += CallRedialPolicy.pollInterval
                }
            }
        }
        #endif
    }

    #if os(iOS)
    /// **先租麦克风、等它就绪，再拨**（2026-11-28，空闲不占音频）。
    ///
    /// 以前麦克风 tap 从进会话页起就一直挂着，通话里（CallKit 握着会话时）不许装 tap
    /// （动音频图会把正在播的一句拆掉），所以通话从一开始就带着一只活的麦克风。现在空闲时它不在，
    /// 只能在**报外呼之前**——会话还归我们的时候——把它通上电：租 `.call`（带麦克风）→ 等
    /// `captureAlive` → 才 `placeOutgoingCall()`。耗时打进日志；超时（`MicAcquirePolicy.timeout`）
    /// 就不拨了，响着告诉用户，免得打通一通没有麦克风的电话。
    private func dialWhenMicReady() {
        audio.acquire(.call, mic: true, reason: "通话派活，先通麦克风")
        guard !captureAlive else {
            placeOutgoingCall()
            return
        }
        callMicPreparing = true
        let startedAt = Date()
        callMicTask?.cancel()
        callMicTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                guard let self, self.inCall, !self.callStartSent else { return }
                let waited = Date().timeIntervalSince(startedAt)
                if self.captureAlive {
                    self.callMicPreparing = false
                    AppLog.info("通话派活：麦克风就绪（等了 \(Int(waited * 1000)) 毫秒），开始拨")
                    self.placeOutgoingCall()
                    return
                }
                if waited >= MicAcquirePolicy.timeout {
                    self.callMicPreparing = false
                    self.micAcquireFailed = true
                    AppLog.warn("通话派活：麦克风 \(Int(MicAcquirePolicy.timeout)) 秒没就绪，不拨了")
                    self.serverError = String(localized: "麦克风没能启动，通话没有接通。")
                    self.continuousEnded(why: "麦克风没能启动")
                    return
                }
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
    }

    /// 真的打出去（`startCall` 的后半段，可能等过上一通收干净、等过麦克风就绪）。
    private func placeOutgoingCall() {
        // CallKit 关着（中国大陆店面，2026-12-03）：不报系统外呼，就在 App 里打。麦克风和
        // 通话那张租约（`.call`，带麦克风 → `.playAndRecord/.voiceChat`，有回声消除）在
        // `dialWhenMicReady` 里已经租好、麦克风已经就绪，会话是我们自己激活的——没有
        // `didActivate` 可等，直接发 `call_start`。回话走主 rig 普通播放；挂断走同一个
        // `hangUpCall` → `calls.endContinuous`（没有 CallKit 通话就直接回 `onContinuousEnded`）。
        // 少的东西：系统通话界面、锁屏绿条、拨号键（App 里的按钮照常能用）。
        guard calls.placesOutgoingCalls else {
            AppLog.info("通话派活：CallKit 关着，在 App 里通话（不报系统外呼）")
            sendCallStartIfNeeded(trigger: "App 内通话（没有 CallKit）")
            return
        }
        // 报外呼之前把 category 配好，从这一刻起会话归 CallKit（和报来电同一条规矩）。
        audio.prepareForCallKitCall(withMic: true)
        calls.startOutgoing(title: boundSession?.displayTitle ?? "Mac")
        AppLog.info("通话派活：发起外呼")
        armCallActivationTimeout()
    }
    #endif

    /// 持续通话中离开了会话页（回到列表）：挂断（2026-10-06，用户改的规则，见
    /// `SessionPageExit`）。走和「挂断」按钮同一条路：声音当场停、`call_end` 当场发
    /// （网关据此撤回正在念的播报、`say_abort`），再请 CallKit 收线。
    func leftSessionPageInCall() {
        #if os(iOS)
        guard inCall else { return }
        MainThreadWatchdog.shared.mark("离开会话页")
        AppLog.info("通话中离开会话页，挂断（2026-10-06 起：离开会话页 = 挂断）")
        hangUpCall(why: "离开会话页")
        #endif
    }

    /// 「挂断」按钮、空闲自动挂断、连接断了——我们自己要挂。
    ///
    /// **本地先变，网络和系统随后补**（2026-10-06，B1）：这一下点出去，声音当场停、
    /// `call_end` 当场发（发了就走，不等回执——网络卡着也不耽误界面），然后才请
    /// CallKit 收线。CallKit 2 秒还没回话（`onContinuousEnded` 没来），本地照样把这通
    /// 电话收掉，不让「挂断」按钮停在一个按了没反应的状态里。
    func hangUpCall(why: String) {
        #if os(iOS)
        guard inCall else { return }
        MainThreadWatchdog.shared.mark("挂断：\(why)")
        recognition.drop(reason: "挂断")
        liveCaption.dropUnfinished()
        // 通话这半边排着的声音立刻清掉；之后到的下行音频（服务端还没收到 call_end
        // 时推出来的那几十毫秒）也不播。
        flushPlaybackSoon(inCall: true)
        audio.endCallAudio(reason: why)
        sendCallEndIfNeeded()
        calls.endContinuous(why: why)
        hangUpFallback?.cancel()
        hangUpFallback = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(2))
            guard !Task.isCancelled, let self, self.inCall else { return }
            AppLog.warn("请求挂断 2 秒了 CallKit 还没回话，本地先把这通电话收掉（\(why)）")
            self.continuousEnded(why: "\(why)（CallKit 没回话，本地收尾）")
        }
        #endif
    }

    /// 发 `call_end`（每通电话只发一次）。发了就走：`GatewayClient.send` 不等回执。
    private func sendCallEndIfNeeded() {
        guard callStartSent, !callEndSent else { return }
        callEndSent = true
        client.send(.callEnd)
    }

    // ── 通话里的临时静音（2026-10-13）──────────────────────

    /// 静音球。
    func toggleCallMute() { setCallMuted(!callMute.muted) }

    /// App 里要改静音（2026-10-15 改成乐观的）：**当场落地**——闸、界面、`mute` 帧都
    /// 不等 CallKit 绕一圈；同时请 CallKit 把系统通话界面上的静音键同步过去，它回来的
    /// 那一下是回声，`CallProvider` 认出来不再报（`MuteEchoFilter`）。系统那边被拒了
    /// 也不回滚（理由见 `CallProvider.requestMute`）。
    func setCallMuted(_ on: Bool) {
        guard inCall else { return }
        guard applyCallMute(on, source: "App 静音球") else { return }
        #if os(iOS)
        calls.requestMute(on)
        #endif
    }

    /// 静音真正生效的地方（幂等）。只动「发不发」那道闸，不碰音频图和会话。
    /// 返回真 = 真的变了。
    @discardableResult
    private func applyCallMute(_ on: Bool, source: String) -> Bool {
        guard inCall else {
            AppLog.info("不在持续通话里，忽略\(on ? "静音" : "取消静音")（\(source)）")
            return false
        }
        guard callMute.muted != on else { return false }
        if on, isTalking, talkIsCallInterrupt {
            // 正按着「按住打断」时被静音（系统通话界面上的静音键）：这一句没说完，
            // 按强制松开丢掉（`talk_end {reason: forced}`），再静音——和「静音那一刻门
            // 还开着的半句丢掉」同一条规矩。松手帧排在 mute 帧前面。
            forceStopTalking(why: "按着按住打断时静音了（\(source)）", release: .muted)
        }
        callMute.setMuted(on)
        if on {
            // 本机识别：正在说的那句丢掉（同网关「静音那一刻没说完的半句丢掉」）。
            recognition.drop(reason: "静音")
            liveCaption.dropUnfinished()
            // 先关闸再告诉网关：之后的帧一帧都不发；在路上的那几帧网关按「静音前」算。
            audio.setUplinkMuted(true)
            sendMuteFrame(true)
            uplinkMeter.text = CallMuteState.meterText
            asrPartial = ""
            // 5 秒上行体检暂停（静音时没音频、系统还可能压成全 0，判出来都是误报）。
            if !callCaptureVerified {
                callCaptureCheck?.cancel()
                callCaptureCheck = nil
            }
        } else {
            // 先告诉网关再开闸：WS 上文本帧和音频帧同序，网关先认「取消静音」，
            // 紧跟着的第一帧就进 VAD——第一个字不会被当成静音期间的帧扔掉。
            sendMuteFrame(false)
            audio.setUplinkMuted(false)
            let dropped = audio.uplinkMute.takeDropped()
            AppLog.info("静音期间扔掉 \(dropped) 帧麦克风音频（没发出去）")
            // 静音期间挂上的上行横幅撤掉；体检没过的从头再数 5 秒。
            if MuteAlarm.clearsOnUnmute(serverError: serverError, raised: callUplinkAlarm) {
                AppLog.info("取消静音，撤掉静音期间的上行横幅：\(serverError ?? "")")
                serverError = nil
            }
            callUplinkAlarm = nil
            #if os(iOS)
            if callStartSent, !callCaptureVerified { armCallCaptureCheck(round: 1) }
            #endif
        }
        AppLog.info("通话\(on ? "静音" : "取消静音")（\(source)）")
        updateRecognitionGate()
        noteCallActivity()
        return true
    }

    /// `mute` 帧：`call_start` 发出去之后才发（之前网关还不在通话里，会忽略）；
    /// 网关明确说过不认的就不发（`GatewayCallCapabilities`）——手机照样停发音频。
    private func sendMuteFrame(_ on: Bool) {
        guard callStartSent, !callEndSent else { return }
        guard GatewayCallCapabilities.sendsMuteFrame(callCapabilities) else {
            AppLog.warn(on
                ? "网关是老进程（不认 mute）：只停发音频，静音那一刻没说完的半句网关不会丢"
                : "网关是老进程（不认 mute）：恢复送音频，不发 mute 帧")
            return
        }
        client.send(.mute(muted: on))
    }

    /// 挂断 / 新的一通电话：回到不静音、闸打开。
    private func resetCallMute() {
        callMute.reset()
        audio.setUplinkMuted(false)
        _ = audio.uplinkMute.takeDropped()
        callCapabilities = nil
        callUplinkAlarm = nil
        callCaptureVerified = false
    }

    /// 通话里有动静（听到你说话、agent 在想/在说、按了键）：空闲时钟拨回现在。
    private func noteCallActivity() {
        callIdle?.note(Date())
    }

    #if os(iOS)
    private func beginCallState(greet: Bool) {
        inCall = true
        callSessionID = boundSession?.id
        callGreet = greet
        callStartSent = false
        callEndSent = false
        callStartDelivery.reset()
        // 拨出去那一刻就是「正在接通…」（2026-09-30）：以前写的是「在听你说」，
        // 服务端的问候语一开念又跳成「agent 在说」，状态栏闪一下，门其实一直关着。
        // 接听回拨转过来的那一刻汇报正在念，照旧写「agent 在说」。
        callPhase = CallPhase.initial(greet: greet)
        let now = Date()
        callStartedAt = now
        callIdle = CallIdleClock(startedAt: now)
        // 新的一通电话从不静音开始（2026-10-13）。CallKit 那边新通话本来就是不静音的。
        resetCallMute()
    }

    private func sendCallStartIfNeeded(trigger: String) {
        guard inCall, !callStartSent else { return }
        callActivationTimeout?.cancel()
        callActivationTimeout = nil
        callStartSent = true
        // 一直送麦克风：`isTalking` 就是 `AudioIO` 上行那道闸。门在服务端（VAD），
        // 送到 Mac 走 Tailscale 不花钱；花钱的只有服务端判定有人声的那几秒。
        audio.isTalking = true
        let delivered = client.send(.callStart(greet: callGreet))
        callStartDelivery.attempted(sent: delivered)
        AppLog.info("持续通话开始（\(trigger)，应一声=\(callGreet)），麦克风一直送，服务端 VAD 当门")
        if !delivered {
            // 推送叫醒后接听：系统交出音频会话时 WS 常常还在选路 / 拨 iroh（2026-12-06）。
            AppLog.warn("call_start 没发出去（还没连上 Mac），连上之后补发")
        }
        if callMute.muted {
            // 接通之前就按了静音：网关这时才进通话，补告诉它一声。
            sendMuteFrame(true)
        }
        // 状态栏上写当前从哪出声。读 AVAudioSession 的路由不放在主线程上（B1）。
        let audio = self.audio
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let label = audio.currentRouteLabel
            MainThread.run { self?.callRoute = label }
        }
        armCallIdleWatch()
        armCallCaptureCheck(round: 1)
        startUplinkMeter()
        updateRecognitionGate()
    }

    /// 持续通话结束（不管是谁挂的）：统一从这里收尾。幂等。
    private func continuousEnded(why: String) {
        guard inCall else { return }
        AppLog.info("持续通话结束：\(why)")
        // 本机识别：挂断那一刻没说完的那句丢掉（网关那边同样丢），字幕撤掉。
        recognition.drop(reason: "挂断")
        liveCaption.dropUnfinished()
        logASRLatencySummary(when: "挂断")
        logTTSLatencySummary(when: "挂断")
        hangUpFallback?.cancel()
        hangUpFallback = nil
        if callStartSent {
            sendCallEndIfNeeded()
            // 和按住说话松开时那一行对称：这通电话麦克风一共送出多少、多响。
            let tally = audio.talkTally
            let seconds = callStartedAt.map { Int(Date().timeIntervalSince($0)) } ?? 0
            AppLog.info("持续通话 \(seconds) 秒，\(tally.meterText)（最后一次重起采集之后的数）")
        }
        stopUplinkMeter()
        audio.isTalking = false
        if talkIsCallInterrupt {
            // 按着「按住打断」时通话断了：按钮复位（服务端随 call_end 收尾那一句）。
            talkIsCallInterrupt = false
            isTalking = false
            talkWatchdog?.cancel()
            talkWatchdog = nil
        }
        inCall = false
        callSessionID = nil
        callStartSent = false
        callEndSent = false
        callStartDelivery.reset()
        callStartedAt = nil
        callPhase = .listening
        resetCallMute()
        // 自动批准的状态**不跟着通话清掉**（2026-09-30）：它是服务端的开关，
        // 通话外按钮照样要显示它。以前这里清成 nil，挂断后标记就没了。
        callIdle = nil
        updateRecognitionGate()
        for task in [callIdleTask, callActivationTimeout, callCaptureCheck, redialWait, callMicTask] { task?.cancel() }
        callMicTask = nil
        callMicPreparing = false
        redialWait = nil
        callIdleTask = nil
        callActivationTimeout = nil
        callCaptureCheck = nil
        // 挂断 = 这通电话的声音到此为止（2026-09-30 问题 2）。**排在收线前面**：
        // 收线后的 repair 会把 stash 里压着的补播到主 rig 上（真机 13:38 旧通话的
        // 半句回话就是这么响起来、又被带进下一通电话的）。
        audio.endCallAudio(reason: why)
        endCallKitOwnership(why: why)
    }

    /// 外呼接通了、系统却迟迟不交出音频会话：5 秒还没 didActivate 就认输挂掉。
    private func armCallActivationTimeout() {
        callActivationTimeout?.cancel()
        callActivationTimeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(5))
            guard !Task.isCancelled, let self, self.inCall, !self.callStartSent else { return }
            AppLog.warn("外呼 5 秒了系统还没交出音频会话（didActivate 没来），挂断")
            self.serverError = String(localized: "系统没把麦克风和听筒交给我们，通话已挂断。")
            self.hangUpCall(why: "等不到 didActivate")
        }
    }

    /// 发出 call_start 5 秒后看一眼：麦克风一帧都没送出去、或者送的全是数字
    /// 静音的话，通话里说什么 Mac 都听不见——必须响亮地说出来，而不是让用户
    /// 对着一部没反应的手机干说。
    ///
    /// 2026-09-28 真机：5 秒送出 254 帧、日志写着「采集是通的」，网关那边 20 秒
    /// 一句人声都没听见。帧数只证明「送了」，证明不了「送的是声音」，所以现在
    /// 连峰值一起看；第一次不对劲先把采集重起一次（`AudioIO.restartCapture`），
    /// 再 5 秒还不对才挂横幅。
    private func armCallCaptureCheck(round: Int) {
        callCaptureCheck?.cancel()
        callCaptureCheck = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(5))
            guard !Task.isCancelled, let self, self.inCall else { return }
            let tally = self.audio.talkTally
            switch CallUplinkVerdict.judge(tally, muted: self.callMute.muted) {
            case .muted:
                // 静音时本来就该被取消掉；万一漏了也不判，取消静音时从头再数。
                AppLog.info("持续通话体检（第 \(round) 次）：静音中，不判，取消静音后再看")
            case .ok:
                self.callCaptureVerified = true
                AppLog.info("持续通话体检（第 \(round) 次）：\(tally.meterText)，采集是通的")
            case .noFrames, .digitalSilence:
                // 横幅上是人话（2026-11-29）；帧数照旧进日志（`meterText`）。
                let what = tally.frames == 0 ? String(localized: "麦克风没送出任何声音") : String(localized: "送出去的全是静音")
                if round == 1 {
                    AppLog.warn("持续通话 5 秒\(what)（\(tally.meterText)，采集活着=\(self.captureAlive)），把采集重起一次再看")
                    self.audio.restartCapture(reason: "持续通话 5 秒\(what)")
                    self.armCallCaptureCheck(round: 2)
                } else {
                    AppLog.warn("持续通话：重起采集之后 5 秒还是\(what)（\(tally.meterText)）——通话里的采集是断的")
                    let message = String(localized: "通话里收不到你的声音（\(what)）。先挂断，用「按住说话」。")
                    self.serverError = message
                    self.callUplinkAlarm = message
                }
            }
        }
    }

    /// 空闲自动挂断的巡查：每 15 秒看一眼。
    private func armCallIdleWatch() {
        callIdleTask?.cancel()
        callIdleTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(15))
                guard !Task.isCancelled, let self, self.inCall else { return }
                let busy = self.activeSessions.contains { $0.status == "running" }
                let limit = self.settings.callIdleMinutes
                guard var clock = self.callIdle else { return }
                let hangUp = clock.shouldHangUp(now: Date(), agentBusy: busy, limitMinutes: limit)
                self.callIdle = clock
                if hangUp {
                    AppLog.info("持续通话 \(limit) 分钟没动静、agent 也没在干活，自动挂断")
                    self.hangUpCall(why: "\(limit) 分钟没动静，自动挂断")
                    return
                }
            }
        }
    }

    /// 通话里的拨号键。1 批准 / 2 否决 / 3 进度 / 5 自动 / 0 重听；岔路口挂着时 1–4 是选项。
    private func handleDtmf(_ digits: String) {
        noteCallActivity()
        for route in CallDtmf.routes(digits, choiceOptions: pendingChoice?.options.count ?? 0) {
            switch route {
            case .hotkey(let key):
                client.send(.hotkey(key: key.rawValue))
                AppLog.info("拨号键 → 热键 \(key.rawValue)（\(key.label)）")
            case .choice(let index):
                if let request = pendingChoice { choose(request, index: index) }
            case .ignored:
                AppLog.info("拨号键没有绑定的意思，忽略")
            }
        }
    }
    #endif

    // ── 回拨播报（M6）──────────────────────────────────

    /// 服务端说有一条播报要念。响铃：系统通知 +（iOS）CallKit 来电 +
    /// App 内那条横幅，三个外壳同一件事。
    private func ring(_ report: IncomingReport) {
        MainThread.assertOnMain("ring(report)")
        AppLog.info("收到 report \(report.taskID) kind=\(report.kind) session=\(report.sessionID)")
        #if os(iOS)
        // 真推送（§3.5）：带 ring_id 的（新网关）先回执 `ringing`——不回，网关 6 秒后就改推送，响第二通。
        // 同一轮已经在响（VoIP 推送叫醒的那通 / 同一轮重发）：不再响，只把来电名换成标题。
        if handleRingDuplicate(report) { return }
        #endif
        // 正在前台看这个会话：这条汇报的文字就在眼前，不响铃，显示出来就记成已读
        // （2026-10-05）。网关一般不会推过来（它知道我在看），这里兜「正在看」那一帧
        // 还没到它那儿的一瞬间。「要你批准」照响。
        if receipts.shouldSkipRing(for: report), receipts.viewing == boundSession?.id, !inCall {
            AppLog.info("report \(report.taskID)：正在看这个会话，不响铃，等显示出来记成已读")
            scheduleSeenCheck()
            return
        }
        incomingReport = report
        alerts.post(report)
        #if os(iOS)
        missedReports.reopen(report.taskID)
        // 报不了系统来电（或手上有一通 App 内通话，见 `reportsRing`）：只有上面的 App 内横幅和系统通知，接听后普通播放——
        // 和 Mac 上一样。**不能**调 `prepareForCallKitCall()`：它把会话交给 CallKit，
        // 没有一通 CallKit 通话来接手的话，播报音频会一直压在 stash 里出不了声。
        guard calls.isEnabled, calls.wanted.reportsRing(inAppCall: inCall && calls.continuousCall == nil) else {
            AppLog.info("report \(report.taskID)：不报系统来电，只发通知、挂 App 内横幅")
            return
        }
        // **必须在 reportNewIncomingCall 之前把 category 配好**：苹果对
        // CallKit 的规矩是「报来电前配 category，接听后等 didActivate 再动
        // 音频」。晚一步的话接听那一刻系统拿到的是一个还没配成
        // playAndRecord/voiceChat 的会话，路由和 AEC 都会是错的。
        audio.prepareForCallKitCall()
        calls.report(report, title: title(of: report.sessionID))
        #endif
    }

    /// 接听。**不切页面**——服务端在 `play_report` 里会把这条连接绑到那条
    /// 会话上并回一帧 bound 的 session_event，页面跟着那一帧走（见
    /// `SessionListView` 上挂的 onChange）。自己抢先切的话，两边同时改
    /// 导航状态，会看到页面闪一下又跳回去。
    func acceptReport(taskID: String) {
        // 这四个入口是「外面的世界」踩进 SwiftUI 状态的唯一几个口子：通知点开、
        // 通知里的两个 action、CallKit 的接听/挂断、URL scheme 唤起、以及服务端
        // 的 report / report_taken 帧。DEBUG 下在**源头**自检一次，下次谁把它们
        // 从后台线程调进来，炸的是这一行，而不是几十帧之后 SwiftUI 抛出的那句
        // 看不出因果的 `_performBlockAfterCATransactionCommit`（见 `MainThread`）。
        MainThread.assertOnMain("acceptReport")
        guard !taskID.isEmpty else { return }
        #if os(iOS)
        // 中国大陆店面：系统那通还在响，先请系统接起来，接起来了会再走到这里（CallKit 恒为假）。
        if calls.answerThroughSystem(taskID: taskID) { return }
        #endif
        AppLog.info("接听播报 \(taskID)（连接=\(connection.label)）")
        // **只收铃，不收线**。M7 之前这里调的是把 CallKit 通话也一起 end 掉的
        // `clearRing`——接听的第一个动作是挂断刚接起来的电话，播报稿那时候才
        // 刚开始合成，用户听到的就是那句「什么也没说就挂了」。通话要一直挂到
        // 念完（`finish(_:)` 里才收线），它是锁屏下能出声的唯一凭据。
        dismissRingUI(taskID: taskID)
        #if os(iOS)
        missedReports.reopen(taskID)
        #endif
        // 播报音频照常从 WS 二进制帧进播放引擎，所以引擎得先起来。
        // 冷启动那条路上 `start()` 已经调过，这里是幂等的。
        #if os(iOS)
        // 被推送叫醒、界面没出来（`startCore`）：后台弹不出授权框，只装观察者（2026-12-06）。
        audio.start(requestPermission: !startedWithoutUI)
        #else
        audio.start()
        #endif

        #if os(iOS)
        // **自检来电到此为止**（第七轮，默认关）：不发 `report_accept`、不进
        // `ReportHandoff`、不上那个 20 秒的超时闹钟——那三样每一样都会在自检
        // 跑到一半时把电话收掉。接听之后就静静等 `didActivate`，三条探针在那儿
        // 跑（见 `CallSelfTestRunner`），跑完通话自然保持着，用户自己按红键挂。
        if CallSelfTest.isSelfTestTask(taskID) {
            CallSelfTestRunner.log("接听的是自检来电 \(taskID)：只跑探针，不碰网关、不播报告")
            return
        }
        #endif

        #if os(iOS)
        // 接听回拨 = 进了一通系统电话。设置开着的话，汇报念完不挂、接着通话
        // （2026-09-28，用户还没最终拍板，设置页能关）。call_start 等 didActivate
        // 再发，汇报期间服务端的门本来就关着（半双工），不会把汇报当成指令。
        switch ReportCallContinuation.decide(
            continueSetting: settings.continueAfterReport, hasCallKitCall: calls.hasCall(taskID: taskID),
            alreadyInCall: inCall, micAuthorized: AudioIO.microphoneAuthorization == .authorized
        ) {
        case .notApplicable:
            break
        case .continueWithMic:
            beginCallState(greet: false)
            calls.markContinuous(taskID: taskID)
            // 麦克风这一刻才租（响铃时不占），并且不靠界面：被推送叫醒、锁屏上接听的进程里
            // 从没碰过麦克风，以前这通电话一帧都送不出去（2026-12-06，见 `AudioIO.enableCallMic`）。
            audio.enableCallMic(reason: "接听回拨，汇报念完接着通话")
            // 本机识别也不等界面：推送叫醒时 `startCore` 没准备它（准备不弹权限框）。没准备好之前
            // 这条连接用网关的识别，准备好了自己发 `asr_mode` 切过来。
            prepareRecognitionIfWanted()
            AppLog.info("接听回拨 \(taskID)：汇报念完不挂，转持续通话（麦克风现在租，界面\(startedWithoutUI ? "还没出来" : "在")）")
        case .reportOnlyMicUnavailable:
            micNoticeTaskID = taskID
            AppLog.warn("接听回拨 \(taskID)：麦克风没授权（\(AudioIO.microphoneAuthorization.rawValue)），只念汇报、念完收线，念完发通知说明")
        }
        #endif
        #if os(iOS)
        // 推送叫醒的（VoIP 来电 / 点开推送通知）：连 Mac 要从头拨，多等一会儿再判「没出声」（§3.4）。
        let origin = pushAcceptOrigin(taskID: taskID)
        #else
        let origin = ReportHandoff.Origin.ws
        #endif
        switch handoff.accept(taskID: taskID, connectionOpen: client.isOpen, origin: origin) {
        case .sendNow(let task):
            if client.send(.reportAccept(taskID: task, hold: !inCall)) {
                AppLog.info("已发出 report_accept \(task)，等服务端念稿")
                if origin == .push, connection != .connected {
                    // socket 开了但还没握上手（推送叫醒后刚拨出去）：这一帧排在这条连接的 hello 后面；
                    // 这条要是没连成，下一发 hello 带上 open_report 兜底（连成了收到第一帧就清掉）。
                    client.openReportTask = task
                }
            } else {
                // socket 明明在却没发出去（编码失败/刚好被关掉）。退回重连那条路，
                // 别让它静默消失——这一帧丢了就是「接了电话没人说话」。
                AppLog.warn("report_accept \(task) 没发出去，改走重连重发")
                carryOverReconnect(taskID: task)
            }
        case .reconnectAndCarry(let task):
            // 后台待久了连接常常已经断了。等退避最长要 30 秒，而用户此刻正把
            // 手机贴在耳朵上——立刻重连，并把这条播报交给下一发 hello 带上去
            // （服务端把 hello 里的 open_report 当成一次 report_accept）。
            AppLog.warn("接听时 WS 是断的，立刻重连并把 report_accept \(task) 交给下一发 hello")
            carryOverReconnect(taskID: task)
        }
        armReportVoiceTimeout(taskID: taskID)
    }

    private func carryOverReconnect(taskID: String) {
        client.openReportTask = taskID
        client.reconnectNow(reason: "接听播报 \(taskID)")
    }

    /// 接听之后等服务端开口的闹钟。听到 `say_start` 就撤。
    private func armReportVoiceTimeout(taskID: String) {
        reportVoiceTimeout?.cancel()
        // 推送叫醒的多等 10 秒（`ReportHandoff.Origin`，§3.4）；WS 的照旧。
        let seconds = handoff.origin == .ws ? Self.reportVoiceTimeoutSeconds : handoff.origin.voiceTimeoutSeconds
        reportVoiceTimeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(seconds))
            guard !Task.isCancelled, let self else { return }
            guard let close = self.handoff.timedOut(taskID: taskID, seconds: seconds) else { return }
            self.finish(close)
        }
    }

    /// 一通念好几条时两条之间的闹钟：网关说了别挂，却迟迟没有下一句，也没说念完了。
    private func armNextReportTimeout() {
        guard let taskID = handoff.taskID else { return }
        reportVoiceTimeout?.cancel()
        reportVoiceTimeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(Self.reportVoiceTimeoutSeconds))
            guard !Task.isCancelled, let self, let close = self.handoff.released(taskID: taskID) else { return }
            AppLog.warn("播报 \(taskID) 之后等不到下一句，收线")
            // 告诉网关这通没了，别再往里念。
            self.client.send(.reportDecline(taskID: taskID))
            self.finish(close)
        }
    }

    /// 这通"电话"到此为止：留一行说明是谁收的线、为什么，然后真的收掉。
    ///
    /// **所有收线都从这一个口子走**（念完、超时、连接断），不然「是我们挂的
    /// 还是系统挂的」又会变回一笔糊涂账。
    private func finish(_ close: ReportHandoff.Close) {
        MainThread.assertOnMain("finish(report)")
        reportVoiceTimeout?.cancel()
        reportVoiceTimeout = nil
        reportHangUpTask?.cancel()
        #if os(iOS)
        let unreachable = pushAnswerFinished(close)
        #endif
        switch close {
        case .spokenThrough:
            AppLog.info("播报 \(close.taskID) \(close.reason)")
        case .neverSpoke, .gatewayLost:
            AppLog.warn("播报 \(close.taskID) \(close.reason)")
        }
        #if os(iOS)
        if let last = handoff.endedOn, last != close.taskID, !close.isSpokenThrough {
            // 一通念好几条，断在后面那条上：接起来的那条听过了，没听完的是这一条。
            noteReportEnded(taskID: close.taskID, .closed(.spokenThrough(taskID: close.taskID)))
            noteReportEnded(taskID: last, .closed(close))
        } else {
            noteReportEnded(taskID: close.taskID, .closed(close))
        }
        if micNoticeTaskID == close.taskID {
            micNoticeTaskID = nil
            if close.isSpokenThrough {
                AppLog.info("播报 \(close.taskID) 念完：麦克风没授权，没接着通话，发通知说明")
                alerts.post(.micNeeded, taskID: nil)
            }
        }
        if inCall, close.isSpokenThrough, calls.hasCall(taskID: close.taskID) {
            // 汇报念完了，电话不挂，转成持续通话（见 acceptReport）。
            calls.adoptAsContinuous(taskID: close.taskID)
            AppLog.info("播报 \(close.taskID) 念完，电话不挂，转持续通话")
            return
        }
        guard calls.hasCall(taskID: close.taskID) else {
            endCallKitOwnership(why: close.reason)
            if inCall { continuousEnded(why: close.reason) }
            return
        }
        // 连不上 Mac（推送叫醒后）：先让那段下降的提示音放完再收线。
        let delay = close.isSpokenThrough ? Self.reportHangUpGraceSeconds : (unreachable ? 1.2 : 0)
        reportHangUpTask = Task { @MainActor [weak self] in
            if delay > 0 { try? await Task.sleep(for: .seconds(delay)) }
            guard !Task.isCancelled, let self else { return }
            self.calls.end(taskID: close.taskID, why: close.reason)
            self.endCallKitOwnership(why: close.reason)
        }
        #endif
    }

    /// 把音频会话的归属从 CallKit 手里要回来。**漏了这一步整个 App 的音频会
    /// 静默失效**（`AudioIO.activateSession` 从此不再 setActive），所以它挂在
    /// 收线和收铃两条路上，重复调是幂等的。
    private func endCallKitOwnership(why: String) {
        #if os(iOS)
        audio.endCallKitCall(reason: why)
        #endif
    }

    /// - Parameter bySystem: 不是用户按的，系统自己把这通结束了：当没听到处理，不替用户「拒接」。
    func declineReport(taskID: String, bySystem: Bool = false) {
        MainThread.assertOnMain("declineReport")
        guard !taskID.isEmpty else { return }
        // 用户在播报念到一半时按红键挂断，走的也是这条路（CXEndCallAction →
        // onDecline）。服务端那边这条播报的响铃早就被 accept 摘掉了，
        // report_decline 落空是无害的，但日志要说清是哪一种。
        #if os(iOS)
        // 自检来电挂断：只把铃和会话归属收干净，**不往网关发 report_decline**
        // ——那个 task_id 服务端压根不认识。
        if CallSelfTest.isSelfTestTask(taskID) {
            CallSelfTestRunner.log("自检来电 \(taskID) 结束（用户挂断）")
            clearRing(taskID: taskID, why: "自检来电结束")
            return
        }
        #endif
        AppLog.info("\(bySystem ? "系统结束了" : "稍后 / 挂断") \(taskID)（此刻状态 \(handoff.step)）")
        let answering = handoff.taskID == taskID
        var ringing = !answering && incomingReport?.taskID == taskID
        #if os(iOS)
        ringing = ringing || (!answering && pushRings.has(taskID))
        let ending: MissedReport.Ending
        if bySystem {
            ending = .systemEnded
        } else if answering {
            ending = handoff.isSpeaking ? .hungUpWhileSpeaking : .hungUpBeforeVoice
        } else if ringing {
            // 推送叫醒、还没连上 Mac 的，这时候还不知道是汇报还是「要你批准」。
            ending = .declined(needsDecision: incomingReport?.taskID == taskID ? incomingReport?.needsDecision : nil)
        } else {
            ending = .alreadyOver
        }
        #endif
        handoff.forget(taskID: taskID)
        reportVoiceTimeout?.cancel()
        reportVoiceTimeout = nil
        #if os(iOS)
        endRing(taskID: taskID, ending, why: "稍后 / 挂断 / 系统结束")
        // 在响的时候被系统结束的：不替用户拒接，网关那边照「没人接」走。
        if bySystem, !answering {
            pushRingResolved(taskID: taskID, why: "系统结束了来电")
            return
        }
        #else
        clearRing(taskID: taskID, why: "用户按了稍后 / 挂断")
        #endif
        #if os(iOS)
        if !client.send(.reportDecline(taskID: taskID, ringing: ringing)), ringing {
            // 推送叫醒后还没连上 Mac 就按了拒接：攒着，连上后补发（§3.4 第 5 步）。攒丢了网关按「没接」算，会再响。
            pendingDeclines.add(taskID, now: ProcessInfo.processInfo.systemUptime)
            AppLog.info("report_decline \(taskID) 先攒着，连上 Mac 后补发")
        }
        // 放在后面：还有没送出去的「稍后」时，后台时间先不还（见 `pushRingResolved`）。
        pushRingResolved(taskID: taskID, why: "稍后 / 挂断")
        #else
        client.send(.reportDecline(taskID: taskID, ringing: ringing))
        #endif
        #if os(iOS)
        if inCall { continuousEnded(why: "汇报没念完就挂了") }
        #endif
    }

    /// 别人接走了 / 超时 / 被拒 —— 服务端让收铃。
    private func dismissRing(taskID: String, reason: String, ended: String?) {
        MainThread.assertOnMain("dismissRing")
        AppLog.info("report_taken \(taskID) reason=\(reason)\(ended.map { "（\($0)）" } ?? "")")
        #if os(iOS)
        // 「这一轮已经结束了」（答 `ringing`）却正在接听这一条：那是接听和报到撞车（接听经 hello 的
        // open_report 抢先到了网关），这一通正在念，不收（真推送 §1.4）。
        if reason == ReportTakenReason.stale, handoff.taskID == taskID {
            AppLog.info("report_taken stale \(taskID)：已经接听了，不收线")
            pushRings.forget(taskID)
            return
        }
        endRing(taskID: taskID, .dismissed(reason: reason, ended: ended), why: "服务端收铃：\(reason)")
        pushRingResolved(taskID: taskID, why: "服务端收铃 \(reason)")
        handoff.forget(taskID: taskID)
        #else
        handoff.forget(taskID: taskID)
        clearRing(taskID: taskID, why: "服务端收铃：\(reason)")
        #endif
    }

    #if os(iOS)
    /// 收铃并收线，再按怎么结束的决定通知是留是撤（2026-12-29）。
    private func endRing(taskID: String, _ ending: MissedReport.Ending, why: String) {
        if incomingReport?.taskID == taskID { incomingReport = nil }
        noteReportEnded(taskID: taskID, ending)
        calls.end(taskID: taskID, why: why)
        endCallKitOwnership(why: why)
    }

    /// 没听到就留一条本地「未接」通知（顶掉同一条播报的响铃通知），听到 / 处理了就撤掉。
    private func noteReportEnded(taskID: String, _ ending: MissedReport.Ending) {
        // 这通已经没了：别让下一发 hello 再请网关念它——手机这头没人听，网关却会当念过了销账。
        if client.openReportTask == taskID { client.openReportTask = nil }
        if case .closed(.neverSpoke) = ending { client.send(.reportDecline(taskID: taskID)) }
        // 自己按过「稍后」了：网关随后的收铃、别的设备没人接，都不改那条通知。
        if missedReports.declined.contains(taskID) { return }
        let now = Int(Date().timeIntervalSince1970)
        switch MissedReport.notice(for: ending, connected: connection == .connected) {
        case .missed:
            alerts.post(.missed, taskID: taskID)
        case .unreachable:
            alerts.post(.unreachable, taskID: taskID)
        case .declined(let known):
            missedReports.noteDeclined(taskID, now: now)
            alerts.dismiss(taskID: taskID)
            alerts.post(.declined(known: known), taskID: taskID)
            AppLog.info("播报 \(taskID) 按了「稍后」，安静地留一条通知（知道是汇报=\(known)）")
            return
        case nil:
            // 已经为这通电话留了通知，这是迟到的收尾（我们自己请系统挂断后它回来的那一下）：别撤。
            if ending == .alreadyOver, missedReports.noticed.contains(taskID) { return }
            if case .declined = ending {
                missedReports.noteDeclined(taskID, now: now)
            } else {
                missedReports.noteSettled(taskID, now: now)
            }
            alerts.dismiss(taskID: taskID)
            return
        }
        AppLog.info("播报 \(taskID) 没听到（\(ending)），留一条本地通知")
        missedReports.noteNoticed(taskID)
    }
    #endif

    /// 收铃 **并且** 收线。用在"这条播报到此为止"的那几条路上。
    private func clearRing(taskID: String, why: String) {
        dismissRingUI(taskID: taskID)
        #if os(iOS)
        calls.end(taskID: taskID, why: why)
        #endif
        endCallKitOwnership(why: why)
    }

    /// **只收铃不收线**：撤掉系统通知和 App 内那条横幅，CallKit 通话原样挂着。
    ///
    /// 接听走的就是这条 —— 分开这两件事正是 M7 那条「接听后什么也没说就挂了」
    /// 的修法（见 `acceptReport`）。
    private func dismissRingUI(taskID: String) {
        if incomingReport?.taskID == taskID { incomingReport = nil }
        alerts.dismiss(taskID: taskID)
    }

    /// URL scheme 唤起：`speech2agent://report?session=&task=`。
    ///
    /// 冷启动（App 没在跑）和热启动（在后台）走同一条路：把 task_id 交给
    /// 下一发 `hello` 带上去，服务端等同一次 report_accept。已经连着的话
    /// 直接发一帧 —— 那时 hello 早发过了，等重连才念就太晚了。
    func handleOpenURL(_ url: URL) {
        MainThread.assertOnMain("handleOpenURL")
        if url.scheme == PairingLink.scheme, url.host == PairingLink.action {
            handlePairingURL(url)
            return
        }
        guard url.scheme == "speech2agent", url.host == "report" else {
            // **脱敏再记**：别的什么链接里带着 token 的话，原样写进 app.log 就落盘了。
            AppLog.warn("不认识的 URL：\(PairingLink.redacted(url))")
            return
        }
        let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        let taskID = items.first { $0.name == "task" }?.value ?? ""
        let sessionID = items.first { $0.name == "session" }?.value ?? ""
        guard !taskID.isEmpty else {
            AppLog.warn("URL 里没有 task：\(url.absoluteString)")
            return
        }
        AppLog.info("URL scheme 唤起：task=\(taskID) session=\(sessionID)")
        if client.isOpen {
            // 连接已经开出去了（哪怕还在握手）：直接发一帧。URLSession 会把
            // 它排在 hello 之后，服务端照常收得到。
            //
            // 判据是「socket 在不在」而不是「连上了没」：hello 在 openSocket()
            // 里同步就发了，这时候再往 openReportTask 里塞值已经晚了——验收时
            // 就是这么丢掉一条播报的（URL 比 hello 晚了 28 毫秒）。
            acceptReport(taskID: taskID)
        } else {
            // 还没连（真冷启动）。交给下一发 hello 带上去，一次往返就闭环。
            client.openReportTask = taskID
            if !sessionID.isEmpty { desiredSessionID = sessionID }
        }
    }

    /// `speech2agent://pair?...`：系统相机扫 Mac 上的配对码唤起。只解析、
    /// 校验，**不改设置**——等用户在同意页上点「同意并连接」（`agreeToConsent` → `confirmPairing`）。
    private func handlePairingURL(_ url: URL) {
        AppLog.info("收到配对链接：\(PairingLink.redacted(url))")
        #if os(iOS)
        switch PairingLink.parse(url) {
        case .success(let link):
            pairingError = nil
            consentRequest = .pairing(link)
        case .failure(let failure):
            AppLog.warn("配对链接不收：\(failure.message)")
            consentRequest = nil
            pairingError = failure.message
        }
        #else
        // Mac 自己连的是 127.0.0.1，没有「配对」这回事。
        AppLog.info("Mac 上不处理配对链接")
        #endif
    }

    #if os(iOS)
    private func applyCallKitDecision(_ decision: CallKitRegion.Decision) {
        let backend = SystemCallBackend.choose(
            callKitAllowed: decision.enabled, os: ProcessInfo.processInfo.operatingSystemVersion)
        calls.setBackend(backend, why: decision.logText)
        systemCallBackend = backend
        // 真推送（§3.2）：报不了系统来电就不要 VoIP 令牌、删掉 VoIP 登记，重发 `push_register`（不带 voip，
        // mode 仍是 ring，网关退到 alert 推送响铃）；开了再要回来。默认的包里 `pushRegistrar` 是 nil。
        applyPushPolicy(why: "CallKit 地区判断")
    }
    #endif

    /// 值班：退后台时保持音频会话，进程不死、WS 不断（iOS）。
    /// macOS 上是空操作——那边没有后台限制。
    func setOnDuty(_ on: Bool) {
        audio.setKeepAlive(on)
    }

    #if os(iOS)
    /// 手动报一通**自检来电**（第七轮）。入口只在「通话内发声自检」开着时
    /// 才出现在设置页里。
    ///
    /// **为什么需要它**：自检要验的是「接听之后通话里能不能出声」，而唯一
    /// 合法的起播时机是 CallKit 的 `didActivate`——没有一通真的来电就走不到
    /// 那儿。真实播报得先有一个跑完的 agent 任务，为了验一条音频链路去等一个
    /// 任务跑完，往返成本太高。
    ///
    /// **走的是和真播报一模一样的那条路**：先 `prepareForCallKitCall()` 配
    /// category，再 `reportNewIncomingCall`。不然自检验的就不是同一条链路了。
    func ringSelfTestCall() {
        MainThread.assertOnMain("ringSelfTestCall")
        let taskID = CallSelfTest.taskPrefix + String(UUID().uuidString.prefix(8))
        let aOnly = CallSelfTest.isAOnly
        let report = IncomingReport(
            sessionID: boundSession?.id ?? "", taskID: taskID,
            text: aOnly
                ? "通话内发声自检（只测探针 A）：接听后先播一声 3 秒的 440Hz 长鸣，停 0.5 秒，再补一声短促的 880Hz 收尾标记音"
                : "通话内发声自检：接听后会依次播 440 / 660 / 880 Hz 三段测试音",
            kind: "done"
        )
        CallSelfTestRunner.log(
            "手动触发自检来电 \(taskID)（\(aOnly ? "只测探针 A" : "三条探针 A/B/C")）"
        )
        // App 内那条横幅也挂上：万一 CallKit 的全屏 UI 又没起来，还能从横幅
        // 上按「接听」走同一条路（`acceptReport`）。
        incomingReport = report
        guard calls.isEnabled else {
            CallSelfTestRunner.log("系统来电关着，自检来电报不出去：自检验的就是系统通话里的发声")
            return
        }
        audio.prepareForCallKitCall()
        calls.report(report, title: "通话内发声自检")
    }
    #endif

    #if DEBUG
    /// 联调后门（仅 DEBUG）：`-autoTalk <秒>` = 进会话后自动按住说话若干秒
    /// 再松开。
    ///
    /// **为什么需要它**：模拟器上没法用脚本点屏幕，而「按住说话」是唯一
    /// 一条验不了的路 —— iPhone 15 首次验收就栽在「一帧都没发出去」上，
    /// 而这个坑在 CLI 上完全看不见。配上 `-autoOpenSession`，一条
    /// `simctl launch` 就能把「进会话 → 采集 → 发帧 → ASR」整条链路走完，
    /// 从网关日志里看结果。
    ///
    /// 只在 DEBUG 里编进去：Release 包里不该有一个能自己开麦克风的开关。
    private func scheduleAutoTalkIfNeeded() {
        guard !autoTalkFired else { return }
        let seconds = UserDefaults.standard.double(forKey: "autoTalk")
        guard seconds > 0 else { return }
        autoTalkFired = true
        AppLog.info("启动参数 -autoTalk \(seconds)：等问候语说完就自动按住说话 \(seconds) 秒")
        Task { @MainActor [weak self] in
            // 先让问候语说完，也给装麦克风 tap（要重启一次引擎）留出时间。
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard let self else { return }
            self.startTalking()
            try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            self.stopTalking()
        }
    }
    #endif

    private func title(of sessionID: String) -> String {
        sessions.first { $0.id == sessionID }?.displayTitle ?? AgentSessionInfo.fallbackTitle
    }

    // ── 手机本机识别（2026-10-20）──────────────────────

    /// 设置页「识别」下面那一行。
    var recognitionStatusLine: String {
        RecognitionSelector.statusLine(
            choice: settings.recognition,
            status: onDeviceStatus,
            gatewaySupportsClientASR: GatewayASRCapability.supports(gatewayCapabilities),
            active: clientASRActive
        )
    }

    /// 设置页「重试」：引擎 / 模型出过错的，收摊重来一遍。
    func retryRecognition() {
        AppLog.info("重试本机识别（上一次：\(onDeviceStatus.fallback?.reason ?? "无")）")
        recognition.shutdown(reason: "重试")
        onDeviceStatus = .checking
        prepareRecognitionIfWanted(force: true)
    }

    private func prepareRecognitionIfWanted(force: Bool = false) {
        #if os(iOS)
        guard settings.recognition == .onDevice else {
            onDeviceStatus = .idle
            return
        }
        if onDeviceStatus.isReady && !force { return }
        if case .downloading = onDeviceStatus, !force { return }
        recognition.prepare(language: settings.voiceLanguage)
        #else
        onDeviceStatus = .unavailable(.notOnThisPlatform)
        #endif
    }

    private func onDeviceStatusChanged(_ status: OnDeviceASRStatus) {
        // 设置已经改成火山了：晚到的「就绪」不算数。
        guard settings.recognition == .onDevice else { return }
        if onDeviceStatus != status {
            switch status {
            case .downloading: break  // 进度每半秒一次，不刷日志
            default: AppLog.info("本机识别状态：\(RecognitionSelector.statusLine(choice: .onDevice, status: status, gatewaySupportsClientASR: nil, active: false))")
            }
        }
        onDeviceStatus = status
        if status.isReady { maybeRequestClientASR() }
    }

    private func recognitionChoiceChanged(_ choice: RecognitionChoice) {
        AppLog.info("设置：识别改成「\(choice.label)」")
        switch choice {
        case .volcano:
            if clientASRActive || clientASRRequested {
                client.send(.asrMode(client: false))
            }
            clientASRRequested = false
            setClientASRActive(false)
            recognition.shutdown(reason: "设置改成火山")
            onDeviceStatus = .idle
        case .onDevice:
            prepareRecognitionIfWanted()
            maybeRequestClientASR()
        }
    }

    /// 能切就切到本机识别：引擎就绪、网关认、这条连接还没请求过、没按着按钮。
    private func maybeRequestClientASR() {
        guard connection == .connected, !clientASRActive, !clientASRRequested, !isTalking,
              GatewayASRCapability.supports(gatewayCapabilities) == true,
              RecognitionSelector.asksForClientASR(choice: settings.recognition, status: onDeviceStatus)
        else { return }
        clientASRRequested = true
        client.send(.asrMode(client: true))
        AppLog.info("请求网关改用手机本机识别（asr_mode client）")
    }

    /// 网关确认了 / 连接换了：这条连接用不用本机识别。
    private func setClientASRActive(_ on: Bool) {
        guard clientASRActive != on else { return }
        clientASRActive = on
        // 先拨闸再动识别器：关掉时下一帧就恢复送音频（网关已经切回火山、在等音频）。
        uplinkTextMode.set(on)
        recognition.setEnabled(on)
        recognitionListening = false
        if !on { liveCaption.dropUnfinished() }
        AppLog.info(on
            ? "本机识别开始用：手机不再送音频，送识别好的字"
            : "本机识别不用了（或连接换了）：回到火山，手机送音频")
        updateRecognitionGate()
        noteClientSpeechForLanguage()
    }

    /// 识别器跑坏了：这次启动里退回火山（设置页写原因、可以点重试）。
    private func clientASRFailed(_ why: String) {
        AppLog.warn("本机识别出错，自动改用火山：\(why)")
        onDeviceStatus = .unavailable(.engineFailed(why))
        if clientASRActive || clientASRRequested {
            client.send(.asrMode(client: false))
        }
        clientASRRequested = false
        setClientASRActive(false)
        recognition.shutdown(reason: "出错：\(why)")
    }

    // ── 语言（2026-11-28，`docs/2026-11-28-英文支持.md`）──────────

    /// 设置页「语言」改了：语音这一侧马上换（识别器换语种、系统语音换一门、告诉网关）；
    /// 界面字等下次启动（`AppSettings.languagePreference`）。
    private func voiceLanguageChanged() {
        let lang = settings.voiceLanguage
        AppLog.info("设置：语言改成 \(settings.languagePreference.rawValue)，语音用 \(lang.wire)（界面这次是 \(AppLanguage.ui.wire)）")
        speech.language = lang
        VoiceLanguageHint.current = lang
        // 播报：换一门语言的语音（用户在那门语言里选过的那个）。
        clientSpeech.system.setLanguage(lang, preferredVoice: settings.systemVoiceID(for: lang))
        refreshSystemVoices()
        // 识别：识别器是按语种起的，换语言 = 先回到火山（别让网关等着一个正在重起的识别器），
        // 收摊、按新语种重新准备；准备好了 `onDeviceStatusChanged` 会再请求本机识别。
        #if os(iOS)
        if settings.recognition == .onDevice {
            if clientASRActive || clientASRRequested {
                client.send(.asrMode(client: false))
            }
            clientASRRequested = false
            setClientASRActive(false)
            recognition.shutdown(reason: "换语言")
            onDeviceStatus = .checking
            prepareRecognitionIfWanted(force: true)
        }
        #endif
        // 网关：认 `lang_en` 才发（老网关不认这一帧）；没连上就等下次 hello 报。
        languageSpeechNotice = nil
        sendLanguageIfSupported()
    }

    private func sendLanguageIfSupported() {
        guard connection == .connected, GatewayLanguageCapability.sendsSetLanguage(gatewayCapabilities) else { return }
        client.send(.setLanguage(lang: settings.voiceLanguage.wire))
        AppLog.info("告诉网关换语言：\(settings.voiceLanguage.wire)")
    }

    /// 横幅上「开启本机语音」：识别、播报都改成手机本机。之后两样都真用上了（网关回了
    /// `asr_mode` / `tts_mode client`），`noteClientSpeechForLanguage` 再报一次语言，横幅撤掉。
    func enableClientSpeechForLanguage() {
        AppLog.info("横幅：为英文打开本机识别 + 本机播报")
        if settings.recognition != .onDevice { settings.recognition = .onDevice }
        if settings.speechOutput != .onDevice { settings.speechOutput = .onDevice }
    }

    /// 横幅上那个按钮有没有用：手机上、识别或播报还有一样没选本机。都选了还在提示，
    /// 是本机那条路此刻用不了（模型在下载 / 装不上）——按钮帮不上，设置页写着原因。
    var canEnableClientSpeech: Bool {
        Self.isPhone && (settings.recognition != .onDevice || settings.speechOutput != .onDevice)
    }

    /// 云端语音提示上的「开启本机语音」：识别、播报都改成手机本机（2026-11-30）。
    func enableClientSpeechForCloudNotice() {
        AppLog.info("横幅：Mac 没配云端语音，打开本机识别 + 本机播报")
        if settings.recognition != .onDevice { settings.recognition = .onDevice }
        if settings.speechOutput != .onDevice { settings.speechOutput = .onDevice }
    }

    /// 云端语音提示带不带按钮：这台手机真能用本机识别时才给（`CloudSpeechNotice.showsEnableButton`）。
    var canEnableClientSpeechForCloud: Bool {
        var systemSupportsOnDevice = false
        #if os(iOS)
        if #available(iOS 26.0, *) { systemSupportsOnDevice = true }
        #endif
        return CloudSpeechNotice.showsEnableButton(
            isPhone: Self.isPhone,
            systemSupportsOnDevice: systemSupportsOnDevice,
            status: onDeviceStatus,
            recognition: settings.recognition,
            speechOutput: settings.speechOutput
        )
    }

    /// 云端语音提示上的「×」：这条连接里不再挂。
    func dismissCloudSpeechNotice() {
        AppLog.info("横幅：收起「没配云端语音」")
        cloudSpeechNotice = nil
        cloudSpeechNoticeDismissed = true
    }

    /// 本机识别 / 播报的开关变了：英文横幅挂着、两样都用上了，就再报一次语言（网关重新判断，不再提示）。
    private func noteClientSpeechForLanguage() {
        // 两样都用上了，网关这边不再需要云端语音：那条提示也撤掉（2026-11-30）。
        if cloudSpeechNotice != nil, clientASRActive, clientTTSActive { cloudSpeechNotice = nil }
        guard languageSpeechNotice != nil, clientASRActive, clientTTSActive else { return }
        languageSpeechNotice = nil
        sendLanguageIfSupported()
    }

    /// 持续通话里手机该不该听：网关说「在听」、没静音、不是按着按住打断（那一句走按住那条）。
    private func updateRecognitionGate() {
        #if os(iOS)
        let shown = CallPhase.shown(wire: callPhase, agent: agentActivity)
        // 手机本机播报（2026-10-21）：手机自己在念的时候也不听——网关那边这时候本来就是
        // 「agent 在说」（等手机回念完），这一条是手机这头的保险。
        let on = clientASRActive && inCall && callStartSent && !callEndSent
            && shown == .listening && !callMute.muted && !talkIsCallInterrupt && !localSpeechActive
        #else
        let on = false
        #endif
        guard on != recognitionListening else { return }
        recognitionListening = on
        recognition.setCallListening(on)
    }

    /// 松手 / 强制松手：本机识别的这一句收尾或丢掉。
    private func releaseClientUtterance(_ release: TalkRelease) {
        if release.discards {
            liveCaption.dropUnfinished()
        }
        guard clientASRActive else { return }
        if release.discards {
            recognition.drop(reason: "强制松开")
        } else {
            recognition.release()
        }
    }

    /// 识别器那边一句话的进展。
    private func handleRecognition(_ output: ClientUtteranceTracker.Output) {
        let now = ProcessInfo.processInfo.systemUptime
        switch output {
        case .begin(let id, let ptt):
            guard clientASRActive else { return }
            client.send(.utteranceStart(id: id, ptt: ptt))
            liveCaption.begin(id: id, now: now)
            captionChanged()
            AppLog.info("本机识别：一句开始 \(id)（\(ptt ? "按住" : "通话里听到人声")）")
            noteCallActivity()
        case .partial(let id, let text):
            guard clientASRActive else { return }
            client.send(.transcript(id: id, text: text, final: false))
            liveCaption.update(id: id, text: text, now: now)
            asrPartial = text
            captionChanged()
            noteCallActivity()
        case .endpoint:
            break  // ClientRecognition 自己处理（叫识别器定稿），不会到这儿
        case .final(let id, let text, let latency):
            liveCaption.finish(id: id, text: text, now: now)
            asrPartial = ""
            noteHeard(text)
            captionChanged()
            guard clientASRActive else {
                AppLog.info("本机识别定稿 \(id) 到的时候已经不用本机识别了，不发")
                return
            }
            client.send(.transcript(id: id, text: text, final: true, latency: latency))
            asrLatency.add(latency)
            if text.isEmpty {
                AppLog.info("本机识别定稿 \(id)：（没听到内容）；\(latency.logText)")
            } else {
                AppLog.info("本机识别定稿 \(id)；\(latency.logText)；内容", content: text, limit: 60)
            }
            noteCallActivity()
        case .dropped(let id, let reason):
            liveCaption.drop(id: id)
            asrPartial = ""
            captionChanged()
            AppLog.info("本机识别：这一句作废 \(id)（\(reason)）")
        }
    }

    /// 底下「你说：…」那一行换成刚听到的这句，上一轮的「agent：…」跟着撤掉——留着就像是在回这一句
    /// （2026-12-29）。没听到内容（空的、只有标点）的不算一轮，两行都不动。
    private func noteHeard(_ text: String) {
        guard ClientUtteranceTracker.hasWords(text) else { return }
        asrFinal = text
        agentSay = ""
    }

    /// 字幕气泡变了：滚到底、排一个过期清理。
    private func captionChanged() {
        requestScrollToBottom()
        captionExpiry?.cancel()
        guard let bubble = liveCaption.bubble else { return }
        let wait = (bubble.final ? LiveCaption.finalLinger : LiveCaption.partialLinger) + 0.1
        captionExpiry = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(wait))
            guard !Task.isCancelled, let self else { return }
            if self.liveCaption.expire(now: ProcessInfo.processInfo.systemUptime) {
                self.requestScrollToBottom()
            } else {
                self.captionChanged()
            }
        }
    }

    private func logASRLatencySummary(when: String) {
        guard !asrLatency.isEmpty else { return }
        AppLog.info("\(asrLatency.summary)（\(when)）")
        asrLatency.reset()
    }

    // ── 手机本机播报（2026-10-21）──────────────────────

    /// 本机播报只做了 iPhone（Mac App 一直让网关合成；共享代码照样编得过）。
    private static var isPhone: Bool {
        #if os(iOS)
        return true
        #else
        return false
        #endif
    }

    /// 有没有这门语言的系统语音（名字是老的：2026-11-28 起看的是 `settings.voiceLanguage`，
    /// `systemVoices` 本来就只装着这门语言的）。
    private var hasChineseVoice: Bool { !systemVoices.isEmpty }

    /// 接线：合成器 → 下行播放队列 → 硬件播完 → `say_ack`。只在 init 里调一次。
    private func wireClientSpeech() {
        let audio = self.audio
        let lane = playbackLane
        let speech = clientSpeech
        // 每块排到下行播放队列上（和 say_start / say_abort / 网关推下来的音频同一条队列、同序）。
        // 轮到时这一句已经被停了（`stillLive` 为假）就不播。
        speech.play = { data, stillLive in
            lane.async {
                guard stillLive() else { return }
                audio.play(data)
            }
        }
        // 合成完了：封口这一句（和 say_end 那一下同一个动作），顺带问「是不是已经播完了」。
        speech.seal = { stillLive, done in
            lane.async {
                guard stillLive() else { return }
                AppLog.info(audio.utteranceSummary())
                done(audio.utteranceDrained)
            }
        }
        audio.onPlaybackDrained = { speech.playbackDrained() }
        speech.onAck = { [weak self] ack in MainThread.run { self?.handleSayAck(ack) } }
        speech.onActiveChanged = { [weak self] on in
            MainThread.run {
                guard let self else { return }
                self.localSpeechActive = on
                self.updateRecognitionGate()
            }
        }
        speech.onCloudChars = { [weak self] chars in MainThread.run { self?.settings.noteCloudChars(chars) } }
        speech.onFallback = { [weak self] why in MainThread.run { self?.lastSpeechFallback = why } }
        let secrets = self.secrets
        speech.volcano.credentials = { VolcanoTTSCredentials.load(from: secrets) }
        speech.volcano.setVoice(settings.cloudVoice)
        speech.system.setLanguage(settings.voiceLanguage, preferredVoice: settings.systemVoiceID(for: settings.voiceLanguage))
        refreshCloudKeyState()
        refreshSystemVoices()
        // 每次开连接：hello 里要不要带 `tts: client`。新连接，网关的确认要重新听。
        client.helloTTS = { [weak self] in
            guard let self else { return nil }
            self.setClientTTSActive(false)
            let ask = SpeechOutputSelector.asksForClientTTS(
                choice: self.settings.speechOutput, isPhone: Self.isPhone, hasChineseVoice: self.hasChineseVoice
            )
            self.clientTTSRequested = ask
            return ask ? "client" : nil
        }
        settings.$speechOutput
            .dropFirst()
            .removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] choice in self?.speechOutputChoiceChanged(choice) }
            .store(in: &cancellables)
        // 两门语言各存一个选择（2026-11-28）：只有此刻那门语言的那个生效。
        settings.$systemVoiceID
            .removeDuplicates()
            .sink { [weak self, weak speech] id in
                guard let self, self.settings.voiceLanguage == .zh else { return }
                speech?.system.setPreferredVoice(id)
            }
            .store(in: &cancellables)
        settings.$systemVoiceIDEn
            .removeDuplicates()
            .sink { [weak self, weak speech] id in
                guard let self, self.settings.voiceLanguage == .en else { return }
                speech?.system.setPreferredVoice(id)
            }
            .store(in: &cancellables)
        settings.$cloudVoice
            .removeDuplicates()
            .sink { [weak speech] voice in speech?.volcano.setVoice(voice) }
            .store(in: &cancellables)
        settings.$speechEngine
            .dropFirst()
            .removeDuplicates()
            .sink { [weak self] engine in
                AppLog.info("设置：本机播报的合成器改成「\(engine.label)」")
                self?.lastSpeechFallback = nil
            }
            .store(in: &cancellables)
        #if os(iOS)
        if settings.speechOutput == .onDevice {
            // 冷启动首块 250–530 毫秒（Mac 实测）：开 App 时先热身，不让它落在第一句话上。
            speech.prewarm()
        }
        #endif
    }

    /// 设置页「播报」下面那一行。
    var speechStatusLine: String {
        SpeechOutputSelector.statusLine(
            choice: settings.speechOutput,
            engine: settings.speechEngine,
            isPhone: Self.isPhone,
            hasChineseVoice: hasChineseVoice,
            gatewaySupportsClientTTS: GatewayTTSCapability.supports(gatewayCapabilities),
            active: clientTTSActive,
            hasCloudKey: hasCloudKey,
            lastFallback: settings.speechEngine == .volcano ? lastSpeechFallback : nil
        )
    }

    /// 设置页那句「只有标准语音」提示：系统里只装了标准质量的中文语音。
    var onlyStandardVoices: Bool { SystemVoicePicker.onlyStandard(systemVoices, language: settings.voiceLanguage) }

    /// 自动挑中的 / 用户选的那个系统语音。
    var activeSystemVoice: SystemVoiceInfo? {
        let preferred = settings.systemVoiceID(for: settings.voiceLanguage)
        return SystemVoicePicker.pick(systemVoices, preferred: preferred.isEmpty ? nil : preferred, language: settings.voiceLanguage)
    }

    /// 重新读一遍装着的系统语音（用户可能刚去系统设置里下载了增强 / 高级语音）。
    /// 列一遍要 55–80 毫秒（Mac 实测），不在主线程上做。
    func refreshSystemVoices() {
        clientSpeech.system.invalidateVoiceCache()
        let language = settings.voiceLanguage
        Task.detached(priority: .utility) { [weak self] in
            let voices = SystemVoicePicker.voices(SystemSpeechProvider.installedVoices(), language: language)
            await MainActor.run {
                // 读的时候语言又换了：作废，换语言那一下自己会再读一遍。
                guard let self, language == self.settings.voiceLanguage else { return }
                self.systemVoices = voices
                let picked = self.activeSystemVoice.map { "\($0.label)（\($0.id)）" } ?? "没有"
                AppLog.info("系统语音（\(language.wire)）\(voices.count) 个，用：\(picked)")
                // 连上网关时语音列表还没读完（hello 没带 tts）：读完了再补请求一次。
                self.maybeRequestClientTTS()
            }
        }
    }

    /// 设置页「保存」火山的 key：进钥匙串。**日志里只写存没存成，不写 key。**
    func saveCloudKey(appID: String, accessToken: String) {
        let ok = VolcanoTTSCredentials.save(appID: appID, accessToken: accessToken, to: secrets)
        refreshCloudKeyState()
        lastSpeechFallback = nil
        AppLog.info("火山直连的 key \(ok ? "已存进钥匙串" : "没存成")（完整：\(hasCloudKey)）")
    }

    /// 设置页「清除」。
    func clearCloudKey() {
        VolcanoTTSCredentials.save(appID: "", accessToken: "", to: secrets)
        refreshCloudKeyState()
        AppLog.info("火山直连的 key 已从钥匙串删掉")
    }

    /// 钥匙串里那串 App ID，设置页只显示尾巴（`VolcanoTTSCredentials.masked`）。存 / 删的时候刷新，
    /// 不在每次画界面时去读钥匙串。
    @Published private(set) var maskedCloudAppID = ""

    private func refreshCloudKeyState() {
        let creds = VolcanoTTSCredentials.load(from: secrets)
        hasCloudKey = creds != nil
        maskedCloudAppID = VolcanoTTSCredentials.masked(creds?.appID)
    }

    /// 能切就切到本机播报：iPhone、选了本机、网关认、这条连接还没请求过。
    private func maybeRequestClientTTS() {
        guard connection == .connected, !clientTTSActive, !clientTTSRequested,
              GatewayTTSCapability.supports(gatewayCapabilities) == true,
              SpeechOutputSelector.asksForClientTTS(
                  choice: settings.speechOutput, isPhone: Self.isPhone, hasChineseVoice: hasChineseVoice
              )
        else { return }
        clientTTSRequested = true
        client.send(.ttsMode(client: true))
        AppLog.info("请求网关改用手机本机播报（tts_mode client）")
    }

    /// 网关确认了 / 连接换了：这条连接用不用本机播报。
    private func setClientTTSActive(_ on: Bool) {
        guard clientTTSActive != on else { return }
        clientTTSActive = on
        if !on {
            clientSpeech.abort(id: nil, reason: "不用本机播报了")
        }
        AppLog.info(on
            ? "本机播报开始用：网关只送字，手机自己合成（\(settings.speechEngine.label)）"
            : "本机播报不用了（或连接换了）：回到网关合成、推音频")
        noteClientSpeechForLanguage()
    }

    private func speechOutputChoiceChanged(_ choice: SpeechOutputChoice) {
        AppLog.info("设置：播报改成「\(choice.label)」")
        switch choice {
        case .mac:
            if clientTTSActive || clientTTSRequested {
                client.send(.ttsMode(client: false))
            }
            clientTTSRequested = false
            setClientTTSActive(false)
        case .onDevice:
            maybeRequestClientTTS()
        }
    }

    /// 网关的 `say`：按设置挑合成器，交给 `ClientSpeech`。
    private func speakLocally(_ request: SayRequest) {
        if !clientTTSActive {
            // 网关在等回执：照样念（不念的话它会等满超时、把汇报当合成失败）。
            AppLog.warn("没确认本机播报却收到 say \(request.speechID)：照样在手机上念")
        }
        currentSayIsLocal = true
        speech.stop()
        // 演示模式只用系统语音：什么都不出手机。
        let plan = demoActive ? SpeechProviderPlan.system(fallback: nil) : SpeechProviderPlanner.plan(
            engine: settings.speechEngine, hasCloudKey: hasCloudKey,
            cap: settings.cloudCapToday, chars: request.text.count
        )
        if case .system(let fallback?) = plan { lastSpeechFallback = fallback }
        AppLog.info(
            "本机播报：收到 say \(request.speechID)（\(request.kind)·\(request.priority)，\(request.text.count) 字"
            + "\(request.fixed ? "，固定句" : "")）→ \(plan.usesCloud ? "火山直连" : "系统语音")"
        )
        clientSpeech.say(request, plan: plan, rate: settings.speechRate)
    }

    /// 设置页「试听」：用此刻的设置念一句（走真的那条路：合成 → 下行播放队列 → 播放引擎），
    /// 不发任何东西给网关。通话里不试听（别和通话的声音叠在一起）。
    func previewSpeech() {
        #if os(iOS)
        guard !inCall else {
            serverError = String(localized: "通话中不能试听，挂断后再试。")
            return
        }
        #endif
        previewCount += 1
        // 试听念语音这门语言的（2026-11-28）：界面可能还是上次启动的语言。
        let english = settings.voiceLanguage == .en
        let text = english
            ? "Hi, I'm your coding assistant. The task is done, and all tests passed."
            : "你好，我是你的编程助手。任务做完了，测试全部通过。"
        let request = SayRequest(speechID: "preview-\(previewCount)", text: text, kind: "preview", fixed: !english)
        let plan = SpeechProviderPlanner.plan(
            engine: settings.speechEngine, hasCloudKey: hasCloudKey,
            cap: settings.cloudCapToday, chars: text.count
        )
        let audio = self.audio
        clientSpeech.abort(id: nil, reason: "试听")
        playbackLane.async {
            audio.flushPlayback(inCall: false)
            audio.beginUtterance(text: text)
        }
        AppLog.info("试听本机播报（\(plan.usesCloud ? "火山直连" : "系统语音")，\(SpeechRateMapping.label(settings.speechRate))）")
        clientSpeech.say(request, plan: plan, rate: settings.speechRate)
    }

    /// `ClientSpeech` 的回执：发给网关，顺带打日志和延迟。试听的那几句不发。
    private func handleSayAck(_ ack: SayAckFrame) {
        let preview = ack.speechID.hasPrefix("preview-")
        let provider = ack.provider?.label ?? "-"
        switch ack.event {
        case .started:
            if let ms = ack.firstAudioMs, !preview { speechLatency.add(provider: provider, firstAudioMs: ms) }
            AppLog.info(
                "本机播报首包：\(ack.speechID) \(provider)，收到 say → 第一块音频 \(ack.firstAudioMs ?? -1) 毫秒"
                + (ack.fallback.map { "（\($0)）" } ?? "")
            )
        case .done:
            AppLog.info("本机播报播完：\(ack.speechID) \(provider)，播了 \(ack.playedMs ?? 0) 毫秒" + (ack.cloudChars > 0 ? "，火山直连 \(ack.cloudChars) 字" : "") + (ack.reason.map { "；\($0)" } ?? ""))
        case .aborted:
            AppLog.info("本机播报停了：\(ack.speechID)（\(ack.reason ?? "")），已播 \(ack.playedMs ?? 0) 毫秒")
        case .failed:
            AppLog.warn("本机播报没念出来：\(ack.speechID)（\(ack.reason ?? "")）")
        }
        guard !preview else { return }
        client.send(.sayAck(ack))
    }

    private func logTTSLatencySummary(when: String) {
        guard !speechLatency.isEmpty else { return }
        AppLog.info("\(speechLatency.summary)（\(when)）")
        speechLatency.reset()
    }

    // ── 收帧 ────────────────────────────────────────────

    private func handle(_ frame: ServerFrame) {
        MainThreadWatchdog.shared.mark("处理 WS 帧 \(frame.kindForWatchdog)")
        // 通话状态、会话状态、识别方式，哪一样变了都可能改「手机该不该听」。
        defer { updateRecognitionGate() }
        switch frame {
        case .asrPartial(let text):
            asrPartial = text
            liveCaption.serverPartial(text, now: ProcessInfo.processInfo.systemUptime)
            captionChanged()
            noteCallActivity()
        case .asrFinal(let text):
            noteHeard(text)
            asrPartial = ""
            liveCaption.serverFinal(text, now: ProcessInfo.processInfo.systemUptime)
            captionChanged()
            noteCallActivity()
        case .capabilities(let list, let server):
            gatewayCapabilities = Set(list)
            AppLog.info("网关能力：\(list.joined(separator: ", "))")
            noteServerVersion(server)
            maybeRequestClientASR()
            maybeRequestClientTTS()
            // 选项目：能力一到就拉一份列表（新会话页打开时再拉一次）。
            if GatewayProjectsCapability.supports(Set(list)) == true { client.send(.projectsFetch()) }
            #if os(iOS)
            // 真推送：网关报了 `push_v1` 才发 presence / ringing / push_register（老网关一帧都不多发）。
            pushCapabilitiesArrived(list)
            #endif
        case .ttsMode(let client):
            AppLog.info("网关确认播报方式：\(client ? "手机本机" : "网关合成（火山）")")
            if !client { clientTTSRequested = false }
            setClientTTSActive(client)
        case .say(let request):
            speakLocally(request)
        case .asrMode(let client):
            AppLog.info("网关确认识别方式：\(client ? "手机本机" : "火山")")
            if !client { clientASRRequested = false }
            setClientASRActive(client)
        case .utteranceDrop(let id, let reason):
            AppLog.info("网关不认本机识别的这一句 \(id)：\(reason)")
            recognition.drop(id: id, reason: "网关：\(reason)")
        case .callState(let active, let phase, let autoApprove, let capabilities):
            #if os(iOS)
            callPhase = phase
            // 通话里每帧状态都带着 task-server 的真值，顺手对一次表；但它可能是
            // 按 5 之前就排着的一帧，**不拿它判按钮那一下成没成**（见 `serverSays`）。
            if active, let autoApprove { applyAutoApprove(autoApprove, resolvesPress: false) }
            if active, inCall {
                // 网关认哪些通话能力（2026-10-13）。老网关不带这个键 = 空集（明确不认 mute）。
                callCapabilities = Set(capabilities ?? [])
            }
            if phase != .listening { noteCallActivity() }
            if !active, inCall, callStartSent {
                AppLog.warn("服务端说通话已经不在了（call_state active=false），本地仍在通话")
            }
            #else
            _ = (active, phase, autoApprove, capabilities)
            #endif
        case .sayStart(let text):
            agentSay = text
            // 新的一句：是不是手机自己合成，看随后来不来 `say`（2026-10-21）。
            currentSayIsLocal = false
            // 服务端要出声了：本地朗读必须先让路。两个声音叠在同一个扬声器上
            // 是灾难，两句都听不清（见 `LocalSpeech` 文件头）。
            speech.stop()
            // 这一句的播放账本从这里清零。规则和读法见 `PlaybackTally`。
            // 和下行音频排在同一条队列上（B1：主线程不碰播放引擎）。
            let audio = self.audio
            playbackLane.async {
                audio.beginUtterance(text: text)
                AppLog.info("服务端开念（\(text.count) 字，引擎在跑=\(audio.isEngineRunning)）：", content: text, limit: 40)
            }
            if handoff.heldNow != nil {
                reportVoiceTimeout?.cancel()
                reportVoiceTimeout = nil
            }
            if handoff.sayStarted() {
                // 等到了，闹钟撤掉。这一行也是「接听 → 出声」那条路上的最后
                // 一个锚点：它出现了，说明服务端确实在这条连接上念了。
                AppLog.info("播报 \(handoff.taskID ?? "?") 开始出声，撤掉超时闹钟")
                reportVoiceTimeout?.cancel()
                reportVoiceTimeout = nil
                #if os(iOS)
                stopConnectingCue()
                #endif
            }
        case .sayAbort(let reason, let speechID):
            // 「要你批准」念到一半就被决定掉了（2026-09-29）：网关已经停发，
            // 手机上缓冲的那几百毫秒也不许再响。通话里只清通话播放那一侧。
            // 手机本机播报（2026-10-21）：先同步掐断这一句的合成（带编号，只停这一句），再清缓冲。
            if speechID != nil || currentSayIsLocal {
                clientSpeech.abort(id: speechID, reason: "网关：\(reason)")
            }
            let audio = self.audio
            let inCall = self.inCall
            playbackLane.async { AppLog.info(SayAbort.apply(reason: reason, inCall: inCall, to: audio)) }
        case .sayEnd:
            // **这一行是 B 那条 bug 的判据**：N=0 就分得出是服务端没发还是
            // 我们没播，不用再猜第二次。
            let audio = self.audio
            if currentSayIsLocal {
                // 手机自己合成的这一句：合成完那一刻已经封过口、打过账（`ClientSpeech.seal`）。
                currentSayIsLocal = false
            } else {
                playbackLane.async { AppLog.info(audio.utteranceSummary()) }
            }
            if let close = handoff.sayEnded() {
                finish(close)
            } else if handoff.heldNow != nil, handoff.isSpeaking {
                armNextReportTimeout()
            }
        case .sessionList(let list):
            book.replaceAll(list)
            refreshAttention()
            scheduleSeenCheck()
            AppLog.info("收到会话列表：\(list.count) 条")
        case .sessionEvent(let session, let bound):
            apply(session: session, bound: bound)
        case .transcript(let event):
            append(event)
        case .permissionRequest(let request):
            receive(request)
        case .taskEvent(let task):
            // 状态变化在 transcript 和 session_event 里都看得到，不重复渲染。
            // 只记一件事：任务不在等你了（在别的设备上批了 / 拒了 / 取消了），它挂着的
            // 那几条请求在这边也算处理完——不然本地兜底的橙点会一直挂着（2026-10-05）。
            resolveRequests(of: task)
        case .report(let report):
            ring(report)
        case .reportTaken(let taskID, let reason, let ended):
            dismissRing(taskID: taskID, reason: reason, ended: ended)
        case .reportCall(let taskID, let now):
            // 上一条念过了：它那条「未接」/「稍后」通知撤掉。
            if let last = handoff.heldNow, last != now { alerts.dismiss(taskID: last) }
            if let now {
                AppLog.info("这通汇报电话接着念 \(now)，念完先不挂")
                handoff.hold(taskID: taskID, now: now)
            } else if let close = handoff.released(taskID: taskID) {
                AppLog.info("网关说在等的都念完了")
                finish(close)
            }
        case .status(let snapshot):
            // 控制台问的那一帧回来了。不记日志：面板开着时每几秒一帧。
            gatewayStatus = snapshot
            if !phoneEverSeen, !snapshot.phones.isEmpty {
                phoneEverSeen = true
                UserDefaults.standard.set(true, forKey: "phoneEverSeen")
            }
        case .autoState(let enabled):
            applyAutoApprove(enabled, resolvesPress: true)
        case .diff(let id, let load):
            guard !id.isEmpty else { break }
            diffLoads[id] = load
            if case .failed(let message) = load { AppLog.warn("取 diff \(id) 失败：\(message)") }
        case .sessionOp("model", let sessionID, let ok, let session, let message):
            // 换模型 / 强度（2026-11-14）：不走置顶那套乐观更新——胶囊等服务端确认了才变
            // （session_event 也会来一份）。
            if ok, let session {
                if boundSession?.id == session.id { boundSession = session }
                showModelNotice(session.modelChipText.map { String(localized: "下一句起用 \($0)") } ?? String(localized: "下一句起用新的设置"))
                AppLog.info("会话 \(sessionID) 换好了：\(session.modelChipText ?? "-")")
            } else {
                showModelNotice(message ?? String(localized: "没换成"))
                AppLog.warn("会话 \(sessionID) 换模型没成：\(message ?? "-")")
            }
        case .sessionOp(let op, let sessionID, let ok, let session, let message):
            if let notice = book.finish(op: op, sessionID: sessionID, ok: ok, session: session, message: message) {
                AppLog.warn("会话操作 \(op) \(sessionID) 失败，已回滚：\(notice)")
                rolledBack(op: op, sessionID: sessionID, notice: notice)
            } else if ok {
                AppLog.info("会话操作 \(op) \(sessionID) 成功")
            }
            refreshAttention()
        case .language(let lang, let required):
            gatewayLanguage = lang
            AppLog.info("网关确认语言：\(lang.wire)（要手机本机语音=\(required)）")
            if !required { languageSpeechNotice = nil }
        case .projects(let list):
            handle(projects: list)
        case .projectAccess(let access):
            handle(projectAccess: access)
        case .projectError(let error):
            handle(projectError: error)
        case .error(let message, let code):
            // 申请被限流 / 冷却 / 不让申请（`access_too_many` 等）：说在申请那一行，不挂红横幅。
            if let code, code.hasPrefix("access_") || code == "project_access_failed" {
                projectStore.mutate { $0.receiveAccessFailure(message) }
                AppLog.warn("申请没成：\(code)")
                return
            }
            if ServerFrame.isHandshakeFailure(message: message, code: code) {
                AppLog.warn("这条连接没握上手（\(message)），等重连")
                return
            }
            if code == GatewayLanguageCapability.needsClientSpeechCode {
                // 英文要手机本机识别 + 播报（2026-11-28）。网关照常干活，这条只是提示：单独一条横幅，
                // 带「开启本机语音」；两样都用上了自己撤（`noteClientSpeechForLanguage`）。
                AppLog.warn("网关提示：这门语言要手机本机识别和播报（\(message)）")
                languageSpeechNotice = message.isEmpty
                    ? String(localized: "英文要用手机本机识别和播报，Mac 上的火山语音只会说中文。")
                    : message
                return
            }
            if code == CloudSpeechNotice.code {
                // 这台 Mac 没配云端语音（2026-11-30）：不是故障，是提示——橙色横幅，iPhone 上能开本机语音
                // 就带按钮（`CloudSpeechNotice`）。这条连接里收起过就不再挂。
                AppLog.warn("网关提示：这台 Mac 没配云端语音（收起过=\(cloudSpeechNoticeDismissed)）")
                guard !cloudSpeechNoticeDismissed else { return }
                cloudSpeechNotice = message.isEmpty ? CloudSpeechNotice.fallbackMessage : message
                return
            }
            serverError = message
            #if os(iOS)
            // 网关说上行没声音（`code=no_audio`）：记下来，取消静音时撤（`MuteAlarm`）。
            if inCall, code == ServerFrame.noAudioCode { callUplinkAlarm = message }
            #else
            _ = code
            #endif
            AppLog.warn("服务端 error：\(message)")
        case .unauthorized:
            // token 不对。停不停重试、界面怎么说，都是 `GatewayClient` 那一层
            // 的事（它先看到这一帧）；这里不挂 serverError——那条红横幅说的
            // 是「服务端出故障了」，而这是「配对失效了」，状态卡片会说。
            AppLog.warn("服务端拒绝了 token（鉴权失败）")
        case .imageAck(let uploadID, let sessionID, let ok, let image, let message):
            handleImageAck(uploadID: uploadID, sessionID: sessionID, ok: ok, image: image, message: message)
        case .imagePending(let sessionID, let list):
            tray.reconcile(sessionID: sessionID, images: list)
        case .image(let result):
            images.receive(result)
        case .models(let menu):
            modelFetchGate.received(provider: menu.provider, now: ProcessInfo.processInfo.systemUptime)
            // 一样的就不写：写了 = `objectWillChange` 一次，整页（连同打开着的菜单）重画。
            if modelStore.menus[menu.provider] != menu { modelStore.menus[menu.provider] = menu }
            AppLog.info("\(menu.provider) 的模型：\(menu.models.count) 个（\(menu.source)），默认 \(menu.defaultModel)")
        case .providers(let menu):
            providerMenu = menu
            AppLog.info("可选的 AI 接口：\(menu.choices.map(\.id).joined(separator: ", "))（默认 \(menu.defaultID)）")
        case .pushState(let state):
            #if os(iOS)
            handlePushState(state)
            #else
            _ = state
            #endif
        case .pushTest(let result):
            #if os(iOS)
            pushTestResult = result
            AppLog.info("推送试发：\(result.what) ok=\(result.ok)\(result.code.map { " code=\($0)" } ?? "")")
            #else
            _ = result
            #endif
        case .unknown:
            break
        }
    }

    private func apply(session: AgentSessionInfo, bound: Bool) {
        book.upsert(session)
        refreshAttention()
        scheduleSeenCheck()

        guard bound else {
            // 正看着的这个会话自己变了（2026-11-08）：最常见的是 task-server 把首条指令截的
            // 那截标题换成了概括出来的。会话页顶上的标题读的是 `boundSession`，不跟上的话
            // 要退出再进来才会变。只换快照，不碰 transcript。
            if boundSession?.id == session.id { boundSession = session }
            return
        }
        // 服务端说「你现在绑在这个会话上」。可能是我们 session_open 的答复，
        // 也可能是没发 session_open 就派活、由服务端替我们选的那个 —— 后者
        // 的 id 和 desiredSessionID（"new" / "latest"）对不上，所以这里
        // 一律以服务端给的为准。
        if boundSession?.id != session.id {
            items.removeAll()
            renderer.reset()
            lastSeq = 0
            shownTaskIDs = []
            diffLoads.removeAll()
        }
        // 托盘跟着会话走（2026-11-01）：换了会话就清空，等这个会话的 `image_pending`。
        tray.bind(session.id)
        boundSession = session
        desiredSessionID = session.id
        desiredWorkdir = nil
        desiredProvider = nil
        desiredModel = nil
        desiredEffort = nil
        desiredProjectID = nil
        projectStore.mutate { $0.denial = nil; $0.access.reset() }
        AppLog.info("已绑定会话 \(session.id) \(LogPrivacy.path(session.workdir)) 标题", content: session.displayTitle)
        claimPendingRequests()
        #if DEBUG
        scheduleAutoTalkIfNeeded()
        #endif
    }

    private func append(_ event: TranscriptEvent) {
        guard event.seq > lastSeq else { return }  // 补齐和实时流会重叠，按 seq 去重
        lastSeq = event.seq
        if let taskID = event.taskID { shownTaskIDs.insert(taskID) }
        guard let line = renderer.line(for: event) else { return }
        // 每条都记一行。日志噪不噪是次要的 —— 会话页上滚过去的东西，
        // 事后只能从这里回看（ws-client 那边是直接打在终端上的）。
        AppLog.info("transcript #\(event.seq) \(event.kind) \(line.toolName)", content: line.text, limit: 60)
        if let target = line.replaces,
           let index = items.firstIndex(where: { $0.id == "line-\(target)" }) {
            // 文件改动顶替掉它那一行「· Edit 路径」，位置不变（见 `TerminalLine.replaces`）。
            var merged = line
            merged.id = target
            items[index] = .line(merged)
            return
        }
        items.append(.line(line))
        // 「▶ 你：…」那一行到了：说完了的字幕气泡功成身退（不然同一句出现两遍）。
        if line.style == .userInstruction {
            liveCaption.instructionLineArrived()
        }
        requestScrollToBottom()
        // 权限那一行的按钮，在决定下来之后就该消失。
        if case .decision = line.style { markLatestAnswered() }
        scheduleSeenCheck()
    }

    private func markLatestAnswered() {
        for case .permission(let request) in items.reversed() where !answered.contains(request.requestID) {
            answered.insert(request.requestID)
            return
        }
    }

    private func receive(_ request: PermissionRequest) {
        guard !request.requestID.isEmpty, !shown.contains(request.requestID) else { return }
        requests[request.requestID] = request
        guard request.sessionID == boundSession?.id else {
            // 别的会话在等授权：列表页上记个红点，但不往当前终端里塞 ——
            // 否则用户按的是屏幕上没有上下文的那件事。
            attentionSessions.insert(request.sessionID)
            AppLog.info("其它会话 \(request.sessionID) 在等授权")
            return
        }
        show(request)
    }

    private func show(_ request: PermissionRequest) {
        shown.insert(request.requestID)
        items.append(.permission(request))
        requestScrollToBottom()
        AppLog.info("权限请求 \(request.requestID) kind=\(request.kind) tool=\(request.tool)")
    }

    /// 绑定之前收到的请求，现在才认得出是不是自己的。
    private func claimPendingRequests() {
        guard let sessionID = boundSession?.id else { return }
        attentionSessions.remove(sessionID)
        for request in requests.values
        where request.sessionID == sessionID && !shown.contains(request.requestID) {
            show(request)
        }
    }

    /// 本地兜底的「等你批准」跟着服务端走（2026-10-05）。
    ///
    /// `attentionSessions` 只管**等批准**（橙点）：权限请求可能比带着计数的会话事件先到。
    /// 汇报（蓝点）完全以服务端的 `unread_reports` 为准——它在会话页上看过就清零，本地
    /// 不能再留一份，否则就是「服务端已读、本地还挂着红点」。以前这里按 `needsAttention`
    /// （含未读汇报）往集合里塞，又特意跳过当前会话不清，从会话页退出来红点照挂。
    private func refreshAttention() {
        for session in sessions {
            if session.archived {
                // 归档的会话不在列表里：本地兜底的橙点也别留（角标本来就不数它）。
                attentionSessions.remove(session.id)
            } else if session.needsDecision {
                attentionSessions.insert(session.id)
            } else if !requests.values.contains(where: {
                $0.sessionID == session.id && !answered.contains($0.requestID)
            }) {
                attentionSessions.remove(session.id)
            }
        }
    }

    /// task 事件说这个任务不在等你了：它挂着的请求在这边也算答过了。
    private func resolveRequests(of task: [String: JSONValue]) {
        guard let taskID = task["id"]?.stringValue, !taskID.isEmpty,
              let status = task["status"]?.stringValue,
              !["needs_confirm", "needs_plan", "needs_choice"].contains(status) else { return }
        var changed = false
        for request in requests.values where request.taskID == taskID && !answered.contains(request.requestID) {
            answered.insert(request.requestID)
            changed = true
        }
        if changed { refreshAttention() }
    }

    // ── 红点「显示过就算读过」（2026-10-05）─────────────────

    /// 「正在看哪个会话」可能变了（进出会话页、前后台、进出通话、连接重建）：变了就
    /// 告诉网关，顺手看看有没有该记成已读的汇报。
    private func updateViewing() {
        guard client.isOpen else { return }
        let target = ReadReceipts.viewingSession(
            appActive: appIsActive, boundSessionID: boundSession?.id, inCall: inCall
        )
        if let change = receipts.viewingChanged(to: target) {
            client.send(.viewing(sessionID: change))
            AppLog.info(change.map { "正在看会话 \($0)（前台、会话页开着）" } ?? "没在看任何会话")
        }
        scheduleSeenCheck()
    }

    /// 节流而不是去抖：一个跑得正欢的会话每秒十几条 transcript，去抖的话只要它一直在
    /// 推就一直发不出去，而前一条汇报的蓝点就一直挂着。
    private func scheduleSeenCheck() {
        guard receipts.viewing != nil, seenCheck == nil else { return }
        seenCheck = Task { @MainActor [weak self] in
            // 等这一波补齐 / 这一屏画完：第一次打开积压的会话时，几百条 transcript
            // 是在同一轮里一口气进来的。
            try? await Task.sleep(for: .milliseconds(300))
            guard let self else { return }
            self.seenCheck = nil
            guard !Task.isCancelled else { return }
            self.sendSeenIfNeeded()
        }
    }

    private func sendSeenIfNeeded() {
        guard client.isOpen, !inCall, let viewing = receipts.viewing, viewing == boundSession?.id else { return }
        let unread = sessions.first(where: { $0.id == viewing })?.unreadReports ?? 0
        guard let seen = receipts.seenToSend(unread: unread, upto: lastSeq) else { return }
        if client.send(.reportsSeen(sessionID: seen.sessionID, uptoSeq: seen.uptoSeq)) {
            AppLog.info("汇报已显示：reports_seen \(seen.sessionID) 到 #\(seen.uptoSeq)（服务端说未读 \(unread)）")
            alerts.dismissSeen(taskIDs: shownTaskIDs)
        }
    }
}

#if os(iOS)
// ── 真推送（2026-12-05，WP5，docs/2026-12-05-真推送设计.md §3）──────────────
//
// 放在这个文件里（而不是另起一个文件）是为了能碰 `handoff`、`client` 这些 private 成员，又不把它们
// 改成 internal。判断都在 `Protocol/Push*.swift`（有单测），这里只是接线。
//
// **默认的包**（`BuildFlavor.hasPush` 为假）：`pushRegistrar` 是 nil——不建 PushKit、不要 APNs 令牌、
// 不找中继、不发 `push_register` / `push_unregister`。仍然会做的只有设计 §5.1 写明的那几样：hello 带
// `device_id` / `presence`（老网关不认、不碍事）；网关报了 `push_v1` 时发 `presence` 变化和 `ringing` 回执
// （没有推送登记的设备，网关照旧走 WS 响铃，见 `push.py` 的 `ring_plan`）。
extension AppModel {
    // ── 接线 ─────────────────────────────────────────

    /// `init` 里调一次（iOS）。
    fileprivate func wirePush() {
        client.helloDeviceID = { [weak self] in self?.deviceID }
        client.helloPresence = { [weak self] in
            guard let self else { return nil }
            // 新连接：hello 带的就是此刻的 presence；还在账上的铃要在新连接上重新报到；网关的推送状态重新听。
            let presence = self.currentPresence()
            self.presenceSync.helloSent(presence)
            self.pushRings.connectionReset()
            self.pushGatewayState = nil
            return presence
        }
        calls.onCallsChanged = { [weak self] in self?.presenceMayHaveChanged() }
        $inCall.removeDuplicates().dropFirst()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.presenceMayHaveChanged() }
            .store(in: &cancellables)
        settings.$onDuty.removeDuplicates().dropFirst()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.presenceMayHaveChanged() }
            .store(in: &cancellables)
        alerts.onPushTapped = { [weak self] taskID in
            self?.pushRings.notePushTap(taskID: taskID, now: ProcessInfo.processInfo.systemUptime)
        }
    }

    /// `AppRuntime.didFinishLaunching` 里调（只在编进了推送的包里）：接好 VoIP 推送和登记变化，
    /// **在 `PushRegistrar.startAtLaunch()` 建 `PKPushRegistry` 之前**。
    func attachPush(_ registrar: PushRegistrar) {
        guard pushRegistrar == nil else { return }
        pushRegistrar = registrar
        registrar.onVoipPush = { [weak self] payload, completion in
            guard let self else {
                completion()
                return
            }
            self.handleVoipPush(payload, completion: completion)
        }
        registrar.onCredentialsChanged = { [weak self] in
            guard let self else { return }
            self.refreshPushAvailability()
            self.syncPushWithGateway(why: "中继登记变了")
        }
        settings.$pushCallbackMode.removeDuplicates().dropFirst()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.applyPushPolicy(why: "回拨方式变了") }
            .store(in: &cancellables)
        // 通知权限给没给是 `push_register.alert_ok`，变了重发。
        alerts.$authorized.removeDuplicates().dropFirst()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.applyPushPolicy(why: "通知权限变了") }
            .store(in: &cancellables)
    }

    // ── 给设置页（WP6）的 ────────────────────────────────

    /// 用户选的回拨方式（默认来电）。
    var pushMode: PushCallbackMode { settings.pushCallbackMode }

    /// 改回拨方式（设置页用；WP6 之前没有入口，一直是默认的来电）。
    func setPushMode(_ mode: PushCallbackMode) {
        guard settings.pushCallbackMode != mode else { return }
        AppLog.info("推送：回拨方式 \(settings.pushCallbackMode.rawValue) → \(mode.rawValue)")
        settings.pushCallbackMode = mode
    }

    /// 设置页「发一条试试」。返回帧发没发出去（结果看 `pushTestResult`）。
    @discardableResult
    func sendPushTest(_ what: PushTestWhat = .notice) -> Bool {
        guard client.isOpen, PushCapability.supported(Array(gatewayCapabilities ?? [])) else { return false }
        pushTestResult = nil
        return client.send(.pushTest(what: what))
    }

    /// APNs 环境（诊断用）。默认的包里是 nil。
    var pushEnvironment: ApsEnvironment.Detection? { pushRegistrar?.environment }

    /// Mac 那边确认过这台手机的推送登记（收到过 `push_state active`；换 Mac / 关掉时清）。设置页状态行用：
    /// 还没确认时说「连上 Mac 后就能用」。不 `@Published`——它只和 `pushGatewayState` 一起变。
    var pushRegisteredWithGateway: Bool { registeredWithGateway }

    /// 最近一次连上的网关报没报 `push_v1`（nil = 这次启动还没连上过）。诊断行用。
    var pushGatewayAdvertised: Bool? { lastGatewaySupportsPush }

    // ── 策略 ─────────────────────────────────────────

    private var pushInputs: PushRegistrationPolicy.Inputs {
        PushRegistrationPolicy.Inputs(
            // 没配对、没同意、演示模式：不向系统要令牌、不去中继登记（2026-12-09）。
            // 推送令牌只在「连上自己的 Mac」之后才有用，同意页上也是这么说的。
            buildHasPush: BuildFlavor.hasPush && pushRegistrar != nil && settings.configured && connectionAllowed,
            relayConfigured: pushRegistrar?.relay != nil,
            systemCallEnabled: systemCallBackend.ringsAsCall,
            mode: settings.pushCallbackMode,
            notificationsAuthorized: alerts.authorized
        )
    }

    private var gatewaySupportsPush: Bool {
        PushCapability.supported(Array(gatewayCapabilities ?? []))
    }

    private static let registeredKey = "pushRegisteredWithGateway"
    private var registeredWithGateway: Bool {
        get { UserDefaults.standard.bool(forKey: Self.registeredKey) }
        set { UserDefaults.standard.set(newValue, forKey: Self.registeredKey) }
    }

    /// 地区闸 / 回拨方式 / 通知权限变了，或者刚启动：按策略向系统要令牌，再对网关重发一次登记。
    func applyPushPolicy(why: String) {
        if let registrar = pushRegistrar {
            registrar.apply(PushRegistrationPolicy.system(pushInputs), blocking: calls.needsBlockingPushDelivery)
        }
        refreshPushAvailability()
        syncPushWithGateway(why: why)
    }

    private func refreshPushAvailability() {
        let next = PushRegistrationPolicy.availability(
            pushInputs,
            gatewaySupportsPush: lastGatewaySupportsPush ?? true,
            gatewayState: pushGatewayState?.status,
            heldKinds: pushRegistrar?.heldKinds ?? []
        )
        if next != pushAvailability { pushAvailability = next }
    }

    /// 对网关发 `push_register` / `push_unregister`（`PushRegistrationPolicy.gateway` 说了算）。
    /// 只在连着、网关报了 `push_v1` 时发；幂等，网关整条替换。
    private func syncPushWithGateway(why: String) {
        guard client.isOpen, gatewaySupportsPush else { return }
        let action = PushRegistrationPolicy.gateway(
            pushInputs, gatewaySupportsPush: true,
            heldKinds: pushRegistrar?.heldKinds ?? [], registeredWithGateway: registeredWithGateway
        )
        switch action {
        case .none:
            return
        case .register(let mode, let alertOK, let kinds):
            guard let registrar = pushRegistrar, let relay = registrar.relay else { return }
            let handles = registrar.handles(for: kinds)
            guard !handles.isEmpty else { return }
            let info = Bundle.main.infoDictionary
            let app = [info?["CFBundleShortVersionString"] as? String, (info?["CFBundleVersion"] as? String).map { "(\($0))" }]
                .compactMap { $0 }.joined(separator: " ")
            let registration = PushRegistration(
                relay: relay.absoluteString, env: registrar.environment.environment, mode: mode, alertOK: alertOK,
                handles: handles, app: app,
                staleFingerprints: UserDefaults.standard.stringArray(forKey: StaleFingerprints.defaultsKey) ?? []
            )
            if client.send(.pushRegister(registration)) {
                AppLog.info("推送：push_register（\(why)）mode=\(mode.rawValue) alert_ok=\(alertOK) kinds=\(kinds.map(\.rawValue).joined(separator: ","))")
            }
        case .unregister:
            if client.send(.pushUnregister) {
                registeredWithGateway = false
                AppLog.info("推送：push_unregister（\(why)）")
            }
        }
    }

    /// 握手后的 `capabilities` 到了。
    fileprivate func pushCapabilitiesArrived(_ list: [String]) {
        let supported = PushCapability.supported(list)
        lastGatewaySupportsPush = supported
        refreshPushAvailability()
        guard supported else { return }
        // hello 之后到现在 presence 要是变过（比如握手那一会儿退到了后台），补一帧。
        presenceMayHaveChanged()
        flushRingAcks()
        syncPushWithGateway(why: "连上")
    }

    fileprivate func handlePushState(_ state: PushState) {
        pushGatewayState = state
        AppLog.info("推送：网关说 push_state \(state.status) kinds=\(state.kinds.map(\.rawValue).joined(separator: ","))\(state.reason.map { " reason=\($0)" } ?? "")")
        switch state.status {
        case .active:
            registeredWithGateway = true
        case .reregister:
            // 网关那边某个 handle 在中继失效了（410 / 401）：全部重新登记，登记上了 `onCredentialsChanged` 重发。
            pushRegistrar?.renewAll(why: "网关说 handle 失效了")
        case .disabled, .relayRefused, .unknown:
            break
        }
        refreshPushAvailability()
    }

    /// 取消配对 / 换 Mac（§1.3 生命周期表）：连着老 Mac 就先 `push_unregister`，再去中继换一对新 handle
    /// （同一个令牌、新 secret），老 Mac 手里那份推过来的 `g` 就对不上了。
    fileprivate func pushPairingChanged(why: String) {
        if client.isOpen, gatewaySupportsPush, registeredWithGateway {
            client.send(.pushUnregister)
            AppLog.info("推送：\(why)，先对老 Mac 发 push_unregister")
        }
        registeredWithGateway = false
        pushGatewayState = nil
        pushRegistrar?.renewAll(why: why)
    }

    // ── presence ────────────────────────────────────

    private func currentPresence() -> PushPresence {
        PushPresence.make(sceneActive: appIsActive, dutyEffective: settings.onDuty, inCall: inCall,
                          callKitCallActive: calls.hasAnyCall)
    }

    /// 前后台 / 值班 / 通话 / CallKit 来电变了：变了就发 `presence`（要网关报过 `push_v1`）。
    fileprivate func presenceMayHaveChanged() {
        guard client.isOpen, gatewaySupportsPush else { return }
        let presence = currentPresence()
        guard presenceSync.shouldSend(presence) else { return }
        if client.send(.presence(presence)) {
            AppLog.info("presence fg=\(presence.fg) keep=\(presence.keep)")
        }
    }

    // ── 一轮铃：回执和去重（§3.5）──────────────────────────

    /// 发还没发的 `ringing`（连着、网关报了 `push_v1` 时）。正在接听的那一条不报到。
    private func flushRingAcks() {
        guard client.isOpen, gatewaySupportsPush else { return }
        pushRings.prune(now: ProcessInfo.processInfo.systemUptime)
        for ack in pushRings.takeAcks(answering: handoff.taskID) {
            if client.send(.ringing(taskID: ack.taskID, ringID: ack.ringID)) {
                AppLog.info("ringing \(ack.taskID) ring=\(ack.ringID)")
            }
        }
    }

    /// WS `report` 到了：带 `ring_id` 的记账、回执；同一轮已经在响就只换来电名，返回真（不再响铃）。
    /// 不带 `ring_id`（老网关）：返回假，和以前一模一样。
    fileprivate func handleRingDuplicate(_ report: IncomingReport) -> Bool {
        guard let ringID = report.ringID else { return false }
        let known = pushRings.noteReport(taskID: report.taskID, ringID: ringID, now: ProcessInfo.processInfo.systemUptime)
        flushRingAcks()
        guard known || calls.hasCall(taskID: report.taskID) || incomingReport?.taskID == report.taskID else { return false }
        AppLog.info("report \(report.taskID)：同一轮已经在响（ring \(ringID)），不再响，只换来电名")
        calls.updateCallerName(taskID: report.taskID, title: title(of: report.sessionID))
        // 推送叫醒的那通还没有 App 内横幅（那时不知道是哪条）：没接的话挂上，打开 App 也看得见。
        if incomingReport == nil, handoff.taskID != report.taskID { incomingReport = report }
        return true
    }

    /// 接听：这次算哪种来路；账上的这一轮到此为止（之后不再报到，免得网关回 stale 把正在念的掐掉）。
    fileprivate func pushAcceptOrigin(taskID: String) -> ReportHandoff.Origin {
        let origin = pushRings.origin(of: taskID)
        pushRings.forget(taskID)
        pendingDeclines.remove(taskID)
        pushRingTimeouts.removeValue(forKey: taskID)?.cancel()
        if origin == .push { AppLog.info("接听的是推送叫醒的 \(taskID)：等开口放宽到 \(origin.voiceTimeoutSeconds) 秒") }
        return origin
    }

    /// 这一轮不响了（收铃 / 拒接 / 本地超时）。
    fileprivate func pushRingResolved(taskID: String, why: String) {
        pushRings.forget(taskID)
        pushRingTimeouts.removeValue(forKey: taskID)?.cancel()
        if pushRingTimeouts.isEmpty, handoff.taskID == nil, pendingDeclines.isEmpty { endPushBackgroundTask(why: why) }
    }

    fileprivate func flushPendingDeclines() {
        guard !pendingDeclines.isEmpty, client.isOpen else { return }
        for taskID in pendingDeclines.drain(now: ProcessInfo.processInfo.systemUptime) {
            if client.send(.reportDecline(taskID: taskID, ringing: true)) { AppLog.info("补发攒着的 report_decline \(taskID)") }
        }
        // 给它一点时间真的发出去，再还后台时间。
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(1))
            guard let self, self.pushRingTimeouts.isEmpty, self.handoff.taskID == nil, self.pendingDeclines.isEmpty else { return }
            self.endPushBackgroundTask(why: "「稍后」补发完了")
        }
    }

    // ── VoIP 推送（§3.3）────────────────────────────────

    /// PushKit 收到一条 VoIP 推送（`PushRegistrar` 转来，主线程、同步）。**不管是什么都报一通来电**，
    /// 报完（系统回话）才调 `completion`。被推送冷启动时这里跑在 `didFinishLaunching` 刚返回之后，
    /// 此前只建了 `AppModel`（不连网、不起音频）和 `PushRegistrar`。
    func handleVoipPush(_ payload: [AnyHashable: Any], completion: @escaping () -> Void) {
        MainThread.assertOnMain("handleVoipPush")
        let push = VoipPush.parse(payload)
        let outcome = VoipPushDecision.decide(
            push,
            gateEnabled: systemCallBackend.ringsAsCall,
            existingCallUUIDs: calls.reportedCallUUIDs,
            otherCallActive: inCall || calls.systemHasOtherCall,
            knownFingerprints: pushRegistrar?.fingerprints ?? [],
            now: Int(Date().timeIntervalSince1970),
            fallbackUUID: UUID()
        )
        let uuid = outcome.callUUID
        switch outcome.action {
        case .reportAndEnd(let reason, let postLocalAlert):
            AppLog.warn("VoIP 推送：报来电后立刻结束（\(reason)）")
            lastThrowawayCall = ProcessInfo.processInfo.systemUptime
            calls.reportPushCall(uuid: uuid, taskID: nil) { [weak self] _ in
                self?.lastThrowawayCall = ProcessInfo.processInfo.systemUptime
                self?.calls.endPushCall(uuid: uuid, why: "\(reason)")
                completion()
            }
            if case .ring(let ring) = push {
                if reason == .staleMac { noteStaleFingerprint(ring.g) }
                if reason == .expired, !missedReports.settled(ring.taskID, pushSentAt: ring.ts) {
                    noteReportEnded(taskID: ring.taskID, .expired)
                }
            }
            if postLocalAlert {
                // 地区闸关着却收到了 VoIP 推送（照理不会）：发一条本地通知让人打开 App，停掉 VoIP 登记，
                // 重发不带 voip 的 push_register（§3.3 表，设计 §7.3 的默认做法）。
                var taskID: String?
                if case .ring(let ring) = push { taskID = ring.taskID }
                if let taskID { pushRings.notePushTap(taskID: taskID, now: ProcessInfo.processInfo.systemUptime) }
                alerts.post(.macCalling, taskID: taskID)
                applyPushPolicy(why: "报不了系统来电却收到 VoIP 推送")
            }
        case .reportDuplicate:
            AppLog.info("VoIP 推送：这一轮已经在响了，同一个 UUID 再报一次（系统会回已存在）")
            var taskID: String?
            if case .ring(let ring) = push { taskID = ring.taskID }
            calls.reportPushCall(uuid: uuid, taskID: taskID) { _ in completion() }
        case .ring(let ring, let alongsideOtherCall):
            AppLog.info("VoIP 推送：响铃 \(ring.taskID) ring=\(ring.ringID)\(alongsideOtherCall ? "（手上还有一通）" : "")")
            // 报来电前配好 category（和 `ring(_:)` 同一个顺序，见那边的注释）。
            audio.prepareForCallKitCall()
            pushRings.notePush(taskID: ring.taskID, ringID: ring.ringID, now: ProcessInfo.processInfo.systemUptime)
            missedReports.reopen(ring.taskID)
            alerts.post(.missed, taskID: ring.taskID, after: TimeInterval(MissedReport.guardSeconds))
            reportPushRing(ring, uuid: uuid, attempt: 1, completion: completion)
            beginPushBackgroundTask()
            armPushRingTimeout(taskID: ring.taskID)
            // 连 Mac：连上、看到 push_v1 后发 `ringing`（网关补发 `report`，来电名换成标题；这一轮已经结束就回 stale 收铃）。
            if hasStarted {
                if client.isOpen { flushRingAcks() } else { client.reconnectNow(reason: "VoIP 推送") }
            } else {
                startCore()
            }
        }
    }

    /// 报真的那一通。没响起来、又是刚被一通「报完就结束」的占着位子：等一会儿再报（PushKit 的 completion
    /// 也等到有结果）。最后还是没响起来就留一条「未接」。
    private func reportPushRing(_ ring: VoipPush.Ring, uuid: UUID, attempt: Int, completion: @escaping () -> Void) {
        calls.reportPushCall(uuid: uuid, taskID: ring.taskID) { [weak self] error in
            guard let self, error != nil, !self.calls.hasCall(taskID: ring.taskID) else {
                completion()
                return
            }
            let since = self.lastThrowawayCall.map { ProcessInfo.processInfo.systemUptime - $0 }
            if let delay = VoipPushDecision.retryDelay(attempt: attempt, sinceThrowaway: since) {
                AppLog.info("VoIP 推送：\(ring.taskID) 没响起来，\(delay) 秒后再报（第 \(attempt) 次）")
                Task { @MainActor [weak self] in
                    try? await Task.sleep(for: .seconds(delay))
                    // 等的时候这一轮已经没了（收铃、接听）：不报了。
                    guard let self, self.pushRings.has(ring.taskID), self.handoff.taskID != ring.taskID,
                          !self.calls.hasCall(taskID: ring.taskID) else {
                        completion()
                        return
                    }
                    self.reportPushRing(ring, uuid: uuid, attempt: attempt + 1, completion: completion)
                }
                return
            }
            completion()
            // 系统没让它响（勿扰、另一通占着……）：音频归属收回来，账清掉。网关那边超时后照常处理。
            self.endRing(taskID: ring.taskID, .systemRefused, why: "VoIP 推送的来电没响起来")
            self.pushRingResolved(taskID: ring.taskID, why: "来电没响起来")
        }
    }

    /// 重装之前的老记录推来的：记下它的 `g`，告诉网关删掉那条（`StaleFingerprints`）。
    private func noteStaleFingerprint(_ g: String?) {
        let known = UserDefaults.standard.stringArray(forKey: StaleFingerprints.defaultsKey) ?? []
        let next = StaleFingerprints.adding(g, to: known)
        guard next != known else { return }
        UserDefaults.standard.set(next, forKey: StaleFingerprints.defaultsKey)
        syncPushWithGateway(why: "收到老记录的推送")
    }

    /// 被推送叫醒、没有界面时的启动：只连 Mac、盯网络。音频、本机识别、通知权限等界面出来再起
    /// （`start()` 里补，见 `startedWithoutUI`）。幂等。
    func startCore() {
        guard !hasStarted else { return }
        hasStarted = true
        startedWithoutUI = true
        AppLog.info("推送叫醒：只连 Mac（不起音频、不弹权限）")
        connect()
        network.onChange = { [weak self] in self?.client.reconnectSoon(reason: "网络变化") }
        network.start()
    }

    private func armPushRingTimeout(taskID: String) {
        pushRingTimeouts[taskID]?.cancel()
        let seconds = VoipPushDecision.localRingTimeoutSeconds
        pushRingTimeouts[taskID] = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(seconds))
            guard !Task.isCancelled, let self else { return }
            self.pushRingTimeouts[taskID] = nil
            guard self.calls.hasCall(taskID: taskID), self.handoff.taskID != taskID else { return }
            let why = "推送来电 \(seconds) 秒没人接"
            self.calls.end(taskID: taskID, why: why, reason: .unanswered)
            self.endRing(taskID: taskID, .unanswered, why: why)
            self.pushRingResolved(taskID: taskID, why: why)
        }
    }

    private func beginPushBackgroundTask() {
        guard pushBackgroundTask == .invalid else { return }
        pushBackgroundTask = UIApplication.shared.beginBackgroundTask(withName: "ahoy.push.connect") { [weak self] in
            MainThread.run { self?.endPushBackgroundTask(why: "系统收回后台时间") }
        }
    }

    private func endPushBackgroundTask(why: String) {
        guard pushBackgroundTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(pushBackgroundTask)
        pushBackgroundTask = .invalid
        AppLog.info("推送后台时间结束（\(why)）")
    }

    // ── 推送接听：提示音和失败（§3.4）─────────────────────────

    fileprivate func startConnectingCueIfNeeded() {
        guard handoff.origin == .push, let taskID = handoff.taskID, !handoff.isSpeaking else { return }
        connectingCueTask?.cancel()
        connectingCueTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(CueTone.connectingDelaySeconds))
            while !Task.isCancelled, let self, self.handoff.taskID == taskID, !self.handoff.isSpeaking {
                self.cues.play(.connecting)
                try? await Task.sleep(for: .seconds(CueTone.connectingIntervalSeconds))
            }
        }
    }

    fileprivate func stopConnectingCue() {
        connectingCueTask?.cancel()
        connectingCueTask = nil
        cues.stop()
    }

    /// `finish` 开头调：停「在连」的提示音；推送叫醒后接听、一直没开口、Mac 也连不上：放「连不上」的
    /// 提示音（通知由 `noteReportEnded` 发）。返回是不是这种情况（收线晚一点，让提示音放完）。
    fileprivate func pushAnswerFinished(_ close: ReportHandoff.Close) -> Bool {
        stopConnectingCue()
        defer {
            if pushRingTimeouts.isEmpty { endPushBackgroundTask(why: "播报收线") }
        }
        guard ReportHandoff.isUnreachable(close, origin: handoff.origin, connected: connection == .connected) else {
            return false
        }
        AppLog.warn("推送叫醒后接听，连不上 Mac：放提示音（播报在网关上还挂着，下一轮会再响）")
        cues.play(.unreachable)
        return true
    }

    #if DEBUG
    /// 联调后门（仅 DEBUG）：`-fakeVoipPush <json | ring:<task_id>>` = 启动时把这段当成一条 VoIP 推送，
    /// 走和 PushKit 一模一样的处理（`handleVoipPush`）。不经苹果、不经中继，模拟器上也能验报来电、去重、
    /// 连 Mac 报到。`ring:<task_id>` = 现编一条新鲜的（ts 为此刻、ring id `<task_id>.debug`、不带 `g`）；
    /// JSON 里 `s2a.ts` 写 0 也会换成此刻。
    func fireFakeVoipPushIfRequested() {
        guard let raw = UserDefaults.standard.string(forKey: "fakeVoipPush"), !raw.isEmpty else { return }
        let now = Int(Date().timeIntervalSince1970)
        var payload: [AnyHashable: Any]
        if raw.hasPrefix("ring:") {
            let task = String(raw.dropFirst("ring:".count))
            payload = ["s2a": ["v": 1, "k": "ring", "ts": now, "d": ["t": task, "r": "\(task).debug"]]]
        } else {
            payload = (raw.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            if var s2a = payload["s2a"] as? [String: Any], S2APayload.integer(s2a["ts"]) == 0 {
                s2a["ts"] = now
                payload["s2a"] = s2a
            }
        }
        AppLog.info("启动参数 -fakeVoipPush：当成一条 VoIP 推送处理")
        handleVoipPush(payload) { AppLog.info("-fakeVoipPush：completion 已调（报来电那一步回话了）") }
    }
    #endif
}
#endif

/// 会话页那行麦克风小字的盒子（2026-11-14，从 `AppModel` 的 `@Published` 里搬出来，见 `uplinkMeter`）。
/// 一样的字不写，省一次重画。
@MainActor
final class UplinkMeterText: ObservableObject {
    @Published private(set) var value = ""
    var text: String {
        get { value }
        set { if value != newValue { value = newValue } }
    }
}

/// 每家的模型列表（2026-11-14，网关 `models` 帧）。从 `AppModel` 里单拎出来：换模型那一页 /
/// 新建会话页只盯这个，通话时 `AppModel` 怎么变都碰不到它们。
@MainActor
final class ModelMenuStore: ObservableObject {
    @Published var menus: [String: ModelMenu] = [:]
}

// ── 协议版本（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §6.2）──────────────
extension AppModel {
    /// `capabilities` 帧里的 `server`：算出对不对得上、记日志。界面还没接（放哪要主人定）。
    func noteServerVersion(_ server: ServerVersionInfo?) {
        let decision = ProtocolCompatibility.evaluate(server: server)
        serverVersion = server
        if decision != protocolCompatibility {
            let who = server.map { " 网关 \($0.version ?? "?")（\($0.build ?? "?")）" } ?? ""
            if decision.isBlocking {
                AppLog.warn("协议版本：\(decision.logText)\(who)")
            } else {
                AppLog.info("协议版本：\(decision.logText)\(who)")
            }
        }
        protocolCompatibility = decision
        #if os(macOS)
        // 打包模式：网关刚报了自己是哪一版，看它是不是包里的那一版（§6.3）。
        if serviceHome.mode == .bundled {
            Task { @MainActor [weak self] in await self?.checkServiceVersions(reason: "网关报了版本") }
        }
        #endif
    }
}

#if os(macOS)
// ── 打包模式（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1.3 H / §3.1 / §6.3，WP7）──────────────
//
// 仓库模式下这里的每个函数第一行就返回（`serviceHome` 不是 `BundledServiceHome`），一样东西都不碰。
extension AppModel {
    /// §1.3 H：打包模式里 Mac 自己连网关的地址和口令**以配置文件为准**（不是设置页手填的那份）。启动时、改完配置后调。
    /// 变了返回 true（调用方决定要不要重连）。仓库模式什么都不做。
    @discardableResult
    func syncOwnConnectionFromConfig() -> Bool {
        let home = serviceHome
        guard home.mode == .bundled,
              let target = OwnConnectionTarget.from(config: home.read(OwnConnectionTarget.keys)) else { return false }
        var changed = false
        if settings.gatewayURL != target.url {
            settings.gatewayURL = target.url
            changed = true
        }
        if settings.token != target.token {
            settings.token = target.token
            changed = true
        }
        if changed {
            AppLog.info("打包模式：Mac 自己的网关地址和口令按配置文件同步（\(LogPrivacy.address(target.url))，口令不记）")
        }
        return changed
    }

    /// 打包模式的首启 / 启动检查（`BundledServiceHome.prepare`：位置、老安装、生成配置、注册服务），然后看服务是不是
    /// 包里的那一版。启动时和 App 回到前台时调；走完一次之后再调只是几次只读的状态查询。
    func refreshBundledServices(reason: String) {
        guard let home = serviceHome as? BundledServiceHome, !bundledPrepareRunning else { return }
        // 正在导入 / 全新开始：别和它抢着注册（搬完它自己会再调一次）。
        if case .running? = migrationRun { return }
        bundledPrepareRunning = true
        let repoRoot = settings.repoRoot
        Task { @MainActor [weak self] in
            let report = await home.prepare(settingsRepoRoot: repoRoot)
            guard let self else { return }
            self.bundledPrepareRunning = false
            self.noteBundledSetup(report, reason: reason)
            if report.configCreated || report.configChanged {
                // 首启可能挑了别的端口：缓存的任务服务地址作废；Mac 自己的地址 / 口令跟着新配置走。
                self.serviceHomes.invalidateTaskServerURL()
                if self.syncOwnConnectionFromConfig() { self.connect() }
            }
            if !report.outcomes.isEmpty { await self.refreshGateway() }
            // 首启清单（WP9）：AI 接口、允许的文件夹、搬家记录也跟着看一眼。
            await self.refreshSetupFacts()
            await self.checkTaskPort(reason: reason, force: true)
            await self.checkServiceVersions(reason: reason)
        }
    }

    // ── 任务服务的端口被别人占了（2026-12-07，`TaskPortRepair`）──────────────

    /// `/health`，但不轻信：打包模式里 launchd 说自己这份任务服务没在跑、端口却有人应答时，那个 200 是别人的
    /// （另一个账号的任务服务……），算「没在跑」——不然界面显示「正常」，实际上每个请求都被它拒。
    /// 仓库模式 `taskPortTracker.foreign` 恒为 false。
    private func probeTaskServer() async -> TaskServerProbe {
        let probe = await TaskServerHealth.check(baseURL: taskServerURL())
        return taskPortTracker.foreign && probe.reachable ? .unreachable : probe
    }

    /// 看一眼任务端口上是不是别人；连着两次（隔几秒）都是，就自动换一个端口（每次启动 App 最多一次）。
    /// 启动检查完、控制台刷新时（5 秒内看过就跳过）、本机管理接口被拒时调。**只在打包模式做事。**
    func checkTaskPort(reason: String, force: Bool = false) async {
        guard let home = serviceHome as? BundledServiceHome, !taskPortCheckRunning else { return }
        let now = Date()
        if !force, let last = taskPortLastCheck, now.timeIntervalSince(last) < 5 { return }
        taskPortCheckRunning = true
        taskPortLastCheck = now
        defer { taskPortCheckRunning = false }

        var busy = taskServerRestarting || bundledPrepareRunning
        if case .running? = migrationRun { busy = true }
        let observation = await home.taskPortObservation(busy: busy)
        let step = taskPortTracker.observe(observation, now: Date())
        if taskPortTracker.foreign, taskServerProbe?.reachable == true { taskServerProbe = .unreachable }
        let changed = step != taskPortLastStep
        taskPortLastStep = step
        switch step {
        case .none:
            taskPortRecheck?.cancel()
            taskPortRecheck = nil
        case .watch:
            if changed { AppLog.warn("任务端口（\(reason)）：自己这份任务服务没在跑、端口却被占着，过几秒再确认一次") }
            // 面板关着时没人来刷新：自己约一次。
            guard taskPortRecheck == nil else { return }
            taskPortRecheck = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(TaskPortRepair.Tracker.confirmAfter + 0.5))
                guard let self, !Task.isCancelled else { return }
                self.taskPortRecheck = nil
                await self.checkTaskPort(reason: "再确认", force: true)
            }
        case .repair:
            taskPortTracker.attempted()
            await repairTaskPort(home: home)
        case .gaveUp:
            if changed { AppLog.warn("任务端口（\(reason)）：这次启动已经自动换过一次端口，还是被占着，不再换（在「高级设置…」里手动改）") }
        }
    }

    /// 换端口：改配置（只那两行）→ App 自己的地址跟上 → 重启任务服务 → 网关在跑就重启网关（它靠 `TASK_SERVER_URL` 找任务服务）。
    private func repairTaskPort(home: BundledServiceHome) async {
        switch await home.repairTaskPort() {
        case .noFreePort(let current):
            AppLog.warn("任务端口 \(current) 被别的进程占着，候选端口也全被占了，换不了")
        case .failed(let why):
            AppLog.warn("任务端口被占，想换端口但设置文件没写成：\(why)")
        case .changed(let from, let to, let plan):
            AppLog.warn(TaskPortRepair.logLine(from: from, to: to, restarts: plan.restarts))
            invalidateTaskServerURLCache()
            taskServerRestarting = true
            let outcome = await home.perform(.restart, .taskServer)
            // 起来、绑上端口要一两秒（和 `restartTaskServer` 一样）。
            if outcome.exitCode == 0 { try? await Task.sleep(for: .seconds(2)) }
            taskServerRestarting = false
            if outcome.exitCode != 0 {
                AppLog.warn("任务端口换成 \(to) 之后重启任务服务退出码 \(outcome.exitCode)\(outcome.detail.map { "（\($0)）" } ?? "")")
            }
            if plan.restarts.contains(.gateway) {
                // 控制台正忙（用户刚拨了开关）就等它一下，最多 10 秒。
                var waited = 0.0
                while !console.isIdle, waited < 10 {
                    try? await Task.sleep(for: .milliseconds(500))
                    waited += 0.5
                }
                if console.isIdle {
                    controlGateway(.restart)
                } else {
                    AppLog.warn("任务端口换了，但控制台一直在忙，网关没重启：它还指着旧端口，在「…」菜单里重启一次网关")
                }
            }
            // 换完再看一眼：好了就不再把 `/health` 当成别人的（不然要等下一轮检查，界面多显示几秒「异常」）。
            let after = taskPortTracker.observe(await home.taskPortObservation(busy: false), now: Date())
            taskPortLastStep = after
            if after == .none {
                AppLog.info("任务端口换成 \(to) 之后，自己这份任务服务在跑了")
            } else {
                AppLog.warn("任务端口换成 \(to) 之后，自己这份任务服务还是没起来；这次启动不再自动换")
            }
            await refreshGateway()
            await refreshSetupFacts()
        }
    }

    /// 结论进模型、进日志（变了才记）。**不记任何配置值。**
    private func noteBundledSetup(_ report: BundledSetupReport, reason: String) {
        let changed = report != bundledSetup
        bundledSetup = report
        guard changed else { return }
        var parts = ["步骤 \(report.progress.step)", "注册 \(report.facts.registration)", "位置 \(report.facts.location)"]
        if let blocker = report.plan.blocker {
            switch blocker {
            case .existingInstall: parts.append("发现了仓库模式的老安装：不生成配置、不注册，等迁移")
            default: parts.append("挡住了：\(blocker)")
            }
        }
        if report.configCreated { parts.append("生成了配置文件（端口 \(report.plan.ports.map { "\($0.ws)/\($0.task)" } ?? "?")）") }
        if report.configChanged { parts.append("补了连接口令") }
        for service in ServiceID.allCases {
            if let outcome = report.outcomes[service] {
                parts.append("\(service.rawValue) 注册/启动退出码 \(outcome.exitCode)\(outcome.detail.map { "（\($0)）" } ?? "")")
            }
        }
        parts += report.notes
        let line = "打包模式（\(reason)）：" + parts.joined(separator: "；")
        if report.plan.blocker != nil || report.notes.contains(where: { !$0.isEmpty }) {
            AppLog.warn(line)
        } else {
            AppLog.info(line)
        }
    }

    /// §6.3：App 更新之后，自带的服务可能还在跑旧代码。比包里的清单版本和每个服务自己报的，不一样的重启
    /// （任务服务有活在跑时不重启，留一句确认）。只在打包模式、包里有清单时跑。
    func checkServiceVersions(reason: String) async {
        guard let home = serviceHome as? BundledServiceHome, let manifest = home.manifest else { return }
        guard !versionCheckRunning else {
            versionCheckAgain = true
            return
        }
        versionCheckRunning = true
        defer {
            versionCheckRunning = false
            if versionCheckAgain {
                versionCheckAgain = false
                Task { @MainActor [weak self] in await self?.checkServiceVersions(reason: "\(reason)（补一次）") }
            }
        }
        let bundle = ServiceVersionCheck.Build(version: manifest.version, build: manifest.build)
        var reported: [ServiceID: ServiceVersionCheck.Reported] = [:]

        // 网关：在跑、而且 Mac 这条连接已经收到能力帧，才看得出版本（老网关不带 `server` = 没报 = 不一致）。
        if await home.perform(.status, .gateway).exitCode != 0 {
            reported[.gateway] = .notRunning
        } else if connection == .connected, gatewayCapabilities != nil {
            reported[.gateway] = .reports(.init(version: serverVersion?.version, build: serverVersion?.build))
        } else {
            reported[.gateway] = .unknown
        }
        // 任务服务：`/health` 的 version / build。
        let probe = await probeTaskServer()
        taskServerProbe = probe
        reported[.taskServer] = probe.reachable ? .reports(.init(version: probe.version, build: probe.build)) : .notRunning
        // 远程服务：状态文件里的 service_version / service_build。
        let statusFile = home.layout.irohStatusFile
        switch PairingSource.irohRemote(statusFile: statusFile) {
        case .starting, .online:
            let status = (try? Data(contentsOf: statusFile)).flatMap(IrohServiceStatus.parse)
            reported[.remote] = .reports(.init(version: status?.serviceVersion, build: status?.serviceBuild))
        case .absent, .down:
            reported[.remote] = .notRunning
        }

        // 「在通话」：Mac 自己在通话 / 响铃，或者有手机停在某个会话上（可能正说着话）。
        let callActive = inCall || incomingReport != nil
            || (gatewayStatus?.phones.contains { !$0.agentSessionID.isEmpty } ?? false)
        let steps = ServiceVersionCheck.plan(bundle: bundle, reported: reported, taskProbe: probe,
                                             callActive: callActive, alreadyRestarted: versionRestarted)
        var askedTask: String?
        // 该换新但这一轮换不了的（等通话完 / 正忙）：记下来，后台巡查会补查。第一次才记日志，补查时不刷屏。
        var deferred = false
        let firstTime = !versionRecheckPending
        for step in steps {
            switch step {
            case .restart(let service):
                let label = "\(service.rawValue) 跑的不是包里的 \(manifest.version)（\(manifest.build)）"
                switch service {
                case .gateway:
                    guard console.isIdle else { deferred = true; continue }
                    versionRestarted.insert(service)
                    AppLog.info("版本检查（\(reason)）：\(label)，重启")
                    controlGateway(.restart)
                case .taskServer:
                    guard !taskServerRestarting else { continue }
                    versionRestarted.insert(service)
                    AppLog.info("版本检查（\(reason)）：\(label)，重启")
                    restartTaskServer()
                case .remote:
                    guard !irohBusy else { deferred = true; continue }
                    versionRestarted.insert(service)
                    AppLog.info("版本检查（\(reason)）：\(label)，重启")
                    controlIroh(.restart)
                }
            case .waitForCall(let service):
                deferred = true
                if firstTime {
                    AppLog.info("版本检查（\(reason)）：\(service.rawValue) 不是包里的版本，正在通话，等通话完再重启")
                }
            case .askFirst(let service, let question):
                askedTask = question
                AppLog.info("版本检查（\(reason)）：\(service.rawValue) 不是包里的版本，但有任务没做完，先不重启")
            }
        }
        pendingTaskServerUpdate = askedTask
        versionRecheckPending = deferred
    }
}
#endif

// ── 演示模式（2026-12-09，App Review 2.1 / 4.2）──────────────────────────
//
// 没有 Mac 也能把 App 走一遍。对面是手机里的一份脚本（`Protocol/DemoBackend.swift`，纯逻辑、有单测），
// 由 `Support/DemoDriver.swift` 定闹钟、送帧。接缝只有一处，在 `GatewayClient`：`send` 把帧拐给
// 脚本，脚本回的帧经 `deliverDemo` 走同一个 `onFrame → handle(frame)`——所以会话列表、会话页、
// 批准、看 diff、来电（CallKit 或 App 内横幅）、念汇报、拨号键，跑的全是真连着 Mac 时的那套代码。
//
// 放在这个文件里是为了能把 private 的状态清干净（和「真推送」那一段同一个理由）。
//
// 规矩：
// - **只在没配对时给进**（`canOfferDemo`）。已经配对的不给，省得真连接和假数据搅在一起。
// - 演示期间不开任何连接（`connect()` 第一行就返回，`GatewayClient` 自己也挡），不向系统要推送令牌、
//   不去中继登记（`pushInputs` 里挡着），播报只用系统语音。什么都不出手机，所以不需要同意页。
// - 演示数据只在内存里：会话、transcript、项目列表都没落盘。退出时全部清掉，回到「还没配对」。
// - 演示里的项目列表是假的、本地的，碰不到任何一台真 Mac 的「允许的文件夹」。
extension AppModel {
    /// 给不给「先看看演示」这个入口：没配对、没在演示里。
    var canOfferDemo: Bool { !demoActive && !settings.configured && settings.gatewayURL.isEmpty }

    func enterDemo() {
        guard canOfferDemo else { return }
        AppLog.info("进入演示模式（内容是虚构的，不连任何 Mac）")
        consentRequest = nil
        let driver = DemoDriver(language: settings.voiceLanguage) { [weak self] frame in
            self?.client.deliverDemo(frame)
        }
        driver.onCallbackPending = { [weak self] pending in self?.demoCallbackPending(pending) }
        demoDriver = driver
        demoActive = true
        // 音频、本机识别、通知权限照常起（`connect()` 在演示里不连）。起过了就不用再起。
        if !hasStarted { start() }
        client.enterDemo { [weak driver] frame in driver?.receive(frame) }
    }

    /// 退出演示：电话挂掉、声音停掉、演示数据全清，回到「还没配对」。
    func exitDemo() {
        guard demoActive else { return }
        AppLog.info("退出演示模式，清掉演示数据")
        forceStopTalking(why: "退出演示", release: .watchdog)
        #if os(iOS)
        if inCall {
            hangUpCall(why: "退出演示")
            continuousEnded(why: "退出演示")
        }
        #endif
        if let report = incomingReport { clearRing(taskID: report.taskID, why: "退出演示") }
        if let taskID = handoff.taskID {
            handoff.forget(taskID: taskID)
            clearRing(taskID: taskID, why: "退出演示")
        }
        reportVoiceTimeout?.cancel()
        reportVoiceTimeout = nil
        reportHangUpTask?.cancel()
        speech.stop()
        clientSpeech.abort(id: nil, reason: "退出演示")
        let audio = self.audio
        playbackLane.async { audio.flushPlayback(inCall: false) }

        demoDriver?.stop()
        demoDriver = nil
        client.exitDemo()
        demoActive = false
        demoCallPending = false
        demoCallbackPending(false)

        // 这次「连接」上谈好的东西、收到的东西，一样不留。
        clientASRRequested = false
        clientTTSRequested = false
        setClientASRActive(false)
        setClientTTSActive(false)
        gatewayCapabilities = nil
        protocolCompatibility = nil
        serverVersion = nil
        gatewayLanguage = nil
        book.replaceAll([])
        items.removeAll()
        renderer.reset()
        lastSeq = 0
        shownTaskIDs = []
        requests.removeAll()
        shown.removeAll()
        answered.removeAll()
        attentionSessions.removeAll()
        diffLoads.removeAll()
        boundSession = nil
        desiredSessionID = nil
        desiredWorkdir = nil
        desiredProvider = nil
        desiredModel = nil
        desiredEffort = nil
        desiredProjectID = nil
        providerMenu = nil
        modelStore.menus = [:]
        modelFetchGate = ModelFetchGate()
        projectStore.mutate { $0 = ProjectPickerState() }
        autoApprove = AutoApproveToggle()
        autoApproveTimeout?.cancel()
        receipts = ReadReceipts()
        liveCaption.drop()
        tray.bind(nil)
        asrPartial = ""
        asrFinal = ""
        agentSay = ""
        serverError = nil
        modelNotice = nil
        languageSpeechNotice = nil
        cloudSpeechNotice = nil
    }

    /// 演示会话页上的「让 agent 现在回拨」：几秒后来电（留出锁屏、退到后台的时间）。
    func demoCallNow() {
        guard demoActive, let driver = demoDriver, !demoCallPending else { return }
        AppLog.info("演示：让 agent 现在回拨")
        demoCallPending = true
        driver.callNow(sessionID: boundSession?.id)
    }

    /// 演示会话页上打的字：和本机识别出来的一句话走同一对帧（`utterance_start` + 定稿的 `transcript`）。
    func demoSend(text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard demoActive, !trimmed.isEmpty else { return }
        demoTypedCount += 1
        let id = "demo-typed-\(demoTypedCount)"
        client.send(.utteranceStart(id: id, ptt: true))
        client.send(.transcript(id: id, text: trimmed, final: true))
    }

    /// 有回拨在排着 / 排完了：排着的时候向系统要一点后台时间——刚退到后台，电话照样打得回来
    /// （尽力而为：系统给多久算多久，不加后台模式、不发假推送）。
    private func demoCallbackPending(_ pending: Bool) {
        if !pending { demoCallPending = false }
        #if os(iOS)
        if pending {
            guard demoBackgroundTask == .invalid else { return }
            demoBackgroundTask = UIApplication.shared.beginBackgroundTask(withName: "demo-callback") { [weak self] in
                MainThread.run { self?.demoCallbackPending(false) }
            }
        } else if demoBackgroundTask != .invalid {
            UIApplication.shared.endBackgroundTask(demoBackgroundTask)
            demoBackgroundTask = .invalid
        }
        #endif
    }

    #if DEBUG
    /// 联调后门（仅 DEBUG，没配对时才认）：`-demoMode YES` 一启动就进演示；`-demoOpenSession <id>`
    /// 接着进那个会话（`demo-web` / `demo-api` / `demo-docs`）；`-demoCallNow YES` 再让 agent 回拨。
    /// 截图、看界面用，Release 包里整个消失。返回进没进演示。
    @discardableResult
    func enterDemoIfRequested() -> Bool {
        let defaults = UserDefaults.standard
        guard defaults.bool(forKey: "demoMode"), canOfferDemo else { return false }
        enterDemo()
        let target = defaults.string(forKey: "demoOpenSession") ?? ""
        let callNow = defaults.bool(forKey: "demoCallNow")
        guard !target.isEmpty || callNow else { return true }
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(1))
            guard let self, self.demoActive else { return }
            if !target.isEmpty { self.open(sessionID: target) }
            guard callNow else { return }
            try? await Task.sleep(for: .seconds(1))
            self.demoCallNow()
        }
        return true
    }
    #endif
}
