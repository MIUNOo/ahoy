// SPDX-License-Identifier: AGPL-3.0-only
import CryptoKit
import Foundation

// 真推送（2026-12-05，设计 §1.1 / §3.7）：手机找中继换 handle 的那一次 `POST /v1/register`，
// 只有请求怎么拼、回答怎么读、存什么、什么时候重新登记——不发请求（那是 WP5 的 `RelayClient`）。
//
// 中继的事实来源：`relay/src/core/api.ts` 的 `register` 和 `relay/README.md`。要点：
// - 请求体只许 `v / token / kind / env / bundle / attest` 六个键（多一个就 400），≤2048 字节，
//   `Content-Type: application/json`（不是就 415）。
// - `token` 是 64–200 个十六进制字符、偶数长度（PushKit / APNs 令牌的十六进制）。
// - 成功：`200 {handle, secret, kind, env, kid, iat, reregister_after}`。
// - 失败：`{"error": {"code", "retry_after"?, "server_time"?, "scope"?}}`；登记会遇到的是
//   `400 bad_request / bundle_not_allowed / env_not_allowed`、`413`、`415`、`429 rate_limited`（scope ip）。

/// 包里配的中继地址（Info.plist 的 `AhoyPushRelayURL`，来自构建设置 `AHOY_PUSH_RELAY_URL`）。
enum PushRelayConfig {
    static let infoKey = "AhoyPushRelayURL"

    /// 读出来能用的地址；空、没展开的 `$(…)`、不是 https（回环地址上的 http 例外，给本机假中继联调）
    /// 一律 nil。末尾的 `/` 去掉。
    static func url(fromInfo info: [String: Any]?) -> URL? {
        guard let raw = info?[infoKey] as? String else { return nil }
        return url(from: raw)
    }

    static func url(from raw: String) -> URL? {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while text.hasSuffix("/") { text.removeLast() }
        guard !text.isEmpty, !text.contains("$("),
              let comps = URLComponents(string: text),
              let scheme = comps.scheme?.lowercased(),
              let host = comps.host?.lowercased(), !host.isEmpty,
              comps.query == nil, comps.fragment == nil, comps.user == nil, comps.password == nil,
              let url = comps.url
        else { return nil }
        switch scheme {
        case "https": return url
        case "http": return ["127.0.0.1", "localhost", "::1"].contains(host) ? url : nil
        default: return nil
        }
    }
}

/// `POST /v1/register` 的请求。
struct RelayRegisterRequest: Equatable, Sendable {
    static let path = "/v1/register"
    static let contentType = "application/json"

    /// 小写十六进制令牌。
    var token: String
    var kind: PushHandleKind
    var env: ApsEnvironment
    var bundle: String

    /// 令牌字节（PushKit `credentials.token` / APNs `deviceToken`）→ 请求。令牌长度不在 32–100 字节
    /// 之间（中继会 400）返回 nil。
    init?(token: Data, kind: PushHandleKind, env: ApsEnvironment, bundle: String) {
        guard (32...100).contains(token.count), !bundle.isEmpty else { return nil }
        self.token = PushTokenHash.hex(token)
        self.kind = kind
        self.env = env
        self.bundle = bundle
    }

    /// 中继地址 + `/v1/register`。
    static func endpoint(relay: URL) -> URL {
        var text = relay.absoluteString
        while text.hasSuffix("/") { text.removeLast() }
        return URL(string: text + path) ?? relay.appendingPathComponent("v1/register")
    }

    /// 请求体。`attest` 是 App Attest 的预留位（v2），v1 发 null。
    func body() -> Data {
        let fields: [String: JSONValue] = [
            "v": .number(1),
            "token": .string(token),
            "kind": .string(kind.rawValue),
            "env": .string(env.rawValue),
            "bundle": .string(bundle),
            "attest": .null,
        ]
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return (try? encoder.encode(fields)) ?? Data()
    }
}

/// 中继的错误（`{"error": {...}}`）。
struct RelayError: Equatable, Sendable, Error {
    var status: Int
    /// 中继的错误码；回答不是中继的格式（代理、网关报错页）时是 `http_<status>`。
    var code: String
    var retryAfter: Int?
    var serverTime: Int?
    var scope: String?

    /// 过一会儿再试有没有用（限流、5xx、网络）。`bad_request` / `bundle_not_allowed` /
    /// `env_not_allowed` 这类再试多少次都一样，等包或配置变了再说。
    var isTransient: Bool {
        status == 429 || status >= 500 || status == 0
    }
}

/// `POST /v1/register` 的成功回答。
struct RelayRegisterResponse: Equatable, Sendable {
    var handle: String
    var secret: String
    var kind: PushHandleKind
    var env: ApsEnvironment
    var kid: String
    var iat: Int
    var reregisterAfter: Int

    /// 和网关 `push.py` 的校验一致：过不了这两条的 handle / secret 交给网关也会被整帧拒掉。
    static func isValidHandle(_ s: String) -> Bool {
        (1...512).contains(s.utf8.count) && s.utf8.allSatisfy { isAlnum($0) || $0 == 0x2E || $0 == 0x5F || $0 == 0x2D }
    }

