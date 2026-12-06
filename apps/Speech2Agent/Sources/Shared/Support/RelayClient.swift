// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation

/// 去推送中继换 handle 的那一次 `POST /v1/register`（真推送 2026-12-05，设计 §1.1 / §3.7）。
///
/// 请求怎么拼、回答怎么读都在 `Protocol/RelayRegistration.swift`（有单测）；这里只发请求。
/// **令牌原文只出现在请求体里**，不进日志；日志只记种类、环境、HTTP 状态和错误码。
/// 不带 cookie、不走缓存（`ephemeral`）；10 秒超时。退避重试由 `PushRegistrar` 管。
final class RelayClient: @unchecked Sendable {
    private let session: URLSession

    init(session: URLSession? = nil) {
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = 10
            config.timeoutIntervalForResource = 15
            config.requestCachePolicy = .reloadIgnoringLocalCacheData
            config.httpCookieStorage = nil
            config.urlCache = nil
            self.session = URLSession(configuration: config)
        }
    }

    func register(_ request: RelayRegisterRequest, relay: URL) async -> RelayRegisterResult {
        var http = URLRequest(url: RelayRegisterRequest.endpoint(relay: relay))
        http.httpMethod = "POST"
        http.setValue(RelayRegisterRequest.contentType, forHTTPHeaderField: "Content-Type")
        http.httpBody = request.body()
        do {
            let (data, response) = try await session.data(for: http)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            return RelayRegisterResult.parse(status: status, body: data, request: request)
        } catch {
            // 没拿到 HTTP 回答（断网、超时、TLS）：status 0 = 暂时的，退避再试。
            return .failure(RelayError(status: 0, code: "network"))
        }
    }
}
#endif
