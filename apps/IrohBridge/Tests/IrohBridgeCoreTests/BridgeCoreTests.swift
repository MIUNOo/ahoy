// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import XCTest
@testable import IrohBridgeCore

final class BridgeConfigTests: XCTestCase {
    func testNoTokenRefusesToOpen() {
        // 没 token 时网关对回环地址放行；桥从回环连进去，等于把远程的人也放进来。
        XCTAssertEqual(BridgeConfig.from(env: [:]), .failure(.noToken))
        XCTAssertEqual(BridgeConfig.from(env: ["WS_AUTH_TOKEN": "  "]), .failure(.noToken))
    }

    func testDefaultsToLoopbackAndPort8092() {
        let config = try? BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t"]).get()
        XCTAssertEqual(config, BridgeConfig(gatewayHost: "127.0.0.1", gatewayPort: 8092, relayURL: nil))
    }

    func testFollowsTheGatewayPort() {
        let config = try? BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t", "WS_PORT": "18092"]).get()
        XCTAssertEqual(config?.gatewayPort, 18092)
        XCTAssertEqual(BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t", "WS_PORT": "abc"]), .failure(.badPort("abc")))
    }

    func testGatewayBoundToOneAddressIsDialedThere() {
        XCTAssertEqual(BridgeConfig.gatewayHost(wsHost: nil), "127.0.0.1")
        XCTAssertEqual(BridgeConfig.gatewayHost(wsHost: "0.0.0.0"), "127.0.0.1")
        XCTAssertEqual(BridgeConfig.gatewayHost(wsHost: "127.0.0.1"), "127.0.0.1")
        XCTAssertEqual(BridgeConfig.gatewayHost(wsHost: "::"), "127.0.0.1")
        // 网关只绑了 Tailscale 地址：127.0.0.1 上没人听，得连它。
        XCTAssertEqual(BridgeConfig.gatewayHost(wsHost: "100.101.102.103"), "100.101.102.103")
    }

    func testRelayURL() {
        let ok = try? BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t", "IROH_RELAY_URL": "https://relay.example.hk"]).get()
        XCTAssertEqual(ok?.relayURL, "https://relay.example.hk")
        let empty = try? BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t", "IROH_RELAY_URL": ""]).get()
        XCTAssertNil(empty?.relayURL)
        for bad in ["http://relay.example", "relay.example", "https://", "https://a b", "https://u:p@relay.example", "https://r.example/?x=1"] {
            XCTAssertEqual(BridgeConfig.from(env: ["WS_AUTH_TOKEN": "t", "IROH_RELAY_URL": bad]), .failure(.badRelay(bad)), bad)
        }
    }

    func testDotEnvKeepsOnlyAskedKeysAndLastWins() {
        let text = """
        # 注释
        VOLC_ACCESS_TOKEN=secret
        WS_PORT=1
        export WS_PORT="8093"
        IROH_RELAY_URL=https://r.example # 注释
        """
        let values = DotEnv.values(in: text, keys: BridgeConfig.envKeys)
        XCTAssertEqual(values, ["WS_PORT": "8093", "IROH_RELAY_URL": "https://r.example"])
    }
}

final class BridgeStatusTests: XCTestCase {
    /// 和 App 那边 `IrohRemoteTests.testParsesTheBridgeStatusFile` 用的是同一份样例：键名是两边的约定。
    func testJSONKeysAreTheContractWithTheApp() throws {
        let status = BridgeStatus(endpointID: "abc", relayURL: "", homeRelay: "https://aps1-1.relay.n0.iroh-canary.iroh.link./",
                                  online: true, directAddrs: ["192.168.1.2:5555"], updatedAt: Date(timeIntervalSince1970: 1_790_000_000),
                                  pid: 42, error: "")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: status.jsonData()) as? [String: Any])
        XCTAssertEqual(Set(object.keys), ["version", "endpoint_id", "relay_url", "home_relay", "online", "direct_addrs", "updated_at", "pid", "error"])
        XCTAssertEqual(object["endpoint_id"] as? String, "abc")
        XCTAssertEqual(object["online"] as? Bool, true)
        XCTAssertEqual(object["updated_at"] as? Int, 1_790_000_000)
        XCTAssertEqual(object["pid"] as? Int, 42)
        XCTAssertEqual(object["version"] as? Int, 1)
    }

    func testWriteIsAtomicAndCreatesThePrivateDirectory() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let url = dir.appendingPathComponent("sub/iroh-status.json")
        try BridgeStatus(endpointID: "x").write(to: url)
        XCTAssertNotNil(try? Data(contentsOf: url))
        let mode = try FileManager.default.attributesOfItem(atPath: url.deletingLastPathComponent().path)[.posixPermissions] as? Int
        XCTAssertEqual(mode, 0o700)
        try? FileManager.default.removeItem(at: dir)
    }
}
