// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 设置页「回拨」那一节的字（真推送 WP6，`PushSettingsText`）：每种 availability × 地区闸 × 方式都过一遍，
/// 再加上配对 / Mac 确认 / 中继出错这几个前提。测试 bundle 跑中文（源语言），英文另由字符串表检查。
final class PushSettingsTextTests: XCTestCase {
    typealias A = PushRegistrationPolicy.Availability
    typealias T = PushSettingsText

    static let allAvailabilities: [A] = [
        .notInBuild, .noRelay, .off, .gatewayTooOld,
        .gatewayRefused(.disabled), .gatewayRefused(.relayRefused), .gatewayRefused(.unknown("later")),
        .relayUnavailable, .needsNotificationPermission, .ringsAsCall, .ringsAsNotification, .notifyOnly,
    ]

    private func inputs(
        _ availability: A, backend: SystemCallBackend = .callKit, mode: PushCallbackMode = .ring, paired: Bool = true,
        macRegistered: Bool = true, relay: T.RelayProblem = .none
    ) -> T.Inputs {
        T.Inputs(availability: availability, backend: backend, mode: mode, paired: paired,
                 macRegistered: macRegistered, relayProblem: relay)
    }

    /// 配好了、Mac 确认过、中继没出错：字只看 availability，不随地区闸 / 方式变。
    func testEveryAvailabilityTimesGateTimesMode() {
        let expected: [(A, String, T.Tone, T.Action?)] = [
            (.notInBuild, "这个版本不带推送。", .off, nil),
            (.noRelay, "这个版本没配推送服务，回拨用不了。", .problem, nil),
            (.off, "已关闭，Mac 不会叫你。", .off, nil),
            (.gatewayTooOld, "Mac 上的 Ahoy 需要更新。", .problem, nil),
            (.gatewayRefused(.disabled), "Mac 上的 Ahoy 关掉了推送。", .problem, nil),
            (.gatewayRefused(.relayRefused), "Mac 上的 Ahoy 不接受这个推送服务。", .problem, nil),
            (.gatewayRefused(.unknown("later")), "Mac 上的 Ahoy 不接受这个推送服务。", .problem, nil),
            (.relayUnavailable, "正在连接推送服务…", .pending, nil),
            (.needsNotificationPermission, "通知没打开，Mac 叫不到你。", .problem, .openNotificationSettings),
            (.ringsAsCall, "来电会在系统通话界面响铃。", .ok, nil),
            (.ringsAsNotification, "会用通知叫你，点开就能接听。", .ok, nil),
            (.notifyOnly, "按你的选择，只发通知、不响铃。", .ok, nil),
        ]
        XCTAssertEqual(expected.count, Self.allAvailabilities.count, "表里要有每一种 availability")
        for (availability, text, tone, action) in expected {
            for backend in [SystemCallBackend.callKit, .none] {
                for mode in PushCallbackMode.allCases {
                    let status = T.status(inputs(availability, backend: backend, mode: mode))
                    let name = "\(availability) backend=\(backend) mode=\(mode)"
                    XCTAssertEqual(status.text, text, name)
                    XCTAssertEqual(status.tone, tone, name)
                    XCTAssertEqual(status.action, action, name)
                }
            }
        }
    }

    func testNotPairedWinsOverEverythingButBuildAndOff() {
        for availability in Self.allAvailabilities {
            let status = T.status(inputs(availability, paired: false, macRegistered: false, relay: .transient))
            switch availability {
            case .notInBuild: XCTAssertEqual(status.text, "这个版本不带推送。")
            case .noRelay: XCTAssertEqual(status.text, "这个版本没配推送服务，回拨用不了。")
            case .off: XCTAssertEqual(status.text, "已关闭，Mac 不会叫你。")
            default:
                XCTAssertEqual(status.text, "还没和 Mac 配对，配对后就能用。", "\(availability)")
                XCTAssertEqual(status.tone, .pending)
            }
        }
    }

