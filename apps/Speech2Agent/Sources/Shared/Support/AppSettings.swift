// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import SwiftUI

/// 网关地址与 token，存 `UserDefaults`。
///
/// 不上 Keychain：token 是本机联调用的共享密钥（`.env` 里的 `WS_AUTH_TOKEN`，
/// 默认还是空的），跟 Tailscale 内网绑在一起；为它引 Keychain 的样板代码
/// 不划算。真要暴露到公网时连同 wss 证书一起重做。
///
/// **启动参数是白送的**：`UserDefaults` 自己会把 `-key value` 形式的启动参数
/// 解析进 NSArgumentDomain，而那个域的优先级最高。所以下面这三个键**不用写
/// 任何解析代码**就能被命令行盖掉，模拟器验收全靠它：
///
/// ```
/// xcrun simctl launch booted io.github.miunoo.ahoy \
///     -gatewayURL ws://127.0.0.1:8092 -configured YES \
///     -autoOpenSession <会话 id> -autoTalk 3
/// ```
///
/// （`-autoOpenSession` 见 `AppModel.start()`，`-autoTalk` 见
/// `AppModel.scheduleAutoTalkIfNeeded()`。模拟器和 Mac 共享网络栈，
/// 所以模拟器上 `127.0.0.1` 指的就是跑网关的这台 Mac。）
@MainActor
final class AppSettings: ObservableObject {
    private enum Key {
        static let gatewayURL = "gatewayURL"
        static let token = "authToken"
        static let configured = "configured"
        static let onDuty = "onDuty"
        static let repoRoot = "repoRoot"
        static let continueAfterReport = "continueCallAfterReport"
        static let callIdleMinutes = "callIdleMinutes"
        static let recognition = "recognition"
        static let speechOutput = "speechOutput"
        static let speechEngine = "speechEngine"
        static let systemVoiceID = "systemVoiceID"
        static let systemVoiceIDEn = "systemVoiceIDEn"
        static let language = "appLanguage"
        static let speechRate = "speechRate"
        static let cloudVoice = "cloudTTSVoice"
        static let cloudDailyCap = "cloudTTSDailyCap"
        static let cloudUsage = "cloudTTSUsage"
        static let irohID = "irohEndpointID"
        static let irohRelay = "irohRelayURL"
        static let lastRoute = "transportLastRoute"
        static let showDiagnostics = "showDiagnostics"
        static let pushCallbackMode = "pushCallbackMode"
    }

    /// 仓库根目录。Mac 控制台拿它拼出 `scripts/gatewayctl.sh` 的绝对路径。
    ///
    /// **为什么必须是配置项，不能写死**：App 是从 `.app` bundle 里跑的，
    /// `Process()` 只能吃绝对路径（`gatewayctl.sh` 自己靠 `${BASH_SOURCE[0]}`
    /// 推 `REPO_ROOT`，前提是调用方给了真路径）；而这个路径因机器而异，
    /// 写死进代码换台机器就失效，且失效方式是「按了没反应」。
    ///
    /// 默认值按「clone 在 `~/Projects/speech2agent`」这个最常见的摆法给，
    /// 不对就去设置页改一次。**这是默认值，不是硬编码**——它从
    /// `NSHomeDirectory()` 拼出来，不含任何一个人的用户名。
    ///
    /// iOS 上这个值没有意义（那边没有控制台，App 也起不了子进程），留着
    /// 只是为了不给一个共享类型加一层 `#if`：一个没人读的字符串比两份
    /// `init` 便宜。
    static let defaultRepoRoot = NSHomeDirectory() + "/Projects/speech2agent"

    /// 默认值和 `.env.example` 的 `WS_PORT=8092` 对齐。
    ///
    /// **iOS 上默认给空**：手机和跑网关的 Mac 不是同一台机器，`127.0.0.1`
    /// 在手机上指向的是手机自己，填着这个默认值上路只会连出一个「连接失败」，
    /// 用户还看不出哪里错。宁可留空逼着填一次真地址（见 `gatewayURLPlaceholder`
    /// 给的例子），也不要一个看着对、实际必错的默认值。
    #if os(iOS)
    static let defaultGatewayURL = ""
    #else
    static let defaultGatewayURL = "ws://127.0.0.1:8092"
    #endif

