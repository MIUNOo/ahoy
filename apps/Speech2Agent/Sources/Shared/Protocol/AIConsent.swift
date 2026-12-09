// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 连接 Mac 之前的同意（2026-12-09，App Review 5.1.2）──────────────────
//
// iPhone App 连上 Mac 之后，你说的话、agent 读到的项目文件会经 Mac 上的 agent 发给第三方 AI 服务。
// 所以**第一次连 Mac 之前**先把这件事说清楚、让人点「同意并连接」；没有这一版的同意记录，
// `AppModel.connect()` 不开任何连接（局域网、iroh 都不开），也不去推送中继登记。
//
// 这里只有能脱离界面单测的部分：版本号、记录的存取、要不要再问一次、写给人看的那几条。
// 界面在 `Views/Pairing/ConsentViews.swift`。Mac App 不问（它连的是本机 127.0.0.1，AI 服务也是
// 在这台 Mac 上自己配的），`requiredOnThisPlatform` 在 Mac 上是假。
//
// **改了下面任何一条的意思（多了一类数据、多了一个接收方）就把 `currentVersion` 加一**：
// 老版本的同意不算数，下次启动会再问一次。只改措辞、不改意思的不用加。

enum AIConsent {
    /// 这一版说明的版本号。
    static let currentVersion = 1

    /// 存在 UserDefaults 里的同意记录：同意的是哪一版、什么时候点的。
    struct Record: Equatable, Codable, Sendable {
        var version: Int
        var agreedAt: Date
    }

    static let defaultsKey = "aiConsentRecord"

    /// 这个平台要不要问。只有 iPhone App 问。
    static var requiredOnThisPlatform: Bool {
        #if os(iOS)
        return true
        #else
        return false
        #endif
    }

    /// 要不要（再）问一次：没同意过，或者同意的是更老的一版。
    /// 存着的版本比现在还新（装回了老版本的 App）不再问——那一版说的只会更多。
    static func needsConsent(stored: Record?, current: Int = currentVersion) -> Bool {
        guard let stored else { return true }
        return stored.version < current
    }

    static func load(from defaults: UserDefaults) -> Record? {
        guard let data = defaults.data(forKey: defaultsKey) else { return nil }
        return try? JSONDecoder().decode(Record.self, from: data)
    }

    /// 记下同意。返回写进去的那条。
    @discardableResult
    static func grant(in defaults: UserDefaults, now: Date = Date(), version: Int = currentVersion) -> Record {
        let record = Record(version: version, agreedAt: now)
        if let data = try? JSONEncoder().encode(record) { defaults.set(data, forKey: defaultsKey) }
        return record
    }

    /// 撤回同意：删掉记录。
    static func withdraw(in defaults: UserDefaults) {
        defaults.removeObject(forKey: defaultsKey)
    }

    // ── 说明的那几条 ──

    /// 一条说明。顺序就是显示的顺序。
    enum Point: String, CaseIterable, Sendable {
        /// 说的话、附的照片 → Mac 上的 agent。
        case speech
        /// agent → 你选的 AI 服务。
        case provider
        /// 云端语音（配了才有）。
        case cloudSpeech
        /// 推送令牌 → 推送中继（只有编进了推送的包才有这一条）。
        case pushRelay
        /// 开发者不收。
        case developer

        var text: String {
            switch self {
            case .speech:
                return String(localized: "你说的话会转成文字，交给你 Mac 上的编程 agent。你附上的照片也会发给它。")
            case .provider:
                return String(localized: "agent 会把你的指令、你附上的照片和它读到的项目文件，发给你在 Mac 上选的 AI 服务（Anthropic、OpenAI，或你配置的其他服务商）。")
            case .cloudSpeech:
                return String(localized: "语音能在 iPhone 上处理时就留在 iPhone 上。否则由你的 Mac 交给你在那里配置的云端语音服务（火山引擎），它会收到你的录音或要念出来的文字；你在这台 iPhone 上填了自己的语音 key 时也一样。")
            case .pushRelay:
                return String(localized: "为了让 iPhone 响铃，它的 Apple 推送令牌会经过 Ahoy 的推送中继，不带任何任务内容。")
            case .developer:
                return String(localized: "Ahoy 的开发者不会收到、也不保存你说的话、你的文件和 agent 的回复。")
            }
        }

        var symbol: String {
            switch self {
            case .speech: return "waveform"
            case .provider: return "cloud"
            case .cloudSpeech: return "speaker.wave.2"
            case .pushRelay: return "bell"
            case .developer: return "lock"
            }
        }
    }

    /// 这个包要显示哪几条。推送那一条只在编进了推送的包里出现（别的包根本不碰中继）。
    static func points(hasPush: Bool) -> [Point] {
        Point.allCases.filter { $0 != .pushRelay || hasPush }
    }

    // ── 隐私政策的地址 ──

    static let privacyInfoKey = "AhoyPrivacyPolicyURL"

    /// Info.plist 里的隐私政策地址（构建设置 `AHOY_PRIVACY_URL`，默认值在 `Configs/Signing.xcconfig`）。
    /// 空、没展开的 `$(…)`、不是 https 的一律 nil（界面上就不出那个链接）。
    static func privacyPolicyURL(fromInfo info: [String: Any]?) -> URL? {
        guard let raw = info?[privacyInfoKey] as? String else { return nil }
        return privacyPolicyURL(from: raw)
    }

    static func privacyPolicyURL(from raw: String) -> URL? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, !text.contains("$("),
              let comps = URLComponents(string: text), comps.scheme == "https",
              let host = comps.host, !host.isEmpty
        else { return nil }
        return comps.url
    }

    // ── 连不连 ──

    /// 现在能不能开到 Mac 的连接、能不能去推送中继登记。演示模式和没同意时都不行。
    static func allowsConnection(required: Bool = requiredOnThisPlatform, stored: Record?, demo: Bool) -> Bool {
        if demo { return false }
        return !required || !needsConsent(stored: stored)
    }
}

/// 同意页是为谁弹的。
enum ConsentRequest: Equatable, Identifiable, Sendable {
    /// 扫了配对码：同意 = 记下同意 + 换上这台 Mac + 连。
    case pairing(PairingLink)
    /// 已经有地址了（手填的，或者升级上来的老安装）：同意 = 记下同意 + 连。
    case existing(gatewayURL: String)

    var id: String {
        switch self {
        case .pairing(let link): return "pairing:\(link.gatewayURL)"
        case .existing(let url): return "existing:\(url)"
        }
    }

    /// 要连的那台 Mac 的短名（`studio.local` → `studio`）。
    var macName: String {
        switch self {
        case .pairing(let link): return link.shortName
        case .existing(let url): return PairingLink.shortName(ofGatewayURL: url) ?? url
        }
    }
}