    func testWorkingStatesWaitForTheMacToConfirm() {
        for availability in [A.ringsAsCall, .ringsAsNotification, .notifyOnly] {
            let status = T.status(inputs(availability, macRegistered: false))
            XCTAssertEqual(status.text, "连上 Mac 后就能用。", "\(availability)")
            XCTAssertEqual(status.tone, .pending)
        }
        // 要人动手的、出错的，不因为 Mac 没确认就被盖掉。
        XCTAssertEqual(T.status(inputs(.needsNotificationPermission, macRegistered: false)).text, "通知没打开，Mac 叫不到你。")
        XCTAssertEqual(T.status(inputs(.gatewayTooOld, macRegistered: false)).text, "Mac 上的 Ahoy 需要更新。")
        XCTAssertEqual(T.status(inputs(.relayUnavailable, macRegistered: false, relay: .transient)).text,
                       "暂时连不上推送服务，会自动重试。")
    }

    func testRelayProblems() {
        XCTAssertEqual(T.status(inputs(.relayUnavailable, relay: .none)).text, "正在连接推送服务…")
        XCTAssertEqual(T.status(inputs(.relayUnavailable, relay: .transient)).text, "暂时连不上推送服务，会自动重试。")
        XCTAssertEqual(T.status(inputs(.relayUnavailable, relay: .rejected)).text, "推送服务不支持这个版本的 Ahoy。")
        // 中继出过错、但手上已经有能用的 handle：照常说能用。
        XCTAssertEqual(T.status(inputs(.ringsAsCall, relay: .transient)).text, "来电会在系统通话界面响铃。")

        XCTAssertEqual(T.RelayProblem(nil), .none)
        XCTAssertEqual(T.RelayProblem(RelayError(status: 503, code: "apns_unavailable")), .transient)
        XCTAssertEqual(T.RelayProblem(RelayError(status: 429, code: "rate_limited")), .transient)
        XCTAssertEqual(T.RelayProblem(RelayError(status: 0, code: "network")), .transient)
        XCTAssertEqual(T.RelayProblem(RelayError(status: 400, code: "bundle_not_allowed")), .rejected)
        XCTAssertEqual(T.RelayProblem(RelayError(status: 410, code: "bad_token")), .rejected)
    }

    /// 和真的策略表连起来：报不了系统来电时永远不会说「系统通话界面响铃」。
    func testRealPolicyNeverPromisesSystemCallsWhereTheyAreOff() {
        for mode in PushCallbackMode.allCases {
            for authorized in [true, false] {
                for held in [Set<PushHandleKind>(), [.alert], [.voip], [.voip, .alert]] {
                    let policy = PushRegistrationPolicy.Inputs(
                        buildHasPush: true, relayConfigured: true, systemCallEnabled: false, mode: mode,
                        notificationsAuthorized: authorized)
                    let availability = PushRegistrationPolicy.availability(
                        policy, gatewaySupportsPush: true, gatewayState: .active, heldKinds: held)
                    let status = T.status(inputs(availability, backend: .none, mode: mode))
                    XCTAssertNotEqual(status.text, "来电会在系统通话界面响铃。", "mode=\(mode) held=\(held)")
                }
            }
        }
    }

    /// 中国大陆店面（LiveCommunicationKit）：给「响铃」，字里不说系统通话界面 / 全屏；别的状态字不变。
    func testLiveCommunicationRingsWithoutPromisingACallScreen() {
        let backend = SystemCallBackend.choose(
            callKitAllowed: false, os: OperatingSystemVersion(majorVersion: 17, minorVersion: 5, patchVersion: 0))
        let policy = PushRegistrationPolicy.Inputs(
            buildHasPush: true, relayConfigured: true, systemCallEnabled: backend.ringsAsCall, mode: .ring,
            notificationsAuthorized: true)
        XCTAssertTrue(PushRegistrationPolicy.system(policy).voip)
        let availability = PushRegistrationPolicy.availability(
            policy, gatewaySupportsPush: true, gatewayState: .active, heldKinds: [.voip, .alert])
        XCTAssertEqual(T.status(inputs(availability, backend: backend)).text, "会像来电一样响铃，显示为横幅或灵动岛。")
        XCTAssertEqual(T.choices(systemCallEnabled: backend.ringsAsCall), [.ring, .notify, .off])
        XCTAssertNil(T.modeNote(systemCallEnabled: backend.ringsAsCall, mode: .ring))
        for other in Self.allAvailabilities where other != .ringsAsCall {
            XCTAssertEqual(T.status(inputs(other, backend: backend)), T.status(inputs(other)), "\(other)")
        }
    }

