// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// Mac 控制台的「允许的文件夹」和「手机的访问申请」（2026-11-28，`docs/2026-11-28-选项目.md`）。
//
// 纯数据和判断（只 import Foundation，单测直接编进来）；跑 HTTP、读口令文件在 macOS 专用的
// `ConsoleAPI` / `AllowedDirsConsole` / `AccessRequestWatcher`。
// 这些接口只给本机：要 `X-Console-Token`（读 `data/console_token`，0600）。**口令永远不进日志。**

/// 名单里的一个文件夹。
struct AllowedDir: Equatable, Identifiable, Sendable {
    /// 来自 `.env ALLOWED_DIRS`（控制台只读）还是 Mac 上加的（可删）。
    enum Source: String, Sendable { case env, managed }

    var path: String
    var display: String
    var name: String
    var source: Source
    var removable: Bool
    var exists: Bool
    var broad: Bool
    var id: String { path }

    init?(json: [String: JSONValue]) {
        guard let path = json["path"]?.stringValue, !path.isEmpty else { return nil }
        self.path = path
        display = json["display"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 } ?? path
        name = json["name"]?.stringValue ?? (path as NSString).lastPathComponent
        source = json["source"]?.stringValue == "env" ? .env : .managed
        removable = json["removable"]?.boolValue ?? (source == .managed)
        exists = json["exists"]?.boolValue ?? true
        broad = json["broad"]?.boolValue ?? false
    }

    init(path: String, display: String? = nil, source: Source = .managed, removable: Bool? = nil,
         exists: Bool = true, broad: Bool = false) {
        self.path = path
        self.display = display ?? path
        name = (path as NSString).lastPathComponent
        self.source = source
        self.removable = removable ?? (source == .managed)
        self.exists = exists
        self.broad = broad
    }
}

/// `GET /allowed-dirs` 整份。
struct AllowedDirsBoard: Equatable, Sendable {
    var dirs: [AllowedDir]
    /// 一个允许的文件夹都没有：task-server 锁着，任何会话都建不了。
    var locked: Bool

    init(dirs: [AllowedDir], locked: Bool? = nil) {
        self.dirs = dirs
        self.locked = locked ?? dirs.isEmpty
    }

    /// 不是这个形状（老服务端的别的接口、乱码）就是 nil。
    init?(body: Data) {
        guard let object = (try? JSONDecoder().decode(JSONValue.self, from: body))?.objectValue,
              let rows = object["dirs"]?.arrayValue else { return nil }
        let dirs = rows.compactMap(\.objectValue).compactMap(AllowedDir.init(json:))
        self.init(dirs: dirs, locked: object["locked"]?.boolValue)
    }
}

/// 控制台请求没成时服务端回的 `{detail, code, needs_confirm?}`。
struct ConsoleFailure: Equatable, Sendable {
    var status: Int
    var code: String?
    var message: String
    /// 范围很宽（`~` 的直接子目录等），要用户确认后带 `confirm_broad` 重发。
    var needsConfirm: Bool

    init(status: Int, code: String? = nil, message: String, needsConfirm: Bool = false) {
        self.status = status
        self.code = code
        self.message = message
        self.needsConfirm = needsConfirm
    }

    init(status: Int, body: Data) {
        let object = (try? JSONDecoder().decode(JSONValue.self, from: body))?.objectValue
        self.status = status
        code = object?["code"]?.stringValue
        // 没有 `code` 的 403 / 404 = 不是我们的接口（旧版任务服务回的是框架自带的 Not Found），
        // 不拿那句英文原话给人看，走 `text` 里的说明。
        let hasCode = object?["code"]?.stringValue != nil
        // `console_only`（2026-12-07）：服务端那句是「这个操作只能在这台 Mac 的控制台上做」——可发请求的就是
        // 这台 Mac 的控制台，照搬给人看只会让人以为「不能在这里加」。真正的意思是「它不认我们带的口令」，
        // 走 `text` 里自己的说明（`ConsoleRejection`）。
        let rejected = status == 403 && code == Self.consoleOnlyCode
        message = (rejected || (!hasCode && (status == 403 || status == 404))) ? "" : (object?["detail"]?.stringValue ?? "")
        needsConfirm = object?["needs_confirm"]?.boolValue ?? (object?["code"]?.stringValue == "path_is_broad")
    }

    /// 服务端 `require_console` 拒绝时的错误码（`task_server/api.py`）。
    static let consoleOnlyCode = "console_only"

    /// 任务服务没把这个请求当成本机控制台的（口令对不上）：`console_only`，或者不带 `code` 的 403。
    var consoleRejected: Bool {
        status == 403 && (code == nil || code == Self.consoleOnlyCode)
    }

