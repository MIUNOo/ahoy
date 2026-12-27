// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
import XCTest

/// 2026-12-03（TestFlight / 审核）两件事的纯判断：
/// 1. 上架包里没有「值班」（`BuildFlavor` / `DutyAvailability`）。
/// 2. 中国大陆店面不用 CallKit（`CallKitRegion`），改用 LiveCommunicationKit（`SystemCallBackend`）。
final class DutyAvailabilityTests: XCTestCase {
    func testSelfBuildOffersDutyAndKeepsTheStoredValue() {
        XCTAssertTrue(DutyAvailability.isOffered(isStore: false))
        XCTAssertTrue(DutyAvailability.effective(stored: true, isStore: false))
        XCTAssertFalse(DutyAvailability.effective(stored: false, isStore: false))
    }

    func testSelfBuildDefaultsToOff() {
        XCTAssertFalse(DutyAvailability.effective(stored: nil, isStore: false))
    }

    /// 从自己编的包（值班开着）升级到上架包：装上之后必须是关的。
    func testStoreBuildIsAlwaysOffEvenIfAnOlderBuildStoredOn() {
        XCTAssertFalse(DutyAvailability.isOffered(isStore: true))
        XCTAssertFalse(DutyAvailability.effective(stored: true, isStore: true))
        XCTAssertFalse(DutyAvailability.effective(stored: false, isStore: true))
        XCTAssertFalse(DutyAvailability.effective(stored: nil, isStore: true))
    }

    /// 关着的值班，退后台时的规矩照旧是「收」——上架包永远走这一支。
    func testStoreBuildNeverAsksForTheSilentLoop() {
        let on = DutyAvailability.effective(stored: true, isStore: true)
        XCTAssertEqual(ScenePhasePolicy.dutyIntent(for: .background, onDutyEnabled: on), .release)
    }

    /// 单测目标不带 STORE_BUILD：编出来的就是自己编的包。
    func testTheTestBuildIsASelfBuild() {
        XCTAssertFalse(BuildFlavor.isStore)
    }
}

final class CallKitRegionTests: XCTestCase {
    func testMainlandChinaStorefrontDisablesCallKit() {
        let d = CallKitRegion.decide(storefront: "CHN", cachedStorefront: nil, deviceRegion: "US")
        XCTAssertFalse(d.enabled)
        XCTAssertEqual(d.basis, .storefront("CHN"))
    }

    func testOtherStorefrontsEnableCallKitEvenWithAChineseDeviceRegion() {
        for code in ["USA", "HKG", "TWN", "MAC", "JPN", "GBR"] {
            let d = CallKitRegion.decide(storefront: code, cachedStorefront: "CHN", deviceRegion: "CN")
            XCTAssertTrue(d.enabled, code)
            XCTAssertEqual(d.basis, .storefront(code))
        }
    }

    func testStorefrontCodeIsCaseAndWhitespaceInsensitive() {
        XCTAssertFalse(CallKitRegion.decide(storefront: " chn ", cachedStorefront: nil, deviceRegion: nil).enabled)
    }

    /// StoreKit 没答（离线、模拟器）：用上一次记下的店面，不看设备地区。
    func testUnknownStorefrontFallsBackToTheCachedOne() {
        let off = CallKitRegion.decide(storefront: nil, cachedStorefront: "CHN", deviceRegion: "US")
        XCTAssertFalse(off.enabled)
        XCTAssertEqual(off.basis, .cachedStorefront("CHN"))
        let on = CallKitRegion.decide(storefront: nil, cachedStorefront: "USA", deviceRegion: "CN")
        XCTAssertTrue(on.enabled)
        XCTAssertEqual(on.basis, .cachedStorefront("USA"))
    }

    func testEmptyStorefrontCountsAsUnknown() {
        let d = CallKitRegion.decide(storefront: "", cachedStorefront: "CHN", deviceRegion: "US")
        XCTAssertEqual(d.basis, .cachedStorefront("CHN"))
    }

