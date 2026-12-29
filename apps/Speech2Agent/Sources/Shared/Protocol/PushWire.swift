// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 真推送（2026-12-05，见 docs/2026-12-05-真推送设计.md §1.3）：App ↔ 网关这一段的帧里用到的值。
//
// 事实来源是 `voice_gateway/src/voice_gateway/push.py`（`parse_presence` / `parse_register` /
// 各个正则）和 `ws_server.py` 文件头那张帧表；和设计文档有出入时以代码为准。
//
// **发送规矩**：除了 `hello` 上的 `device_id` / `presence`（老网关不认 hello 里多出来的键，
// 总是安全的），这里的帧只在网关的 `capabilities` 里有 `push_v1` 时才发（`PushCapability`）。
// 这一层只管编解码，谁在什么时候发，是 WP5（`PushRegistrar` / `AppModel`）的事。

/// 网关报的能力字符串。
enum PushCapability {
    static let v1 = "push_v1"

    static func supported(_ capabilities: [String]) -> Bool { capabilities.contains(v1) }
}

/// `presence {fg, keep}`：App 在不在前台、进程在后台会不会一直活着。
///
/// 网关拿它决定这台手机这一轮走 WS 响铃还是推送响铃（`push.py` 的 `ws_ringable`）：
/// 前台或保活 → WS；后台且不保活、又登记了推送 → 推送。两个字段都必须是布尔，
/// 不是布尔网关整帧不认。
struct PushPresence: Equatable, Sendable {
    /// 场景是 active。
    var fg: Bool
    /// 进程在后台也会一直活着：值班生效（自己编的包）、持续通话中、CallKit 来电在响或在通话。
    var keep: Bool

    /// 按 App 此刻的状态拼一个 presence（纯函数，WP5 在场景变化 / 通话起止时调）。
    static func make(sceneActive: Bool, dutyEffective: Bool, inCall: Bool, callKitCallActive: Bool) -> PushPresence {
        PushPresence(fg: sceneActive, keep: dutyEffective || inCall || callKitCallActive)
    }

    var json: [String: JSONValue] { ["fg": .bool(fg), "keep": .bool(keep)] }
}

/// 中继发的 handle 有两种：PushKit（VoIP）的和普通 APNs（alert）的。
enum PushHandleKind: String, CaseIterable, Sendable, Codable {
    case voip
    case alert
}

/// 用户选的回拨方式，也是 `push_register.mode`。
enum PushCallbackMode: String, CaseIterable, Sendable, Codable {
    /// 来电（CallKit 能用时走 VoIP 推送；不能用时网关退到 alert 推送响铃）。
    case ring
    /// 只发通知。
    case notify
    /// 关。
    case off
}

/// 一对中继给的凭据。**secret 是凭据**：不进日志、不进 `kindForLog` 以外的任何地方。
struct PushHandleCredential: Equatable, Sendable {
    var kind: PushHandleKind
    var handle: String
    var secret: String

    var json: [String: JSONValue] {
        ["kind": .string(kind.rawValue), "handle": .string(handle), "secret": .string(secret)]
    }
}

/// `push_register` 帧的内容（整条替换网关上这台设备的记录，幂等）。
///
/// 网关的校验（`push.parse_register`）：`relay` 是 https（`PUSH_ALLOW_INSECURE_RELAY` 时回环 http
/// 也行）、不带 query / fragment / 账号，≤256 字符；`env` / `mode` 是枚举；`alert_ok` 是布尔；
/// `handles` 最多两条、每种最多一条，handle 匹配 `^[A-Za-z0-9._-]{1,512}$`，secret 匹配
/// `^[A-Za-z0-9_-]{22,64}$`；`app` 截到 32 字符。不合规的帧网关只记一行日志、不回帧。
struct PushRegistration: Equatable, Sendable {
    var relay: String
    var env: ApsEnvironment
    var mode: PushCallbackMode
    /// 通知权限给了没有（没给时网关不靠 alert 推送响铃 / 发通知）。
    var alertOK: Bool
    var handles: [PushHandleCredential]
    /// App 版本，比如 `1.0 (183)`，只进网关日志。nil / 空 = 不带。
    var app: String? = nil
    /// 这台手机收到过的老记录的 `g`（`StaleFingerprints`）。空 = 不带。
    var staleFingerprints: [String] = []

    var json: [String: JSONValue] {
        var fields: [String: JSONValue] = [
            "type": .string("push_register"),
            "relay": .string(relay),
            "env": .string(env.rawValue),
            "mode": .string(mode.rawValue),
            "alert_ok": .bool(alertOK),
            "handles": .array(handles.map { .object($0.json) }),
        ]
        if let app, !app.isEmpty { fields["app"] = .string(app) }
        if !staleFingerprints.isEmpty { fields["stale_g"] = .array(staleFingerprints.map { .string($0) }) }
        return fields
    }
}