    // ── 方式 ─────────────────────────────────────────

    func testModeChoicesAndDisplay() {
        XCTAssertEqual(T.choices(systemCallEnabled: true), [.ring, .notify, .off])
        XCTAssertEqual(T.choices(systemCallEnabled: false), [.notify, .off], "报不了系统来电时不给「响铃」")
        XCTAssertEqual(T.label(.ring), "响铃")
        XCTAssertEqual(T.label(.notify), "通知")
        XCTAssertEqual(T.label(.off), "关")

        for mode in PushCallbackMode.allCases {
            XCTAssertEqual(T.displayed(mode, systemCallEnabled: true), mode)
            XCTAssertTrue(T.choices(systemCallEnabled: false).contains(T.displayed(mode, systemCallEnabled: false)),
                          "显示的那一格总在可选的里面：\(mode)")
        }
        XCTAssertEqual(T.displayed(.ring, systemCallEnabled: false), .notify)
    }

    func testPickingStoresTheRightMode() {
        // 能用系统来电：点什么存什么。
        for picked in PushCallbackMode.allCases {
            for current in PushCallbackMode.allCases {
                XCTAssertEqual(T.stored(picked: picked, current: current, systemCallEnabled: true), picked)
            }
        }
        // 不能用：点「通知」存「响铃」（网关按来电去叫），原本就是「通知」的不动；「关」就是关。
        XCTAssertEqual(T.stored(picked: .notify, current: .off, systemCallEnabled: false), .ring)
        XCTAssertEqual(T.stored(picked: .notify, current: .ring, systemCallEnabled: false), .ring)
        XCTAssertEqual(T.stored(picked: .notify, current: .notify, systemCallEnabled: false), .notify)
        XCTAssertEqual(T.stored(picked: .off, current: .ring, systemCallEnabled: false), .off)
    }

    func testModeNoteOnlyWhereSystemCallsAreOff() {
        let note = "你所在的地区不使用系统通话界面，所以用通知叫你。"
        for mode in PushCallbackMode.allCases {
            XCTAssertNil(T.modeNote(systemCallEnabled: true, mode: mode))
            XCTAssertEqual(T.modeNote(systemCallEnabled: false, mode: mode), mode == .off ? nil : note)
        }
        XCTAssertTrue(T.needsNotificationPermission(.ring))
        XCTAssertTrue(T.needsNotificationPermission(.notify))
        XCTAssertFalse(T.needsNotificationPermission(.off))
    }

    func testFooter() {
        let on = "任务完成或需要你时，Mac 会叫你。推送里不带任何内容。"
        XCTAssertEqual(T.footer(mode: .ring, dutyOn: false), on)
        XCTAssertEqual(T.footer(mode: .notify, dutyOn: true), on)
        XCTAssertEqual(T.footer(mode: .off, dutyOn: false), "关着时 Mac 不会叫你，汇报等你打开 Ahoy 再送到。")
        XCTAssertEqual(T.footer(mode: .off, dutyOn: true), "关着时 Mac 不经推送叫你；值班开着，App 在后台也连着，照样能响铃。")
    }

    // ── 测试通知 ─────────────────────────────────────

