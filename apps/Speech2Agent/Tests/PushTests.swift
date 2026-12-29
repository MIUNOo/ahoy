// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 真推送（2026-12-05，docs/2026-12-05-真推送设计.md）手机这一侧的纯逻辑：帧、负载、ring id、
/// 配对指纹、环境判断、两张决策表、中继登记的请求和回答。
///
/// 和中继 / 网关对得上的那部分拿 `relay/testvectors/v1.json` 当参照（测试 bundle 按引用收了这个文件，
/// 见 project.yml；万一没收进来，按源码位置去仓库里找）。

// MARK: - 测试向量

enum RelayVectors {
    static func load(file: StaticString = #filePath) throws -> [String: Any] {
        let bundled = Bundle(for: BundleToken.self).url(forResource: "v1", withExtension: "json")
        let fromSource = URL(fileURLWithPath: "\(file)")
            .deletingLastPathComponent()        // Tests
            .deletingLastPathComponent()        // Speech2Agent
            .deletingLastPathComponent()        // apps
            .deletingLastPathComponent()        // 仓库根
            .appendingPathComponent("relay/testvectors/v1.json")
        let url = try XCTUnwrap(bundled ?? (FileManager.default.fileExists(atPath: fromSource.path) ? fromSource : nil),
                                "找不到 relay/testvectors/v1.json")
        let root = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        XCTAssertEqual(root["format"] as? String, "ahoy-relay-testvectors")
        XCTAssertEqual(root["version"] as? Int, 1)
        return root
    }

    private final class BundleToken {}
}

// MARK: - 帧

