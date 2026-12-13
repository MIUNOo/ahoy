// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 选项目（2026-11-28，`docs/2026-11-28-选项目.md`）：新建会话时点着选工作目录，不再手输绝对路径。
//
// 这一份只有纯判断（只 import Foundation，单测直接编进来）：条目解码、分组 / 搜索、
// 「申请访问」的状态机、什么时候该显示选择器。服务端全包了列表、去重、路径反查和校验，
// Swift 只管显示和发帧。**手机永远拿不到绝对路径**，也没有任何一帧能放宽边界。

/// 网关 `projects` 帧里的一个条目。
struct ProjectItem: Equatable, Identifiable, Sendable {
    var id: String
    /// 文件夹名；重名时界面靠 `path` 区分。
    var name: String
    /// `~/…` 缩写，手机上只显示、不展开。
    var path: String
    /// 在允许的文件夹里，或者有一张还没用掉的「允许一次」。false = 要申请。
    var allowed: Bool
    /// `listed` / `once` / `none`（none → 显示「申请」）。
    var access: String
    var branch: String?
    /// unix 秒。
    var lastUsed: TimeInterval?
    var sources: [String]
    var favorite: Bool

    init(id: String, name: String, path: String, allowed: Bool = true, access: String = "listed",
         branch: String? = nil, lastUsed: TimeInterval? = nil, sources: [String] = [], favorite: Bool = false) {
        self.id = id
        self.name = name
        self.path = path
        self.allowed = allowed
        self.access = access
        self.branch = branch
        self.lastUsed = lastUsed
        self.sources = sources
        self.favorite = favorite
    }

    /// 宽容解码：没有 `id` 的丢掉；`allowed` 缺省按 true（老条目不带就是能用的）。
    init?(json: [String: JSONValue]) {
        guard let id = json["id"]?.stringValue, !id.isEmpty else { return nil }
        let path = json["path"]?.stringValue ?? ""
        self.id = id
        self.path = path
        let name = json["name"]?.stringValue ?? ""
        self.name = name.isEmpty ? (path as NSString).lastPathComponent : name
        allowed = json["allowed"]?.boolValue ?? true
        access = json["access"]?.stringValue ?? (allowed ? "listed" : "none")
        branch = json["branch"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        lastUsed = json["last_used"]?.doubleValue
        sources = (json["sources"]?.arrayValue ?? []).compactMap(\.stringValue)
        favorite = json["favorite"]?.boolValue ?? false
    }

    /// 搜索：名字、路径、分支里含关键词（不分大小写，空白切词，每个词都要中）。
    func matches(_ query: String) -> Bool {
        let words = query.lowercased().split(whereSeparator: \.isWhitespace)
        if words.isEmpty { return true }
        let haystack = "\(name) \(path) \(branch ?? "")".lowercased()
        return words.allSatisfy { haystack.contains($0) }
    }
}

/// `projects` 帧整份：条目 + 默认选中哪个。
struct ProjectList: Equatable, Sendable {
    var items: [ProjectItem]
    /// 最近活跃会话的项目；不在列表里就 nil。
    var defaultID: String?

    static let empty = ProjectList(items: [], defaultID: nil)

    init(items: [ProjectItem], defaultID: String?) {
        self.items = items
        self.defaultID = defaultID
    }

