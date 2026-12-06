// SPDX-License-Identifier: AGPL-3.0-only
import CryptoKit
import Foundation

// 真推送（2026-12-05，设计 §1.4 / §3.3）：手机收到的 APNs / PushKit 负载里 Ahoy 自己那一段（`s2a`）。
//
// 负载由中继按固定模板拼（`relay/src/core/payload.ts`，样本在 `relay/testvectors/v1.json`）：
//
//     VoIP 响铃：{"s2a":{"v":1,"k":"ring","ts":<中继 unix 秒>,"d":{"t":task_id,"r":ring_id,"g":g}}}
//     alert 响铃：{"aps":{…},"s2a":{"v":1,"k":"ring","ts":…,"d":{…}}}
//     alert 通知：{"aps":{…},"s2a":{"v":1,"k":"notice","reason":"done|waiting|missed|test","ts":…,"d":{…}}}
//
// `d` 是网关塞的不透明数据，原样透传：最多 6 个键（`[a-z]{1,8}`），值是字符串或数字。网关现在
// 发 `t`（task_id）、`r`（ring_id，只有响铃有）、`g`（配对指纹）。没有标题、没有正文——标题等手机
// 连上来后从 WS `report` 拿，通知文字是本地化键（`PUSH_TITLE` / `PUSH_BODY_*`）。

/// 解出来的 `s2a` 段。`parse` 对什么都宽容地拒绝：不是字典、版本不是 1、类型认不出、字段类型
/// 不对，一律返回 nil（不崩、不猜）。
struct S2APayload: Equatable, Sendable {
    enum Kind: Equatable, Sendable {
        case ring
        case notice(reason: String)
    }

    /// 只认 v1。更新的中继换了格式就走 `/v2`，那时这里会认不出、返回 nil。
    static let version = 1

    var kind: Kind
    /// 中继发出这条推送时的 unix 秒。
    var ts: Int
    /// `d.t`：哪个任务。
    var taskID: String?
    /// `d.r`：哪一轮响铃（同一轮的 WS 铃和推送铃共用它）。
    var ringID: String?
    /// `d.g`：配对指纹（`PairingFingerprint`），用来认出「这是不是现在配着的那台 Mac 发来的」。
    var g: String?

    /// 从 PushKit 的 `payload.dictionaryRepresentation` 或通知的 `userInfo` 里解。
    static func parse(_ userInfo: [AnyHashable: Any]) -> S2APayload? {
        guard let s2a = userInfo["s2a"] as? [String: Any] ?? (userInfo["s2a"] as? [AnyHashable: Any]).map(stringKeyed)
        else { return nil }
        guard let v = integer(s2a["v"]), v == version,
              let k = s2a["k"] as? String,
              let ts = integer(s2a["ts"])
        else { return nil }
        let kind: Kind
        switch k {
        case "ring": kind = .ring
        case "notice":
            guard let reason = s2a["reason"] as? String, !reason.isEmpty else { return nil }
            kind = .notice(reason: reason)
        default: return nil
        }
        var payload = S2APayload(kind: kind, ts: ts)
        if let raw = s2a["d"] {
            guard let d = raw as? [String: Any] ?? (raw as? [AnyHashable: Any]).map(stringKeyed) else { return nil }
            payload.taskID = nonEmptyString(d["t"])
            payload.ringID = nonEmptyString(d["r"])
            payload.g = nonEmptyString(d["g"])
        }
        return payload
    }

    /// 从一段 JSON 解（单测拿 `testvectors/v1.json` 里中继真发给 APNs 的 body 喂进来）。
    static func parse(json: Data) -> S2APayload? {
        guard let root = try? JSONSerialization.jsonObject(with: json) as? [String: Any] else { return nil }
        return parse(root)
    }

    init(kind: Kind, ts: Int, taskID: String? = nil, ringID: String? = nil, g: String? = nil) {
        self.kind = kind
        self.ts = ts
        self.taskID = taskID
        self.ringID = ringID
        self.g = g
    }

    /// 通知点开时找任务 id：先看老的 Bark / 本地通知那条 `userInfo["task_id"]`，再看推送的 `s2a.d.t`。
    static func taskID(fromUserInfo userInfo: [AnyHashable: Any]) -> String? {
        if let id = nonEmptyString(userInfo["task_id"]) { return id }
        return parse(userInfo)?.taskID
    }

    private static func stringKeyed(_ dict: [AnyHashable: Any]) -> [String: Any] {
        var out: [String: Any] = [:]
        for (key, value) in dict { if let key = key as? String { out[key] = value } }
        return out
    }

    /// JSON 数字 → Int。拒绝布尔（`NSNumber` 里的 CFBoolean）、小数、字符串。
    static func integer(_ raw: Any?) -> Int? {
        if let n = raw as? NSNumber {
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return nil }
            let d = n.doubleValue
            guard d.isFinite, d == d.rounded(), abs(d) < 1e15 else { return nil }
            return Int(d)
        }
        if let i = raw as? Int { return i }
        return nil
    }

    private static func nonEmptyString(_ raw: Any?) -> String? {
        guard let s = raw as? String else { return nil }
        let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }
}

