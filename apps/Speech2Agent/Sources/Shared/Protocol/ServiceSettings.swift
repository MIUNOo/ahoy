// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 服务设置：「云端语音…」「高级设置…」两页背后的逻辑（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §4，WP10）──
//
// 主人定的位置：控制台「…」菜单里两项，各开一页小 sheet。纯逻辑，编进单测（`ServiceSettingsTests`）。
//
// **两种模式都能用**，区别只在两处：
// - 改的是哪个文件：打包模式是 Ahoy 自己的设置文件；仓库模式是**仓库里的 `.env`**（页面上写明，只动改到的那几行）。
// - 两个密钥（火山的 Access Token、Bark 的 Key）放哪（§4.3）：打包模式进**登录钥匙串**（和 AI 接口的 Key
//   同一套：`/usr/bin/security`，ACL 只信任它自己），设置文件里不留；仓库模式照旧写 `.env`（开发者的 `.env`
//   本来就是这么用的，网关先读 `.env`，钥匙串只在 `.env` 里空着时才看——见 `voice_gateway/keychain_secrets.py`）。
//
// 保存一律经 `ConfigChangePlan`（改了谁、要重启谁、要不要先问、手机要不要重扫）+ `ServiceConfigFile`（原子写、
// 只动改到的行）。

/// 两个密钥在钥匙串里的位置。**和 `voice_gateway/keychain_secrets.py` 的 `SECRETS` 一字不差**（两边单测各钉一份）。
enum ServiceSecrets {
    struct Item: Equatable, Sendable {
        /// 设置文件里对应的键。
        var key: String
        var service: String
        var account: String
    }

    static let items: [Item] = [
        Item(key: "VOLC_ACCESS_TOKEN", service: "speech2agent.volc", account: "access_token"),
        Item(key: "BARK_KEY", service: "speech2agent.bark", account: "key"),
    ]

    static var keys: Set<String> { Set(items.map(\.key)) }

    static func item(_ key: String) -> Item? { items.first { $0.key == key } }

    /// 存（或覆盖）：送给 `security -i` 的那一行（值不进 argv）。`-T /usr/bin/security`：和 AI 接口的 Key 一样，
    /// 常驻的网关用 `security find-generic-password -w` 读它不弹授权框。值的字符限死（`ProviderKeychain.validate`），
    /// 命令行里不用操心引号。
    static func addCommand(key: String, value: String) -> String? {
        guard let item = item(key), case .success(let value) = ProviderKeychain.validate(value) else { return nil }
        let path = ProviderKeychain.securityPath
        return "add-generic-password -U -s \(item.service) -a \(item.account) -l Ahoy-\(item.key) -T \(path) -w \(value)\n"
    }

    /// 在不在（不带 `-w`，不把值读出来）。
    static func existsArguments(key: String) -> [String]? {
        item(key).map { ["find-generic-password", "-s", $0.service, "-a", $0.account] }
    }

    static func deleteArguments(key: String) -> [String]? {
        item(key).map { ["delete-generic-password", "-s", $0.service, "-a", $0.account] }
    }
}

/// 钥匙串（单测换成假的；App 里是 `SecurityCLISecretStore`，跑 `/usr/bin/security`）。**只问在不在，从不读值。**
protocol ServiceSecretStore: Sendable {
    func exists(_ key: String) async -> Bool
    /// 存完再查一次在不在：在 = true。
    func store(_ key: String, _ value: String) async -> Bool
    func delete(_ key: String) async
}

/// 密钥放哪。
enum SecretPlacement: Equatable, Sendable {
    /// 登录钥匙串（打包模式）。
    case keychain
    /// 设置文件（仓库模式：仓库里的 `.env`）。
    case configFile

    static func `for`(_ mode: ServiceMode) -> SecretPlacement {
        mode == .bundled ? .keychain : .configFile
    }
}

/// 一页上用户改了什么。`config` 进设置文件；`secrets` 是密钥（值 nil = 清掉）。没改的键不出现在这里。
struct SettingsEdit: Equatable, Sendable {
    var config: [String: String] = [:]
    var secrets: [String: String?] = [:]

    var isEmpty: Bool { config.isEmpty && secrets.isEmpty }
}

/// 保存要做的事（`SettingsSave.plan` 的结果）。
struct SettingsSavePlan: Equatable, Sendable {
    /// 写进设置文件的（值和现在一样的不在里面）。
    var fileWrites: [String: String]
    /// 写进钥匙串的（nil = 删掉）。
    var keychainWrites: [String: String?]
    /// 要重启谁、要不要先问、手机要不要重扫。
    var change: ConfigChangePlan