    static func isValidSecret(_ s: String) -> Bool {
        (22...64).contains(s.utf8.count) && s.utf8.allSatisfy { isAlnum($0) || $0 == 0x5F || $0 == 0x2D }
    }

    private static func isAlnum(_ b: UInt8) -> Bool {
        (b >= 0x30 && b <= 0x39) || (b >= 0x41 && b <= 0x5A) || (b >= 0x61 && b <= 0x7A)
    }
}

enum RelayRegisterResult: Equatable, Sendable {
    case success(RelayRegisterResponse)
    case failure(RelayError)

    /// 读中继的回答。`request` 用来核对回来的 kind / env 是不是我们要的那一种。
    /// `status == 0` 表示没拿到 HTTP 回答（网络错误），由调用方传。
    static func parse(status: Int, body: Data, request: RelayRegisterRequest) -> RelayRegisterResult {
        let root = try? JSONDecoder().decode([String: JSONValue].self, from: body)
        guard status == 200 else {
            let err = root?["error"]?.objectValue
            let code = err?["code"]?.stringValue
            return .failure(RelayError(
                status: status,
                code: (code?.isEmpty ?? true) ? "http_\(status)" : code!,
                retryAfter: err?["retry_after"]?.intValue,
                serverTime: err?["server_time"]?.intValue,
                scope: err?["scope"]?.stringValue))
        }
        guard let root,
              let handle = root["handle"]?.stringValue, RelayRegisterResponse.isValidHandle(handle),
              let secret = root["secret"]?.stringValue, RelayRegisterResponse.isValidSecret(secret),
              root["kind"]?.stringValue == request.kind.rawValue,
              root["env"]?.stringValue == request.env.rawValue,
              let iat = root["iat"].flatMap(Self.integer)
        else { return .failure(RelayError(status: status, code: "bad_response")) }
        return .success(RelayRegisterResponse(
            handle: handle, secret: secret, kind: request.kind, env: request.env,
            kid: root["kid"]?.stringValue ?? "",
            iat: iat,
            reregisterAfter: root["reregister_after"].flatMap(Self.integer) ?? PushCredential.defaultReregisterAfter))
    }

    private static func integer(_ value: JSONValue) -> Int? {
        if case .number(let d) = value, d.isFinite, d == d.rounded() { return Int(d) }
        return nil
    }
}

/// 存进钥匙串的一份登记（设计 §3.7：service `com.speech2agent.push`，account `push.voip` / `push.alert`）。
/// **不存令牌原文**，只存它的 SHA-256，用来认出令牌变了。
struct PushCredential: Codable, Equatable, Sendable {
    static let keychainService = "com.speech2agent.push"
    /// 中继没说时的重新登记间隔：30 天。
    static let defaultReregisterAfter = 30 * 86_400

    static func keychainAccount(_ kind: PushHandleKind) -> String { "push.\(kind.rawValue)" }

    var kind: PushHandleKind
    var handle: String
    var secret: String
    var tokenSHA256: String
    var env: ApsEnvironment
    var relay: String
    var bundle: String
    var iat: Int
    var reregisterAfter: Int

    enum CodingKeys: String, CodingKey {
        case kind, handle, secret, env, relay, bundle, iat
        case tokenSHA256 = "token_sha256"
        case reregisterAfter = "reregister_after"
    }

    init(response: RelayRegisterResponse, token: Data, relay: URL, bundle: String) {
        kind = response.kind
        handle = response.handle
        secret = response.secret
        tokenSHA256 = PushTokenHash.sha256Hex(token)
        env = response.env
        self.relay = relay.absoluteString
        self.bundle = bundle
        iat = response.iat
        reregisterAfter = response.reregisterAfter
    }

    /// 配对指纹（推送里的 `g` 要和它对上）。
    var fingerprint: String? { PairingFingerprint.g(secret: secret) }

    var handleForGateway: PushHandleCredential { PushHandleCredential(kind: kind, handle: handle, secret: secret) }

    /// 为什么要重新去中继登记；nil = 不用。
    enum RenewReason: Equatable, Sendable {
        case tokenChanged, envChanged, relayChanged, bundleChanged, aged
    }

    /// - Parameter token: 系统此刻给的令牌；nil = 这次启动还没拿到（不据此判断）。
    func renewReason(token: Data?, env: ApsEnvironment, relay: URL, bundle: String, now: Int) -> RenewReason? {
        if let token, PushTokenHash.sha256Hex(token) != tokenSHA256 { return .tokenChanged }
        if env != self.env { return .envChanged }
        if relay.absoluteString != self.relay { return .relayChanged }
        if bundle != self.bundle { return .bundleChanged }
        if now - iat > reregisterAfter { return .aged }
        return nil
    }
}

/// 令牌的十六进制和哈希。
enum PushTokenHash {
    static func hex(_ data: Data) -> String {
        data.map { String(format: "%02x", $0) }.joined()
    }

    static func sha256Hex(_ data: Data) -> String {
        hex(Data(SHA256.hash(data: data)))
    }
}
