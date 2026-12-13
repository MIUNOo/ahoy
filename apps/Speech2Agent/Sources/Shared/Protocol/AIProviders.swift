// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 多接口（2026-11-05，docs/2026-11-05-多接口.md）──────────────────────
//
// 会话可以跑在别家的模型上（DeepSeek / Kimi / 智谱 / 千问 / MiniMax / OpenRouter / 自定义），
// 复用同一个 Claude Code agent，只是 task-server 给 claude 子进程换了地址和 Key。
//
// 两条规矩（用户定的）：
// - **建会话时选、钉在会话上**，中途不换。新会话页上一个「AI」选择器，默认值在 Mac 控制台设。
// - **Key 只在 Mac 的登录钥匙串里**，Mac 控制台「…」›「AI 接口」里填。手机只知道「能选哪几家」
//   （id + 名字），永远拿不到 Key。
//
// 放在 Protocol 目录是为了编进单测 target：解码、选择器的默认值、钥匙串命令都是纯函数。

/// 新建会话页能选的一家（网关 `providers` 帧里的一行）。
struct ProviderChoice: Equatable, Identifiable, Sendable {
    var id: String
    var name: String
    /// 看不看得了图。看不了的会话里发图，服务端会直接拒（中文说明）。
    var vision: Bool

    init(id: String, name: String, vision: Bool) {
        self.id = id
        self.name = name
        self.vision = vision
    }

    init?(json: [String: JSONValue]) {
        guard let id = json["id"]?.stringValue, !id.isEmpty else { return nil }
        self.id = id
        name = json["name"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 } ?? id
        vision = json["vision"]?.boolValue ?? false
    }
}

/// 答 `providers_fetch` 的那一帧：能选哪几家、默认是哪家。
struct ProviderMenu: Equatable, Sendable {
    static let claude = "claude"

    var defaultID: String
    var choices: [ProviderChoice]

    init(defaultID: String, choices: [ProviderChoice]) {
        self.defaultID = defaultID
        self.choices = choices
    }

    init(json: [String: JSONValue]) {
        let rows = (json["providers"]?.arrayValue ?? []).compactMap(\.objectValue)
        choices = rows.compactMap(ProviderChoice.init(json:))
        defaultID = json["default"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 } ?? Self.claude
    }

    /// 选择器出不出来：只有一家（或者老 task-server 一家都不报）就不出——没得选，不占地方。
    var showsPicker: Bool { choices.count > 1 }

    /// 选择器一打开选中哪家：服务端说的默认那家；它不在列表里（Key 刚被删）就第一家。
    var initialSelection: String {
        choices.contains { $0.id == defaultID } ? defaultID : (choices.first?.id ?? Self.claude)
    }

    /// 发 `session_open new` 时带的 provider。选择器没出来 = 不带（服务端用默认那家）。
    func providerToSend(selected: String) -> String? {
        guard showsPicker, choices.contains(where: { $0.id == selected }) else { return nil }
        return selected
    }
}

// ── Mac 控制台「AI 接口」那一页 ───────────────────────────

/// `GET /providers` 里的一行（Mac 控制台直连 task-server，127.0.0.1）。**没有 Key**。
struct ProviderConfig: Equatable, Identifiable, Sendable {
    var id: String
    var name: String
    var baseURL: String
    var model: String
    var presetModel: String
    var vision: Bool
    var needsKey: Bool
    var configured: Bool
    var hint: String
    /// `claude_code`（默认）或 `codex`（2026-11-14，接入 Codex）。老 task-server 不带 = claude_code。
    var kind: String
    /// Codex 那一行：本机 `codex login` 的状态（chatgpt / apikey / loggedin / missing / 空 = 没登录）。
    var login: String
    /// Key 可填可不填（Codex：不填就用本机登录）。
    var keyOptional: Bool
    /// Claude / Codex 这两行（2026-11-15，一键「连接」）：本机命令行在哪、登没登、正在连接没有。
    /// 老 task-server 不带 = nil，界面照旧。
    var local: LocalCLIStatus?

