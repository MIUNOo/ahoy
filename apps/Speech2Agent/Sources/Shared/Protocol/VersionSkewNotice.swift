// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 两头版本对不上时给人看的那句（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §6.2）。
///
/// 主人定的位置：Mac 控制台和 iPhone 会话列表现成的横幅那一处。一头只是旧一点（还能用）→ 不挡事的横幅；
/// 真连不上（`ProtocolCompatibility.isBlocking`）→ 一张卡片。说清楚**该更新哪一边**，不说协议号。
/// 纯逻辑，编进单测（`VersionSkewNoticeTests`）。
struct VersionSkewNotice: Equatable, Sendable {
    /// 这句话显示在哪一头。
    enum Side: Equatable, Sendable {
        /// iPhone（会话列表）：对面是 Mac。
        case phone
        /// Mac 控制台：对面是这台 Mac 自己的后台服务。
        case mac
    }

    var title: String
    var text: String
    var blocking: Bool

    static func make(_ compatibility: ProtocolCompatibility?, side: Side) -> VersionSkewNotice? {
        guard let compatibility else { return nil }
        switch (compatibility, side) {
        case (.compatible, _), (.legacyServer, _):
            return nil
        case (.serverNewer, .phone):
            return VersionSkewNotice(
                title: String(localized: "有新版本"),
                text: String(localized: "Mac 上的 Ahoy 比这台 iPhone 上的新。更新 iPhone 上的 Ahoy（TestFlight），才能用上新功能。"),
                blocking: false)
        case (.serverNewer, .mac):
            return VersionSkewNotice(
                title: String(localized: "有新版本"),
                text: String(localized: "后台服务比这个 Ahoy 新。更新这台 Mac 上的 Ahoy，才能用上新功能。"),
                blocking: false)
        case (.serverTooOld, .phone):
            return VersionSkewNotice(
                title: String(localized: "需要更新 Mac 上的 Ahoy"),
                text: String(localized: "Mac 上的 Ahoy 太旧了，这台 iPhone 和它对不上。在 Mac 上更新 Ahoy，再回来。"),
                blocking: true)
        case (.serverTooOld, .mac):
            return VersionSkewNotice(
                title: String(localized: "后台服务太旧了"),
                text: String(localized: "后台服务和这个 Ahoy 对不上。退出 Ahoy 再打开一次；还不行就重新安装 Ahoy。"),
                blocking: true)
        case (.clientTooOld, .phone):
            return VersionSkewNotice(
                title: String(localized: "需要更新这台 iPhone 上的 Ahoy"),
                text: String(localized: "这台 iPhone 上的 Ahoy 太旧了，Mac 不让它连。更新 iPhone 上的 Ahoy（TestFlight）。"),
                blocking: true)
        case (.clientTooOld, .mac):
            return VersionSkewNotice(
                title: String(localized: "需要更新这台 Mac 上的 Ahoy"),
                text: String(localized: "这个 Ahoy 比后台服务旧太多，连不上。更新这台 Mac 上的 Ahoy。"),
                blocking: true)
        }
    }
}
