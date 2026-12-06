// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 协议版本（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §6）。常量和帧对着仓库根的
/// `protocol/version.json`（测试 bundle 按引用收了这个文件，见 project.yml；万一没收进来，按源码位置去仓库里找）。
enum ProtocolVersionVectors {
    static func load(file: StaticString = #filePath) throws -> [String: Any] {
        let bundled = Bundle(for: BundleToken.self).url(forResource: "version", withExtension: "json")
        let fromSource = URL(fileURLWithPath: "\(file)")
            .deletingLastPathComponent()        // Tests
            .deletingLastPathComponent()        // Speech2Agent
            .deletingLastPathComponent()        // apps
            .deletingLastPathComponent()        // 仓库根
            .appendingPathComponent("protocol/version.json")
        let url = try XCTUnwrap(bundled ?? (FileManager.default.fileExists(atPath: fromSource.path) ? fromSource : nil),
                                "找不到 protocol/version.json")
        let root = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        XCTAssertEqual(root["format"] as? String, "ahoy-protocol-version")
        return root
    }

    private final class BundleToken {}
}

final class ProtocolVersionTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let data = try XCTUnwrap(try frame.jsonString().data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    func testConstantsMatchSharedVector() throws {
        let root = try ProtocolVersionVectors.load()
        XCTAssertEqual(root["protocol"] as? Int, ProtocolVersion.current)
        XCTAssertEqual(root["min_server_protocol"] as? Int, ProtocolVersion.minimumServer)
        XCTAssertNotNil(root["min_client_protocol"] as? Int)
    }

    /// hello 里的 `app` 和向量里的例子一模一样。
    func testHelloAppMatchesVector() throws {
        let root = try ProtocolVersionVectors.load()
        let example = try XCTUnwrap(root["hello_app_example"] as? [String: Any])
        let app = AppVersionInfo(version: try XCTUnwrap(example["version"] as? String),
                                 build: try XCTUnwrap(example["build"] as? String),
                                 protocolVersion: try XCTUnwrap(example["protocol"] as? Int))
        XCTAssertEqual(app.protocolVersion, ProtocolVersion.current)
        let fields = try json(.hello(token: nil, deviceToken: nil, platform: "ios", app: app))
        let sent = try XCTUnwrap(fields["app"] as? [String: Any])
        XCTAssertEqual(sent as NSDictionary, example as NSDictionary)
        XCTAssertEqual(fields["type"] as? String, "hello")
    }

    /// 不给 `app` 时 hello 和以前一字不差。
    func testHelloWithoutAppUnchanged() throws {
        XCTAssertEqual(try ClientFrame.hello(token: nil, deviceToken: nil).jsonString(), #"{"type":"hello"}"#)
        XCTAssertNil(try json(.hello(token: "t", deviceToken: nil, platform: "macos"))["app"])
    }

    func testAppVersionFromInfo() {
        let info = AppVersionInfo.current(info: ["CFBundleShortVersionString": "0.1", "CFBundleVersion": "188"])
        XCTAssertEqual(info, AppVersionInfo(version: "0.1", build: "188", protocolVersion: ProtocolVersion.current))
        XCTAssertEqual(AppVersionInfo.current(info: nil), AppVersionInfo(version: "", build: "", protocolVersion: 1))
    }

    func testCapabilitiesServerDecodesVector() throws {
        let root = try ProtocolVersionVectors.load()
        let example = try XCTUnwrap(root["capabilities_server_example"] as? [String: Any])
        let frameData = try JSONSerialization.data(withJSONObject: ["type": "capabilities", "capabilities": ["mute"], "server": example])
        let frame = ServerFrame.decode(try XCTUnwrap(String(data: frameData, encoding: .utf8)))
        let expected = ServerVersionInfo(version: example["version"] as? String, build: example["build"] as? String,
                                         protocolVersion: try XCTUnwrap(example["protocol"] as? Int),
                                         minClientProtocol: try XCTUnwrap(example["min_client_protocol"] as? Int))
        XCTAssertEqual(frame, .capabilities(["mute"], server: expected))
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: expected), .compatible)
        // 向量里网关要求的最低客户端协议，本机满足。
        XCTAssertGreaterThanOrEqual(ProtocolVersion.current, expected.minClientProtocol)
        XCTAssertEqual(expected.minClientProtocol, root["min_client_protocol"] as? Int)
    }

    /// 老网关：`capabilities` 不带 `server`。
    func testCapabilitiesWithoutServer() {
        XCTAssertEqual(ServerFrame.decode(#"{"type":"capabilities","capabilities":["mute","client_asr"]}"#),
                       .capabilities(["mute", "client_asr"]))
        XCTAssertEqual(ServerFrame.decode(#"{"type":"capabilities","capabilities":[],"server":{"version":"x"}}"#),
                       .capabilities([], server: nil), "没有 protocol 字段的 server 当没报")
        XCTAssertEqual(ServerFrame.decode(#"{"type":"capabilities","capabilities":[],"server":{"protocol":2}}"#),
                       .capabilities([], server: ServerVersionInfo(version: nil, build: nil, protocolVersion: 2, minClientProtocol: 0)))
    }

    func testMismatchDecision() {
        func server(_ p: Int, minClient: Int = 0) -> ServerVersionInfo {
            ServerVersionInfo(version: "v", build: "b", protocolVersion: p, minClientProtocol: minClient)
        }
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: nil), .legacyServer)
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server(1)), .compatible)
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server(2)), .serverNewer(server: 2))
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server(0)), .serverTooOld(server: 0))
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server(2, minClient: 2)), .clientTooOld(minimum: 2))
        // 网关太老优先于其他判断。
        XCTAssertEqual(ProtocolCompatibility.evaluate(server: server(1), client: 3, minimumServer: 2), .serverTooOld(server: 1))
        XCTAssertFalse(ProtocolCompatibility.legacyServer.isBlocking)
        XCTAssertFalse(ProtocolCompatibility.compatible.isBlocking)
        XCTAssertFalse(ProtocolCompatibility.serverNewer(server: 2).isBlocking)
        XCTAssertTrue(ProtocolCompatibility.serverTooOld(server: 0).isBlocking)
        XCTAssertTrue(ProtocolCompatibility.clientTooOld(minimum: 2).isBlocking)
    }
}
