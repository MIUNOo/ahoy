// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 首启清单（2026-12-06，WP9）：每一行打勾全从事实算，要先解决的事占掉整张卡片，全做完收成一行、收起后不再出现。
final class SetupChecklistTests: XCTestCase {
    /// 一台走完首启、服务都在跑的 Mac（还差 AI、文件夹、手机）。
    private func ready() -> SetupChecklist.Input {
        var base = SetupFacts()
        base.configExists = true
        base.exposureChosen = true
        base.registration = .enabled
        return SetupChecklist.Input(base: base, blocker: nil, gatewayRunning: true, taskReachable: true,
                                    remoteOnline: true, live: SetupLiveFacts(), phoneEverSeen: false, dismissed: false)
    }

    private func rows(_ input: SetupChecklist.Input) -> [SetupChecklist.Row] {
        guard case .list(let rows, _) = SetupChecklist.card(input) else {
            XCTFail("不是清单：\(SetupChecklist.card(input))")
            return []
        }
        return rows
    }

    func testFiveRowsInOrder() {
        XCTAssertEqual(rows(ready()).map(\.id), [.location, .services, .ai, .folders, .phone])
    }

    /// 线框图那一格：前三行打勾，后两行各带一个按钮，「3 / 5 完成」。
    func testWireframeState() {
        var input = ready()
        input.live = SetupLiveFacts(localAgentName: "Claude", otherProviderConfigured: false, allowedFolderCount: 0)
        guard case .list(let rows, let done) = SetupChecklist.card(input) else { return XCTFail() }
        XCTAssertEqual(done, 3)
        XCTAssertEqual(rows.map(\.done), [true, true, true, false, false])
        XCTAssertEqual(rows[0].title, "已放进「应用程序」")
        XCTAssertEqual(rows[1].title, "后台服务已允许并启动")
        XCTAssertEqual(rows[2].title, "已连接 Claude")
        XCTAssertEqual(rows[3].title, "加一个允许的文件夹")
        XCTAssertEqual(rows[3].action, .openAllowedFolders)
        XCTAssertEqual(rows[3].actionTitle, "添加…")
        XCTAssertEqual(rows[4].title, "配对 iPhone")
        XCTAssertEqual(rows[4].action, .showPairing)
        XCTAssertEqual(rows[4].actionTitle, "显示配对码")
        XCTAssertTrue(rows[3].current, "SetupProgress 说现在该加文件夹")
        XCTAssertFalse(rows[4].current)
        XCTAssertNil(rows[0].action, "做完的行没有按钮")
        XCTAssertEqual(SetupChecklist.countText(done: done, total: rows.count), "3 / 5 完成")
    }

    /// 关掉 App 再打开：同样的事实 → 同样的卡片（不存「做到第几步」）。
    func testSameFactsSameCard() {
        var input = ready()
        input.live = SetupLiveFacts(localAgentName: "Codex", allowedFolderCount: 2)
        XCTAssertEqual(SetupChecklist.card(input), SetupChecklist.card(input))
        XCTAssertEqual(rows(input)[2].title, "已连接 Codex")
        XCTAssertTrue(rows(input)[4].current)
    }

    func testOtherProviderCountsAsAIDone() {
        var input = ready()
        input.live = SetupLiveFacts(localAgentName: nil, otherProviderConfigured: true, allowedFolderCount: 1)
        let row = rows(input)[2]
        XCTAssertTrue(row.done)
        XCTAssertEqual(row.title, "已配好 AI 接口")
    }

    func testUnknownLiveFactsAreNotDone() {
        var input = ready()
        input.live = nil
        let rows = rows(input)
        XCTAssertFalse(rows[2].done)
        XCTAssertEqual(rows[2].title, "连接 Claude 或 Codex")
        XCTAssertEqual(rows[2].action, .openAIProviders)
        XCTAssertTrue(rows[2].current)
        XCTAssertFalse(rows[3].done)
    }

    func testServiceNotRunningShowsWhichAndRetry() {
        var input = ready()
        input.remoteOnline = false
        input.gatewayRunning = false
        let row = rows(input)[1]
        XCTAssertFalse(row.done)
        XCTAssertEqual(row.title, "允许并启动后台服务")
        XCTAssertEqual(row.action, .retryStart)
        XCTAssertEqual(row.actionTitle, "重试")
        XCTAssertEqual(row.detail, "没在运行：网关、远程服务")
        XCTAssertTrue(row.current)
    }

    func testStillSettingUp() {
        var input = ready()
        input.base.configExists = false
        input.base.exposureChosen = false
        input.base.registration = .notRegistered
        let row = rows(input)[1]
        XCTAssertFalse(row.done)
        XCTAssertEqual(row.detail, "正在设置后台服务…")
        XCTAssertTrue(row.current, "networkChoice / createServices 都落在服务这一行")
    }

    func testAllDoneCollapsesThenStaysDismissed() {
        var input = ready()
        input.live = SetupLiveFacts(localAgentName: "Claude", allowedFolderCount: 1)
        input.phoneEverSeen = true
        XCTAssertEqual(SetupChecklist.card(input), .allDone)
        input.dismissed = true
        XCTAssertEqual(SetupChecklist.card(input), .hidden)
        // 收起之后某一项退回去（文件夹删光了）：清单也不再回来打扰。
        input.live?.allowedFolderCount = 0
        XCTAssertEqual(SetupChecklist.card(input), .hidden)
    }

    func testDismissedStillShowsProblems() {
        var input = ready()
        input.dismissed = true
        input.base.registration = .requiresApproval
        XCTAssertEqual(SetupChecklist.card(input), .special(.needsApproval))
    }