    init(json: [String: JSONValue]) {
        id = json["id"]?.stringValue ?? ""
        name = json["name"]?.stringValue ?? id
        baseURL = json["base_url"]?.stringValue ?? ""
        model = json["model"]?.stringValue ?? ""
        presetModel = json["preset_model"]?.stringValue ?? ""
        vision = json["vision"]?.boolValue ?? false
        needsKey = json["needs_key"]?.boolValue ?? (id != ProviderMenu.claude)
        configured = json["configured"]?.boolValue ?? false
        hint = json["hint"]?.stringValue ?? ""
        kind = json["kind"]?.stringValue ?? "claude_code"
        login = json["login"]?.stringValue ?? ""
        keyOptional = json["key_optional"]?.boolValue ?? false
        local = json["local"]?.objectValue.map(LocalCLIStatus.init(json:))
    }

    var isCustom: Bool { id == "custom" }
    var isCodex: Bool { kind == "codex" }
    /// 有编辑器（Key / 模型名）的行：要 Key 的那几家，加上 Codex（模型名可改、Key 可选）。
    var isEditable: Bool { needsKey || isCodex }
    private var codexLoggedIn: Bool { ["chatgpt", "apikey", "loggedin"].contains(login) }

    /// 那一行中间那一格：Claude「本机登录」、填了「sk-••••」、没填「未填」。
    /// **不显示 Key 的任何一截**：这一页拿不到 Key（task-server 不回），也不该拿。
    var statusText: String {
        if let local {
            if local.login.isRunning { return String(localized: "浏览器里登录中…") }
            switch local.state {
            case .connected: return String(localized: "✓ 已连接")
            case .missing: return String(localized: "未安装")
            case .unknown: return String(localized: "已安装")
            case .loggedOut:
                // Codex 没登录但填了 Key：照样能用。
                return isCodex && configured ? "sk-••••" : String(localized: "未登录")
            }
        }
        if isCodex {
            if codexLoggedIn { return String(localized: "本机登录 ✓") }
            if configured { return "sk-••••" }
            return login == "missing" ? String(localized: "未安装") : String(localized: "未登录")
        }
        if !needsKey { return String(localized: "本机登录") }
        if isCustom && baseURL.isEmpty { return String(localized: "地址+Key") }
        return configured ? "sk-••••" : String(localized: "未填")
    }

    /// 本机登录那两行右边的按钮（2026-11-15）。没有 local（老 task-server）= nil，按老规矩。
    var localAction: LocalAction? {
        guard let local else { return nil }
        if local.login.isRunning { return .cancel }
        switch local.state {
        case .connected: return .test
        case .missing: return .redetect
        case .loggedOut: return isCodex && configured ? .test : .connect
        case .unknown: return .connect
        }
    }

    /// 已连接时跟在「✓ 已连接」后面的那一小段：「Pro 账号」「ChatGPT 账号」。
    var accountText: String {
        guard let local, local.state == .connected else { return "" }
        return local.account
    }

    /// 右边那个按钮上的字。
    var actionLabel: String {
        if let action = localAction { return action.label }
        if isCodex { return configured ? String(localized: "测试") : String(localized: "填写") }
        if !needsKey { return "" }
        if isCustom && !configured { return String(localized: "添加") }
        return configured ? String(localized: "测试") : String(localized: "填写")
    }
}

/// 本机登录那两行的按钮（2026-11-15）。
enum LocalAction: Equatable, Sendable {
    case test, connect, cancel, redetect

    var label: String {
        switch self {
        case .test: return String(localized: "测试")
        case .connect: return String(localized: "连接")
        case .cancel: return String(localized: "取消")
        case .redetect: return String(localized: "重新检测")
        }
    }
}

/// `GET /providers` 里 claude / codex 那一行的 `local`（2026-11-15，task-server local_cli.py）。
///
/// 只有结论：在哪、什么版本、登没登、什么账号。**没有 token**，task-server 也不读凭据文件。
struct LocalCLIStatus: Equatable, Sendable {
    enum State: String, Sendable {
        case missing
        case loggedOut = "logged_out"
        case connected
        /// 老版本 CLI 没有查状态的命令：找到了，但不知道登没登。
        case unknown
    }

