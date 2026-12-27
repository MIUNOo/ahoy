// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 这台 iPhone 上能不能用 CallKit（系统来电界面 / 系统通话）（2026-12-03）。
///
/// **规矩**：App Store 中国大陆店面的用户不许用 CallKit。Ahoy 不在那个店面上架，但用户的店面
/// 会变（换 Apple 账号地区、TestFlight），所以代码里照样得管。上架包和自己编的包一样管——这是
/// 法规要求，不是为了过审。macOS 没有 CallKit，不涉及。
///
/// 关掉之后（2026-12-26 起）：回拨改用 LiveCommunicationKit 报来电（`SystemCallBackend`）；系统太老没有它时
/// 只走 App 内横幅 + 系统通知，接听后普通播放。「通话派活」两种情况都在 App 里打（不报系统外呼），
/// 见 `AppModel.ring` / `placeOutgoingCall`、`CallProvider.setBackend`。
///
/// 这里只有纯判断（有单测）；去问 StoreKit、存缓存的是 `CallKitRegionGate`（iOS）。
enum CallKitRegion {
    /// 判断依据，进日志用。
    enum Basis: Equatable, Sendable {
        /// StoreKit 刚说的店面（ISO 3166-1 alpha-3，比如 CHN、USA）。
        case storefront(String)
        /// 上一次 StoreKit 说过的店面（存在 UserDefaults 里）。
        case cachedStorefront(String)
        /// 从没拿到过店面：退到设备的地区设置（ISO 3166-1 alpha-2，比如 CN）。nil = 连地区都没有。
        case deviceRegion(String?)
        /// DEBUG 启动参数 `-simulateStorefront XXX` 假装的店面。
        case simulated(String)
    }

    struct Decision: Equatable, Sendable {
        var enabled: Bool
        var basis: Basis

        var logText: String {
            let what = enabled ? "用 CallKit" : "不用 CallKit"
            switch basis {
            case .storefront(let code): return "\(what)（App Store 店面 \(code)）"
            case .cachedStorefront(let code): return "\(what)（上次记下的店面 \(code)）"
            case .deviceRegion(let region): return "\(what)（还不知道店面，按设备地区 \(region ?? "未知")）"
            case .simulated(let code): return "\(what)（DEBUG 假装店面 \(code)）"
            }
        }
    }

    /// 中国大陆店面的国家码（`Storefront.countryCode` 是 alpha-3）。
    static let mainlandChinaStorefront = "CHN"
    /// 中国大陆的地区码（`Locale.Region.identifier` 是 alpha-2）。
    static let mainlandChinaRegion = "CN"

    static func isMainlandChina(storefront code: String) -> Bool {
        normalized(code) == mainlandChinaStorefront
    }

    static func isMainlandChina(region code: String) -> Bool {
        normalized(code) == mainlandChinaRegion
    }

    /// 决定用不用 CallKit。优先级：DEBUG 假装的店面 > StoreKit 刚说的店面 > 上次记下的店面 > 设备地区。
    ///
    /// **店面还不知道时的取舍**（StoreKit 回 nil：第一次启动没网、模拟器、没登 Apple 账号）：
    /// 先用上一次记下的店面——店面极少变，记下的那个几乎总是对的；连一次都没拿到过，就看设备地区，
    /// 地区是中国大陆（CN）就先不用，否则先用。
    /// - 地区是 CN、店面其实不是（在大陆用美区账号）：在拿到店面之前（通常就是启动后一两秒）没有系统
    ///   来电界面，回拨照样有通知和 App 内横幅——少一点体验，没有违规。
    /// - 地区不是 CN、店面其实是（把系统地区改成别处的大陆账号）：拿到店面之前可能用一次 CallKit。
    ///   这种人从这个店面根本装不到 Ahoy（不在那个店面上架），只可能是换过账号地区的老用户，
    ///   而且一拿到店面就关、之后一直按缓存关着。宁可这一头漏一下，也不让所有地区是 CN 的人
    ///   永远等 StoreKit。
    /// 这个判断**不等 StoreKit**：启动和第一次按住说话都不被它拖住，店面一到再改判。
    static func decide(
        storefront: String?, cachedStorefront: String?, deviceRegion: String?, simulated: String? = nil
    ) -> Decision {
        if let code = clean(simulated) {
            return Decision(enabled: !isMainlandChina(storefront: code), basis: .simulated(code))
        }
        if let code = clean(storefront) {
            return Decision(enabled: !isMainlandChina(storefront: code), basis: .storefront(code))
        }
        if let code = clean(cachedStorefront) {
            return Decision(enabled: !isMainlandChina(storefront: code), basis: .cachedStorefront(code))
        }
        let region = clean(deviceRegion)
        return Decision(enabled: !(region.map(isMainlandChina(region:)) ?? false), basis: .deviceRegion(region))
    }

    private static func clean(_ code: String?) -> String? {
        guard let code else { return nil }
        let trimmed = normalized(code)
        return trimmed.isEmpty ? nil : trimmed
    }

    private static func normalized(_ code: String) -> String {
        code.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
    }
}

/// 回拨来电报给系统的哪一套框架（2026-12-26）。纯判断（有单测）；真去报的是 `CallProvider` 和它的两个后端。
enum SystemCallBackend: String, Equatable, Sendable, CaseIterable {
    /// CallKit：中国大陆以外的店面。
    case callKit = "CallKit"
    /// LiveCommunicationKit（iOS 17.4 起）：中国大陆店面。横幅 / 灵动岛，没有全屏来电界面。
    case liveCommunication = "LiveCommunicationKit"
    /// 都不能用：只有通知和 App 内横幅。
    case none = "none"

    /// CallKit 能用就一直用它；不能用时看系统有没有 LiveCommunicationKit。
    static func choose(callKitAllowed: Bool, os: OperatingSystemVersion) -> SystemCallBackend {
        if callKitAllowed { return .callKit }
        return (os.majorVersion, os.minorVersion) >= (17, 4) ? .liveCommunication : .none
    }

    /// 回拨能像来电一样响（要 VoIP 令牌、设置里有「响铃」）。
    var ringsAsCall: Bool { self != .none }

    /// 「通话派活」报不报系统外呼。LiveCommunicationKit 那边照旧在 App 里打。
    var placesOutgoingCalls: Bool { self == .callKit }

    /// 报来电是 async 的：VoIP 推送要在主线程以外收，等报完再从 PushKit 的回调返回（`PushRegistrar`）。
    var needsBlockingPushDelivery: Bool { self == .liveCommunication }

    /// WS 来的这条播报要不要报系统来电。`inAppCall`：手上正有一通没报给系统的 App 内通话——那时再报来电会把
    /// 音频会话从它手里交出去，所以只发通知、挂横幅。
    func reportsRing(inAppCall: Bool) -> Bool {
        switch self {
        case .callKit: return true
        case .liveCommunication: return !inAppCall
        case .none: return false
        }
    }
}