/// 一条 VoIP 推送解出来是什么（设计 §3.3 第 1 步）。
///
/// **不管解成什么，收到 VoIP 推送都必须报一通来电**（iOS 13 起不报就杀进程，屡次不报系统就不再
/// 投递 VoIP 推送）。`.invalid` 也要报——报完立刻结束，见 `VoipPushDecision`。
enum VoipPush: Equatable, Sendable {
    struct Ring: Equatable, Sendable {
        var taskID: String
        var ringID: String
        /// 配对指纹；缺了 = 没法核对（`VoipPushDecision` 按「对不上」处理，除非手机自己也不知道指纹）。
        var g: String?
        /// 中继发出时的 unix 秒。
        var ts: Int
    }

    case ring(Ring)
    case invalid(reason: String)

    static func parse(_ payload: [AnyHashable: Any]) -> VoipPush {
        guard let s2a = S2APayload.parse(payload) else { return .invalid(reason: "no_s2a_v1") }
        guard s2a.kind == .ring else { return .invalid(reason: "not_ring") }
        guard let taskID = s2a.taskID else { return .invalid(reason: "no_task") }
        guard let ringID = s2a.ringID, RingID.isPlausible(ringID) else { return .invalid(reason: "no_ring_id") }
        return .ring(Ring(taskID: taskID, ringID: ringID, g: s2a.g, ts: s2a.ts))
    }
}

/// 一轮响铃的 id（网关 `make_ring_id`：`<task_id>.<6 位十六进制>`；手机不靠这个格式）。
///
/// **同一轮响铃只有一通 CallKit 来电**：WS 的 `report.ring_id` 和推送的 `d.r` 是同一个值，
/// 两边都用 `callUUID` 算 UUID，于是 WS 铃 + 升级出来的 VoIP 推送叠在一起时，CallKit 看到的是
/// 同一个 UUID（第二次报来电回 `callUUIDAlreadyExists`），不会响两通。
enum RingID {
    /// 网关的 `ringing` 帧把 ring_id 截到 160 字符；比这长、或是空的，当不合规。
    static let maxLength = 160

    static func isPlausible(_ ringID: String) -> Bool {
        !ringID.isEmpty && ringID.count <= maxLength
    }

    /// 由 ring id 确定地算出 CallKit 通话的 UUID：`SHA-1("s2a-ring:" + ringID)` 取前 16 字节，
    /// 按 RFC 4122 打上版本 5 和变体位（「UUIDv5 风格」，没有命名空间那一段）。
    static func callUUID(_ ringID: String) -> UUID {
        let digest = Array(Insecure.SHA1.hash(data: Data(("s2a-ring:" + ringID).utf8)))
        var b = Array(digest.prefix(16))
        b[6] = (b[6] & 0x0F) | 0x50
        b[8] = (b[8] & 0x3F) | 0x80
        return UUID(uuid: (b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
                           b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15]))
    }
}

/// 配对指纹 `g`（设计 §1.4）：`b64url(HMAC-SHA256(key = secret 的字节, msg = "s2a-ring-g"))` 的前 11 个字符。
///
/// 网关拿它手里的 secret 算好塞进每条推送（`push.pairing_fingerprint`），手机拿自己当前登记的
/// secret 算一遍比对：对不上 = 推送来自一台已经解除配对 / 换掉的 Mac（它手里还是老 handle）。
/// 换 Mac 时手机去中继重新登记（同一个令牌换一对新 handle + secret），老 Mac 的 `g` 就对不上了。
enum PairingFingerprint {
    static let domain = "s2a-ring-g"
    static let length = 11

    /// secret 解不开（不是 b64url、太短）返回 nil。
    static func g(secret: String) -> String? {
        guard let key = Base64URL.decode(secret), key.count >= 16 else { return nil }
        let mac = HMAC<SHA256>.authenticationCode(for: Data(domain.utf8), using: SymmetricKey(data: key))
        return String(Base64URL.encode(Data(mac)).prefix(length))
    }
}

/// RFC 4648 §5 的 URL 安全 base64，不带 `=` 填充（中继和网关都这么用）。
enum Base64URL {
    static func encode(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    /// 宽容解码（和网关 `b64url_decode` 一样补齐 `=`）；出现标准字母表的 `+` `/` 或别的字符返回 nil。
    static func decode(_ text: String) -> Data? {
        let trimmed = text.trimmingCharacters(in: .whitespaces)
        guard trimmed.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" || $0 == "=") })
        else { return nil }
        var base = trimmed.replacingOccurrences(of: "=", with: "")
            .replacingOccurrences(of: "-", with: "+")
            .replacingOccurrences(of: "_", with: "/")
        base += String(repeating: "=", count: (4 - base.count % 4) % 4)
        return Data(base64Encoded: base)
    }
}