    var state: State
    var account: String
    var email: String
    var path: String
    var version: String
    /// `.env` 里配的路径不存在之类的（中文）。
    var problem: String
    /// 官方安装命令（没找到时给人复制；**不替人装**）。
    var install: [String]
    var login: LoginProgress

    init(json: [String: JSONValue]) {
        state = json["state"]?.stringValue.flatMap(State.init(rawValue:)) ?? .unknown
        account = json["account"]?.stringValue ?? ""
        email = json["email"]?.stringValue ?? ""
        path = json["path"]?.stringValue ?? ""
        version = json["version"]?.stringValue ?? ""
        problem = json["problem"]?.stringValue ?? ""
        install = (json["install"]?.arrayValue ?? []).compactMap(\.stringValue)
        login = LoginProgress(json: json["login"]?.objectValue ?? [:])
    }

    /// 那一行底下的一小行灰字：「/opt/homebrew/bin/claude · 2.1.325」。
    var whereText: String {
        [path, version].filter { !$0.isEmpty }.joined(separator: " · ")
    }
}

/// 「连接」的进度：idle / running / succeeded / failed / cancelled。
struct LoginProgress: Equatable, Sendable {
    var state: String
    var message: String
    /// 登录命令打出来的地址：浏览器没自己开的话给一个「点这里」。
    var url: String

    init(state: String = "idle", message: String = "", url: String = "") {
        self.state = state
        self.message = message
        self.url = url
    }

    init(json: [String: JSONValue]) {
        state = json["state"]?.stringValue ?? "idle"
        message = json["message"]?.stringValue ?? ""
        url = json["url"]?.stringValue ?? ""
    }

    var isRunning: Bool { state == "running" }

    /// 登录结束后那一行底下的结论：(通没通, 一句中文)。进行中 / 没连过 = nil。
    var note: (ok: Bool, text: String)? {
        switch state {
        case "succeeded": return (true, message.isEmpty ? String(localized: "已连接") : message)
        case "failed": return (false, message.isEmpty ? String(localized: "登录没成功") : message)
        case "cancelled": return (true, message.isEmpty ? String(localized: "已取消") : message)
        default: return nil
        }
    }

    /// 能不能当成链接点（只认 https）。
    var browserURL: URL? {
        guard url.hasPrefix("https://") else { return nil }
        return URL(string: url)
    }
}

/// `GET /providers` 的整份。
struct ProviderBoard: Equatable, Sendable {
    var defaultID: String
    var rows: [ProviderConfig]

    init(json: [String: JSONValue]) {
        defaultID = json["default"]?.stringValue ?? ProviderMenu.claude
        rows = (json["providers"]?.arrayValue ?? []).compactMap(\.objectValue).map(ProviderConfig.init(json:))
            .filter { !$0.id.isEmpty }
    }

    init?(body: Data) {
        guard let value = try? JSONDecoder().decode(JSONValue.self, from: body),
              let object = value.objectValue else { return nil }
        self.init(json: object)
    }

    /// 「新会话默认用」那个选择器的选项：填好了的。
    var defaultChoices: [ProviderConfig] { rows.filter(\.configured) }

    /// 有没有哪一行正在「连接」（2026-11-15）：有就隔一会儿再拉一次列表。
    var anyLoginRunning: Bool { rows.contains { $0.local?.login.isRunning == true } }
}

/// 钥匙串里的 Key（2026-11-05）。
///
/// **用 `/usr/bin/security` 写，并且 ACL 只信任它自己**（`-T /usr/bin/security`）：task-server
/// 是 launchd 起的 Python，读的时候走的也是 `security find-generic-password -w`，这样读不弹
/// 授权框。命令经 `security -i` 的**标准输入**送进去，Key 不进任何进程的 argv（`ps` 看不到）。
enum ProviderKeychain {
    /// 和 task-server `providers.KEYCHAIN_SERVICE` 一字不差。
    static let service = "speech2agent.provider"
    static let securityPath = "/usr/bin/security"

