// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 这个包的推送走 APNs 的哪套环境（2026-12-05 真推送，设计 §3.8）。原始值就是线上的字符串
/// （中继 `POST /v1/register` 的 `env`、`push_register.env`）。
///
/// **运行时看描述文件判断**，不看 Debug / Release，也不看 `appStoreReceiptURL`（TestFlight 的收据
/// 叫 sandboxReceipt，可 TestFlight 的 APNs 是 production）：
/// - 读包里的 `embedded.mobileprovision`，取 `Entitlements["aps-environment"]`：
///   `development` → sandbox，`production` → production。
/// - 没有这个文件 → production（App Store 包没有；TestFlight 包有没有不确定，但两者都是 production）。
/// - 模拟器 → sandbox。
/// - 文件在但读不出来 / 没有这条 entitlement / 值认不出 → production，并在 `Detection.basis` 里
///   写明原因进日志（签了名的真机包几乎不会这样；真这样了推送本来也收不到，换哪套都一样）。
///
/// 环境配错的症状是中继回 `410 bad_token`；v1 不自动换环境，只把日志写响（见设计 §3.8）。
enum ApsEnvironment: String, CaseIterable, Sendable, Codable {
    case sandbox
    case production

    /// 判断结果和依据（依据只进日志）。
    struct Detection: Equatable, Sendable {
        enum Basis: Equatable, Sendable {
            /// 描述文件里的 `aps-environment` 值。
            case entitlement(String)
            /// 包里没有描述文件（App Store / 可能还有 TestFlight）。
            case noProfile
            /// 有描述文件，但找不到其中的 plist 或解析不了。
            case unreadableProfile
            /// 描述文件里没有 `aps-environment`（这个 App ID 没开推送）。
            case noApsEntitlement
            /// 模拟器。
            case simulator
        }

        var environment: ApsEnvironment
        var basis: Basis

        var logText: String {
            switch basis {
            case .entitlement(let value): return "\(environment.rawValue)（描述文件 aps-environment = \(value)）"
            case .noProfile: return "\(environment.rawValue)（包里没有描述文件）"
            case .unreadableProfile: return "\(environment.rawValue)（描述文件读不出来，按 production）"
            case .noApsEntitlement: return "\(environment.rawValue)（描述文件里没有 aps-environment，按 production）"
            case .simulator: return "\(environment.rawValue)（模拟器）"
            }
        }
    }

    static func detect(provisionData: Data?, isSimulator: Bool = false) -> ApsEnvironment {
        inspect(provisionData: provisionData, isSimulator: isSimulator).environment
    }

    static func inspect(provisionData: Data?, isSimulator: Bool = false) -> Detection {
        if isSimulator { return Detection(environment: .sandbox, basis: .simulator) }
        guard let data = provisionData else { return Detection(environment: .production, basis: .noProfile) }
        guard let plist = embeddedPlist(in: data),
              let root = try? PropertyListSerialization.propertyList(from: plist, format: nil) as? [String: Any]
        else { return Detection(environment: .production, basis: .unreadableProfile) }
        guard let entitlements = root["Entitlements"] as? [String: Any],
              let value = entitlements["aps-environment"] as? String
        else { return Detection(environment: .production, basis: .noApsEntitlement) }
        let env: ApsEnvironment = value == "development" ? .sandbox : .production
        return Detection(environment: env, basis: .entitlement(value))
    }

    /// `embedded.mobileprovision` 是一个 CMS 签名包，里面原样夹着一段 XML plist：
    /// 取第一个 `<?xml` 到其后第一个 `</plist>`（含）之间的字节。
    static func embeddedPlist(in data: Data) -> Data? {
        let start = Data("<?xml".utf8)
        let end = Data("</plist>".utf8)
        guard let head = data.range(of: start),
              let tail = data.range(of: end, in: head.upperBound..<data.endIndex)
        else { return nil }
        return data.subdata(in: head.lowerBound..<tail.upperBound)
    }
}