    /// 给人看的那句。服务端没带 `detail` 时按状态码补一句。
    var text: String {
        if !message.isEmpty { return message }
        switch status {
        case 403: return ConsoleRejection.text(ownServiceRunning: nil, port: nil, mode: .repository)
        case 404: return String(localized: "任务服务是旧版，没有「允许的文件夹」：在「…」菜单里重启任务服务")
        default: return String(localized: "任务服务出错了（HTTP \(String(status))）")
        }
    }
}

/// 任务服务不认这台 Mac 的本机口令时怎么说（2026-12-07）。
///
/// 真机（打包模式、全新账号）：在「允许的文件夹」里加桌面上的文件夹，看到的是服务端那句「这个操作只能在这台 Mac
/// 的控制台上做」。服务端只有一处会回它（`require_console`：不是回环 / 带了代理或浏览器的头 / 口令对不上），
/// 而 Mac 控制台的请求只可能栽在「口令对不上」——也就是**应答的那个进程手里的口令，不是我们从数据目录读到的那份**：
/// - 端口上是另一份任务服务（另一份安装、这台 Mac 上另一个用户的 Ahoy），自己这份因为端口被占起不来；
/// - 或者自己这份启动之后，数据目录被换过（口令文件是新的，进程手里还是旧的）。
/// 两种都不是「不能在这里加」，所以不照搬服务端那句，说清是哪一种、怎么办。
enum ConsoleRejection {
    /// - `ownServiceRunning`：自己这份任务服务此刻在不在跑（launchd 说的）；nil = 没查 / 查不出。
    /// - `port`：请求发去的端口（给人对照用），nil 就不提。
    static func text(ownServiceRunning: Bool?, port: Int?, mode: ServiceMode) -> String {
        let where_ = port.map { String(localized: "端口 \(String($0)) 上") } ?? String(localized: "这个端口上")
        if ownServiceRunning == false {
            let fix: String
            switch mode {
            case .bundled:
                fix = String(localized: "关掉占着端口的那一份（另一份 Ahoy，或这台 Mac 上别的用户开着的 Ahoy），或者在「…」菜单的「高级设置…」里给任务服务换一个端口，然后重启任务服务。")
            case .repository:
                fix = String(localized: "关掉占着端口的那一份，或者把 .env 里的 TASK_SERVER_PORT 和 TASK_SERVER_URL 换一个端口，然后重启任务服务。")
            }
            return Sentences.join(
                String(localized: "\(where_)应答的不是 Ahoy 自己的任务服务（自己这份没在运行），它不认这台 Mac 的口令。"), fix)
        }
        return String(localized: "\(where_)的任务服务不认这台 Mac 的本机口令：它可能不是 Ahoy 自己这一份（另一份安装或别的用户占着同一个端口），也可能启动之后数据目录换过。在「…」菜单里重启任务服务再试。")
    }

    /// `http://127.0.0.1:8091` → 8091。
    static func port(of baseURL: String) -> Int? {
        URLComponents(string: baseURL)?.port
    }

    /// 进日志的那一行。**不含口令、不含路径。**
    static func logLine(ownServiceRunning: Bool?, port: Int?) -> String {
        let own: String
        switch ownServiceRunning {
        case true?: own = "在跑"
        case false?: own = "没在跑"
        case nil: own = "状态不明"
        }
        return "本机管理接口被拒（console_only）：端口 \(port.map(String.init) ?? "?")，自己的任务服务\(own)——应答的进程手里的口令和数据目录里的不一样"
    }
}

/// 「范围很大」的文件夹要用户再点一次才加（2026-12-07）：一次拖进来几个时**一个个问**。
///
/// 以前只有一个「待确认」的位置，后来的把先来的盖掉——拖三个进来，只问最后一个，前两个悄悄没了。
/// 现在排队：最前面那个显示在页面上，「仍然允许」/「取消」之后轮到下一个。纯值，单测钉着。
///
/// 哪些算「范围很大」是任务服务定的（`task_server/allowlist.py` 的 `check_addable`）：主目录的直接子目录，
/// `~/Desktop`、`~/Documents`、`~/Downloads`（还有 Pictures / Movies / Music）**里面任何一层**的文件夹，以及
/// `/Volumes/<盘>` 整个盘。所以桌面上一个很小的项目文件夹也会走到这里——卡片上的话要读起来是「再确认一次」，
/// 不是「不让加」。
struct BroadConfirmQueue: Equatable, Sendable {
    struct Item: Equatable, Identifiable, Sendable {
        /// 发给任务服务的绝对路径。
        var path: String
        /// 给人看的写法（`~/Desktop/foo`）；预检没给就是路径本身。
        var display: String
        var id: String { path }

        init(path: String, display: String? = nil) {
            self.path = path
            self.display = display.flatMap { $0.isEmpty ? nil : $0 } ?? path
        }