    func testRepositoryChoiceHidesCard() {
        var input = ready()
        input.base.existingInstallFound = true
        input.base.existingInstallChoice = .useRepositoryMode
        XCTAssertEqual(SetupChecklist.card(input), .hidden)
    }

    // ── 要先解决的事 ─────────────────────────────────────

    func testLocationProblems() {
        for location in [BundleLocation.translocated, .notInApplications, .otherCopy("/Applications/Ahoy.app")] {
            var input = ready()
            input.base.location = location
            XCTAssertEqual(SetupChecklist.card(input), .special(.location(location)))
        }
        var moved = ready()
        moved.base.location = .moved(from: "/Users/x/Downloads/Ahoy.app")
        XCTAssertTrue(rows(moved)[0].done, "挪过的照常用")
        XCTAssertTrue(SetupChecklist.specialBody(.location(.otherCopy("/A/Ahoy.app"))).contains("/A/Ahoy.app"))
        XCTAssertEqual(SetupChecklist.specialTitle(.location(.otherCopy("x"))), "另一份 Ahoy 在管后台服务")
        XCTAssertEqual(SetupChecklist.specialTitle(.location(.translocated)), "先把 Ahoy 放进「应用程序」")
    }

    func testExistingInstallCarriesRepoRoot() {
        var input = ready()
        input.base.configExists = false
        input.base.existingInstallFound = true
        let plan = MigrationPlan(repoRoot: "/Users/x/speech2agent", items: [.copyConfig], agentsToStop: [])
        input.blocker = .existingInstall(plan)
        XCTAssertEqual(SetupChecklist.card(input), .special(.existingInstall(repoRoot: "/Users/x/speech2agent")))
        input.blocker = .existingInstall(nil)
        XCTAssertEqual(SetupChecklist.card(input), .special(.existingInstall(repoRoot: nil)))
        XCTAssertTrue(SetupChecklist.specialBody(.existingInstall(repoRoot: "/r")).contains("/r"))
    }

    func testApprovalAndBlockers() {
        var input = ready()
        input.base.registration = .requiresApproval
        XCTAssertEqual(SetupChecklist.card(input), .special(.needsApproval))
        input = ready()
        input.blocker = .portsExhausted
        XCTAssertEqual(SetupChecklist.card(input), .special(.portsExhausted))
        input.blocker = .noRandomness
        XCTAssertEqual(SetupChecklist.card(input), .special(.noRandomness))
        input = ready()
        // 「安装不完整」只在 plist 文件真的不在包里时出现。
        input.base.registration = BundledControl.resolveRegistration(reported: .notFound, plistInBundle: false)
        XCTAssertEqual(SetupChecklist.card(input), .special(.brokenInstall))
        // 全新安装（SMAppService 报 `.notFound`，文件在）不是包坏了。
        input = ready()
        input.base.registration = BundledControl.resolveRegistration(reported: .notFound, plistInBundle: true)
        XCTAssertNotEqual(SetupChecklist.card(input), .special(.brokenInstall))
    }

    func testChoiceTexts() {
        XCTAssertEqual(SetupChecklist.choiceTitle(.importIt), "导入（保留配对和会话）")
        XCTAssertEqual(SetupChecklist.choiceTitle(.startFresh), "全新开始")
        XCTAssertEqual(SetupChecklist.choiceTitle(.useRepositoryMode), "继续用仓库模式（开发者）")
    }

    /// 打包模式的字里不出现开发者的词。
    func testNoJargonInBundledTexts() {
        var texts: [String] = []
        let specials: [SetupChecklist.Special] = [
            .location(.translocated), .location(.notInApplications), .location(.otherCopy("/A")),
            .needsApproval, .existingInstall(repoRoot: "/r"), .existingInstall(repoRoot: nil),
            .portsExhausted, .noRandomness, .brokenInstall,
        ]
        for special in specials { texts += [SetupChecklist.specialTitle(special), SetupChecklist.specialBody(special)] }
        texts += [ExistingInstallChoice.importIt, .startFresh].map(SetupChecklist.choiceDetail)
        texts += SetupChecklist.rows(facts: SetupFacts(), progress: SetupProgress(step: .location), localName: nil).map(\.title)
        for text in texts {
            for word in [".env", "LaunchAgent", "gatewayctl", "launchctl", "plist"] {
                XCTAssertFalse(text.contains(word), "\(text) 里有「\(word)」")
            }
        }
    }

    // ── AI 接口那份列表 ───────────────────────────────────

    func testAIFactsFromProviderBoard() throws {
        let body = #"""
        {"default":"claude","providers":[
          {"id":"claude","name":"Claude","configured":true,"local":{"state":"logged_out"}},
          {"id":"codex","name":"Codex","configured":true,"kind":"codex","local":{"state":"connected"}},
          {"id":"deepseek","name":"DeepSeek","configured":false}
        ]}
        """#
        let board = try XCTUnwrap(ProviderBoard(body: Data(body.utf8)))
        let ai = SetupLiveFacts.ai(from: board)
        XCTAssertEqual(ai.localName, "Codex")
        XCTAssertFalse(ai.otherConfigured)

        let other = #"{"providers":[{"id":"claude","name":"Claude","local":{"state":"missing"}},{"id":"kimi","name":"Kimi","configured":true}]}"#
        let board2 = try XCTUnwrap(ProviderBoard(body: Data(other.utf8)))
        XCTAssertNil(SetupLiveFacts.ai(from: board2).localName)
        XCTAssertTrue(SetupLiveFacts.ai(from: board2).otherConfigured)
    }
}
