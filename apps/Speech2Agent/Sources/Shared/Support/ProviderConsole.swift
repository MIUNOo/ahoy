// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

/// 控制台「…」›「AI 接口」那一页背后的活（2026-11-05，多接口）。
///
/// 两条路，故意分开：
/// - **Key → 登录钥匙串**：这台 Mac 上直接跑 `/usr/bin/security`（`ProviderKeychain`），不经任何
///   网络、不经 task-server。task-server 要用时自己去钥匙串读。
/// - **非机密配置（模型名、自定义地址、默认哪家）→ task-server**：`PUT /providers/{id}` 等，
///   直连 127.0.0.1（和「任务服务」那一行查 `/health` 是同一个地址）。
///
/// 日志里永远只有接口 id 和结论，没有 Key。
@MainActor
final class ProviderConsole: ObservableObject {
    @Published private(set) var board: ProviderBoard?
    /// 拉不到列表时给人看的那句话（多半是任务服务没在跑 / 是旧版）。
    @Published private(set) var loadError: String?
    /// 正在忙的那一行（存 Key、测试）。
    @Published private(set) var busy: Set<String> = []
    /// 每一行最近一次操作的结果：(通没通, 一句中文)。
    @Published private(set) var notes: [String: (ok: Bool, text: String)] = [:]
    /// 每家的模型列表（2026-11-14，`GET /providers/{id}/models`）：模型那一栏的下拉。
    @Published private(set) var modelMenus: [String: ModelMenu] = [:]

    private var baseURL = TaskServerHealth.defaultURL
    /// 「连接」进行中时隔一会儿拉一次列表（2026-11-15）。页面关掉就停。
    private var poller: Task<Void, Never>?

    func load(baseURL: String) async {
        self.baseURL = baseURL
        await reload()
    }

    func reload() async {
        switch await request("GET", "providers") {
        case .success(let data):
            if let board = ProviderBoard(body: data) {
                apply(board)
                loadError = nil
            } else {
                loadError = String(localized: "任务服务的回复看不懂")
            }
        case .failure(let problem):
            loadError = problem.message(oldServerHint: true)
        }
    }

    /// 换上新的一份列表。哪一行的「连接」刚结束，就把结论写到那一行底下；还有在连的就接着轮询。
    private func apply(_ next: ProviderBoard) {
        let before = board
        board = next
        for row in next.rows {
            guard let login = row.local?.login else { continue }
            let was = before?.rows.first(where: { $0.id == row.id })?.local?.login
            if was?.isRunning == true, !login.isRunning, let note = login.note {
                notes[row.id] = note
                AppLog.info("AI 接口 \(row.id)：连接结束（\(login.state)）")
            }
        }
        if next.anyLoginRunning { startPolling() }
    }

    private func startPolling() {
        guard poller == nil else { return }
        poller = Task { [weak self] in
            // 最多等 6 分钟（task-server 那边 5 分钟就会自己停掉登录）。
            for _ in 0..<240 {
                try? await Task.sleep(nanoseconds: 1_500_000_000)
                guard let self, !Task.isCancelled else { return }
                await self.reload()
                if self.board?.anyLoginRunning != true { break }
            }
            self?.poller = nil
        }
    }

    /// 页面关掉：不再轮询（task-server 那边的登录照常进行，下次打开接着看）。
    func stop() {
        poller?.cancel()
        poller = nil
    }

    // ── 本机登录的两家：连接 / 取消 / 重新检测（2026-11-15）──

    func noteCopied(_ id: String) {
        notes[id] = (true, String(localized: "已复制，粘到终端里运行"))
    }

    /// 「连接」：task-server 起官方登录命令，它自己开浏览器。马上回来，进度靠轮询。
    func connect(_ id: String) async {
        notes[id] = nil
        switch await request("POST", "providers/\(id)/login", timeout: 15) {
        case .success(let data):
            if let board = ProviderBoard(body: data) {
                apply(board)
                // 一下就失败了（没找到命令行之类）：没有「进行中 → 结束」那一下，直接写结论。
                if let login = board.rows.first(where: { $0.id == id })?.local?.login,
                   !login.isRunning, let note = login.note {
                    notes[id] = note
                }
            }
            AppLog.info("AI 接口 \(id)：开始连接")
        case .failure(let problem):
            notes[id] = (false, problem.message(oldServerHint: true))
        }
    }

