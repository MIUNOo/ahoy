// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 换 bundle id 之后把老设置搬过来（2026-11-28）。
///
/// Mac 版的 bundle id 从 `com.speech2agent.mac` 换成了 `io.github.miunoo.ahoy.mac`（换了 Apple 账号，
/// 老的 iOS id 挂在别的 Team 名下用不了，三个 id 一起换）。UserDefaults 的域跟着 bundle id 走，
/// 不搬的话第一次打开新 App 就是一张白纸：网关地址、token、「已配置」、配对相关的开关全丢。
///
/// 规则很简单，**只搬一次**：
/// - 新域里已经有东西（用户在新 App 里设过了）→ 不碰，只记一笔「搬过了」；
/// - 新域是空的、老域有值 → 整份拷过来，再记一笔；
/// - 搬过一次以后再也不看老域（老域留着不删，回退到老 App 还能用）。
///
/// 只在 macOS 上做：Mac 版没开 App Sandbox（见 project.yml），能读别的域；iOS 换 bundle id
/// 就是一个全新的 App，沙盒里读不到老 App 的任何东西，用户删掉老 App 重新配对即可。
///
/// 只 import Foundation，编进单测 bundle（见 project.yml 的 Speech2AgentTests.sources）。
enum LegacyDefaultsMigration {
    static let legacyDomain = "com.speech2agent.mac"
    /// 搬过的标记，写在新域里。
    static let markerKey = "migratedFromLegacyBundleID"

    /// 纯判断：给定新域现有内容、老域内容，返回要写进新域的键值；不用搬返回 nil。
    /// 返回非 nil 时总是带上 `markerKey`（哪怕老域是空的，也记一笔，下次不再看）。
    static func plan(current: [String: Any], legacy: [String: Any]?) -> [String: Any]? {
        guard current[markerKey] == nil else { return nil }
        var out: [String: Any] = [markerKey: true]
        // 新域里有了用户自己的东西就不盖。
        if current.isEmpty, let legacy {
            for (key, value) in legacy where key != markerKey {
                out[key] = value
            }
        }
        return out
    }

    /// 在 App 启动、建 `AppSettings` 之前调。`bundleID` 等于老域（还在用老 id 编的包）时什么都不做。
    @discardableResult
    static func run(defaults: UserDefaults = .standard,
                    bundleID: String? = Bundle.main.bundleIdentifier,
                    legacyDomain: String = legacyDomain) -> Int {
        guard let bundleID, bundleID != legacyDomain else { return 0 }
        let current = defaults.persistentDomain(forName: bundleID) ?? [:]
        let legacy = defaults.persistentDomain(forName: legacyDomain)
        guard let writes = plan(current: current, legacy: legacy) else { return 0 }
        for (key, value) in writes {
            defaults.set(value, forKey: key)
        }
        return writes.count - 1
    }
}