    /// Key 能有的字符。各家的 Key 都是这一类（字母数字和 - _ . 等）；限死它，命令行里
    /// 就不用操心引号转义——也挡住了粘贴时带进来的空格、换行、中文引号。
    static func validate(_ raw: String) -> Result<String, KeyProblem> {
        let key = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !key.isEmpty else { return .failure(.empty) }
        guard key.count <= 512 else { return .failure(.tooLong) }
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.~+/=:")
        guard key.unicodeScalars.allSatisfy(allowed.contains) else { return .failure(.badCharacters) }
        return .success(key)
    }

    enum KeyProblem: Error, Equatable {
        case empty, tooLong, badCharacters

        var message: String {
            switch self {
            case .empty: return String(localized: "Key 是空的")
            case .tooLong: return String(localized: "Key 太长了，检查一下是不是粘多了")
            case .badCharacters: return String(localized: "Key 里有不该有的字符（空格、引号、中文？），重新复制一次")
            }
        }
    }

    static func account(_ providerID: String) -> String? {
        let ok = !providerID.isEmpty && providerID.unicodeScalars.allSatisfy {
            CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz0123456789_-").contains($0)
        }
        return ok ? providerID : nil
    }

    /// 存（或覆盖）一把 Key：送给 `security -i` 的那一行。`-U` = 已有就更新。
    /// `security -i` 不管成没成都退 0，所以存完要用 `existsArguments` 再查一次。
    static func addCommand(providerID: String, key: String) -> String? {
        guard let account = account(providerID), case .success(let key) = validate(key) else { return nil }
        return "add-generic-password -U -s \(service) -a \(account) -l Speech2Agent-AI-\(account) -T \(securityPath) -w \(key)\n"
    }

    /// 查这把 Key 在不在（不带 `-w`，不把 Key 读出来）。退出码 0 = 在。
    static func existsArguments(providerID: String) -> [String]? {
        guard let account = account(providerID) else { return nil }
        return ["find-generic-password", "-s", service, "-a", account]
    }

    /// 删一把 Key。
    static func deleteArguments(providerID: String) -> [String]? {
        guard let account = account(providerID) else { return nil }
        return ["delete-generic-password", "-s", service, "-a", account]
    }
}

// ── 选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）────────────
//
// 接口（哪家）建会话时选、钉死；**模型和强度**建的时候选，会话里也能改，下一句起生效。
// 列表从网关的 `models` 帧来（task-server 能在线拿就在线拿，拿不到用内置的）；列表最后永远
// 有一项「自定义…」自己敲模型名。没有强度这回事的模型（`efforts` 空）不显示「强度」那一栏。

/// 强度的名字。服务端每一档都带了 `label`，但那是**中文**（`task_server/models.py` 的 `EFFORT_LABELS`，
/// 不跟连接的语言走）。认识的档位一律用这张表（按界面语言查；中文和服务端给的一字不差），
/// 不认识的才用服务端给的（2026-12-12：英文界面上不再冒出「极高」）。
enum EffortNames {
    static let table: [String: String] = [
        "none": String(localized: "不思考"), "minimal": String(localized: "最低"), "low": String(localized: "低"), "medium": String(localized: "中"),
        "high": String(localized: "高"), "xhigh": String(localized: "极高"), "max": String(localized: "最高"), "ultra": String(localized: "超高"),
        "persistent": String(localized: "持续"),
    ]

    static func label(_ id: String) -> String { table[id] ?? id }

    /// 服务端用的中文名（不查表的原文），用来把 `effort_label` 认回档位。
    private static let serverNames: [String: String] = [
        "不思考": "none", "最低": "minimal", "低": "low", "中": "medium", "高": "high", "极高": "xhigh", "最高": "max", "超高": "ultra",
        "持续": "persistent",
    ]

    /// 会话上的 `effort_label`（服务端给的中文）→ 界面语言。`effort` 有就按档位查；没有（用的是默认档，
    /// 服务端只给了名字）就把名字认回档位；都认不出来原样显示。
    static func display(label: String, effort: String?) -> String {
        if let effort, let known = table[effort] { return known }
        if let id = serverNames[label], let known = table[id] { return known }
        return label
    }
}