    func cancelLogin(_ id: String) async {
        switch await request("DELETE", "providers/\(id)/login") {
        case .success(let data):
            if let board = ProviderBoard(body: data) { apply(board) }
            notes[id] = (true, String(localized: "已取消"))
        case .failure(let problem):
            notes[id] = (false, problem.message(oldServerHint: false))
        }
    }

    /// 「重新检测」：刚装好 claude / codex，让 task-server 现找一遍。
    func redetect(_ id: String) async {
        busy.insert(id)
        defer { busy.remove(id) }
        switch await request("POST", "providers/redetect", timeout: 20) {
        case .success(let data):
            if let board = ProviderBoard(body: data) { apply(board) }
            let row = board?.rows.first { $0.id == id }
            if row?.local?.state == .missing {
                notes[id] = (false, String(localized: "还是没找到"))
            } else {
                notes[id] = (true, String(localized: "找到了：\(row?.local?.whereText ?? "")"))
            }
        case .failure(let problem):
            notes[id] = (false, problem.message(oldServerHint: true))
        }
    }

    /// 存 Key（写钥匙串），顺手改模型名 / 自定义的地址和名字，然后测一次。
    func save(_ row: ProviderConfig, key: String, model: String, baseURL: String, name: String, vision: Bool) async {
        busy.insert(row.id)
        defer { busy.remove(row.id) }
        let trimmedKey = key.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedKey.isEmpty {
            if case .failure(let problem) = ProviderKeychain.validate(trimmedKey) {
                notes[row.id] = (false, problem.message)
                return
            }
            let stored = await Self.storeKey(providerID: row.id, key: trimmedKey)
            guard stored else {
                notes[row.id] = (false, String(localized: "Key 没存进钥匙串（钥匙串锁着？）"))
                AppLog.warn("AI 接口 \(row.id)：Key 没存进钥匙串")
                return
            }
            AppLog.info("AI 接口 \(row.id)：Key 已存进登录钥匙串")
        }
        var body: [String: JSONValue] = [:]
        if row.isEditable { body["model"] = .string(model.trimmingCharacters(in: .whitespaces)) }
        if row.isCustom {
            body["base_url"] = .string(baseURL.trimmingCharacters(in: .whitespaces))
            body["name"] = .string(name.trimmingCharacters(in: .whitespaces))
            body["vision"] = .bool(vision)
        }
        // 没改配置也 PUT 一次：让 task-server 把「有没有 Key」的缓存清掉，列表马上变「sk-••••」。
        switch await request("PUT", "providers/\(row.id)", body: body) {
        case .success(let data):
            if let board = ProviderBoard(body: data) { apply(board) }
        case .failure(let problem):
            notes[row.id] = (false, problem.message(oldServerHint: true))
            return
        }
        if board?.rows.first(where: { $0.id == row.id })?.configured == true {
            await runTest(row.id)
        } else {
            notes[row.id] = (true, String(localized: "已保存"))
        }
    }

    /// 拉一家的模型列表（2026-11-14）。拉不到就不出下拉，照旧手敲。
    func loadModels(_ id: String) async {
        guard case .success(let data) = await request("GET", "providers/\(id)/models", timeout: 30),
              let object = (try? JSONDecoder().decode(JSONValue.self, from: data))?.objectValue else { return }
        modelMenus[id] = ModelMenu(json: object)
    }

    func test(_ id: String) async {
        busy.insert(id)
        defer { busy.remove(id) }
        await runTest(id)
    }

    private func runTest(_ id: String) async {
        notes[id] = (true, String(localized: "测试中…"))
        switch await request("POST", "providers/\(id)/test", timeout: 30) {
        case .success(let data):
            let object = (try? JSONDecoder().decode(JSONValue.self, from: data))?.objectValue ?? [:]
            let ok = object["ok"]?.boolValue ?? false
            let text = object["message"]?.stringValue ?? (ok ? String(localized: "通") : String(localized: "不通"))
            notes[id] = (ok, text)
            AppLog.info("AI 接口 \(id) 测试：\(ok ? "通" : "不通")")
        case .failure(let problem):
            notes[id] = (false, problem.message(oldServerHint: true))
        }
    }

