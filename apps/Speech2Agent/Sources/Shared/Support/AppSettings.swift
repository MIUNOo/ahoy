import Foundation
import SwiftUI

/// 网关地址与 token，存 `UserDefaults`。
///
/// 不上 Keychain：token 是本机联调用的共享密钥（`.env` 里的 `WS_AUTH_TOKEN`，
/// 默认还是空的），跟 Tailscale 内网绑在一起；为它引 Keychain 的样板代码
/// 不划算。真要暴露到公网时连同 wss 证书一起重做。
///
/// **启动参数是白送的**：`UserDefaults` 自己会把 `-key value` 形式的启动参数
/// 解析进 NSArgumentDomain，而那个域的优先级最高。所以下面这三个键**不用写
/// 任何解析代码**就能被命令行盖掉，模拟器验收全靠它：
///
/// ```
/// xcrun simctl launch booted com.speech2agent.ios \
///     -gatewayURL ws://127.0.0.1:8092 -configured YES \
///     -autoOpenSession <会话 id> -autoTalk 3
/// ```
///
/// （`-autoOpenSession` 见 `AppModel.start()`，`-autoTalk` 见
/// `AppModel.scheduleAutoTalkIfNeeded()`。模拟器和 Mac 共享网络栈，
/// 所以模拟器上 `127.0.0.1` 指的就是跑网关的这台 Mac。）
@MainActor
final class AppSettings: ObservableObject {
    private enum Key {
        static let gatewayURL = "gatewayURL"
        static let token = "authToken"
        static let configured = "configured"
        static let onDuty = "onDuty"
    }

    /// 默认值和 `.env.example` 的 `WS_PORT=8092` 对齐。
    ///
    /// **iOS 上默认给空**：手机和跑网关的 Mac 不是同一台机器，`127.0.0.1`
    /// 在手机上指向的是手机自己，填着这个默认值上路只会连出一个「连接失败」，
    /// 用户还看不出哪里错。宁可留空逼着填一次真地址（见 `gatewayURLPlaceholder`
    /// 给的例子），也不要一个看着对、实际必错的默认值。
    #if os(iOS)
    static let defaultGatewayURL = ""
    #else
    static let defaultGatewayURL = "ws://127.0.0.1:8092"
    #endif

    /// 设置页输入框的占位文字。跟 `defaultGatewayURL` 分开是因为 iOS 上
    /// 默认值是空的，但占位提示还是得给个能抄的例子。
    ///
    /// **别把 Tailscale 例子写成裸 IP**：iOS 这边的 ATS 例外只认
    /// `ts.net` 这个域名（含子域），不认 IP 字面量（见 `project.yml` 里
    /// iOS target 的 ATS 注释）。填 `ws://100.x.x.x:8092` 这种裸 IP 会被
    /// ATS 拦掉、连接静默失败，得用 MagicDNS 主机名。
    static var gatewayURLPlaceholder: String {
        #if os(iOS)
        "ws://192.168.x.x:8092 或 Tailscale 的 ws://你的Mac名.tailXXXX.ts.net:8092"
        #else
        defaultGatewayURL
        #endif
    }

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
