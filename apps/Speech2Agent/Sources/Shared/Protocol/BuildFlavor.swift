// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 这是上架包（App Store / TestFlight）还是自己编的包（2026-12-03）。
///
/// **全 App 只在这一处读编译条件 `STORE_BUILD` / `PUSH_ENABLED`**，别处一律问 `BuildFlavor.isStore` / `hasPush`，
/// 不要再散落 `#if STORE_BUILD`。条件从哪来：`project.yml` 里 iOS target 的
/// `AHOY_STORE_BUILD`（默认 NO），`scripts/release-ios.sh` 出包时在命令行上传
/// `AHOY_STORE_BUILD=YES`。平时 Debug / Release、别人 clone 下来自己编，都是自己编的包。
///
/// 两种包差在哪（只差这些，别的一样）：
/// - **值班**（退到后台循环播静音，让进程不被挂起、能接回拨）：只有自己编的包有。
///   「靠播静音音频保活」是 App 审核明确会拒的做法；自己编的包（免费账号、没有推送）
///   没有别的办法在后台接回拨，所以留着。见 `DutyAvailability`。
enum BuildFlavor {
    /// 写成计算属性、直接返回字面量：Release 优化时 `if BuildFlavor.isStore` 的死分支整个被删掉，
    /// 上架包里连值班那几句界面字都不剩。
    @inline(__always)
    static var isStore: Bool {
        #if STORE_BUILD
        return true
        #else
        return false
        #endif
    }

    /// 这个包编没编进真推送（APNs / PushKit 经中继，2026-12-05，见 docs/2026-12-05-真推送设计.md §3.9）。
    ///
    /// 编译条件 `PUSH_ENABLED` 来自构建设置 `AHOY_PUSH`：默认 NO（`Configs/Signing.xcconfig`），
    /// 付费账号自己编的在 `Configs/Local.xcconfig` 里写 `AHOY_PUSH = YES`，出上架包时
    /// `scripts/release-ios.sh` 在命令行上传。NO 的包里没有 `aps-environment` entitlement、
    /// 不碰 PushKit、不找中继——免费账号 clone 下来照样能签能跑。
    @inline(__always)
    static var hasPush: Bool {
        #if PUSH_ENABLED
        return true
        #else
        return false
        #endif
    }
}

/// 「值班」在这个包里有没有、此刻算不算开着。纯函数，`isStore` 由调用方传进来，单测两种包都能测。
enum DutyAvailability {
    /// 这个包里有没有值班开关（设置页显不显示、能不能打开）。
    static func isOffered(isStore: Bool) -> Bool { !isStore }

    /// 值班此刻算不算开着。`stored` 是 UserDefaults 里存的值（没存过 = nil，默认关）。
    ///
    /// **上架包一律关**，不管存的是什么：从自己编的包（值班开着）升级到上架包的人，
    /// 装上之后值班必须是关的——上架包里压根没有那个开关，开着就再也关不掉了。
    static func effective(stored: Bool?, isStore: Bool) -> Bool {
        guard isOffered(isStore: isStore) else { return false }
        return stored ?? false
    }
}