    /// 一次店面都没拿到过：设备地区是中国大陆就先不用，其余先用。
    func testNeverKnownStorefrontFallsBackToTheDeviceRegion() {
        XCTAssertFalse(CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: "CN").enabled)
        XCTAssertFalse(CallKitRegion.decide(storefront: nil, cachedStorefront: "", deviceRegion: "cn").enabled)
        XCTAssertTrue(CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: "US").enabled)
        XCTAssertTrue(CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: "HK").enabled)
        XCTAssertTrue(CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: "TW").enabled)
        let none = CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: nil)
        XCTAssertTrue(none.enabled)
        XCTAssertEqual(none.basis, .deviceRegion(nil))
    }

    /// DEBUG `-simulateStorefront` 压过一切。
    func testSimulatedStorefrontWins() {
        let d = CallKitRegion.decide(storefront: "USA", cachedStorefront: "USA", deviceRegion: "US", simulated: "CHN")
        XCTAssertFalse(d.enabled)
        XCTAssertEqual(d.basis, .simulated("CHN"))
        let empty = CallKitRegion.decide(storefront: "CHN", cachedStorefront: nil, deviceRegion: nil, simulated: "")
        XCTAssertEqual(empty.basis, .storefront("CHN"))
    }

    /// 店面是 alpha-3、地区是 alpha-2，别拿错表。
    func testAlpha3AndAlpha2AreNotMixedUp() {
        XCTAssertFalse(CallKitRegion.isMainlandChina(storefront: "CN"))
        XCTAssertFalse(CallKitRegion.isMainlandChina(region: "CHN"))
        XCTAssertTrue(CallKitRegion.isMainlandChina(storefront: "CHN"))
        XCTAssertTrue(CallKitRegion.isMainlandChina(region: "CN"))
    }

    func testLogTextNamesTheBasis() {
        let d = CallKitRegion.decide(storefront: nil, cachedStorefront: nil, deviceRegion: "CN")
        XCTAssertTrue(d.logText.contains("CN"))
        XCTAssertTrue(d.logText.contains("不用 CallKit"))
    }
}

final class SystemCallBackendTests: XCTestCase {
    private func os(_ major: Int, _ minor: Int) -> OperatingSystemVersion {
        OperatingSystemVersion(majorVersion: major, minorVersion: minor, patchVersion: 0)
    }

    /// 中国大陆以外永远是 CallKit，不看系统版本。
    func testCallKitWhereverItIsAllowed() {
        for version in [os(17, 0), os(17, 5), os(26, 0)] {
            for code in ["USA", "HKG", "TWN", "MAC", "JPN"] {
                let d = CallKitRegion.decide(storefront: code, cachedStorefront: "CHN", deviceRegion: "CN")
                XCTAssertEqual(SystemCallBackend.choose(callKitAllowed: d.enabled, os: version), .callKit, code)
            }
        }
    }

    func testMainlandChinaUsesLiveCommunicationFrom17_4() {
        let allowed = CallKitRegion.decide(storefront: "CHN", cachedStorefront: nil, deviceRegion: "US").enabled
        let table: [(OperatingSystemVersion, SystemCallBackend)] = [
            (os(16, 9), .none), (os(17, 3), .none), (os(17, 4), .liveCommunication),
            (os(17, 5), .liveCommunication), (os(18, 0), .liveCommunication), (os(26, 0), .liveCommunication),
        ]
        for (version, expected) in table {
            XCTAssertEqual(SystemCallBackend.choose(callKitAllowed: allowed, os: version), expected, "\(version)")
        }
    }

    func testWhatEachBackendDoes() {
        typealias B = SystemCallBackend
        XCTAssertEqual(B.allCases.filter(\.ringsAsCall), [.callKit, .liveCommunication])
        XCTAssertEqual(B.allCases.filter(\.placesOutgoingCalls), [.callKit])
        XCTAssertEqual(B.allCases.filter(\.needsBlockingPushDelivery), [.liveCommunication], "CallKit 照旧在主队列上收推送")
    }

    /// CallKit 不看手上有没有通话（和以前一样）；LiveCommunicationKit 不打断 App 内通话。
    func testReportsRing() {
        for inAppCall in [true, false] {
            XCTAssertTrue(SystemCallBackend.callKit.reportsRing(inAppCall: inAppCall))
            XCTAssertFalse(SystemCallBackend.none.reportsRing(inAppCall: inAppCall))
            XCTAssertEqual(SystemCallBackend.liveCommunication.reportsRing(inAppCall: inAppCall), !inAppCall)
        }
    }
}
