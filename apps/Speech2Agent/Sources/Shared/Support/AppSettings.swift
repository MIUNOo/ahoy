import Foundation
import SwiftUI

/// 网关地址与 token，存 `UserDefaults`。
///
/// 不上 Keychain：token 是本机联调用的共享密钥（`.env` 里的 `WS_AUTH_TOKEN`，
/// 默认还是空的），跟 Tailscale 内网绑在一起；为它引 Keychain 的样板代码
/// 不划算。真要暴露到公网时连同 wss 证书一起重做。
@MainActor
final class AppSettings: ObservableObject {
    private enum Key {
        static let gatewayURL = "gatewayURL"
        static let token = "authToken"
        static let configured = "configured"
        static let onDuty = "onDuty"
    }

    /// 默认值和 `.env.example` 的 `WS_PORT=8092` 对齐。
    static let defaultGatewayURL = "ws://127.0.0.1:8092"

    private let defaults: UserDefaults

    @Published var gatewayURL: String {
        didSet { defaults.set(gatewayURL, forKey: Key.gatewayURL) }
    }

    @Published var token: String {
        didSet { defaults.set(token, forKey: Key.token) }
    }

    /// 首启弹设置页靠它。用单独一个键而不是「gatewayURL 是不是空的」：
    /// 用户可能就是想用默认地址，那样一按保存也该记住「问过了」。
    @Published var configured: Bool {
        didSet { defaults.set(configured, forKey: Key.configured) }
    }

    /// 值班开关（M6）：iOS 上退到后台时是否保持音频会话，好让进程别死、
    /// WS 别断，回拨那声铃才响得出来。
    ///
    /// **默认开**：不开的话 M6 的核心场景（锁屏响铃）根本不成立，而
    /// 「为什么不响」对用户来说是不可诊断的。愿意省电就自己关，代价是
    /// App 被系统回收后只剩 Bark 通知那条路。
    ///
    /// macOS 上这个开关没有意义（那边没有后台限制），设置页里也不显示。
    @Published var onDuty: Bool {
        didSet { defaults.set(onDuty, forKey: Key.onDuty) }
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        gatewayURL = defaults.string(forKey: Key.gatewayURL) ?? Self.defaultGatewayURL
        token = defaults.string(forKey: Key.token) ?? ""
        configured = defaults.bool(forKey: Key.configured)
        // `bool(forKey:)` 对没写过的键返回 false，而这个开关要默认开。
        onDuty = defaults.object(forKey: Key.onDuty) as? Bool ?? true
    }

    var url: URL? { URL(string: gatewayURL) }
}