/// 服务端原样给过来、又要上界面的名字（模型名）。task-server 的内置列表是中文写的
/// （「Opus（最新）」「Kimi K3（1M 上下文）」），不跟连接的语言走。英文界面上把认识的几个词换掉、
/// 全角括号换成半角；换完还带汉字就退回模型 id（至少是拉丁字母）。中文界面原样。
enum ServerText {
    private static let words: [(String, String)] = [
        ("最新", "latest"), ("上下文", "context"), ("经 ", "via "), ("经", "via "), ("推荐", "recommended"), ("默认", "default"),
    ]

    static func modelName(_ name: String, id: String, language: AppLanguage = .ui) -> String {
        guard language == .en, LocalSpeechVoice.containsHan(name) || name.contains("（") else { return name }
        var text = name
        for (zh, en) in words { text = text.replacingOccurrences(of: zh, with: en) }
        text = text.replacingOccurrences(of: "（", with: " (").replacingOccurrences(of: "）", with: ")")
            .replacingOccurrences(of: "，", with: ", ").replacingOccurrences(of: "  ", with: " ")
        return LocalSpeechVoice.containsHan(text) ? id : text
    }
}

struct EffortChoice: Equatable, Identifiable, Sendable {
    var id: String
    var label: String

    init(id: String, label: String? = nil) {
        self.id = id
        self.label = EffortNames.table[id] ?? label.flatMap { $0.isEmpty ? nil : $0 } ?? id
    }
}

/// `models` 帧里的一个模型。
struct ModelChoice: Equatable, Identifiable, Sendable {
    var id: String
    var name: String
    /// 这个模型有哪几档强度（从低到高）。空 = 没这回事。
    var efforts: [EffortChoice]
    /// 不选时用哪档。nil = 不知道（交给那家自己的默认，选项里显示「默认」）。
    var defaultEffort: String?

    init(id: String, name: String? = nil, efforts: [EffortChoice] = [], defaultEffort: String? = nil) {
        self.id = id
        self.name = name.flatMap { $0.isEmpty ? nil : ServerText.modelName($0, id: id) } ?? id
        self.efforts = efforts
        self.defaultEffort = defaultEffort.flatMap { id in efforts.contains { $0.id == id } ? id : nil }
    }

    init?(json: [String: JSONValue]) {
        guard let id = json["id"]?.stringValue, !id.isEmpty else { return nil }
        let efforts = (json["efforts"]?.arrayValue ?? []).compactMap(\.objectValue).compactMap { row -> EffortChoice? in
            guard let eid = row["id"]?.stringValue, !eid.isEmpty else { return nil }
            return EffortChoice(id: eid, label: row["label"]?.stringValue)
        }
        self.init(id: id, name: json["name"]?.stringValue, efforts: efforts,
                  defaultEffort: json["default_effort"]?.stringValue)
    }
}

/// 答 `models_fetch {provider}` 的那一帧。
struct ModelMenu: Equatable, Sendable {
    /// 选择器里「自定义…」那一项的 tag。不会和真模型名撞（模型名不收空格和中文）。
    static let customTag = "自定义 …"

    var provider: String
    /// 这家配的默认模型（Claude 是任务服务的 TASK_MODEL）。永远在 `models` 里（服务端保证）。
    var defaultModel: String
    var models: [ModelChoice]
    /// `online` / `builtin` / `none`（老服务端：空列表）。
    var source: String
    /// 这家有没有强度这回事（自定义模型名时据此决定要不要给强度）。
    var effortSupported: Bool

    init(provider: String, defaultModel: String, models: [ModelChoice], source: String = "builtin",
         effortSupported: Bool = false) {
        self.provider = provider
        self.defaultModel = defaultModel
        self.models = models
        self.source = source
        self.effortSupported = effortSupported
    }

    init(json: [String: JSONValue]) {
        provider = json["provider"]?.stringValue ?? ProviderMenu.claude
        defaultModel = json["default_model"]?.stringValue ?? ""
        models = (json["models"]?.arrayValue ?? []).compactMap(\.objectValue).compactMap(ModelChoice.init(json:))
        source = json["source"]?.stringValue ?? "builtin"
        effortSupported = json["effort"]?.boolValue ?? false
    }