/// `push_test {what}`：设置页「发一条试试」。网关目前只支持 `notice`（`call` 回 `unsupported`）。
enum PushTestWhat: String, Sendable {
    case notice
    case call
}

/// S→C `push_state {status, kinds, reason?}`。
struct PushState: Equatable, Sendable {
    enum Status: Equatable, Sendable {
        /// 记录可用。
        case active
        /// 中继说某个 handle 失效了（410 / 401）：去中继重新登记、再发一次 `push_register`。
        case reregister
        /// 网关关了推送（`PUSH_ENABLED=false`）。
        case disabled
        /// 网关不接受这个中继地址（`reason` = `not_https` / `host_not_allowed`）。
        case relayRefused
        /// 更新的网关加的状态：不认识就原样留着，别当错误。
        case unknown(String)

        init(wire: String) {
            switch wire {
            case "active": self = .active
            case "reregister": self = .reregister
            case "disabled": self = .disabled
            case "relay_refused": self = .relayRefused
            default: self = .unknown(wire)
            }
        }
    }

    var status: Status
    /// 网关手上此刻还有的 handle 种类。认不出的种类丢掉。
    var kinds: [PushHandleKind]
    var reason: String?

    init(status: Status, kinds: [PushHandleKind], reason: String? = nil) {
        self.status = status
        self.kinds = kinds
        self.reason = reason
    }

    init(json: [String: JSONValue]) {
        status = Status(wire: json["status"]?.stringValue ?? "")
        kinds = (json["kinds"]?.arrayValue ?? []).compactMap { $0.stringValue.flatMap(PushHandleKind.init(rawValue:)) }
        let reason = json["reason"]?.stringValue
        self.reason = (reason?.isEmpty ?? true) ? nil : reason
    }
}

/// S→C `push_test {what, ok, code?}`：答 C→S `push_test`。
///
/// `code`（网关 `_push_test`）：`bad_request` / `disabled` / `not_registered` / `unsupported` /
/// `too_soon` / `relay_failed`。`what` 在 `bad_request` 时是空串，所以留成字符串。
struct PushTestResult: Equatable, Sendable {
    var what: String
    var ok: Bool
    var code: String?

    init(what: String, ok: Bool, code: String? = nil) {
        self.what = what
        self.ok = ok
        self.code = code
    }

    init(json: [String: JSONValue]) {
        what = json["what"]?.stringValue ?? ""
        ok = json["ok"]?.boolValue ?? false
        let code = json["code"]?.stringValue
        self.code = (code?.isEmpty ?? true) ? nil : code
    }
}

/// `report_taken.reason` 里和推送有关的那个值。
enum ReportTakenReason {
    /// `ringing` 到网关的时候这一轮已经结束了（被接走 / 超时 / 撤回）：收铃。
    static let stale = "stale"
}

/// 一台手机一个的设备 id（`hello.device_id`）：网关按它认「这是同一台手机」、存推送登记。
///
/// 不是秘密，放钥匙串只为了**卸载重装之后还是它**（2026-12-29）。以前只在 UserDefaults 里，重装一次
/// 网关就多一条记录，一轮铃推好几条到同一台手机。UserDefaults 里也留一份：钥匙串写不进 / 读不出时用它，
/// 老版本的 id 也从那儿搬过来。格式必须过网关的 `^[A-Za-z0-9-]{8,64}$`，
/// 不过的网关当没带（等于老 App）。
enum DeviceIdentity {
    static let defaultsKey = "pushDeviceID"

    static func isValid(_ id: String) -> Bool {
        (8...64).contains(id.utf8.count) && id.utf8.allSatisfy { byte in
            (byte >= 0x30 && byte <= 0x39) || (byte >= 0x41 && byte <= 0x5A) || (byte >= 0x61 && byte <= 0x7A) || byte == 0x2D
        }
    }

    /// 新编一个：大写 UUID 字符串（36 字符，只有十六进制和连字符）。
    static func generate() -> String { UUID().uuidString }

    static let keychainAccount = "device.id"

    /// 读存着的（钥匙串优先）；都没有或不合规就编一个新的存进去。
    static func loadOrCreate(in defaults: UserDefaults, secrets: SecretStore, make: () -> String = generate) -> String {
        if let kept = secrets.read(keychainAccount), isValid(kept) {
            if defaults.string(forKey: defaultsKey) != kept { defaults.set(kept, forKey: defaultsKey) }
            return kept
        }
        var id = defaults.string(forKey: defaultsKey) ?? ""
        if !isValid(id) {
            id = make()
            defaults.set(id, forKey: defaultsKey)
        }
        secrets.write(id, for: keychainAccount)
        return id
    }
}