    /// 设置页输入框的占位文字。跟 `defaultGatewayURL` 分开是因为 iOS 上
    /// 默认值是空的，但占位提示还是得给个能抄的例子。
    ///
    /// **别把 Tailscale 例子写成裸 IP**：iOS 这边的 ATS 例外只认
    /// `ts.net` 这个域名（含子域），不认 IP 字面量（见 `project.yml` 里
    /// iOS target 的 ATS 注释）。填 `ws://100.x.x.x:8092` 这种裸 IP 会被
    /// ATS 拦掉、连接静默失败，得用 MagicDNS 主机名。
    static var gatewayURLPlaceholder: String {
        #if os(iOS)
        String(localized: "ws://192.168.x.x:8092 或 Tailscale 的 ws://你的Mac名.tailXXXX.ts.net:8092")
        #else
        defaultGatewayURL
        #endif
    }

    private let defaults: UserDefaults

    @Published var gatewayURL: String {
        didSet { defaults.set(gatewayURL, forKey: Key.gatewayURL) }
    }

    @Published var token: String {
        didSet { defaults.set(token, forKey: Key.token) }
    }

    /// 首启弹设置页靠它。用单独一个键而不是「gatewayURL 是不是空的」：
    /// 用户可能就是想用默认地址，那样一按保存也该记住「问过了」。
    @Published var configured: Bool {
        didSet { defaults.set(configured, forKey: Key.configured) }
    }

    /// 值班开关（M6）：iOS 上退到后台时是否保持音频会话，好让进程别死、
    /// WS 别断，回拨那声铃才响得出来。
    ///
    /// **默认关**（2026-11-28 由「默认开」改）：用户要求「没有通话的时候不应该占用扬声器和
    /// 麦克风」，而这个开关的实现恰恰是退后台时循环播静音、占着输出（别人的音乐被打断、
    /// 蓝牙耳机被占）。所以占不占由用户自己说了算；关着时退后台不久 App 被系统冻住，
    /// 回拨只剩 Bark 通知那条路（点开通知再接）。要锁屏直接响铃就自己打开。
    ///
    /// macOS 上这个开关没有意义（那边没有后台限制），设置页里也不显示。
    ///
    /// **上架包里恒为假**（2026-12-03，`BuildFlavor` / `DutyAvailability`）：设置页不显示这个开关，
    /// 读出来一律是关，谁想把它改成开都会被拨回去——从自己编的包升级上来、值班开着的人也一样。
    @Published var onDuty: Bool {
        didSet {
            if onDuty, !DutyAvailability.isOffered(isStore: BuildFlavor.isStore) {
                onDuty = false
                return
            }
            defaults.set(onDuty, forKey: Key.onDuty)
        }
    }

    /// 回拨来电接听、汇报念完之后**不挂断**，直接转成持续通话（2026-09-28）。
    ///
    /// **默认开，但用户还没明确拍板**——关掉就回到「念完 2 秒自动挂断」的老行为。
    @Published var continueAfterReport: Bool {
        didSet { defaults.set(continueAfterReport, forKey: Key.continueAfterReport) }
    }

    /// 持续通话里连续多少分钟没动静就自动挂断。0 = 不自动挂。
    @Published var callIdleMinutes: Int {
        didSet { defaults.set(callIdleMinutes, forKey: Key.callIdleMinutes) }
    }

    /// 识别在哪做（2026-10-20）：手机本机（默认，iOS 26+）/ 火山（Mac）。本机用不了时
    /// 自动走火山，设置页写原因（`RecognitionSelector`）。Mac App 不看它，一直走火山。
    @Published var recognition: RecognitionChoice {
        didSet { defaults.set(recognition.rawValue, forKey: Key.recognition) }
    }

    // ── 播报在哪合成（2026-10-21，`docs/2026-10-21-手机本机播报.md`）──────
    // App ID / Access Token **不在这里**：它们是凭据，存钥匙串（`SecretStore`）。

    /// 播报：手机本机（默认，网关认 `client_tts` 时）/ 火山（Mac）。Mac App 不看它。
    @Published var speechOutput: SpeechOutputChoice {
        didSet { defaults.set(speechOutput.rawValue, forKey: Key.speechOutput) }
    }

    /// 手机本机里用哪个合成器：系统语音（默认）/ 火山（手机直连，要填 key）。
    @Published var speechEngine: SpeechEngineChoice {
        didSet { defaults.set(speechEngine.rawValue, forKey: Key.speechEngine) }
    }