    func testTestResultLines() {
        let cases: [(T.TestOutcome, String, Bool)] = [
            (.answered(PushTestResult(what: "notice", ok: true)), "已发出，几秒内应该会收到一条通知。", true),
            (.answered(PushTestResult(what: "notice", ok: false, code: "too_soon")), "刚发过，稍等一会儿再试。", false),
            (.answered(PushTestResult(what: "notice", ok: false, code: "not_registered")), "Mac 还没登记这台 iPhone，稍后再试。", false),
            (.answered(PushTestResult(what: "notice", ok: false, code: "unsupported")), "Mac 上的 Ahoy 需要更新。", false),
            (.answered(PushTestResult(what: "notice", ok: false, code: "disabled")), "Mac 上的 Ahoy 关掉了推送。", false),
            (.answered(PushTestResult(what: "notice", ok: false, code: "relay_failed")), "没发出去，稍后再试。", false),
            (.answered(PushTestResult(what: "", ok: false, code: "bad_request")), "没发出去，稍后再试。", false),
            (.answered(PushTestResult(what: "notice", ok: false)), "没发出去，稍后再试。", false),
            (.notSent(connected: false), "没连上 Mac，连上后再试。", false),
            (.notSent(connected: true), "Mac 上的 Ahoy 需要更新。", false),
            (.timedOut, "Mac 没有回应，稍后再试。", false),
        ]
        for (outcome, text, ok) in cases {
            XCTAssertEqual(T.test(outcome), T.TestLine(text: text, ok: ok), "\(outcome)")
        }
    }

    // ── 诊断行 ───────────────────────────────────────

    func testDiagnosticsLine() {
        XCTAssertEqual(
            T.diagnostics(environment: .sandbox, heldKinds: [.alert, .voip], relayError: nil,
                          gatewaySupportsPush: true, gatewayState: PushState(status: .active, kinds: [.voip, .alert])),
            "APNs sandbox · held voip,alert · relay ok · gateway active [voip,alert]")
        XCTAssertEqual(
            T.diagnostics(environment: .production, heldKinds: [], relayError: RelayError(status: 503, code: "apns_unavailable"),
                          gatewaySupportsPush: false, gatewayState: nil),
            "APNs production · held - · relay apns_unavailable (503) · gateway no push_v1")
        XCTAssertEqual(
            T.diagnostics(environment: nil, heldKinds: [.alert], relayError: nil, gatewaySupportsPush: nil,
                          gatewayState: PushState(status: .relayRefused, kinds: [], reason: "host_not_allowed")),
            "APNs - · held alert · relay ok · gateway relay_refused [] host_not_allowed")
    }

    // ── 字符串表 ─────────────────────────────────────

    /// 这一节能说出的每一句都在字符串表里、有英文（测试 bundle 跑中文，出的就是表里的键）。
    func testEveryLineIsInTheCatalogWithEnglish() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources/Shared/Resources/Localizable.xcstrings")
        let root = try XCTUnwrap(try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        let strings = try XCTUnwrap(root["strings"] as? [String: Any])

        var lines = Set<String>()
        for availability in Self.allAvailabilities {
            for paired in [true, false] {
                for registered in [true, false] {
                    for relay in [T.RelayProblem.none, .transient, .rejected] {
                        lines.insert(T.status(inputs(availability, paired: paired, macRegistered: registered, relay: relay)).text)
                    }
                }
            }
        }
        lines.insert(T.status(inputs(.ringsAsCall, backend: .liveCommunication)).text)
        for mode in PushCallbackMode.allCases {
            lines.insert(T.label(mode))
            lines.insert(T.footer(mode: mode, dutyOn: false))
            lines.insert(T.footer(mode: mode, dutyOn: true))
            if let note = T.modeNote(systemCallEnabled: false, mode: mode) { lines.insert(note) }
        }
        let outcomes: [T.TestOutcome] = [
            .notSent(connected: true), .notSent(connected: false), .timedOut,
            .answered(PushTestResult(what: "notice", ok: true)),
        ] + ["too_soon", "not_registered", "unsupported", "disabled", "relay_failed"].map {
            .answered(PushTestResult(what: "notice", ok: false, code: $0))
        }
        for outcome in outcomes { lines.insert(T.test(outcome).text) }

        for line in lines {
            let entry = try XCTUnwrap(strings[line] as? [String: Any], "字符串表里没有：\(line)")
            let en = (((entry["localizations"] as? [String: Any])?["en"] as? [String: Any])?["stringUnit"]
                as? [String: Any])?["value"] as? String
            XCTAssertFalse((en ?? "").isEmpty, "缺英文：\(line)")
        }
        // 界面上直接写的那几个字。
        for key in ["状态", "方式", "回拨", "发一个测试通知", "打开通知设置"] {
            XCTAssertNotNil(strings[key], "字符串表里没有：\(key)")
        }
    }
}