    var isEmpty: Bool { fileWrites.isEmpty && keychainWrites.isEmpty }
}

enum SettingsSave {
    /// - `current`：设置文件里此刻的值（至少含 `edit` 里那些键，包括密钥的键）。
    /// - `running` / `taskProbe`：交给 `ConfigChangePlan`（只重启在跑的；task 有活要先问）。
    ///
    /// 钥匙串模式下：密钥写进钥匙串；设置文件里那一行要是还有值（导入的老配置），一起清空——网关先读设置文件，
    /// 不清空的话钥匙串里的新值永远轮不到。
    static func plan(edit: SettingsEdit, placement: SecretPlacement, current: [String: String],
                     running: Set<ServiceID>, taskProbe: TaskServerProbe?) -> SettingsSavePlan {
        var fileChanges = edit.config.filter { current[$0.key] != $0.value }
        var keychain: [String: String?] = [:]
        for (key, value) in edit.secrets {
            switch placement {
            case .configFile:
                let text = value ?? ""
                if current[key] != text { fileChanges[key] = text }
            case .keychain:
                keychain[key] = value
                if let old = current[key], !old.isEmpty { fileChanges[key] = "" }
            }
        }
        // 钥匙串里的那几个也算「改了」（读不出旧值，没法比）：重启和「要不要问」照样按键名算。
        var planned = fileChanges
        var plannedCurrent = current.filter { fileChanges[$0.key] != nil }
        for key in keychain.keys where planned[key] == nil {
            planned[key] = "\u{1}keychain"
            plannedCurrent[key] = nil
        }
        var change = ConfigChangePlan.plan(changes: planned, current: plannedCurrent, running: running, taskProbe: taskProbe)
        change.writes = fileChanges
        return SettingsSavePlan(fileWrites: fileChanges, keychainWrites: keychain, change: change)
    }

    /// 存完给人看的那句。`restarted`：真的去重启了哪些。
    static func resultText(_ plan: SettingsSavePlan, restarted: [ServiceID], tokenRegenerated: Bool = false) -> String {
        guard !plan.isEmpty else { return String(localized: "没有改动。") }
        var parts = [String(localized: "已保存。")]
        if !restarted.isEmpty {
            let names = restarted.map(SetupChecklist.serviceName).joined(separator: String(localized: "、"))
            parts.append(String(localized: "正在重启：\(names)。"))
        } else if !plan.change.restarts.isEmpty || !plan.change.writes.isEmpty || !plan.keychainWrites.isEmpty {
            parts.append(String(localized: "没在运行的服务下次启动时用新设置。"))
        }
        if tokenRegenerated {
            parts.append(String(localized: "所有 iPhone 都要重新配对：在控制台点「显示配对码」，用 iPhone 再扫一次。"))
        } else if plan.change.repairPhones {
            parts.append(String(localized: "iPhone 要重新扫一次配对码。"))
        }
        return parts.joined(separator: " ")
    }

    /// 页面最上面那句：改的是哪个文件。仓库模式写明是仓库里的 `.env`（开发者的文件，要说清楚）。
    static func fileNote(_ mode: ServiceMode, path: String) -> String? {
        switch mode {
        case .repository:
            return String(localized: "这里改的是仓库里的 .env（\(path)），只改动到的那几行，别的不碰。")
        case .bundled:
            return nil
        }
    }
}

// ── 「云端语音…」 ───────────────────────────────────────

struct CloudVoiceForm: Equatable, Sendable {
    /// 要从设置文件读的键（密钥那一行也读：仓库模式要知道填没填，打包模式要知道文件里有没有残留）。
    static let readKeys: Set<String> = ["VOLC_APP_ID", "VOLC_ACCESS_TOKEN", "ASR_DAILY_SECONDS_CAP", "TTS_DAILY_CHARS_CAP"]
    static let tokenKey = "VOLC_ACCESS_TOKEN"
    /// 代码里的默认上限（`voice_gateway/config.py`）。
    static let defaultASRCap = "3600"
    static let defaultTTSCap = "20000"

    var appID: String
    /// 新填的 Access Token。空 = 不动现在的。
    var tokenDraft = ""
    /// 点了「清除」。
    var clearToken = false
    var asrCap: String
    var ttsCap: String

    /// 打开时的值（比对「改了什么」用）。
    private(set) var original: [String: String] = [:]

