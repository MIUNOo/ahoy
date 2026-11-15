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
    }

    var isCustom: Bool { id == "custom" }
    var isCodex: Bool { kind == "codex" }
    /// 有编辑器（Key / 模型名）的行：要 Key 的那几家，加上 Codex（模型名可改、Key 可选）。
    var isEditable: Bool { needsKey || isCodex }
    private var codexLoggedIn: Bool { ["chatgpt", "apikey", "loggedin"].contains(login) }

    /// 那一行中间那一格：Claude「本机登录」、填了「sk-••••」、没填「未填」。
    /// **不显示 Key 的任何一截**：这一页拿不到 Key（task-server 不回），也不该拿。
    var statusText: String {
        if isCodex {
            if codexLoggedIn { return "本机登录 ✓" }
            if configured { return "sk-••••" }
            return login == "missing" ? "未安装" : "未登录"
        }
        if !needsKey { return "本机登录" }
        if isCustom && baseURL.isEmpty { return "地址+Key" }
        return configured ? "sk-••••" : "未填"
    }

    /// 右边那个按钮上的字。
    var actionLabel: String {
        if isCodex { return configured ? "测试" : "填写" }
        if !needsKey { return "" }
        if isCustom && !configured { return "添加" }
        return configured ? "测试" : "填写"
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
            case .empty: return "Key 是空的"
            case .tooLong: return "Key 太长了，检查一下是不是粘多了"
            case .badCharacters: return "Key 里有不该有的字符（空格、引号、中文？），重新复制一次"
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
