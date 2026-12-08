// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 自动更新开不开（2026-12-07，`Protocol/UpdaterGate.swift`）：Debug、仓库模式、没配更新地址 / 公钥的包一律不查。
final class UpdaterGateTests: XCTestCase {
    private let feed = "https://github.com/example/ahoy/releases/latest/download/appcast.xml"
    /// 32 个字节的 base64（测试用的假公钥：全是 0x07）。
    private let key = Data(repeating: 7, count: 32).base64EncodedString()

    private func info(feed: String? = nil, key: String? = nil) -> [String: Any] {
        var d: [String: Any] = ["CFBundleVersion": "200"]
        d[UpdateSource.feedKey] = feed ?? self.feed
        d[UpdateSource.publicKeyKey] = key ?? self.key
        return d
    }

    private func decide(isMac: Bool = true, debug: Bool = false, override: String? = nil, manifest: Bool = true,
                        info: [String: Any]?) -> UpdaterGate.Decision {
        UpdaterGate.decide(isMac: isMac, isDebugBuild: debug, modeOverride: override, hasRuntimeManifest: manifest, info: info)
    }

    func testOfficialBundledBuildChecksForUpdates() {
        let decision = decide(info: info())
        XCTAssertEqual(decision, .active(UpdateSource(feedURL: URL(string: feed)!, publicKey: key)))
        XCTAssertEqual(decision.source?.feedURL.host, "github.com")
    }

    func testEveryConditionIsRequired() {
        XCTAssertEqual(decide(isMac: false, info: info()), .off(.notMac))
        XCTAssertEqual(decide(debug: true, info: info()), .off(.debugBuild))
        // 包里没有运行时清单（Xcode 编的包）
        XCTAssertEqual(decide(manifest: false, info: info()), .off(.repositoryMode))
        // 有清单，但开发者指定了仓库模式
        XCTAssertEqual(decide(override: ServiceModeChoice.repositoryOverride, info: info()), .off(.repositoryMode))
        // 不认识的覆盖值不算数（`ServiceModeChoice` 只认 "repository"）
        XCTAssertNotNil(decide(override: "bundled", info: info()).source)
        XCTAssertEqual(decide(info: nil), .off(.notConfigured))
        XCTAssertEqual(decide(info: [:]), .off(.notConfigured))
        XCTAssertNil(decide(debug: true, manifest: false, info: nil).source)
    }

    func testFeedAndKeyMustBothBePresentAndSane() {
        // 自己出的包：两样都是空的（xcconfig 的默认值）
        XCTAssertEqual(decide(info: info(feed: "", key: "")), .off(.notConfigured))
        // 只有一样
        XCTAssertEqual(decide(info: info(key: "")), .off(.notConfigured))
        XCTAssertEqual(decide(info: info(feed: "")), .off(.notConfigured))
        XCTAssertEqual(decide(info: info(feed: "   ", key: " \n")), .off(.notConfigured))
        // 没展开的构建设置
        XCTAssertEqual(decide(info: info(feed: "$(AHOY_UPDATE_FEED_URL)")), .off(.notConfigured))
        XCTAssertEqual(decide(info: info(key: "$(AHOY_UPDATE_PUBLIC_KEY)")), .off(.notConfigured))
        // 不是 https、没有主机、带账号
        for bad in ["http://example.com/appcast.xml", "file:///tmp/appcast.xml", "https:///appcast.xml",
                    "https:/example.com/appcast.xml", "appcast.xml", "https://user:pw@example.com/appcast.xml"] {
            XCTAssertEqual(decide(info: info(feed: bad)), .off(.notConfigured), bad)
        }
        // 公钥：不是 base64、长度不是 32 字节
        for bad in ["not base64!", Data(repeating: 7, count: 31).base64EncodedString(),
                    Data(repeating: 7, count: 64).base64EncodedString()] {
            XCTAssertEqual(decide(info: info(key: bad)), .off(.notConfigured), bad)
        }
        // 值不是字符串
        XCTAssertEqual(decide(info: [UpdateSource.feedKey: 1, UpdateSource.publicKeyKey: true]), .off(.notConfigured))
    }

    func testValuesAreTrimmed() {
        let source = UpdateSource.from(info: info(feed: " \(feed)\n", key: " \(key) "))
        XCTAssertEqual(source?.feedURL.absoluteString, feed)
        XCTAssertEqual(source?.publicKey, key)
    }

    func testLogLineSaysWhyAndNeverPrintsThePath() {
        XCTAssertEqual(UpdaterGate.logLine(decide(info: info())), "自动更新：开（github.com）")
        XCTAssertEqual(UpdaterGate.logLine(.off(.debugBuild)), "自动更新：关（Debug 构建）")
        XCTAssertEqual(UpdaterGate.logLine(.off(.repositoryMode)), "自动更新：关（仓库模式）")
        XCTAssertEqual(UpdaterGate.logLine(.off(.notConfigured)), "自动更新：关（这个包没配更新地址和公钥）")
        XCTAssertEqual(UpdaterGate.logLine(.off(.notMac)), "自动更新：关（不是 Mac）")
    }
}
