// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 换 bundle id 后搬老设置（2026-11-28）。用临时的两个 suite 当「新域 / 老域」，跑完删掉。
final class LegacyDefaultsMigrationTests: XCTestCase {
    private var newName = ""
    private var oldName = ""
    private var defaults: UserDefaults!

    override func setUp() {
        let tag = UUID().uuidString
        newName = "test.ahoy.new.\(tag)"
        oldName = "test.ahoy.old.\(tag)"
        defaults = UserDefaults(suiteName: newName)
    }

    override func tearDown() {
        defaults.removePersistentDomain(forName: newName)
        defaults.removePersistentDomain(forName: oldName)
    }

    private func seedOld(_ values: [String: Any]) {
        defaults.setPersistentDomain(values, forName: oldName)
    }

    private func run() -> Int {
        LegacyDefaultsMigration.run(defaults: defaults, bundleID: newName, legacyDomain: oldName)
    }

    func testCopiesOldValuesIntoEmptyNewDomainOnce() {
        seedOld(["gatewayURL": "ws://127.0.0.1:8092", "authToken": "t", "configured": true])
        XCTAssertEqual(run(), 3)
        XCTAssertEqual(defaults.string(forKey: "gatewayURL"), "ws://127.0.0.1:8092")
        XCTAssertEqual(defaults.string(forKey: "authToken"), "t")
        XCTAssertTrue(defaults.bool(forKey: "configured"))
        XCTAssertTrue(defaults.bool(forKey: LegacyDefaultsMigration.markerKey))

        // 搬过以后老域再改也不会再搬第二次。
        seedOld(["gatewayURL": "ws://changed"])
        XCTAssertEqual(run(), 0)
        XCTAssertEqual(defaults.string(forKey: "gatewayURL"), "ws://127.0.0.1:8092")
        // 老域留着不删。
        XCTAssertNotNil(defaults.persistentDomain(forName: oldName))
    }

    func testDoesNotOverwriteNonEmptyNewDomain() {
        defaults.set("ws://mine", forKey: "gatewayURL")
        seedOld(["gatewayURL": "ws://old", "authToken": "t"])
        XCTAssertEqual(run(), 0)
        XCTAssertEqual(defaults.string(forKey: "gatewayURL"), "ws://mine")
        XCTAssertNil(defaults.string(forKey: "authToken"))
        XCTAssertTrue(defaults.bool(forKey: LegacyDefaultsMigration.markerKey))
    }

    func testNoLegacyDomainJustMarks() {
        XCTAssertEqual(run(), 0)
        XCTAssertTrue(defaults.bool(forKey: LegacyDefaultsMigration.markerKey))
    }

    func testSameBundleIDIsNoOp() {
        seedOld(["gatewayURL": "ws://old"])
        XCTAssertEqual(LegacyDefaultsMigration.run(defaults: defaults, bundleID: oldName, legacyDomain: oldName), 0)
        XCTAssertNil(defaults.object(forKey: LegacyDefaultsMigration.markerKey))
    }

    func testPlanIsPure() {
        XCTAssertNil(LegacyDefaultsMigration.plan(current: [LegacyDefaultsMigration.markerKey: true], legacy: ["a": 1]))
        let p = LegacyDefaultsMigration.plan(current: [:], legacy: ["a": 1])
        XCTAssertEqual(p?["a"] as? Int, 1)
        XCTAssertEqual(p?[LegacyDefaultsMigration.markerKey] as? Bool, true)
    }
}