    /// 用户在语音列表里选的那个系统语音（`AVSpeechSynthesisVoice.identifier`）。空 = 自动挑最好的。
    /// 这是**中文**那一个（键名是老的）；英文另存一个（`systemVoiceIDEn`，2026-11-28），切语言不互相冲掉。
    @Published var systemVoiceID: String {
        didSet { defaults.set(systemVoiceID, forKey: Key.systemVoiceID) }
    }

    /// 英文的系统语音（2026-11-28）。空 = 自动挑最好的 en-US。
    @Published var systemVoiceIDEn: String {
        didSet { defaults.set(systemVoiceIDEn, forKey: Key.systemVoiceIDEn) }
    }

    /// 这门语言选的系统语音。
    func systemVoiceID(for language: AppLanguage) -> String {
        language == .en ? systemVoiceIDEn : systemVoiceID
    }

    /// 设置页「语言」（2026-11-28）：跟随系统 / 中文 / English。语音（识别、播报、报给网关的
    /// `lang`）马上跟着换；界面字要下次启动（改的同时写 `AppleLanguages`，系统按它挑字符串表）。
    @Published var languagePreference: AppLanguagePreference {
        didSet {
            defaults.set(languagePreference.rawValue, forKey: Key.language)
            // 只在用户真动了这个选项时写：iOS「设置 › Ahoy › 语言」也写同一个键，跟随系统时不去碰它。
            if let languages = languagePreference.appleLanguages {
                defaults.set(languages, forKey: "AppleLanguages")
            } else {
                defaults.removeObject(forKey: "AppleLanguages")
            }
        }
    }

    /// 语音此刻用的语言（识别、播报、网关）。
    var voiceLanguage: AppLanguage { languagePreference.effective(ui: AppLanguage.ui) }

    /// 语速倍数（0.5…2，1 = 正常），系统语音和火山直连共用（`SpeechRateMapping`）。
    @Published var speechRate: Double {
        didSet { defaults.set(speechRate, forKey: Key.speechRate) }
    }

    /// 火山直连的音色。资源 id 跟着它推（`VolcTTS.resourceID(forVoice:)`）。
    @Published var cloudVoice: String {
        didSet { defaults.set(cloudVoice, forKey: Key.cloudVoice) }
    }

    /// 火山直连每天最多合成多少字（0 = 不设上限）。到了就改用系统语音。
    @Published var cloudDailyCap: Int {
        didSet {
            defaults.set(cloudDailyCap, forKey: Key.cloudDailyCap)
            cloudUsage.limit = max(0, cloudDailyCap)
        }
    }

    /// 今天火山直连已经用了多少字（跨天清零，见 `DailyCharCap`）。
    @Published var cloudUsage: DailyCharCap {
        didSet {
            if let data = try? JSONEncoder().encode(cloudUsage) { defaults.set(data, forKey: Key.cloudUsage) }
        }
    }

    // ── 远程连接（2026-10-30，`docs/2026-10-30-远程连接iroh.md`）──────────
    // 都来自配对码，用户不手填：Mac 的 iroh endpoint id、自建中继（空 = n0 公共中继）。
    // 不是凭据（id 是公钥，中继是个公开地址），和网关地址一样放 UserDefaults。

    /// 配对码里 Mac 的 iroh endpoint id。空 = 码里没有，只走直连。
    @Published var irohID: String {
        didSet { defaults.set(irohID, forKey: Key.irohID) }
    }

    /// 配对码里的自建中继。空 = n0 公共中继。
    @Published var irohRelay: String {
        didSet { defaults.set(irohRelay, forKey: Key.irohRelay) }
    }

    /// 回拨方式（真推送 2026-12-05，`push_register.mode`）：来电 / 只发通知 / 关。默认来电（CallKit 不能用的
    /// 地区网关退到时效性通知响铃）。只在编进了推送的包里有意义；设置页那一栏等主人定了位置再做（WP6），
    /// 改它走 `AppModel.setPushMode`。
    @Published var pushCallbackMode: PushCallbackMode {
        didSet { defaults.set(pushCallbackMode.rawValue, forKey: Key.pushCallbackMode) }
    }

    /// 上次连上走的哪条路（`TransportLadder` 先试它）。
    var lastRoute: TransportRoute? {
        get { defaults.string(forKey: Key.lastRoute).flatMap(TransportRoute.init(rawValue:)) }
        set { defaults.set(newValue?.rawValue, forKey: Key.lastRoute) }
    }

    /// 经 iroh 连 Mac 要的那两样。没有 id 就是 nil。
    var irohPeer: IrohPeer? {
        guard let id = IrohEndpointID.normalize(irohID) else { return nil }
        return IrohPeer(endpointID: id, relayURL: irohRelay.isEmpty ? nil : irohRelay)
    }

