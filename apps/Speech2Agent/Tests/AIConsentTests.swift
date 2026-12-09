// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 连接 Mac 之前的同意（2026-12-09，`AIConsent`）：版本、记录的存取、连不连、隐私政策地址。
final class AIConsentTests: XCTestCase {
    private var defaults: UserDefaults!
    private let suite = "AIConsentTests"

    override func setUp() {
        super.setUp()
        UserDefaults().removePersistentDomain(forName: suite)
        defaults = UserDefaults(suiteName: suite)
    }

    override func tearDown() {
        UserDefaults().removePersistentDomain(forName: suite)
        super.tearDown()
    }

    func testNoRecordNeedsConsent() {
        XCTAssertTrue(AIConsent.needsConsent(stored: nil))
        XCTAssertNil(AIConsent.load(from: defaults))
    }

    func testCurrentVersionDoesNotAskAgain() {
        let record = AIConsent.Record(version: AIConsent.currentVersion, agreedAt: Date())
        XCTAssertFalse(AIConsent.needsConsent(stored: record))
    }

    /// 说明改了意思（版本加一）：老的同意不算数，再问一次。
    func testOlderVersionAsksAgain() {
        let old = AIConsent.Record(version: 1, agreedAt: Date())
        XCTAssertTrue(AIConsent.needsConsent(stored: old, current: 2))
        XCTAssertFalse(AIConsent.needsConsent(stored: old, current: 1))
    }

    /// 装回了老版本的 App：存着的版本更新，不再问。
    func testNewerStoredVersionDoesNotAsk() {
        let newer = AIConsent.Record(version: 5, agreedAt: Date())
        XCTAssertFalse(AIConsent.needsConsent(stored: newer, current: 2))
    }

    func testGrantStoresVersionAndDate() throws {
        let when = Date(timeIntervalSince1970: 1_796_000_000)
        let written = AIConsent.grant(in: defaults, now: when)
        XCTAssertEqual(written, AIConsent.Record(version: AIConsent.currentVersion, agreedAt: when))
        let loaded = try XCTUnwrap(AIConsent.load(from: defaults))
        XCTAssertEqual(loaded.version, AIConsent.currentVersion)
        XCTAssertEqual(loaded.agreedAt.timeIntervalSince1970, when.timeIntervalSince1970, accuracy: 0.001)
        XCTAssertFalse(AIConsent.needsConsent(stored: loaded))
    }

    func testWithdrawRemovesTheRecord() {
        AIConsent.grant(in: defaults)
        AIConsent.withdraw(in: defaults)
        XCTAssertNil(AIConsent.load(from: defaults))
        XCTAssertTrue(AIConsent.needsConsent(stored: AIConsent.load(from: defaults)))
    }

    func testGarbageInDefaultsCountsAsNoConsent() {
        defaults.set(Data("not json".utf8), forKey: AIConsent.defaultsKey)
        XCTAssertNil(AIConsent.load(from: defaults))
    }

    // ── 连不连 ──

    func testConnectionNeedsConsentWhereRequired() {
        let ok = AIConsent.Record(version: AIConsent.currentVersion, agreedAt: Date())
        XCTAssertFalse(AIConsent.allowsConnection(required: true, stored: nil, demo: false), "iPhone 上没同意：不连")
        XCTAssertTrue(AIConsent.allowsConnection(required: true, stored: ok, demo: false))
        XCTAssertTrue(AIConsent.allowsConnection(required: false, stored: nil, demo: false), "Mac App 不问")
    }

    func testDemoNeverConnects() {
        let ok = AIConsent.Record(version: AIConsent.currentVersion, agreedAt: Date())
        XCTAssertFalse(AIConsent.allowsConnection(required: true, stored: ok, demo: true))
        XCTAssertFalse(AIConsent.allowsConnection(required: false, stored: nil, demo: true))
    }

    /// 单测跑在 Mac 上：这个平台不问。
    func testMacDoesNotRequireConsent() {
        XCTAssertFalse(AIConsent.requiredOnThisPlatform)
    }

    // ── 说明的那几条 ──

    func testPushRelayPointOnlyInPushBuilds() {
        XCTAssertEqual(AIConsent.points(hasPush: false), [.speech, .provider, .cloudSpeech, .developer])
        XCTAssertEqual(AIConsent.points(hasPush: true), [.speech, .provider, .cloudSpeech, .pushRelay, .developer])
    }

    func testEveryPointHasTextAndSymbol() {
        for point in AIConsent.Point.allCases {
            XCTAssertFalse(point.text.isEmpty, point.rawValue)
            XCTAssertFalse(point.symbol.isEmpty, point.rawValue)
        }
    }

    // ── 隐私政策地址 ──

    func testPrivacyURLFromInfo() {
        let info: [String: Any] = [AIConsent.privacyInfoKey: "https://github.com/example/ahoy/blob/master/PRIVACY.md"]
        XCTAssertEqual(AIConsent.privacyPolicyURL(fromInfo: info)?.absoluteString,
                       "https://github.com/example/ahoy/blob/master/PRIVACY.md")
    }

    func testPrivacyURLRejectsEmptyUnexpandedAndNonHTTPS() {
        XCTAssertNil(AIConsent.privacyPolicyURL(fromInfo: nil))
        XCTAssertNil(AIConsent.privacyPolicyURL(fromInfo: [:]))
        XCTAssertNil(AIConsent.privacyPolicyURL(from: ""))
        XCTAssertNil(AIConsent.privacyPolicyURL(from: "   "))
        XCTAssertNil(AIConsent.privacyPolicyURL(from: "$(AHOY_PRIVACY_URL)"), "构建设置没展开")
        XCTAssertNil(AIConsent.privacyPolicyURL(from: "http://example.com/privacy"), "只收 https")
        XCTAssertNil(AIConsent.privacyPolicyURL(from: "https:/"), "xcconfig 里 // 被当成注释截断的样子")
        XCTAssertNotNil(AIConsent.privacyPolicyURL(from: " https://example.com/privacy \n"))
    }

    // ── 同意页是为谁弹的 ──

    func testConsentRequestNamesTheMac() {
        let link = PairingLink(host: "studio.local", port: 8092, token: "t")
        XCTAssertEqual(ConsentRequest.pairing(link).macName, "studio")
        XCTAssertEqual(ConsentRequest.existing(gatewayURL: "ws://your-mac.your-tailnet.ts.net:8092").macName, "your-mac")
        XCTAssertEqual(ConsentRequest.existing(gatewayURL: "ws://192.168.1.20:8092").macName, "192.168.1.20")
        XCTAssertEqual(ConsentRequest.existing(gatewayURL: "garbage").macName, "garbage", "解不出主机名就原样写")
        XCTAssertNotEqual(ConsentRequest.pairing(link).id, ConsentRequest.existing(gatewayURL: link.gatewayURL).id)
    }
}