    init(json: [String: JSONValue]) {
        items = (json["items"]?.arrayValue ?? []).compactMap(\.objectValue).compactMap(ProjectItem.init(json:))
        defaultID = json["default_id"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
    }

    func item(_ id: String?) -> ProjectItem? {
        guard let id else { return nil }
        return items.first { $0.id == id }
    }

    /// 打开新会话页时默认选谁：服务端说的 `default_id`（要是个存在的条目）。
    var initialSelection: String? {
        item(defaultID)?.id
    }

    /// 选择器里三段（服务端排好序，这里只分段、不重排）：
    /// ★ 收藏 → 最近（有 `last_used`）→ Mac 上的项目（只被 git 扫到的）。搜索时只留命中的。
    func sections(matching query: String = "") -> [ProjectSection] {
        let hits = items.filter { $0.matches(query) }
        let favorites = hits.filter(\.favorite)
        let rest = hits.filter { !$0.favorite }
        let recent = rest.filter { $0.lastUsed != nil }
        let others = rest.filter { $0.lastUsed == nil }
        return [
            ProjectSection(kind: .favorites, items: favorites),
            ProjectSection(kind: .recent, items: recent),
            ProjectSection(kind: .onMac, items: others),
        ].filter { !$0.items.isEmpty }
    }
}

struct ProjectSection: Equatable, Identifiable, Sendable {
    enum Kind: String, Sendable { case favorites, recent, onMac }
    var kind: Kind
    var items: [ProjectItem]
    var id: String { kind.rawValue }

    var title: String {
        switch kind {
        // 小节标题单独一个键（2026-12-12）：中文和「收藏」这个动作同字，英文是 Favorites / Favorite。
        case .favorites: return String(localized: "PROJECTS_FAVORITES_SECTION", defaultValue: "收藏")
        case .recent: return String(localized: "最近")
        case .onMac: return String(localized: "Mac 上的项目")
        }
    }
}

/// 「最近用过」那一列的相对时间：「2小时前」/「2 hours ago」。`now` 可注入，单测钉死。
enum ProjectTime {
    static func relative(_ unix: TimeInterval?, now: Date = Date(), locale: Locale = AppLanguage.ui.formattingLocale) -> String? {
        guard let unix else { return nil }
        let formatter = RelativeDateTimeFormatter()
        formatter.locale = locale
        formatter.unitsStyle = .short
        let date = Date(timeIntervalSince1970: unix)
        // 未来的时间（两台机器的钟差几秒）按「刚刚」处理，不出「3秒后」。
        if date > now { return formatter.localizedString(for: now, relativeTo: now) }
        return formatter.localizedString(for: date, relativeTo: now)
    }
}

// ── 网关的能力 ──

enum GatewayProjectsCapability {
    static let name = "projects"

    /// nil = 网关还没报过能力。老网关（报了、里头没有 `projects`）= false。
    static func supports(_ capabilities: Set<String>?) -> Bool? {
        guard let capabilities else { return nil }
        return capabilities.contains(name)
    }
}

// ── 申请访问 ──

/// `project_access` 帧：`state` = pending / allowed_once / added / denied / expired。
struct ProjectAccess: Equatable, Sendable {
    enum State: String, Sendable { case pending, allowedOnce = "allowed_once", added, denied, expired }

    var requestID: String?
    var projectID: String?
    var state: State?
    var message: String

    init(requestID: String?, projectID: String?, state: State?, message: String) {
        self.requestID = requestID
        self.projectID = projectID
        self.state = state
        self.message = message
    }

    init(json: [String: JSONValue]) {
        requestID = json["request_id"]?.stringValue
        projectID = json["id"]?.stringValue
        state = json["state"]?.stringValue.flatMap(State.init(rawValue:))
        message = json["message"]?.stringValue ?? ""
    }
}

/// 建会话 / 申请失败时网关发的 `error`（带 `code` 的目录类错误）。
struct ProjectError: Equatable, Sendable {
    var message: String
    var code: String
    var projectID: String?
    var canRequest: Bool

    static let notAllowed = "workdir_not_allowed"
    static let noAllowedDirs = "no_allowed_dirs"
    static let unknownProject = "project_unknown"

    /// 这些 code 单独成帧（`ServerFrame.projectError`）：目录类错误要驱动选择器，别的 error 照旧红横幅。
    static let codes: Set<String> = [
        "workdir_not_allowed", "no_allowed_dirs", "workdir_missing", "workdir_not_dir",
        "workdir_not_absolute", "project_unknown",
    ]