    /// 「诊断信息」开关（2026-11-29，开源前）：给排查用的读数——会话页那行麦克风读数、
    /// 设置页的日志文件位置、Mac 控制台「…」里的连接明细——默认不出现，打开这个开关才有。
    ///
    /// **正式包默认关，DEBUG 包默认开**（开发时照旧一直看得见）；用户拨过就按他拨的。
    /// 只有那几个小视图读它，`AppModel` 不跟着它发布。
    @Published var showDiagnostics: Bool {
        didSet { defaults.set(showDiagnostics, forKey: Key.showDiagnostics) }
    }

    #if DEBUG
    static let diagnosticsDefault = true
    #else
    static let diagnosticsDefault = false
    #endif

    /// 见 `defaultRepoRoot`。设置页里 macOS 才显示这一行。
    @Published var repoRoot: String {
        didSet { defaults.set(repoRoot, forKey: Key.repoRoot) }
    }

    /// `gatewayctl.sh` 的绝对路径。
    var gatewayctlPath: String {
        URL(fileURLWithPath: repoRoot)
            .appendingPathComponent("scripts/gatewayctl.sh")
            .path
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        gatewayURL = defaults.string(forKey: Key.gatewayURL) ?? Self.defaultGatewayURL
        token = defaults.string(forKey: Key.token) ?? ""
        configured = defaults.bool(forKey: Key.configured)
        // 没写过的键默认关（空闲不占音频）。以前默认开：老用户没动过这个开关的，升级后就变成关。
        // 上架包：不管存的是什么一律关（`DutyAvailability.effective`），存的值也改成关。
        onDuty = DutyAvailability.effective(
            stored: defaults.object(forKey: Key.onDuty) as? Bool, isStore: BuildFlavor.isStore
        )
        if BuildFlavor.isStore, defaults.bool(forKey: Key.onDuty) { defaults.set(false, forKey: Key.onDuty) }
        repoRoot = defaults.string(forKey: Key.repoRoot) ?? Self.defaultRepoRoot
        showDiagnostics = defaults.object(forKey: Key.showDiagnostics) as? Bool ?? Self.diagnosticsDefault
        irohID = defaults.string(forKey: Key.irohID) ?? ""
        irohRelay = defaults.string(forKey: Key.irohRelay) ?? ""
        pushCallbackMode = defaults.string(forKey: Key.pushCallbackMode).flatMap(PushCallbackMode.init(rawValue:)) ?? .ring
        continueAfterReport = defaults.object(forKey: Key.continueAfterReport) as? Bool ?? true
        callIdleMinutes = defaults.object(forKey: Key.callIdleMinutes) as? Int ?? CallIdleClock.defaultMinutes
        recognition = defaults.string(forKey: Key.recognition).flatMap(RecognitionChoice.init(rawValue:))
            ?? RecognitionChoice.default
        speechOutput = defaults.string(forKey: Key.speechOutput).flatMap(SpeechOutputChoice.init(rawValue:))
            ?? SpeechOutputChoice.default
        speechEngine = defaults.string(forKey: Key.speechEngine).flatMap(SpeechEngineChoice.init(rawValue:))
            ?? SpeechEngineChoice.default
        systemVoiceID = defaults.string(forKey: Key.systemVoiceID) ?? ""
        systemVoiceIDEn = defaults.string(forKey: Key.systemVoiceIDEn) ?? ""
        languagePreference = defaults.string(forKey: Key.language).flatMap(AppLanguagePreference.init(rawValue:))
            ?? AppLanguagePreference.default
        let rate = defaults.object(forKey: Key.speechRate) as? Double ?? SpeechRateMapping.default
        speechRate = min(max(rate, SpeechRateMapping.range.lowerBound), SpeechRateMapping.range.upperBound)
        cloudVoice = defaults.string(forKey: Key.cloudVoice).flatMap { $0.isEmpty ? nil : $0 } ?? VolcTTS.defaultVoice
        let cap = max(0, defaults.object(forKey: Key.cloudDailyCap) as? Int ?? 0)
        cloudDailyCap = cap
        let today = DailyCharCap.dayKey(Date())
        var usage = defaults.data(forKey: Key.cloudUsage).flatMap { try? JSONDecoder().decode(DailyCharCap.self, from: $0) }
            ?? DailyCharCap(limit: cap, day: today)
        usage.limit = cap
        usage.roll(to: today)
        cloudUsage = usage
    }