    static func load(config: [String: String]) -> CloudVoiceForm {
        var form = CloudVoiceForm(
            appID: trimmed(config["VOLC_APP_ID"]),
            asrCap: capText(config["ASR_DAILY_SECONDS_CAP"], fallback: defaultASRCap),
            ttsCap: capText(config["TTS_DAILY_CHARS_CAP"], fallback: defaultTTSCap)
        )
        form.original = ["VOLC_APP_ID": form.appID, "ASR_DAILY_SECONDS_CAP": form.asrCap, "TTS_DAILY_CHARS_CAP": form.ttsCap]
        return form
    }

    /// 读进来的值去掉首尾空白（手改的文件里多个空格不算「改了」）。
    static func trimmed(_ raw: String?) -> String {
        (raw ?? "").trimmingCharacters(in: .whitespaces)
    }

    /// `3600.0` 这类写法显示成 `3600`；空 = 默认。
    static func capText(_ raw: String?, fallback: String) -> String {
        let text = (raw ?? "").trimmingCharacters(in: .whitespaces)
        guard !text.isEmpty else { return fallback }
        if let value = Double(text), value >= 0, value == value.rounded(), value < 1e9 { return String(Int(value)) }
        return text
    }

    /// 不合法就是那句话；合法 = nil。
    func problem() -> String? {
        for (text, name) in [(asrCap, String(localized: "每日识别上限")), (ttsCap, String(localized: "每日合成上限"))] {
            let trimmed = text.trimmingCharacters(in: .whitespaces)
            guard let value = Int(trimmed), value >= 0, value <= 100_000_000 else {
                return String(localized: "「\(name)」要填一个整数（0 = 不设上限）。")
            }
        }
        let id = appID.trimmingCharacters(in: .whitespaces)
        if !id.isEmpty, !DotEnvEdit.isWritable(id) || id.contains(" ") {
            return String(localized: "App ID 里有不该有的字符。")
        }
        let token = tokenDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        if !token.isEmpty, case .failure(let why) = ProviderKeychain.validate(token) {
            return why.message
        }
        return nil
    }

    /// 改了什么（没改的键不出现）。
    func edit() -> SettingsEdit {
        var edit = SettingsEdit()
        let values = [
            "VOLC_APP_ID": appID.trimmingCharacters(in: .whitespaces),
            "ASR_DAILY_SECONDS_CAP": asrCap.trimmingCharacters(in: .whitespaces),
            "TTS_DAILY_CHARS_CAP": ttsCap.trimmingCharacters(in: .whitespaces),
        ]
        for (key, value) in values where original[key] != value { edit.config[key] = value }
        let token = tokenDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        if !token.isEmpty {
            edit.secrets[Self.tokenKey] = token
        } else if clearToken {
            edit.secrets[Self.tokenKey] = .some(nil)
        }
        return edit
    }

    /// 页面底下那一行状态（来自网关 `status` 帧的 `cloud_speech`）。
    static func statusLine(_ report: CloudSpeechReport?, gatewayOn: Bool) -> String {
        guard gatewayOn, let report else { return String(localized: "网关没在运行，看不到云端语音的状态。") }
        if report.configured { return String(localized: "云端语音已开：网关这边能听能说。") }
        let names = report.missing.map(missingName)
        if names.isEmpty { return String(localized: "云端语音没开。") }
        return String(localized: "云端语音没开：缺 \(names.joined(separator: String(localized: "、")))。")
    }

    static func missingName(_ key: String) -> String {
        switch key {
        case "VOLC_APP_ID": return "App ID"
        case "VOLC_ACCESS_TOKEN": return "Access Token"
        default: return key
        }
    }
}

// ── 「高级设置…」 ───────────────────────────────────────

/// 网关对谁开放（`WS_HOST`）。phase 1 只提供「这个 Wi-Fi 和远程」一种（§3.1 / §10 第 1 条：只走加密远程的配对码
/// 要等 phase 2）；现在的值不是它（开发者手配的 127.0.0.1、某个网卡地址）就多一项「保持现在的设置」，不偷偷改掉。
enum NetworkRange: Equatable, Hashable, Sendable {
    case lan
    case keep(String)

    static func from(wsHost: String?) -> NetworkRange {
        let host = (wsHost ?? "").trimmingCharacters(in: .whitespaces)
        // 没写 = 代码默认 0.0.0.0（`voice_gateway/config.py`）。
        if host.isEmpty || host == NetworkExposure.lan.wsHost { return .lan }
        return .keep(host)
    }