    /// 从钥匙串删掉这把 Key。
    func clearKey(_ id: String) async {
        busy.insert(id)
        defer { busy.remove(id) }
        await Self.deleteKey(providerID: id)
        AppLog.info("AI 接口 \(id)：Key 已从钥匙串删掉")
        _ = await request("PUT", "providers/\(id)", body: [:])
        notes[id] = (true, String(localized: "Key 已删除"))
        await reload()
    }

    func setDefault(_ id: String) async {
        switch await request("POST", "providers/default", body: ["provider": .string(id)]) {
        case .success(let data):
            if let board = ProviderBoard(body: data) { apply(board) }
        case .failure(let problem):
            notes[id] = (false, problem.message(oldServerHint: false))
        }
    }

    // ── HTTP ──

    enum Problem: Error {
        case unreachable
        case notFound
        case rejected(String)

        func message(oldServerHint: Bool) -> String {
            switch self {
            case .unreachable: return String(localized: "连不上任务服务（它在跑吗？）")
            case .notFound:
                return oldServerHint ? String(localized: "任务服务是旧版，没有 AI 接口：在「…」菜单里重启任务服务") : String(localized: "没有这个接口")
            case .rejected(let text): return text
            }
        }
    }

    private func request(_ method: String, _ path: String, body: [String: JSONValue]? = nil,
                         timeout: TimeInterval = 5) async -> Result<Data, Problem> {
        guard let url = URL(string: baseURL)?.appendingPathComponent(path) else { return .failure(.unreachable) }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = timeout
        // 语言（2026-12-12）：和「允许的文件夹」那边（`ConsoleAPI`）一样带上，服务端回的话才有机会说英文。
        if let lang = ConsoleLanguageHeader.value(for: .ui) {
            request.setValue(lang, forHTTPHeaderField: ConsoleLanguageHeader.name)
        }
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "content-type")
            request.httpBody = try? JSONEncoder().encode(body)
        }
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if status == 200 { return .success(data) }
            if status == 404 { return .failure(.notFound) }
            let detail = (try? JSONDecoder().decode(JSONValue.self, from: data))?.objectValue?["detail"]?.stringValue
            return .failure(.rejected(detail ?? String(localized: "任务服务出错了（HTTP \(status)）")))
        } catch {
            return .failure(.unreachable)
        }
    }

    // ── 钥匙串 ──

    /// `security -i`，命令从标准输入进去：Key 不进 argv。存完再查一次在不在（`-i` 不管成败都退 0）。
    nonisolated static func storeKey(providerID: String, key: String) async -> Bool {
        guard let command = ProviderKeychain.addCommand(providerID: providerID, key: key),
              let check = ProviderKeychain.existsArguments(providerID: providerID) else { return false }
        return await Task.detached(priority: .userInitiated) {
            _ = runSecurity(["-i"], stdin: Data(command.utf8))
            return runSecurity(check, stdin: nil) == 0
        }.value
    }

    nonisolated static func deleteKey(providerID: String) async {
        guard let args = ProviderKeychain.deleteArguments(providerID: providerID) else { return }
        _ = await Task.detached(priority: .userInitiated) { runSecurity(args, stdin: nil) }.value
    }

    /// 跑一次 `/usr/bin/security`，回退出码。输出一律丢掉（`-i` 模式会回显命令，里面有 Key）。
    nonisolated private static func runSecurity(_ arguments: [String], stdin: Data?) -> Int32 {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: ProviderKeychain.securityPath)
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        let input = Pipe()
        process.standardInput = stdin == nil ? FileHandle.nullDevice : input
        do {
            try process.run()
        } catch {
            return -1
        }
        if let stdin {
            input.fileHandleForWriting.write(stdin)
            try? input.fileHandleForWriting.close()
        }
        process.waitUntilExit()
        return process.terminationStatus
    }
}
#endif
