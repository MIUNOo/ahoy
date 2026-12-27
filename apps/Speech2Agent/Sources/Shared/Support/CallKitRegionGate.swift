// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation
import StoreKit

/// 按 App Store 店面决定用不用 CallKit（2026-12-03）：中国大陆店面（CHN）不用。
/// 规矩和「还不知道店面时怎么办」的取舍都写在 `CallKitRegion.decide` 上（纯函数，有单测）。
///
/// **不拖启动**：`init` 只读缓存和设备地区，同步、不碰 StoreKit；`start()` 起一个 Task 去问
/// `Storefront.current`、再一直跟着 `Storefront.updates`，答案到了才改判（`decision` 一变，
/// `AppModel` 就据它选系统来电的后端，交给 `CallProvider.setBackend`）。
///
/// DEBUG 联调：启动参数 `-simulateStorefront CHN`（或 USA 等）= 假装这个店面，不问 StoreKit。
@MainActor
final class CallKitRegionGate: ObservableObject {
    @Published private(set) var decision: CallKitRegion.Decision

    /// 上一次 StoreKit 说过的店面国家码。
    static let cacheKey = "lastStorefrontCountry"
    #if DEBUG
    static let simulateKey = "simulateStorefront"
    #endif

    private let defaults: UserDefaults
    private let simulated: String?
    private var watcher: Task<Void, Never>?

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        #if DEBUG
        simulated = defaults.string(forKey: Self.simulateKey)
        #else
        simulated = nil
        #endif
        decision = CallKitRegion.decide(
            storefront: nil,
            cachedStorefront: defaults.string(forKey: Self.cacheKey),
            deviceRegion: Locale.current.region?.identifier,
            simulated: simulated
        )
        AppLog.info("CallKit 地区判断（启动，未问 StoreKit）：\(decision.logText)")
    }

    /// 开始问 StoreKit 并跟着店面变化。幂等；不等结果就返回。
    func start() {
        guard watcher == nil, simulated == nil else { return }
        watcher = Task { [weak self] in
            let current = await Storefront.current
            self?.apply(current?.countryCode, trigger: "Storefront.current")
            for await storefront in Storefront.updates {
                self?.apply(storefront.countryCode, trigger: "Storefront.updates")
            }
        }
    }

    private func apply(_ countryCode: String?, trigger: String) {
        if let countryCode, !countryCode.isEmpty {
            defaults.set(countryCode, forKey: Self.cacheKey)
        }
        let next = CallKitRegion.decide(
            storefront: countryCode,
            cachedStorefront: defaults.string(forKey: Self.cacheKey),
            deviceRegion: Locale.current.region?.identifier
        )
        guard next != decision else { return }
        AppLog.info("CallKit 地区判断（\(trigger)）：\(next.logText)")
        decision = next
    }
}
#endif