    /// 选项：永远有 `.lan`；现在不是它就再加上现在这一项。
    static func options(current: NetworkRange) -> [NetworkRange] {
        current == .lan ? [.lan] : [.lan, current]
    }

    static func isLoopback(_ host: String) -> Bool {
        ["127.0.0.1", "localhost", "::1"].contains(host.lowercased())
    }

    var label: String {
        switch self {
        case .lan:
            return String(localized: "这个 Wi-Fi 和远程（推荐）")
        case .keep(let host) where Self.isLoopback(host):
            return String(localized: "保持现在的设置：只在这台 Mac 上")
        case .keep(let host):
            return String(localized: "保持现在的设置：只听 \(host)")
        }
    }

    var detail: String {
        switch self {
        case .lan:
            return String(localized: "iPhone 和这台 Mac 在同一个 Wi-Fi 时直接连；不在时走 Ahoy 加密的远程连接。")
        case .keep(let host) where Self.isLoopback(host):
            return String(localized: "同一个 Wi-Fi 上的 iPhone 直连不进来，只能走远程连接；这样的配对码这一版还出不来。")
        case .keep:
            return String(localized: "只有连到这个地址的设备能直连。")
        }
    }

    /// 同一个 Wi-Fi 上直连没有加密的那句提醒（白话）。
    static var cleartextNote: String {
        String(localized: "注意：同一个 Wi-Fi 上的直连没有加密，连接口令在这个 Wi-Fi 里是明文传的。在咖啡馆、酒店这类不信任的网络里，别人有可能截到它。远程连接是端到端加密的。")
    }
}

struct AdvancedForm: Equatable, Sendable {
    static let readKeys: Set<String> = [
        "WS_HOST", "LOG_CONVERSATION", "TASK_MODEL", "BARK_URL", "BARK_KEY",
        "WS_PORT", "TASK_SERVER_PORT", "TASK_SERVER_URL",
    ]
    static let barkKey = "BARK_KEY"
    static let defaultModel = "opus"

    var network: NetworkRange
    var logConversation: Bool
    var taskModel: String
    var barkURL: String
    /// 新填的 Bark Key。空 = 不动现在的。
    var barkKeyDraft = ""
    var clearBarkKey = false
    var wsPort: String
    var taskPort: String

    private(set) var original: [String: String] = [:]
    private(set) var originalNetwork: NetworkRange = .lan
    private(set) var originalLog = false
    /// 打开时的 `TASK_SERVER_URL`（改任务服务端口时跟着改它的端口）。
    private(set) var taskServerURL = ""

    static func load(config: [String: String]) -> AdvancedForm {
        let taskURL = config["TASK_SERVER_URL"].flatMap { $0.isEmpty ? nil : $0 } ?? ServiceLayout.defaultTaskServerURL
        let taskPort = nonEmpty(config["TASK_SERVER_PORT"])
            ?? URLComponents(string: taskURL)?.port.map(String.init) ?? String(PortPlan.standard.task)
        var form = AdvancedForm(
            network: NetworkRange.from(wsHost: config["WS_HOST"]),
            logConversation: boolValue(config["LOG_CONVERSATION"]),
            taskModel: nonEmpty(config["TASK_MODEL"]) ?? defaultModel,
            barkURL: CloudVoiceForm.trimmed(config["BARK_URL"]),
            wsPort: nonEmpty(config["WS_PORT"]) ?? String(PairingReadiness.defaultPort),
            taskPort: taskPort
        )
        form.original = ["TASK_MODEL": form.taskModel, "BARK_URL": form.barkURL, "WS_PORT": form.wsPort,
                         "TASK_SERVER_PORT": form.taskPort]
        form.originalNetwork = form.network
        form.originalLog = form.logConversation
        form.taskServerURL = taskURL
        return form
    }

    private static func nonEmpty(_ raw: String?) -> String? {
        let text = CloudVoiceForm.trimmed(raw)
        return text.isEmpty ? nil : text
    }

    /// pydantic 认的真值（`true/1/yes/on`）。
    static func boolValue(_ raw: String?) -> Bool {
        ["true", "1", "yes", "on"].contains((raw ?? "").trimmingCharacters(in: .whitespaces).lowercased())
    }

    static func port(_ text: String) -> Int? {
        guard let value = Int(text.trimmingCharacters(in: .whitespaces)), (1024...65535).contains(value) else { return nil }
        return value
    }