    init(message: String, code: String, projectID: String? = nil, canRequest: Bool = false) {
        self.message = message
        self.code = code
        self.projectID = projectID
        self.canRequest = canRequest
    }

    /// 能给「申请」按钮：不在名单里 + 服务端说能申请 + 知道是哪个项目。
    var offersRequest: Bool { code == Self.notAllowed && canRequest && projectID != nil }
}

/// 「申请在 Mac 上允许」走到哪一步（选择器和建会话失败的横幅共用这一份）。
/// 一次只跟一个申请：同时点两个，后一个顶掉前一个的显示（服务端两条都照常处理）。
struct ProjectAccessFlow: Equatable, Sendable {
    enum Phase: Equatable, Sendable {
        case idle
        /// 已发 `project_access_request`，等网关第一帧回执。
        case sending
        /// Mac 上还没点。
        case pending
        /// `allowed_once` / `added`：可以用了。
        case granted(persistent: Bool)
        /// `denied` / `expired` / 申请本身被拒（限流、冷却…）：带一句人话。
        case refused(String)
    }

    private(set) var projectID: String?
    private(set) var requestID: String?
    private(set) var phase: Phase = .idle

    /// 点了「申请」。已经在等同一个项目就不重发（返回 false）。
    mutating func begin(projectID: String) -> Bool {
        if self.projectID == projectID, phase == .sending || phase == .pending { return false }
        self.projectID = projectID
        requestID = nil
        phase = .sending
        return true
    }

    /// 网关的 `project_access` 帧。不是我们在跟的那个项目 / 申请的（别的页发的）忽略。
    mutating func apply(_ access: ProjectAccess) {
        guard let state = access.state else { return }
        if let projectID, let id = access.projectID, id != projectID { return }
        if let requestID, let id = access.requestID, id != requestID { return }
        if requestID == nil { requestID = access.requestID }
        if projectID == nil { projectID = access.projectID }
        switch state {
        case .pending: phase = .pending
        case .allowedOnce: phase = .granted(persistent: false)
        case .added: phase = .granted(persistent: true)
        case .denied: phase = .refused(access.message.isEmpty ? String(localized: "Mac 上拒绝了这次申请") : access.message)
        case .expired: phase = .refused(access.message.isEmpty ? String(localized: "申请超时没人处理，可以再申请一次") : access.message)
        }
    }

    /// 申请本身出错（限流、冷却、不让申请）：网关回的是 `error`，不是 `project_access`。
    mutating func fail(_ message: String) {
        guard phase == .sending || phase == .pending else { return }
        phase = .refused(message)
    }

    mutating func reset() {
        projectID = nil
        requestID = nil
        phase = .idle
    }

    /// 这个项目现在的申请进度（给列表那一行显示用）。
    func phase(for id: String) -> Phase {
        projectID == id ? phase : .idle
    }

    var isWaiting: Bool { phase == .sending || phase == .pending }
}

/// 选择器的选择：从列表里点的 / 手输的路径。
enum ProjectChoice: Equatable, Sendable {
    case none
    case project(String)
    case manual(String)
}

/// 新会话页的项目状态机（纯值）。`ProjectStore` 套一层 `@Published`。
struct ProjectPickerState: Equatable, Sendable {
    /// nil = 网关还没报过能力。
    var supported: Bool?
    /// nil = 还没收到过 `projects` 帧。
    var list: ProjectList?
    var choice: ProjectChoice = .none
    var access = ProjectAccessFlow()
    /// 这次选择器该显示的「锁着」提示（`no_allowed_dirs`）。
    var lockedMessage: String?
    /// 建会话被拒（`workdir_not_allowed`）时的那条：横幅用。
    var denial: ProjectError?

    /// 显示项目选择器：网关明说认 `projects`；没报 / 老网关 = 旧的文本框。
    var usesPicker: Bool { supported == true }

    var items: [ProjectItem] { list?.items ?? [] }

    var selectedItem: ProjectItem? {
        if case .project(let id) = choice { return list?.item(id) }
        return nil
    }