    /// 火山直连这一句花掉的字数记上（跨天自动清零）。
    func noteCloudChars(_ chars: Int) {
        var usage = cloudUsage
        usage.roll(to: DailyCharCap.dayKey(Date()))
        usage.add(chars)
        cloudUsage = usage
    }

    /// 此刻的上限账（先按今天滚一下）。
    var cloudCapToday: DailyCharCap {
        var usage = cloudUsage
        usage.roll(to: DailyCharCap.dayKey(Date()))
        usage.limit = cloudDailyCap
        return usage
    }

    var url: URL? { URL(string: gatewayURL) }
}

#if os(macOS)
/// `scripts/gatewayctl.sh` 的 `Process()` 封装（Mac 控制台，2026-09-16）。
///
/// **仓库里第一处 shell out**，所以把讲究都写在这儿：
///
/// - **只看退出码。** 脚本打印的是「运行中（launchd，登录自启）」这类给人
///   读的中文，改一个字，任何字符串匹配都会静默失效——不报错，只是从此
///   永远显示错的。`output` 只进日志，不参与任何判断。
/// - **不需要 sudo。** `gatewayctl.sh` 操作的是 `gui/$(id -u)/<label>`，
///   用户级 LaunchAgent，不是 root 的 LaunchDaemon。
/// - **前提是 App 没沙盒。** `project.yml` 里 macOS target 的
///   `ENABLE_APP_SANDBOX: NO` / `ENABLE_HARDENED_RUNTIME: NO`（`.pbxproj`
///   同步确认），仓库里也没有 entitlements 文件。哪天为了上架把这两行改了，
///   这条路当场失效，得改走 XPC / Helper Tool 那条更重的。
enum GatewayCtl {
    struct Outcome: Equatable, Sendable {
        /// 脚本的退出码。**判断状态只看它。** -1 是我们自己给的：脚本压根
        /// 没起来（路径不对、文件不在）。
        let exitCode: Int32
        /// stdout + stderr 合起来。只进日志。
        let output: String
    }

    /// 跑一次 `gatewayctl.sh <action> ws`。
    ///
    /// `restart` 那一下要两三秒，绝不能压在主线程上——菜单栏面板会整个卡住，
    /// 而用户刚按完按钮，卡住看起来就像没反应。所以整段挪到 detached 任务里。
    @MainActor
    /// `service` 默认 ws（网关开关）；「重启任务服务」传 task（2026-09-28 晚）。
    static func run(_ action: String, service: String = "ws", settings: AppSettings) async -> Outcome {
        let script = settings.gatewayctlPath
        let repoRoot = settings.repoRoot
        return await Task.detached(priority: .userInitiated) {
            runBlocking(action: action, service: service, script: script, repoRoot: repoRoot)
        }.value
    }

    private static func runBlocking(action: String, service: String, script: String, repoRoot: String) -> Outcome {
        let process = Process()
        // 走 `/bin/bash <脚本>` 而不是直接执行脚本本身。两个好处：脚本对
        // bash 来说只是一份数据，不需要 +x 位；也绕开了「脚本文件带
        // com.apple.quarantine 时首次执行可能弹 Gatekeeper」那一档事。
        // `gatewayctl.sh` 用 `${BASH_SOURCE[0]}` 推 REPO_ROOT，这种调用法
        // 照样对——传进去的就是绝对路径。
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [script, action, service]
        process.currentDirectoryURL = URL(fileURLWithPath: repoRoot)
        // PATH 显式给全。App 从 Finder 双击起来时环境极简，脚本里的
        // launchctl / lsof / pgrep / ps 一个都找不到——而找不到的表现是
        // 「退出码非 0」，和「网关没在跑」长得一模一样，极难排查。
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        process.environment = environment

        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        do {
            try process.run()
        } catch {
            return Outcome(
                exitCode: ConsoleProblem.scriptNotRunExitCode,
                output: String(localized: "起不来 \(script)：\(error.localizedDescription)（去设置页确认仓库路径）")
            )
        }
        // **先读干净，再等它退出。** 反过来的话：管道缓冲区（64KB）满了脚本
        // 会阻塞在 write 上，而我们阻塞在 waitUntilExit 上，两边互等，界面
        // 永远停在「重启中」。`start` 失败时会 `tail -20` 日志，输出不小。
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return Outcome(
            exitCode: process.terminationStatus,
            output: String(data: data, encoding: .utf8) ?? ""
        )
    }
}
#endif