    func problem() -> String? {
        guard let ws = Self.port(wsPort) else { return String(localized: "网关端口要填 1024 到 65535 之间的数。") }
        guard let task = Self.port(taskPort) else { return String(localized: "任务服务端口要填 1024 到 65535 之间的数。") }
        if ws == task { return String(localized: "两个端口不能一样。") }
        let model = taskModel.trimmingCharacters(in: .whitespaces)
        if model.isEmpty || !DotEnvEdit.isWritable(model) || model.contains(" ") {
            return String(localized: "默认模型要填一个模型名（比如 opus）。")
        }
        let bark = barkURL.trimmingCharacters(in: .whitespaces)
        if !bark.isEmpty {
            guard let url = URL(string: bark), let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
                  url.host != nil else {
                return String(localized: "Bark 地址要是 https:// 开头的网址。")
            }
        }
        let key = barkKeyDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        if !key.isEmpty, case .failure(let why) = ProviderKeychain.validate(key) { return why.message }
        return nil
    }

    /// `TASK_SERVER_URL` 跟着新端口走：原来指着本机（127.0.0.1 / localhost）才改端口；指着别处的不动它。
    static func taskURL(_ current: String, port: Int) -> String? {
        guard var parts = URLComponents(string: current), let host = parts.host?.lowercased(),
              ["127.0.0.1", "localhost"].contains(host) else { return nil }
        parts.port = port
        return parts.string
    }

    func edit() -> SettingsEdit {
        var edit = SettingsEdit()
        if network != originalNetwork, network == .lan { edit.config["WS_HOST"] = NetworkExposure.lan.wsHost }
        if logConversation != originalLog { edit.config["LOG_CONVERSATION"] = logConversation ? "true" : "false" }
        let model = taskModel.trimmingCharacters(in: .whitespaces)
        if model != original["TASK_MODEL"] { edit.config["TASK_MODEL"] = model }
        let bark = barkURL.trimmingCharacters(in: .whitespaces)
        if bark != original["BARK_URL"] { edit.config["BARK_URL"] = bark }
        if let ws = Self.port(wsPort), String(ws) != original["WS_PORT"] { edit.config["WS_PORT"] = String(ws) }
        if let task = Self.port(taskPort), String(task) != original["TASK_SERVER_PORT"] {
            edit.config["TASK_SERVER_PORT"] = String(task)
            if let url = Self.taskURL(taskServerURL, port: task) { edit.config["TASK_SERVER_URL"] = url }
        }
        let key = barkKeyDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        if !key.isEmpty {
            edit.secrets[Self.barkKey] = key
        } else if clearBarkKey {
            edit.secrets[Self.barkKey] = .some(nil)
        }
        return edit
    }

    /// 改了的端口（存之前看一眼有没有被别的程序占着）。
    func changedPorts() -> [Int] {
        var ports: [Int] = []
        if let ws = Self.port(wsPort), String(ws) != original["WS_PORT"] { ports.append(ws) }
        if let task = Self.port(taskPort), String(task) != original["TASK_SERVER_PORT"] { ports.append(task) }
        return ports
    }

    /// 「重新生成连接口令」：只改这一行。
    static func regenerateTokenEdit(_ token: String) -> SettingsEdit {
        SettingsEdit(config: ["WS_AUTH_TOKEN": token])
    }
}

// ── 仓库模式里 Mac 自己那条连接 ─────────────────────────

extension OwnConnectionTarget {
    /// 仓库模式：Mac 自己的地址和口令是设置页手填的（打包模式走 `from(config:)`，§1.3 H）。在这里改了口令 / 网关端口之后，
    /// 原来和 `.env` 对得上的那一样跟着改——否则一改完 Mac 自己就连不上了。原来就对不上的（开发者另有打算）不动。
    /// 返回要改成的值；nil = 不动。
    static func repositoryFollow(settingsURL: String, settingsToken: String,
                                 before: [String: String], after: [String: String]) -> (url: String?, token: String?) {
        var newToken: String?
        let oldToken = before["WS_AUTH_TOKEN"] ?? ""
        if let token = after["WS_AUTH_TOKEN"], token != oldToken, !oldToken.isEmpty, settingsToken == oldToken {
            newToken = token
        }
        var newURL: String?
        let oldPort = Int(before["WS_PORT"] ?? "") ?? PairingReadiness.defaultPort
        if let raw = after["WS_PORT"], let port = Int(raw), port != oldPort,
           var parts = URLComponents(string: settingsURL), let host = parts.host?.lowercased(),
           ["127.0.0.1", "localhost"].contains(host), (parts.port ?? PairingReadiness.defaultPort) == oldPort {
            parts.port = port
            newURL = parts.string
        }
        return (newURL, newToken)
    }
}