final class PushClientFrameTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let data = try XCTUnwrap(try frame.jsonString().data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    /// 老路子一字不差：不给 deviceID / presence 时 hello 和以前完全一样。
    func testHelloWithoutPushFieldsIsByteIdentical() throws {
        XCTAssertEqual(try ClientFrame.hello(token: nil, deviceToken: nil).jsonString(), #"{"type":"hello"}"#)
        XCTAssertEqual(
            try ClientFrame.hello(token: "tk", deviceToken: nil, openReport: "t-1", platform: "ios", asr: "client",
                                  tts: "client", lang: "en").jsonString(),
            #"{"asr":"client","lang":"en","open_report":{"task_id":"t-1"},"platform":"ios","token":"tk","tts":"client","type":"hello"}"#)
        XCTAssertEqual(try ClientFrame.hello(token: nil, deviceToken: nil, deviceID: "").jsonString(), #"{"type":"hello"}"#)
    }

    func testHelloCarriesDeviceIDAndPresence() throws {
        let fields = try json(.hello(token: nil, deviceToken: nil, platform: "ios",
                                     deviceID: "8F0C2A4E-1B2C-4D5E-9F00-112233445566",
                                     presence: PushPresence(fg: false, keep: true)))
        XCTAssertEqual(fields["device_id"] as? String, "8F0C2A4E-1B2C-4D5E-9F00-112233445566")
        let presence = try XCTUnwrap(fields["presence"] as? [String: Any])
        XCTAssertEqual(presence["fg"] as? Bool, false)
        XCTAssertEqual(presence["keep"] as? Bool, true)
        XCTAssertEqual(presence.count, 2)
        XCTAssertNil(fields["device_token"], "device_token 照旧不用")
    }

    func testPresenceFrame() throws {
        XCTAssertEqual(try ClientFrame.presence(PushPresence(fg: true, keep: false)).jsonString(),
                       #"{"fg":true,"keep":false,"type":"presence"}"#)
    }

    func testPresenceKeepRule() {
        XCTAssertEqual(PushPresence.make(sceneActive: true, dutyEffective: false, inCall: false, callKitCallActive: false),
                       PushPresence(fg: true, keep: false))
        for (duty, call, callKit) in [(true, false, false), (false, true, false), (false, false, true)] {
            XCTAssertTrue(PushPresence.make(sceneActive: false, dutyEffective: duty, inCall: call, callKitCallActive: callKit).keep)
        }
        XCTAssertEqual(PushPresence.make(sceneActive: false, dutyEffective: false, inCall: false, callKitCallActive: false),
                       PushPresence(fg: false, keep: false))
    }

    /// 字段名和网关 `push.parse_register` 读的一致：relay / env / mode / alert_ok / handles[{kind, handle, secret}] / app。
    func testPushRegisterFrame() throws {
        let reg = PushRegistration(
            relay: "https://relay.example.com", env: .production, mode: .ring, alertOK: true,
            handles: [PushHandleCredential(kind: .voip, handle: "h1.k2.VOIP", secret: "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"),
                      PushHandleCredential(kind: .alert, handle: "h1.k2.ALERT", secret: "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8")],
            app: "1.0 (183)")
        let fields = try json(.pushRegister(reg))
        XCTAssertEqual(fields["type"] as? String, "push_register")
        XCTAssertEqual(fields["relay"] as? String, "https://relay.example.com")
        XCTAssertEqual(fields["env"] as? String, "production")
        XCTAssertEqual(fields["mode"] as? String, "ring")
        XCTAssertEqual(fields["alert_ok"] as? Bool, true)
        XCTAssertEqual(fields["app"] as? String, "1.0 (183)")
        let handles = try XCTUnwrap(fields["handles"] as? [[String: String]])
        XCTAssertEqual(handles, [
            ["kind": "voip", "handle": "h1.k2.VOIP", "secret": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"],
            ["kind": "alert", "handle": "h1.k2.ALERT", "secret": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"],
        ])
        // 斜杠不转义：网关按 URL 解析 relay。
        XCTAssertTrue(try ClientFrame.pushRegister(reg).jsonString().contains("https://relay.example.com"))
        // 日志里只有帧种类。
        XCTAssertEqual(ClientFrame.pushRegister(reg).kindForLog, "push_register")
    }

    func testPushRegisterCarriesStaleFingerprints() throws {
        var reg = PushRegistration(relay: "https://r.example", env: .sandbox, mode: .ring, alertOK: true, handles: [])
        XCTAssertNil(try json(.pushRegister(reg))["stale_g"], "没有就不带")
        reg.staleFingerprints = ["dnwXRJy81VT"]
        XCTAssertEqual(try json(.pushRegister(reg))["stale_g"] as? [String], ["dnwXRJy81VT"])

        var list = StaleFingerprints.adding(nil, to: [])
        list = StaleFingerprints.adding("short", to: list)
        XCTAssertEqual(list, [])
        for i in 0..<20 { list = StaleFingerprints.adding(String(format: "g%010d", i), to: list) }
        XCTAssertEqual(list.count, StaleFingerprints.maxCount)
        XCTAssertEqual(StaleFingerprints.adding(list[0], to: list), list, "不重复记")
    }

    func testPushRegisterWithoutHandlesOrApp() throws {
        let reg = PushRegistration(relay: "https://r.example", env: .sandbox, mode: .off, alertOK: false, handles: [])
        XCTAssertEqual(try ClientFrame.pushRegister(reg).jsonString(),
                       #"{"alert_ok":false,"env":"sandbox","handles":[],"mode":"off","relay":"https://r.example","type":"push_register"}"#)
    }

    func testOtherPushFrames() throws {
        XCTAssertEqual(try ClientFrame.pushUnregister.jsonString(), #"{"type":"push_unregister"}"#)
        XCTAssertEqual(try ClientFrame.ringing(taskID: "task-42", ringID: "task-42.a1b2c3").jsonString(),
                       #"{"ring_id":"task-42.a1b2c3","task_id":"task-42","type":"ringing"}"#)
        XCTAssertEqual(try ClientFrame.pushTest(what: .notice).jsonString(), #"{"type":"push_test","what":"notice"}"#)
        XCTAssertEqual(try ClientFrame.pushTest(what: .call).jsonString(), #"{"type":"push_test","what":"call"}"#)
    }
}

final class PushServerFrameTests: XCTestCase {
    func testPushStateActive() {
        guard case .pushState(let state) = ServerFrame.decode(#"{"type":"push_state","status":"active","kinds":["voip","alert"]}"#) else {
            return XCTFail()
        }
        XCTAssertEqual(state, PushState(status: .active, kinds: [.voip, .alert]))
    }

    func testPushStateStatusesAndReason() {
        let table: [(String, PushState.Status)] = [
            ("reregister", .reregister), ("disabled", .disabled), ("relay_refused", .relayRefused),
            ("something_new", .unknown("something_new")),
        ]
        for (wire, status) in table {
            let text = #"{"type":"push_state","status":"\#(wire)","kinds":[],"reason":"host_not_allowed"}"#
            guard case .pushState(let state) = ServerFrame.decode(text) else { return XCTFail(wire) }
            XCTAssertEqual(state.status, status, wire)
            XCTAssertEqual(state.reason, "host_not_allowed")
            XCTAssertEqual(state.kinds, [])
        }
    }

    /// 更新的网关可能多报一种 handle、少给字段：认不出的丢掉，缺的按空。
    func testPushStateTolerance() {
        guard case .pushState(let state) = ServerFrame.decode(#"{"type":"push_state","status":"active","kinds":["voip","sms",3],"extra":1}"#) else {
            return XCTFail()
        }
        XCTAssertEqual(state.kinds, [.voip])
        XCTAssertNil(state.reason)
        guard case .pushState(let bare) = ServerFrame.decode(#"{"type":"push_state"}"#) else { return XCTFail() }
        XCTAssertEqual(bare.status, .unknown(""))
        XCTAssertEqual(bare.kinds, [])
    }

    func testPushTestReply() {
        guard case .pushTest(let ok) = ServerFrame.decode(#"{"type":"push_test","what":"notice","ok":true}"#) else { return XCTFail() }
        XCTAssertEqual(ok, PushTestResult(what: "notice", ok: true))
        guard case .pushTest(let bad) = ServerFrame.decode(#"{"type":"push_test","what":"","ok":false,"code":"too_soon"}"#) else { return XCTFail() }
        XCTAssertEqual(bad, PushTestResult(what: "", ok: false, code: "too_soon"))
    }

    func testReportCarriesRingID() {
        guard case .report(let report) = ServerFrame.decode(
            #"{"type":"report","session_id":"s","task_id":"task-42","text":"好了","kind":"done","ring_id":"task-42.a1b2c3"}"#
        ) else { return XCTFail() }
        XCTAssertEqual(report.ringID, "task-42.a1b2c3")
        XCTAssertEqual(report.taskID, "task-42")
    }

    /// 老网关不带 ring_id：nil，其余照旧。空串 / 超长当没有。
    func testReportWithoutRingIDIsUnchanged() {
        guard case .report(let report) = ServerFrame.decode(#"{"type":"report","session_id":"s","task_id":"t","text":"x","kind":"done"}"#) else {
            return XCTFail()
        }
        XCTAssertNil(report.ringID)
        XCTAssertEqual(report, IncomingReport(sessionID: "s", taskID: "t", text: "x", kind: "done"))
        guard case .report(let empty) = ServerFrame.decode(#"{"type":"report","task_id":"t","ring_id":""}"#) else { return XCTFail() }
        XCTAssertNil(empty.ringID)
        let long = String(repeating: "r", count: 161)
        guard case .report(let tooLong) = ServerFrame.decode(#"{"type":"report","task_id":"t","ring_id":"\#(long)"}"#) else { return XCTFail() }
        XCTAssertNil(tooLong.ringID)
    }

    func testReportTakenStale() {
        guard case .reportTaken(let taskID, let reason, nil) = ServerFrame.decode(#"{"type":"report_taken","task_id":"t","reason":"stale"}"#) else {
            return XCTFail()
        }
        XCTAssertEqual(taskID, "t")
        XCTAssertEqual(reason, ReportTakenReason.stale)
    }

    func testCapability() {
        XCTAssertTrue(PushCapability.supported(["client_asr", "push_v1"]))
        XCTAssertFalse(PushCapability.supported(["client_asr", "push_v2"]))
    }
}

// MARK: - 设备 id

final class DeviceIdentityTests: XCTestCase {
    func testGeneratedIDsSatisfyTheGatewayRegex() throws {
        let regex = try NSRegularExpression(pattern: "^[A-Za-z0-9-]{8,64}$")
        for _ in 0..<50 {
            let id = DeviceIdentity.generate()
            XCTAssertTrue(DeviceIdentity.isValid(id), id)
            XCTAssertEqual(regex.numberOfMatches(in: id, range: NSRange(id.startIndex..., in: id)), 1, id)
        }
        XCTAssertNotEqual(DeviceIdentity.generate(), DeviceIdentity.generate())
    }

    /// 和网关 test_push_ws.py 的坏例子一致。
    func testValidation() {
        XCTAssertTrue(DeviceIdentity.isValid("8F0C2A4E-1B2C-4D5E-9F00-112233445566"))
        XCTAssertTrue(DeviceIdentity.isValid("abcdefgh"))
        XCTAssertTrue(DeviceIdentity.isValid(String(repeating: "x", count: 64)))
        for bad in ["short", String(repeating: "x", count: 65), "has space-1234", "ünicode-12345", "under_score1", ""] {
            XCTAssertFalse(DeviceIdentity.isValid(bad), bad)
        }
    }

    func testLoadOrCreatePersistsAndReplacesGarbage() throws {
        let suite = "PushTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let secrets = MemorySecretStore()
        let first = DeviceIdentity.loadOrCreate(in: defaults, secrets: secrets, make: { "AAAAAAAA-1111" })
        XCTAssertEqual(first, "AAAAAAAA-1111")
        XCTAssertEqual(DeviceIdentity.loadOrCreate(in: defaults, secrets: secrets, make: { "BBBBBBBB-2222" }), "AAAAAAAA-1111", "存过就一直用它")
        defaults.removePersistentDomain(forName: suite)
        XCTAssertEqual(DeviceIdentity.loadOrCreate(in: defaults, secrets: secrets, make: { "BBBBBBBB-2222" }), "AAAAAAAA-1111",
                       "卸载重装：UserDefaults 没了，钥匙串还在，还是同一个 id")
        XCTAssertEqual(defaults.string(forKey: DeviceIdentity.defaultsKey), "AAAAAAAA-1111")
        defaults.set("bad id!", forKey: DeviceIdentity.defaultsKey)
        XCTAssertEqual(DeviceIdentity.loadOrCreate(in: defaults, secrets: MemorySecretStore(), make: { "CCCCCCCC-3333" }), "CCCCCCCC-3333")
    }

    func testTheOldDefaultsIDMovesIntoTheKeychain() throws {
        let suite = "PushTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set("OLD-DEVICE-ID", forKey: DeviceIdentity.defaultsKey)
        let secrets = MemorySecretStore()
        XCTAssertEqual(DeviceIdentity.loadOrCreate(in: defaults, secrets: secrets), "OLD-DEVICE-ID")
        XCTAssertEqual(secrets.read(DeviceIdentity.keychainAccount), "OLD-DEVICE-ID")
    }
}

// MARK: - 负载

final class PushPayloadTests: XCTestCase {
    /// 中继真发给 APNs 的每一个 body（向量文件的 payloads）都解得开，解出来的和 request_body 里的 data 一致。
    func testParsesEveryRelayPayloadVector() throws {
        let root = try RelayVectors.load()
        let payloads = try XCTUnwrap(root["payloads"] as? [[String: Any]])
        var checked = 0
        for vector in payloads {
            let name = vector["name"] as? String ?? "?"
            let expect = try XCTUnwrap(vector["expect"] as? [String: Any])
            guard expect["status"] as? Int == 200 else { continue }
            let apns = try XCTUnwrap(expect["apns"] as? [String: Any])
            let body = try XCTUnwrap((apns["body"] as? String)?.data(using: .utf8))
            let headers = try XCTUnwrap(apns["headers"] as? [String: String])
            let request = try XCTUnwrap(JSONSerialization.jsonObject(
                with: XCTUnwrap((vector["request_body"] as? String)?.data(using: .utf8))) as? [String: Any])
            let data = request["data"] as? [String: Any] ?? [:]

            let payload = try XCTUnwrap(S2APayload.parse(json: body), name)
            XCTAssertEqual(payload.ts, vector["now"] as? Int, name)
            XCTAssertEqual(payload.taskID, data["t"] as? String, name)
            XCTAssertEqual(payload.ringID, data["r"] as? String, name)
            XCTAssertEqual(payload.g, data["g"] as? String, name)
            switch request["kind"] as? String {
            case "ring": XCTAssertEqual(payload.kind, .ring, name)
            case "notice": XCTAssertEqual(payload.kind, .notice(reason: try XCTUnwrap(request["reason"] as? String)), name)
            default: XCTFail(name)
            }

            let dict = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [AnyHashable: Any])
            let voip = VoipPush.parse(dict)
            if headers["apns-push-type"] == "voip" {
                XCTAssertEqual(voip, .ring(VoipPush.Ring(taskID: "task-42", ringID: "task-42.a1b2c3",
                                                        g: data["g"] as? String, ts: 1_733_390_000)), name)
            } else if payload.kind != .ring {
                XCTAssertEqual(voip, .invalid(reason: "not_ring"), name)
            }
            checked += 1
        }
        XCTAssertGreaterThanOrEqual(checked, 8)
    }

    func testVoipRingSample() {
        let dict: [AnyHashable: Any] = ["s2a": ["v": 1, "k": "ring", "ts": 1_733_390_000,
                                                "d": ["t": "task-42", "r": "task-42.a1b2c3", "g": "dnwXRJy81VT"]]]
        XCTAssertEqual(VoipPush.parse(dict), .ring(.init(taskID: "task-42", ringID: "task-42.a1b2c3", g: "dnwXRJy81VT", ts: 1_733_390_000)))
    }

    /// 一个都不能崩，一个都不能猜。
    func testMalformedPayloadsAreRejected() {
        let table: [(String, [AnyHashable: Any], String)] = [
            ("空", [:], "no_s2a_v1"),
            ("s2a 不是字典", ["s2a": "x"], "no_s2a_v1"),
            ("版本 2", ["s2a": ["v": 2, "k": "ring", "ts": 1, "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("版本是字符串", ["s2a": ["v": "1", "k": "ring", "ts": 1, "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("版本是布尔", ["s2a": ["v": true, "k": "ring", "ts": 1, "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("没有 ts", ["s2a": ["v": 1, "k": "ring", "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("ts 是小数", ["s2a": ["v": 1, "k": "ring", "ts": 1.5, "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("不认识的 k", ["s2a": ["v": 1, "k": "hangup", "ts": 1, "d": ["t": "a", "r": "b"]]], "no_s2a_v1"),
            ("notice 没 reason", ["s2a": ["v": 1, "k": "notice", "ts": 1]], "no_s2a_v1"),
            ("d 不是字典", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": [1, 2]]], "no_s2a_v1"),
            ("notice 不响", ["s2a": ["v": 1, "k": "notice", "reason": "done", "ts": 1, "d": ["t": "a"]]], "not_ring"),
            ("没 task", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": ["r": "b"]]], "no_task"),
            ("task 是数字", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": ["t": 7, "r": "b"]]], "no_task"),
            ("空 d", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": [String: Any]()]], "no_task"),
            ("没 ring id", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": ["t": "a"]]], "no_ring_id"),
            ("ring id 太长", ["s2a": ["v": 1, "k": "ring", "ts": 1, "d": ["t": "a", "r": String(repeating: "r", count: 161)]]], "no_ring_id"),
        ]
        for (name, dict, reason) in table {
            XCTAssertEqual(VoipPush.parse(dict), .invalid(reason: reason), name)
        }
    }

    /// 多出来的键（中继 v1 里将来的 `d.x`、更新的字段）不影响。
    func testExtraKeysAreIgnored() {
        let dict: [AnyHashable: Any] = ["aps": ["alert": "x"], "s2a": ["v": 1, "k": "ring", "ts": 5, "new": true,
                                                                    "d": ["t": "a", "r": "a.1", "n": 3, "x": "blob"]]]
        XCTAssertEqual(VoipPush.parse(dict), .ring(.init(taskID: "a", ringID: "a.1", g: nil, ts: 5)))
    }

    func testTaskIDFromNotificationUserInfo() {
        XCTAssertEqual(S2APayload.taskID(fromUserInfo: ["task_id": "bark-1"]), "bark-1", "老通知的键优先")
        XCTAssertEqual(S2APayload.taskID(fromUserInfo: ["s2a": ["v": 1, "k": "notice", "reason": "missed", "ts": 1, "d": ["t": "t-9"]]]), "t-9")
        XCTAssertNil(S2APayload.taskID(fromUserInfo: ["s2a": ["v": 1, "k": "notice", "reason": "test", "ts": 1, "d": [String: Any]()]]))
        XCTAssertNil(S2APayload.taskID(fromUserInfo: [:]))
    }
}

// MARK: - ring id / 指纹

final class RingIDTests: XCTestCase {
    /// 固定值（Python 照同一算法算的）：哪天换了算法，WS 铃和推送铃就会变成两通，这里先红。
    func testCallUUIDIsDeterministicAndPinned() {
        XCTAssertEqual(RingID.callUUID("task-42.a1b2c3").uuidString, "C3CF2AB1-E673-58BF-B38A-49D00DC0F4D5")
        XCTAssertEqual(RingID.callUUID("t.000000").uuidString, "AFEA6568-6CB7-5DD1-914C-2524944AD889")
        XCTAssertEqual(RingID.callUUID("task-42.a1b2c3"), RingID.callUUID("task-42.a1b2c3"))
        XCTAssertNotEqual(RingID.callUUID("task-42.a1b2c3"), RingID.callUUID("task-42.a1b2c4"))
    }

    func testCallUUIDHasVersion5AndRFCVariant() {
        for id in ["a", "task-42.a1b2c3", String(repeating: "z", count: 160), "任务.abcdef"] {
            let u = RingID.callUUID(id).uuid
            XCTAssertEqual(u.6 >> 4, 5, id)
            XCTAssertEqual(u.8 >> 6, 0b10, id)
        }
    }

    /// 向量文件里每个 handle 的 secret → g，和中继 / 网关算的一样。
    func testPairingFingerprintMatchesVectors() throws {
        let handles = try XCTUnwrap(RelayVectors.load()["handles"] as? [[String: Any]])
        XCTAssertEqual(handles.count, 4)
        for h in handles {
            let secret = try XCTUnwrap(h["secret"] as? String)
            XCTAssertEqual(PairingFingerprint.g(secret: secret), h["g"] as? String, h["name"] as? String ?? "")
        }
    }

    func testPairingFingerprintRejectsGarbage() {
        XCTAssertNil(PairingFingerprint.g(secret: ""))
        XCTAssertNil(PairingFingerprint.g(secret: "abc"), "太短")
        XCTAssertNil(PairingFingerprint.g(secret: "h28UdARxbs1uB/B0QRWh2BuWKulPn21kdjFbLGld+tQ"), "标准字母表不认")
        XCTAssertNil(PairingFingerprint.g(secret: "空的空的空的空的空的空的空的空的空的空的"))
    }

    func testBase64URLRoundTrip() throws {
        let bytes = Data((0..<64).map { UInt8(($0 * 37) & 0xFF) })
        let text = Base64URL.encode(bytes)
        XCTAssertFalse(text.contains("=") || text.contains("+") || text.contains("/"))
        XCTAssertEqual(Base64URL.decode(text), bytes)
        XCTAssertEqual(try XCTUnwrap(Base64URL.decode("h28UdARxbs1uB_B0QRWh2BuWKulPn21kdjFbLGld-tQ")).count, 32)
    }
}

// MARK: - 环境

final class ApsEnvironmentTests: XCTestCase {
    /// 拼一个像 `embedded.mobileprovision` 的东西：CMS 外壳的二进制 + 原样一段 XML plist + 签名尾巴。
    private func profile(aps: String?, extra: String = "") -> Data {
        var entitlements = "<key>application-identifier</key><string>TEAM.io.github.miunoo.ahoy</string>"
        if let aps { entitlements += "<key>aps-environment</key><string>\(aps)</string>" }
        let xml = """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0"><dict>
        <key>AppIDName</key><string>Ahoy</string>
        <key>Entitlements</key><dict>\(entitlements)</dict>\(extra)
        </dict></plist>
        """
        var data = Data([0x30, 0x80, 0x06, 0x09, 0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07, 0x02, 0xA0, 0x80, 0x00, 0xFF])
        data.append(Data(xml.utf8))
        data.append(Data([0x00, 0x00, 0xA0, 0x82, 0x0B, 0x3C, 0x30, 0x82, 0x04, 0x31]))
        return data
    }

    func testDetectionTable() {
        let table: [(String, Data?, Bool, ApsEnvironment, ApsEnvironment.Detection.Basis)] = [
            ("development", profile(aps: "development"), false, .sandbox, .entitlement("development")),
            ("production", profile(aps: "production"), false, .production, .entitlement("production")),
            ("没有文件（App Store）", nil, false, .production, .noProfile),
            ("模拟器", nil, true, .sandbox, .simulator),
            ("模拟器也不看文件", profile(aps: "production"), true, .sandbox, .simulator),
            ("没有 aps-environment", profile(aps: nil), false, .production, .noApsEntitlement),
            ("认不出的值", profile(aps: "staging"), false, .production, .entitlement("staging")),
            ("垃圾", Data((0..<512).map { UInt8($0 % 251) }), false, .production, .unreadableProfile),
            ("空文件", Data(), false, .production, .unreadableProfile),
            ("plist 截断", Data("<?xml version=\"1.0\"?><plist><dict><key>Entitlements".utf8), false, .production, .unreadableProfile),
            ("plist 坏了", Data("<?xml version=\"1.0\"?><plist><dict><key>x</dict></plist>".utf8), false, .production, .unreadableProfile),
        ]
        for (name, data, sim, env, basis) in table {
            let d = ApsEnvironment.inspect(provisionData: data, isSimulator: sim)
            XCTAssertEqual(d.environment, env, name)
            XCTAssertEqual(d.basis, basis, name)
            XCTAssertEqual(ApsEnvironment.detect(provisionData: data, isSimulator: sim), env, name)
            XCTAssertFalse(d.logText.isEmpty)
        }
    }

    /// 描述文件后面还有别的 `</plist>`（证书里不会有，但别取到最后一个）。
    func testTakesTheFirstPlist() {
        var data = profile(aps: "development")
        data.append(Data("</plist>garbage</plist>".utf8))
        XCTAssertEqual(ApsEnvironment.detect(provisionData: data), .sandbox)
    }

    func testWireValues() {
        XCTAssertEqual(ApsEnvironment.sandbox.rawValue, "sandbox")
        XCTAssertEqual(ApsEnvironment.production.rawValue, "production")
    }
}

// MARK: - 登记决策表

final class PushRegistrationPolicyTests: XCTestCase {
    private func inputs(push: Bool = true, relay: Bool = true, callKit: Bool = true,
                        mode: PushCallbackMode = .ring, notify: Bool = true) -> PushRegistrationPolicy.Inputs {
        .init(buildHasPush: push, relayConfigured: relay, systemCallEnabled: callKit, mode: mode, notificationsAuthorized: notify)
    }

    func testSystemRegistrationTable() {
        typealias R = PushRegistrationPolicy.SystemRegistration
        let table: [(String, PushRegistrationPolicy.Inputs, R)] = [
            ("免费包", inputs(push: false), .none),
            ("没中继", inputs(relay: false), .none),
            ("关了", inputs(mode: .off), .none),
            ("来电 + CallKit", inputs(), R(voip: true, alert: true)),
            ("来电 + 报不了系统来电", inputs(callKit: false), R(voip: false, alert: true)),
            ("只通知", inputs(mode: .notify), R(voip: false, alert: true)),
            ("只通知 + 没通知权限（alert 照登记，不弹框）", inputs(mode: .notify, notify: false), R(voip: false, alert: true)),
            ("来电 + 没通知权限", inputs(notify: false), R(voip: true, alert: true)),
            ("免费包什么模式都不登记", inputs(push: false, mode: .notify), .none),
        ]
        for (name, input, expected) in table {
            XCTAssertEqual(PushRegistrationPolicy.system(input), expected, name)
        }
        XCTAssertEqual(R(voip: true, alert: true).kinds, [.voip, .alert])
        XCTAssertEqual(R.none.kinds, [])
    }

    func testGatewayActionTable() {
        typealias A = PushRegistrationPolicy.GatewayAction
        let both: Set<PushHandleKind> = [.voip, .alert]
        let table: [(String, PushRegistrationPolicy.Inputs, Bool, Set<PushHandleKind>, Bool, A)] = [
            ("老网关：什么都不发", inputs(), false, both, true, .none),
            ("正常", inputs(), true, both, false, .register(mode: .ring, alertOK: true, kinds: [.voip, .alert])),
            ("只拿到 alert", inputs(), true, [.alert], false, .register(mode: .ring, alertOK: true, kinds: [.alert])),
            ("CallKit 关了：不带 voip，mode 仍是 ring", inputs(callKit: false), true, both, true,
             .register(mode: .ring, alertOK: true, kinds: [.alert])),
            ("只通知：不带 voip", inputs(mode: .notify, notify: false), true, both, false,
             .register(mode: .notify, alertOK: false, kinds: [.alert])),
            ("关了、登记过：撤销", inputs(mode: .off), true, both, true, .unregister),
            ("关了、没登记过：不发", inputs(mode: .off), true, both, false, .none),
            ("中继还没登记上", inputs(), true, [], false, .none),
            ("中继没登记上、网关上有老记录：撤销", inputs(), true, [], true, .unregister),
            ("CallKit 关了且只有 voip handle", inputs(callKit: false), true, [.voip], true, .unregister),
            ("免费包", inputs(push: false), true, both, false, .none),
        ]
        for (name, input, supports, held, registered, expected) in table {
            XCTAssertEqual(PushRegistrationPolicy.gateway(input, gatewaySupportsPush: supports, heldKinds: held,
                                                          registeredWithGateway: registered), expected, name)
        }
    }

    func testAvailabilityTable() {
        typealias V = PushRegistrationPolicy.Availability
        let both: Set<PushHandleKind> = [.voip, .alert]
        let table: [(String, PushRegistrationPolicy.Inputs, Bool, PushState.Status?, Set<PushHandleKind>, V)] = [
            ("免费包", inputs(push: false), true, nil, both, .notInBuild),
            ("没中继", inputs(relay: false), true, nil, both, .noRelay),
            ("关了", inputs(mode: .off), true, nil, both, .off),
            ("老网关", inputs(), false, nil, both, .gatewayTooOld),
            ("网关关了推送", inputs(), true, .disabled, both, .gatewayRefused(.disabled)),
            ("网关不认中继", inputs(), true, .relayRefused, both, .gatewayRefused(.relayRefused)),
            ("来电", inputs(), true, .active, both, .ringsAsCall),
            ("来电，还没收到 push_state", inputs(), true, nil, both, .ringsAsCall),
            ("来电，reregister 中照旧", inputs(), true, .reregister, both, .ringsAsCall),
            ("CallKit 不能用：通知响铃", inputs(callKit: false), true, .active, both, .ringsAsNotification),
            ("CallKit 不能用 + 没通知权限", inputs(callKit: false, notify: false), true, .active, both, .needsNotificationPermission),
            ("来电但 voip 没拿到：退到通知", inputs(), true, .active, [.alert], .ringsAsNotification),
            ("一个 handle 都没有", inputs(), true, .active, [], .relayUnavailable),
            ("只通知", inputs(mode: .notify), true, .active, both, .notifyOnly),
            ("只通知 + 没权限", inputs(mode: .notify, notify: false), true, .active, both, .needsNotificationPermission),
            ("只通知但没有 alert handle", inputs(mode: .notify), true, .active, [.voip], .relayUnavailable),
        ]
        for (name, input, supports, state, held, expected) in table {
            XCTAssertEqual(PushRegistrationPolicy.availability(input, gatewaySupportsPush: supports, gatewayState: state,
                                                               heldKinds: held), expected, name)
        }
    }
}

// MARK: - VoIP 推送决策表

final class VoipPushDecisionTests: XCTestCase {
    private let now = 1_733_390_000
    private let fallback = UUID(uuidString: "00000000-0000-4000-8000-000000000001")!
    private let ringUUID = RingID.callUUID("task-42.a1b2c3")

    private func ring(g: String? = "dnwXRJy81VT", ts: Int? = nil) -> VoipPush {
        .ring(.init(taskID: "task-42", ringID: "task-42.a1b2c3", g: g, ts: ts ?? now))
    }

    private func decide(_ push: VoipPush, gate: Bool = true, existing: Set<UUID> = [], other: Bool = false,
                        known: Set<String> = ["dnwXRJy81VT", "ZmkX4f_SYli"], at: Int? = nil) -> VoipPushDecision.Outcome {
        VoipPushDecision.decide(push, gateEnabled: gate, existingCallUUIDs: existing, otherCallActive: other,
                                knownFingerprints: known, now: at ?? now, fallbackUUID: fallback)
    }

    func testDecisionTable() {
        typealias A = VoipPushDecision.Action
        guard case .ring(let r) = ring() else { return XCTFail() }
        let table: [(String, VoipPushDecision.Outcome, UUID, A)] = [
            ("正常", decide(ring()), ringUUID, .ring(r, alongsideOtherCall: false)),
            ("另一通在打：照报", decide(ring(), other: true), ringUUID, .ring(r, alongsideOtherCall: true)),
            ("解不开：随机 UUID，报完就挂", decide(.invalid(reason: "no_task")), fallback,
             .reportAndEnd(.invalid("no_task"), postLocalAlert: false)),
            ("老 Mac 的 g", decide(ring(g: "AAAAAAAAAAA")), fallback, .reportAndEnd(.staleMac, postLocalAlert: false)),
            ("没带 g、手机知道自己的指纹", decide(ring(g: nil)), fallback, .reportAndEnd(.staleMac, postLocalAlert: false)),
            ("手机不知道指纹（没解锁过）：不核对", decide(ring(g: "AAAAAAAAAAA"), known: []), ringUUID, .ring(r.with(g: "AAAAAAAAAAA"), alongsideOtherCall: false)),
            ("alert handle 的指纹也认", decide(ring(g: "ZmkX4f_SYli")), ringUUID, .ring(r.with(g: "ZmkX4f_SYli"), alongsideOtherCall: false)),
            ("在路上 91 秒", decide(ring(ts: now - 91)), fallback, .reportAndEnd(.expired, postLocalAlert: false)),
            ("在路上 90 秒还响", decide(ring(ts: now - 90)), ringUUID, .ring(r.with(ts: now - 90), alongsideOtherCall: false)),
            ("中继时钟快一点也响", decide(ring(ts: now + 30)), ringUUID, .ring(r.with(ts: now + 30), alongsideOtherCall: false)),
            ("CallKit 本该关着", decide(ring(), gate: false), fallback, .reportAndEnd(.systemCallOff, postLocalAlert: true)),
            ("同一轮已经在响（WS 铃）", decide(ring(), existing: [ringUUID]), ringUUID, .reportDuplicate),
            ("重复优先于过期：不能把正在响的那通掐掉", decide(ring(ts: now - 500), existing: [ringUUID]), ringUUID, .reportDuplicate),
            ("重复优先于 g 对不上", decide(ring(g: "AAAAAAAAAAA"), existing: [ringUUID]), ringUUID, .reportDuplicate),
            ("别的通话的 UUID 不算重复", decide(ring(), existing: [fallback]), ringUUID, .ring(r, alongsideOtherCall: false)),
        ]
        for (name, outcome, uuid, action) in table {
            XCTAssertEqual(outcome.callUUID, uuid, name)
            XCTAssertEqual(outcome.action, action, name)
        }
    }

    /// 铁律：没有哪一格是「不报来电」——每个结果都带一个要报的 UUID。
    func testEveryOutcomeReportsACall() {
        let pushes: [VoipPush] = [ring(), ring(g: nil), ring(ts: 0), .invalid(reason: "x")]
        for push in pushes {
            for gate in [true, false] {
                for existing in [Set<UUID>(), [ringUUID]] {
                    for known in [Set<String>(), ["dnwXRJy81VT"]] {
                        let outcome = decide(push, gate: gate, existing: existing, known: known)
                        if case .reportAndEnd = outcome.action {
                            XCTAssertEqual(outcome.callUUID, fallback, "报完就结束的绝不用这一轮的 UUID")
                        } else {
                            XCTAssertEqual(outcome.callUUID, ringUUID, "同一轮永远是同一个 UUID")
                        }
                    }
                }
            }
        }
    }

    /// 重装过的手机一轮收到两条：老记录的（`g` 不认识）和真的。谁先到都一样：真的那通在响、没人结束它。
    func testAStalePushOfTheSameRoundNeverTouchesTheRealRing() {
        let real = ring(), stale = ring(g: "AAAAAAAAAAA")
        for order in [[real, stale], [stale, real], [stale, real, stale], [stale, stale, real]] {
            var ringing = Set<UUID>(), ended = Set<UUID>()
            for push in order {
                let outcome = VoipPushDecision.decide(
                    push, gateEnabled: true, existingCallUUIDs: ringing, otherCallActive: false,
                    knownFingerprints: ["dnwXRJy81VT"], now: now, fallbackUUID: UUID())
                switch outcome.action {
                // 记进表里是报的那一刻，不等系统回话：第一条还没报完时第二条到了也走这里。
                case .ring: ringing.insert(outcome.callUUID)
                case .reportAndEnd: ended.insert(outcome.callUUID)
                case .reportDuplicate: XCTAssertTrue(ringing.contains(outcome.callUUID))
                }
            }
            XCTAssertEqual(ringing, [ringUUID])
            XCTAssertFalse(ended.contains(ringUUID))
        }
    }

    /// 老记录那通先占了唯一的位子，真的那通报不上：等一会儿再报，有上限。
    func testTheRealRingIsRetriedOnlyRightAfterAThrowawayCall() {
        XCTAssertNil(VoipPushDecision.retryDelay(attempt: 1, sinceThrowaway: nil), "勿扰之类：没有占位的，不重试")
        XCTAssertNil(VoipPushDecision.retryDelay(attempt: 1, sinceThrowaway: 6))
        let delays = (1...6).compactMap { VoipPushDecision.retryDelay(attempt: $0, sinceThrowaway: 0.3) }
        XCTAssertEqual(delays.count, 4)
        XCTAssertLessThan(delays.reduce(0, +), 5, "PushKit 那条队列最多堵 10 秒")
    }
}

private extension VoipPush.Ring {
    func with(g: String? = nil, ts: Int? = nil) -> VoipPush.Ring {
        var copy = self
        if let g { copy.g = g }
        if let ts { copy.ts = ts }
        return copy
    }
}

// MARK: - 中继登记

final class RelayRegistrationTests: XCTestCase {
    private let voipToken = Data((0..<32).map { UInt8(0xA0 + $0 % 4 * 0x11) })
    private let relay = URL(string: "https://relay.example.com")!

    func testRequestBody() throws {
        let token = Data([0xA0, 0xA0, 0xA0, 0xA0, 0xA0, 0xA0, 0xA0, 0xA0, 0xB1, 0xB1, 0xB1, 0xB1, 0xB1, 0xB1, 0xB1, 0xB1,
                          0xC2, 0xC2, 0xC2, 0xC2, 0xC2, 0xC2, 0xC2, 0xC2, 0xD3, 0xD3, 0xD3, 0xD3, 0xD3, 0xD3, 0xD3, 0xD3])
        let req = try XCTUnwrap(RelayRegisterRequest(token: token, kind: .voip, env: .production, bundle: "io.github.miunoo.ahoy"))
        // 令牌十六进制和向量文件里那个 voip 令牌一样。
        XCTAssertEqual(req.token, "a0a0a0a0a0a0a0a0b1b1b1b1b1b1b1b1c2c2c2c2c2c2c2c2d3d3d3d3d3d3d3d3")
        XCTAssertEqual(String(data: req.body(), encoding: .utf8),
                       #"{"attest":null,"bundle":"io.github.miunoo.ahoy","env":"production","kind":"voip","token":"a0a0a0a0a0a0a0a0b1b1b1b1b1b1b1b1c2c2c2c2c2c2c2c2d3d3d3d3d3d3d3d3","v":1}"#)
        // 中继只认这六个键，多一个就 400。
        let keys = try XCTUnwrap(JSONSerialization.jsonObject(with: req.body()) as? [String: Any]).keys
        XCTAssertEqual(Set(keys), ["v", "token", "kind", "env", "bundle", "attest"])
        XCTAssertLessThan(req.body().count, 2048)
    }

    func testRequestRejectsBadTokens() {
        XCTAssertNil(RelayRegisterRequest(token: Data(count: 31), kind: .alert, env: .sandbox, bundle: "b"))
        XCTAssertNil(RelayRegisterRequest(token: Data(count: 101), kind: .alert, env: .sandbox, bundle: "b"))
        XCTAssertNil(RelayRegisterRequest(token: Data(count: 32), kind: .alert, env: .sandbox, bundle: ""))
        XCTAssertNotNil(RelayRegisterRequest(token: Data(count: 100), kind: .alert, env: .sandbox, bundle: "b"))
    }

    func testEndpoint() {
        XCTAssertEqual(RelayRegisterRequest.endpoint(relay: relay).absoluteString, "https://relay.example.com/v1/register")
        XCTAssertEqual(RelayRegisterRequest.endpoint(relay: URL(string: "https://r.example/base/")!).absoluteString,
                       "https://r.example/base/v1/register")
    }

    private func request(_ kind: PushHandleKind = .voip, _ env: ApsEnvironment = .production) -> RelayRegisterRequest {
        RelayRegisterRequest(token: voipToken, kind: kind, env: env, bundle: "io.github.miunoo.ahoy")!
    }

    /// 回答的样子照 relay/README.md，handle / secret 用向量文件里真的那一对。
    func testParsesSuccess() throws {
        let vector = try XCTUnwrap((RelayVectors.load()["handles"] as? [[String: Any]])?.first)
        let handle = try XCTUnwrap(vector["handle"] as? String)
        let secret = try XCTUnwrap(vector["secret"] as? String)
        let body = try JSONSerialization.data(withJSONObject: [
            "handle": handle, "secret": secret, "kind": "voip", "env": "production",
            "kid": "k2", "iat": 1_733_390_000, "reregister_after": 2_592_000,
        ])
        let result = RelayRegisterResult.parse(status: 200, body: body, request: request())
        XCTAssertEqual(result, .success(RelayRegisterResponse(
            handle: handle, secret: secret, kind: .voip, env: .production, kid: "k2", iat: 1_733_390_000, reregisterAfter: 2_592_000)))
        XCTAssertTrue(RelayRegisterResponse.isValidHandle(handle))
        XCTAssertTrue(RelayRegisterResponse.isValidSecret(secret))
    }

    func testRejectsMismatchedOrMalformedSuccess() {
        let good: [String: Any] = ["handle": "h1.k2.abc", "secret": "h28UdARxbs1uB_B0QRWh2BuWKulPn21kdjFbLGld-tQ",
                                   "kind": "voip", "env": "production", "kid": "k2", "iat": 1]
        func parse(_ patch: [String: Any?]) -> RelayRegisterResult {
            var obj = good
            for (k, v) in patch { obj[k] = v }
            let body = try! JSONSerialization.data(withJSONObject: obj)
            return RelayRegisterResult.parse(status: 200, body: body, request: request())
        }
        guard case .success(let ok) = parse([:]) else { return XCTFail() }
        XCTAssertEqual(ok.reregisterAfter, PushCredential.defaultReregisterAfter, "没给就按 30 天")
        let bad: [(String, [String: Any?])] = [
            ("kind 不对", ["kind": "alert"]), ("env 不对", ["env": "sandbox"]),
            ("handle 有怪字符", ["handle": "h1 k2"]), ("secret 太短", ["secret": "abc"]),
            ("secret 有 /", ["secret": "h28UdARxbs1uB/B0QRWh2BuWKulPn21kdjFbLGld-tQ"]),
            ("没 iat", ["iat": nil]), ("iat 是字符串", ["iat": "1"]),
        ]
        for (name, patch) in bad {
            XCTAssertEqual(parse(patch), .failure(RelayError(status: 200, code: "bad_response")), name)
        }
        XCTAssertEqual(RelayRegisterResult.parse(status: 200, body: Data("not json".utf8), request: request()),
                       .failure(RelayError(status: 200, code: "bad_response")))
    }

    func testParsesErrors() {
        func parse(_ status: Int, _ text: String) -> RelayRegisterResult {
            RelayRegisterResult.parse(status: status, body: Data(text.utf8), request: request())
        }
        XCTAssertEqual(parse(400, #"{"error":{"code":"bundle_not_allowed"}}"#),
                       .failure(RelayError(status: 400, code: "bundle_not_allowed")))
        XCTAssertEqual(parse(429, #"{"error":{"code":"rate_limited","retry_after":120,"scope":"ip"}}"#),
                       .failure(RelayError(status: 429, code: "rate_limited", retryAfter: 120, scope: "ip")))
        XCTAssertEqual(parse(502, "<html>Bad Gateway</html>"), .failure(RelayError(status: 502, code: "http_502")))
        XCTAssertEqual(parse(0, ""), .failure(RelayError(status: 0, code: "http_0")))
        XCTAssertTrue(RelayError(status: 429, code: "rate_limited").isTransient)
        XCTAssertTrue(RelayError(status: 503, code: "x").isTransient)
        XCTAssertTrue(RelayError(status: 0, code: "http_0").isTransient)
        XCTAssertFalse(RelayError(status: 400, code: "env_not_allowed").isTransient)
    }

    func testCredentialStorageAndRenewal() throws {
        let response = RelayRegisterResponse(handle: "h1.k2.abc", secret: "h28UdARxbs1uB_B0QRWh2BuWKulPn21kdjFbLGld-tQ",
                                             kind: .voip, env: .production, kid: "k2", iat: 1000, reregisterAfter: 100)
        let cred = PushCredential(response: response, token: voipToken, relay: relay, bundle: "io.github.miunoo.ahoy")
        XCTAssertEqual(cred.fingerprint, "dnwXRJy81VT", "向量 voip_production_k2 的 g")
        XCTAssertEqual(cred.tokenSHA256.count, 64)
        XCTAssertFalse(cred.tokenSHA256.contains(PushTokenHash.hex(voipToken)), "不存令牌原文")
        XCTAssertEqual(cred.handleForGateway, PushHandleCredential(kind: .voip, handle: "h1.k2.abc", secret: response.secret))
        XCTAssertEqual(PushCredential.keychainAccount(.voip), "push.voip")
        XCTAssertEqual(PushCredential.keychainAccount(.alert), "push.alert")

        // 编码成设计里的键，原样解回来。
        let data = try JSONEncoder().encode(cred)
        let keys = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any]).keys
        XCTAssertEqual(Set(keys), ["kind", "handle", "secret", "token_sha256", "env", "relay", "bundle", "iat", "reregister_after"])
        XCTAssertEqual(try JSONDecoder().decode(PushCredential.self, from: data), cred)

        let other = URL(string: "https://other.example")!
        let table: [(String, Data?, ApsEnvironment, URL, String, Int, PushCredential.RenewReason?)] = [
            ("都没变", voipToken, .production, relay, "io.github.miunoo.ahoy", 1100, nil),
            ("还没拿到令牌", nil, .production, relay, "io.github.miunoo.ahoy", 1100, nil),
            ("令牌变了", Data(count: 32), .production, relay, "io.github.miunoo.ahoy", 1000, .tokenChanged),
            ("环境变了", voipToken, .sandbox, relay, "io.github.miunoo.ahoy", 1000, .envChanged),
            ("中继变了", voipToken, .production, other, "io.github.miunoo.ahoy", 1000, .relayChanged),
            ("bundle 变了", voipToken, .production, relay, "com.x.ahoy", 1000, .bundleChanged),
            ("到期", voipToken, .production, relay, "io.github.miunoo.ahoy", 1101, .aged),
        ]
        for (name, token, env, url, bundle, now, expected) in table {
            XCTAssertEqual(cred.renewReason(token: token, env: env, relay: url, bundle: bundle, now: now), expected, name)
        }
    }

    func testRelayURLFromInfoPlist() {
        let table: [(String?, String?)] = [
            ("https://relay.example.com", "https://relay.example.com"),
            ("https://relay.example.com/", "https://relay.example.com"),
            ("  https://relay.example.com/push  ", "https://relay.example.com/push"),
            ("", nil),
            ("$(AHOY_PUSH_RELAY_URL)", nil),
            ("https:", nil),
            ("http://relay.example.com", nil),
            ("http://127.0.0.1:8787", "http://127.0.0.1:8787"),
            ("http://localhost:8787", "http://localhost:8787"),
            ("ftp://relay.example.com", nil),
            ("https://relay.example.com/?q=1", nil),
            ("https://user:pw@relay.example.com", nil),
            (nil, nil),
        ]
        for (raw, expected) in table {
            let info: [String: Any]? = raw.map { [PushRelayConfig.infoKey: $0] }
            XCTAssertEqual(PushRelayConfig.url(fromInfo: info)?.absoluteString, expected, raw ?? "nil")
        }
        XCTAssertNil(PushRelayConfig.url(fromInfo: nil))
    }
}

// MARK: - 包 / 接听超时

final class PushBuildAndHandoffTests: XCTestCase {
    /// 单测目标不带 PUSH_ENABLED：编出来的是没有推送的包。
    func testTheTestBuildHasNoPush() {
        XCTAssertFalse(BuildFlavor.hasPush)
    }

    func testHandoffOriginDecidesTheVoiceTimeout() {
        var handoff = ReportHandoff()
        XCTAssertEqual(handoff.origin, .ws)
        _ = handoff.accept(taskID: "t", connectionOpen: true)
        XCTAssertEqual(handoff.origin.voiceTimeoutSeconds, 20)
        XCTAssertEqual(handoff.accept(taskID: "t2", connectionOpen: false, origin: .push), .reconnectAndCarry(taskID: "t2"))
        XCTAssertEqual(handoff.origin, .push)
        XCTAssertEqual(handoff.origin.voiceTimeoutSeconds, 30)
        _ = handoff.accept(taskID: "t3", connectionOpen: true)
        XCTAssertEqual(handoff.origin, .ws, "下一通照它自己的来路")
    }
}
