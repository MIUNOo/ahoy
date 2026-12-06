// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 版本对不上时那句话（2026-12-06，§6.2）：说该更新哪一边；只是旧一点是横幅，真对不上才挡。
final class VersionSkewNoticeTests: XCTestCase {
    func testNothingWhenCompatible() {
        for side in [VersionSkewNotice.Side.phone, .mac] {
            XCTAssertNil(VersionSkewNotice.make(nil, side: side))
            XCTAssertNil(VersionSkewNotice.make(.compatible, side: side))
            XCTAssertNil(VersionSkewNotice.make(.legacyServer, side: side), "老网关不报版本：照旧只看能力清单")
        }
    }

    /// 表驱动：(状态, 哪一头) → (挡不挡, 字里要说的那一边)。
    func testWhichSideToUpdate() throws {
        let cases: [(ProtocolCompatibility, VersionSkewNotice.Side, Bool, String)] = [
            (.serverNewer(server: 2), .phone, false, "更新 iPhone 上的 Ahoy"),
            (.serverNewer(server: 2), .mac, false, "更新这台 Mac 上的 Ahoy"),
            (.serverTooOld(server: 0), .phone, true, "在 Mac 上更新 Ahoy"),
            (.serverTooOld(server: 0), .mac, true, "重新安装 Ahoy"),
            (.clientTooOld(minimum: 9), .phone, true, "更新 iPhone 上的 Ahoy"),
            (.clientTooOld(minimum: 9), .mac, true, "更新这台 Mac 上的 Ahoy"),
        ]
        for (compat, side, blocking, says) in cases {
            let notice = try XCTUnwrap(VersionSkewNotice.make(compat, side: side), "\(compat) \(side)")
            XCTAssertEqual(notice.blocking, blocking, "\(compat) \(side)")
            XCTAssertEqual(notice.blocking, compat.isBlocking, "和 ProtocolCompatibility 的判断一致")
            XCTAssertTrue(notice.text.contains(says), "\(notice.text) 应该说「\(says)」")
            XCTAssertFalse(notice.text.contains("协议"), "不跟人说协议号")
            XCTAssertFalse(notice.title.isEmpty)
        }
    }
}
