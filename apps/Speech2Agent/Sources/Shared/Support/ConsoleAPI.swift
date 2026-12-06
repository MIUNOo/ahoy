// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import Foundation

/// Mac 控制台直连 task-server 的「本机管理接口」（2026-11-28，`docs/2026-11-28-选项目.md`）：
/// 允许的文件夹、手机的访问申请。和「AI 接口」那一页同一个地址（127.0.0.1），不经网关；
/// 区别是这些接口要 `X-Console-Token`——读 `<数据目录>/console_token`，每个请求都带。
///
/// **口令不进日志、不进错误文本、不存到别处**：每次请求现读文件（服务端重新生成了也跟得上）。
struct ConsoleAPI: Sendable {
    var baseURL: String
    /// 口令文件在哪（2026-12-06 起由 `ServiceHome.consoleTokenFile` 给）。**每个请求现调一次**：
    /// `TASK_DB_PATH` 在 `.env` 里改过的话跟着走（只读这一个键）。
    var tokenFile: @Sendable () -> URL
    var language: AppLanguage = .ui
    /// 仓库模式还是打包模式（2026-12-06，§1.3 F）：只决定「读不到口令」那几句怎么说（`ServiceTexts`）。
    var mode: ServiceMode = .repository

    enum Outcome: Sendable {
        case ok(Data)
        /// 连不上任务服务。
        case unreachable
        /// 读不到口令文件（任务服务还没起过 / 数据目录对不上）。
        case noToken
        case failed(ConsoleFailure)
    }

    /// 口令文件。
    func tokenURL() -> URL {
        tokenFile()
    }

    private func readToken() -> String? {
        guard let text = try? String(contentsOf: tokenURL(), encoding: .utf8) else { return nil }
        return ConsoleToken.parse(text)
    }

    func request(_ method: String, _ path: String, query: [URLQueryItem] = [], body: [String: JSONValue]? = nil,
                 timeout: TimeInterval = 5) async -> Outcome {
        let outcome = await send(method, path, query: query, body: body, timeout: timeout)
        Self.trace(method, path, outcome, tokenFile: tokenURL())
        return outcome
    }

    /// 请求边界那一行日志（`ConsoleRequestTrace`：不含口令和内容，轮询只在结果变了时记）。
    private static let traceState = TraceBox()

    private final class TraceBox: @unchecked Sendable {
        let lock = NSLock()
        var trace = ConsoleRequestTrace()
    }

    private static func trace(_ method: String, _ path: String, _ outcome: Outcome, tokenFile: URL) {
        let result: ConsoleRequestTrace.Result
        switch outcome {
        case .ok: result = .status(200, code: nil)
        case .failed(let failure): result = .status(failure.status, code: failure.code)
        case .unreachable: result = .unreachable
        case .noToken: result = .noToken(fileExists: FileManager.default.fileExists(atPath: tokenFile.path))
        }
        traceState.lock.lock()
        let line = traceState.trace.note(method: method, path: path, result: result)
        traceState.lock.unlock()
        guard let line else { return }
        if case .status(200, _) = result { AppLog.info(line) } else { AppLog.warn(line) }
    }

    private func send(_ method: String, _ path: String, query: [URLQueryItem], body: [String: JSONValue]?,
                      timeout: TimeInterval) async -> Outcome {
        guard let token = readToken() else { return .noToken }
        guard let url = ConsoleEndpoint.url(baseURL: baseURL, path: path, query: query) else { return .unreachable }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = timeout
        request.setValue(token, forHTTPHeaderField: ConsoleToken.header)
        if let lang = ConsoleLanguageHeader.value(for: language) {
            request.setValue(lang, forHTTPHeaderField: ConsoleLanguageHeader.name)
        }
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "content-type")
            request.httpBody = try? JSONEncoder().encode(body)
        }
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if (200..<300).contains(status) { return .ok(data) }
            return .failed(ConsoleFailure(status: status, body: data))
        } catch {
            return .unreachable
        }
    }
}
#endif