        /// 卡片标题：问的是哪个。
        var title: String { String(localized: "要允许「\(display)」吗？") }

        /// 卡片正文：允许了会怎样、为什么多问这一句。
        var message: String {
            Sentences.join(
                String(localized: "允许后，手机上的会话能读写这个文件夹里的所有文件，包括里面的子文件夹。"),
                String(localized: "多问这一句，是因为它在桌面、文稿、下载这类常放私人文件的地方，或者它本身范围很大。确认里面只有你愿意交给 AI 的东西，再点「仍然允许」。"))
        }
    }

    private(set) var items: [Item] = []

    /// 现在该问的那个。
    var current: Item? { items.first }

    /// 这个问完之后还有几个在等。
    var waiting: Int { max(0, items.count - 1) }

    var isEmpty: Bool { items.isEmpty }

    /// 「还有 N 个文件夹等你确认」；后面没有了就是 nil。
    var waitingNote: String? {
        waiting > 0 ? String(localized: "这个之后还有 \(waiting) 个文件夹等你确认。") : nil
    }

    /// 排到队尾。同一个路径已经在等就不重复排（同一个文件夹拖了两次）。
    mutating func enqueue(_ item: Item) {
        guard !items.contains(where: { $0.path == item.path }) else { return }
        items.append(item)
    }

    /// 最前面那个有了答案（允许或取消都一样）：拿走它，轮到下一个。返回被拿走的那个。
    @discardableResult
    mutating func resolveCurrent() -> Item? {
        items.isEmpty ? nil : items.removeFirst()
    }

    mutating func clear() {
        items.removeAll()
    }
}

/// 手机发来的访问申请（Mac 控制台看到的版本：带 `~/…` 缩写，不带手机那边的东西）。
struct AccessRequest: Equatable, Identifiable, Sendable {
    var id: String
    var state: String
    var name: String
    /// `~/code/foo`。
    var path: String
    var projectID: String?
    var requestedAt: TimeInterval
    var expiresAt: TimeInterval

    init(id: String, state: String = "pending", name: String, path: String, projectID: String? = nil,
         requestedAt: TimeInterval, expiresAt: TimeInterval) {
        self.id = id
        self.state = state
        self.name = name
        self.path = path
        self.projectID = projectID
        self.requestedAt = requestedAt
        self.expiresAt = expiresAt
    }

    init?(json: [String: JSONValue]) {
        guard let id = json["id"]?.stringValue, !id.isEmpty else { return nil }
        self.id = id
        state = json["state"]?.stringValue ?? "pending"
        let path = json["path"]?.stringValue ?? ""
        self.path = path
        let name = json["name"]?.stringValue ?? ""
        self.name = name.isEmpty ? (path as NSString).lastPathComponent : name
        projectID = json["project_id"]?.stringValue
        requestedAt = json["requested_at"]?.doubleValue ?? 0
        expiresAt = json["expires_at"]?.doubleValue ?? 0
    }

    var isPending: Bool { state == "pending" }

    /// 已经过期（或者不是待处理）：别再弹。`expiresAt` 缺省（0）= 不按时间判，听服务端的。
    func isStale(now: Date) -> Bool {
        !isPending || (expiresAt > 0 && now.timeIntervalSince1970 >= expiresAt)
    }

    /// 弹窗里那句：「iPhone 想在 ~/code/foo 工作」。
    var prompt: String { String(localized: "iPhone 想在 \(path) 工作") }

    static func list(body: Data) -> [AccessRequest]? {
        guard let object = (try? JSONDecoder().decode(JSONValue.self, from: body))?.objectValue,
              let rows = object["requests"]?.arrayValue else { return nil }
        return rows.compactMap(\.objectValue).compactMap(AccessRequest.init(json:))
    }
}

/// Mac 上点的三个答案。字符串和服务端 `access_requests.DECISIONS` 一字不差。
enum AccessDecision: String, CaseIterable, Sendable {
    case deny
    case allowOnce = "allow_once"
    case addToList = "add_to_list"
}

/// 待处理申请的队列规则（纯值，单测钉着）：新来的要弹、没了的 / 过期的要收。
struct AccessRequestQueue: Equatable, Sendable {
    /// 当前该显示的（按到达顺序，已剔除过期的）。
    private(set) var pending: [AccessRequest] = []
    /// 弹过的 id：同一条只弹一次（用户关掉面板后别再弹，菜单栏卡片还在）。
    private(set) var announced: Set<String> = []

    /// 一次轮询的结果。返回这一轮**新**该弹的那几条。
    mutating func update(with fetched: [AccessRequest], now: Date) -> [AccessRequest] {
        let live = fetched.filter { !$0.isStale(now: now) }
        pending = live
        let fresh = live.filter { !announced.contains($0.id) }
        announced.formUnion(fresh.map(\.id))
        // 已经不在待处理里的 id 不必一直记着。
        announced.formIntersection(Set(live.map(\.id)))
        return fresh
    }