    /// 服务端没有任何允许的文件夹（列表空、拉到过）。
    var isEmptyList: Bool { list != nil && items.isEmpty }

    /// 打开新会话页：选上 `default_id`（只有刚打开、还没选过时；已有选择留着）。
    mutating func prepareForNewSession() {
        denial = nil
        access.reset()
        switch choice {
        case .project(let id) where list?.item(id) != nil: return
        case .manual(let text) where !text.isEmpty: return
        default: break
        }
        choice = list?.initialSelection.map(ProjectChoice.project) ?? .none
    }

    mutating func receive(list next: ProjectList) {
        list = next
        if !next.items.isEmpty { lockedMessage = nil }
        // 选中的项目已经不在了（Mac 上移走 / 改名）：清掉，别让 开始 发一个服务端不认的 id。
        if case .project(let id) = choice, next.item(id) == nil {
            choice = next.initialSelection.map(ProjectChoice.project) ?? .none
        }
        // 没选过：直接默认上次的。
        if choice == .none, let initial = next.initialSelection { choice = .project(initial) }
    }

    /// `project_access` 帧。「允许了」就把那一项标成可用并选上。
    mutating func receive(access frame: ProjectAccess) {
        access.apply(frame)
        guard case .granted(let persistent) = access.phase, let id = access.projectID,
              var item = list?.item(id), let index = list?.items.firstIndex(where: { $0.id == id }) else { return }
        item.allowed = true
        item.access = persistent ? "listed" : "once"
        list?.items[index] = item
        choice = .project(id)
        if denial?.projectID == id { denial = nil }
    }

    /// 目录类错误（建会话被拒 `workdir_not_allowed` 等）。
    mutating func receive(error: ProjectError) {
        switch error.code {
        case ProjectError.noAllowedDirs:
            lockedMessage = error.message
            denial = nil
        case ProjectError.unknownProject:
            // 服务端不认这个 id（列表过期了）：清掉选择，`AppModel` 会紧接着刷新列表。
            if case .project = choice { choice = .none }
            denial = error
        default:
            denial = error
        }
        if access.isWaiting, error.code != ProjectError.notAllowed { access.fail(error.message) }
    }

    /// 申请被限流 / 冷却 / 不让申请（网关回 `error`，不是 `project_access`）：
    /// code 是 `access_*` 之类。目录类错误不走这里。
    mutating func receiveAccessFailure(_ message: String) {
        access.fail(message)
    }

    /// 选中某项。没权限的也能选（要先申请）；**手输的路径与之互斥**。
    mutating func select(_ id: String) {
        choice = .project(id)
        denial = nil
    }

    mutating func selectManual(_ path: String) {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        choice = trimmed.isEmpty ? .none : .manual(trimmed)
        denial = nil
    }

    /// 本地先翻星标（乐观更新），网关随后回最新的 `projects`。
    mutating func setFavoriteLocally(_ id: String, on: Bool) {
        guard let index = list?.items.firstIndex(where: { $0.id == id }) else { return }
        list?.items[index].favorite = on
    }

    /// 「开始」能不能点：
    /// - 选了没权限的（还没申请成）→ 不能；等着 Mac 回 → 不能；
    /// - 选了能用的 / 手输了路径 → 能；
    /// - 什么都没选：列表是空的（锁着 / 老 task-server）让它去试服务端的默认目录，由服务端说话；
    ///   列表非空就要先选一个。
    var canStart: Bool {
        switch choice {
        case .manual: return true
        case .project(let id):
            guard let item = list?.item(id) else { return false }
            return item.allowed
        case .none:
            return list == nil || items.isEmpty
        }
    }

    /// 发 `session_open` 用的：(project_id, workdir)。手输的路径**原样**发，不在手机上展开 `~`。
    var openTarget: (projectID: String?, workdir: String) {
        switch choice {
        case .project(let id): return (id, "")
        case .manual(let text): return (nil, text)
        case .none: return (nil, "")
        }
    }
}