    /// 选择器一打开选哪个：默认那个；列表空（老服务端）就是「自定义…」。
    var initialModel: String { models.isEmpty ? Self.customTag : (models.first { $0.id == defaultModel }?.id ?? models[0].id) }

    func model(_ id: String) -> ModelChoice? { models.first { $0.id == id } }

    /// 某个模型的强度选项。自己敲的模型名：这家有强度的话借默认模型的那几档（猜的，服务端还会再校验）。
    func efforts(for modelID: String) -> [EffortChoice] {
        if let known = model(modelID) { return known.efforts }
        guard effortSupported else { return [] }
        return model(defaultModel)?.efforts ?? models.first?.efforts ?? []
    }

    /// 强度选择器一打开选哪档：那个模型的默认档；不知道就 nil（「默认」）。
    func initialEffort(for modelID: String) -> String? { model(modelID)?.defaultEffort }

    /// 「默认」要不要作为一项出现：这个模型不知道自己的默认档时出现（nil 就是「交给那家」）。
    func offersDefaultEffort(for modelID: String) -> Bool { model(modelID)?.defaultEffort == nil }
}

/// 选择器选出来的东西 → 发给网关的 `model` / `effort`。和默认一样的就不带（服务端存 NULL =
/// 跟着默认走：控制台以后改了默认模型，这个会话也跟着变）。
enum ModelPick {
    static func modelToSend(menu: ModelMenu?, selected: String, custom: String) -> String? {
        let raw = selected == ModelMenu.customTag ? custom : selected
        let model = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !model.isEmpty, model != menu?.defaultModel else { return nil }
        return model
    }

    /// `effort`：选了「默认」（nil）、或者这个模型没强度 → 不带。选的正好是默认档也不带。
    static func effortToSend(menu: ModelMenu?, modelID: String, selected: String?) -> String? {
        guard let selected, let menu else { return nil }
        let options = menu.efforts(for: modelID)
        guard options.contains(where: { $0.id == selected }) else { return nil }
        return selected == menu.initialEffort(for: modelID) ? nil : selected
    }
}

/// 会话页胶囊只看这几样（2026-11-14，修「通话时点开胶囊一直闪」）。从 `AgentSessionInfo` 里
/// 摘出来：会话行别的字段（状态、未读数、最后活跃时间……）通话时一直在变，胶囊不该跟着重画。
struct ModelChipState: Equatable, Identifiable, Sendable {
    var id: String { sessionID }
    var sessionID: String
    var provider: String
    var providerName: String?
    var model: String
    var modelCustom: Bool
    var effort: String?
    var effortSupported: Bool
    var chipText: String

    init?(session: AgentSessionInfo) {
        guard let chipText = session.modelChipText else { return nil }
        sessionID = session.id
        provider = session.provider ?? ProviderMenu.claude
        providerName = session.providerName
        model = session.model ?? ""
        modelCustom = session.modelCustom
        effort = session.effort
        effortSupported = session.effortSupported
        self.chipText = chipText
    }
}

/// `models_fetch` 的闸（2026-11-14）。同一家：问出去还没回（`inFlightTimeout` 内）不再问；
/// 回过、还在 `cacheTTL` 里（和服务端那 10 分钟缓存一样长）也不再问，除非 `force`。
/// `force` 只跳过缓存、不跳过「正在问」。断线后问出去的那句回不来，超时后自然放行。
struct ModelFetchGate: Sendable {
    static let cacheTTL: TimeInterval = 600
    static let inFlightTimeout: TimeInterval = 10

    private var sentAt: [String: TimeInterval] = [:]
    private var receivedAt: [String: TimeInterval] = [:]

    /// 该不该发这一句；该发就顺手记成「正在问」。
    mutating func shouldSend(provider: String, now: TimeInterval, force: Bool = false) -> Bool {
        if let sent = sentAt[provider], now - sent < Self.inFlightTimeout { return false }
        if !force, let got = receivedAt[provider], now - got < Self.cacheTTL { return false }
        sentAt[provider] = now
        return true
    }

    mutating func received(provider: String, now: TimeInterval) {
        sentAt[provider] = nil
        receivedAt[provider] = now
    }
}