    /// 本地先处理掉一条（点了按钮）。
    mutating func remove(_ id: String) {
        pending.removeAll { $0.id == id }
    }

    /// 还没到期但本地时钟到了的：不等下一次轮询就收。
    mutating func expire(now: Date) {
        pending.removeAll { $0.isStale(now: now) }
    }
}

/// 本机口令在哪、怎么带。
enum ConsoleToken {
    static let header = "X-Console-Token"
    static let fileName = "console_token"

    /// task-server 的数据目录 = `TASK_DB_PATH`（默认 `./data/tasks.db`）所在的目录；相对路径相对仓库根。
    static func dataDirectory(repoRoot: String, taskDBPath: String?) -> URL {
        let root = URL(fileURLWithPath: repoRoot, isDirectory: true)
        let raw = taskDBPath?.trimmingCharacters(in: .whitespaces) ?? ""
        let db = raw.isEmpty ? "./data/tasks.db" : (raw as NSString).expandingTildeInPath
        let url = db.hasPrefix("/") ? URL(fileURLWithPath: db) : root.appendingPathComponent(db)
        return url.deletingLastPathComponent().standardizedFileURL
    }

    static func fileURL(repoRoot: String, taskDBPath: String?) -> URL {
        dataDirectory(repoRoot: repoRoot, taskDBPath: taskDBPath).appendingPathComponent(fileName)
    }

    /// 文件内容 → 口令。太短（服务端要 ≥32）、空的都当没有。
    static func parse(_ text: String) -> String? {
        let token = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return token.count >= 32 ? token : nil
    }
}

/// 控制台请求的语言头：只有英文才带 `X-Speech-Lang: en`（和网关同一条规矩，`docs/2026-11-28-英文支持.md`）。
enum ConsoleLanguageHeader {
    static let name = "X-Speech-Lang"

    static func value(for language: AppLanguage) -> String? {
        language == .en ? "en" : nil
    }
}

/// 管理接口的请求地址（2026-11-28）。先用 URL 拼路径再拆成 URLComponents：baseURL 没有路径时，
/// NSString 拼出来的 "allowed-dirs" 不带开头的 "/"，URLComponents.url 直接是 nil，
/// 表现成「连不上任务服务」——其实请求根本没发出去（真机上「允许的文件夹」一直空着）。
enum ConsoleEndpoint {
    static func url(baseURL: String, path: String, query: [URLQueryItem] = []) -> URL? {
        guard let joined = URL(string: baseURL)?.appendingPathComponent(path),
              var parts = URLComponents(url: joined, resolvingAgainstBaseURL: false)
        else { return nil }
        if !query.isEmpty { parts.queryItems = query }
        return parts.url
    }
}

/// 本机管理接口一次请求的「不含内容」的记录（2026-12-06：真机上「加文件夹不刷新 / 手机申请没到 Mac」查不出原因，
/// 在请求边界留一行）。只记：方法、接口（路径里的 id 换成 `*`）、结果（HTTP 状态 / 连不上 / 没口令）、服务端给的
/// 错误码。**不记口令、不记路径参数和回复内容、不记口令文件在哪**（那里面有用户名）。
///
/// 轮询（GET 每 3 秒）只在结果变了时记一行；改东西的请求（POST / DELETE）每次都记。
struct ConsoleRequestTrace: Sendable {
    enum Result: Equatable, Sendable {
        case status(Int, code: String?)
        case unreachable
        /// 口令文件不在（`fileExists == false`）或内容不对（太短 / 空）。
        case noToken(fileExists: Bool)
    }

    private var last: [String: Result] = [:]

    /// `projects/access-requests/ar_123/resolve` → `projects/access-requests/*/resolve`。
    static func endpoint(_ path: String) -> String {
        path.split(separator: "/").map { segment in
            segment.allSatisfy { $0.isLowercase || $0 == "-" || $0 == "_" } ? String(segment) : "*"
        }.joined(separator: "/")
    }

    static func line(method: String, path: String, result: Result) -> String {
        let what: String
        switch result {
        case .status(let status, let code): what = "HTTP \(status)" + (code.map { "（\($0)）" } ?? "")
        case .unreachable: what = "连不上"
        case .noToken(let exists): what = exists ? "口令文件内容不对" : "口令文件不在"
        }
        return "本机管理接口 \(method) \(endpoint(path)) → \(what)"
    }

    /// 这次要不要记。返回要记的那一行（nil = 不记）。
    mutating func note(method: String, path: String, result: Result) -> String? {
        let key = "\(method) \(Self.endpoint(path))"
        if method == "GET", last[key] == result { return nil }
        last[key] = result
        return Self.line(method: method, path: path, result: result)
    }
}
