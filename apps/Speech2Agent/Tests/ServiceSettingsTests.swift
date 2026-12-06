// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 「云端语音…」「高级设置…」（2026-12-06，WP10）：改了什么、写哪、重启谁、要不要先问、手机要不要重扫，
/// 钥匙串的位置和命令，以及仓库模式里 Mac 自己那条连接怎么跟着改。
final class ServiceSettingsTests: XCTestCase {
    private let idle = TaskServerProbe(reachable: true)

    // ── 钥匙串的位置（和网关 `keychain_secrets.SECRETS` 一字不差）──

    func testSecretLocationsMatchTheGateway() {
        XCTAssertEqual(ServiceSecrets.items.map { [$0.key, $0.service, $0.account] }, [
            ["VOLC_ACCESS_TOKEN", "speech2agent.volc", "access_token"],
            ["BARK_KEY", "speech2agent.bark", "key"],
        ])
    }

    func testKeychainCommandsNeverPutTheValueInArgv() throws {
        let command = try XCTUnwrap(ServiceSecrets.addCommand(key: "VOLC_ACCESS_TOKEN", value: " abc-123 "))
        XCTAssertEqual(command,
                       "add-generic-password -U -s speech2agent.volc -a access_token -l Ahoy-VOLC_ACCESS_TOKEN -T /usr/bin/security -w abc-123\n")
        XCTAssertNil(ServiceSecrets.addCommand(key: "VOLC_ACCESS_TOKEN", value: "has space"), "限死字符，不用转义")
        XCTAssertNil(ServiceSecrets.addCommand(key: "WS_AUTH_TOKEN", value: "x"), "只认这两个")
        XCTAssertEqual(ServiceSecrets.existsArguments(key: "BARK_KEY"),
                       ["find-generic-password", "-s", "speech2agent.bark", "-a", "key"])
        XCTAssertFalse(ServiceSecrets.existsArguments(key: "BARK_KEY")!.contains("-w"), "只问在不在，不读值")
        XCTAssertEqual(ServiceSecrets.deleteArguments(key: "BARK_KEY"),
                       ["delete-generic-password", "-s", "speech2agent.bark", "-a", "key"])
    }

    func testPlacementPerMode() {
        XCTAssertEqual(SecretPlacement.for(.bundled), .keychain)
        XCTAssertEqual(SecretPlacement.for(.repository), .configFile)
    }

    // ── 保存的计划 ───────────────────────────────────────

    func testOnlyChangedKeysAreWrittenAndOnlyRunningServicesRestart() {
        let edit = SettingsEdit(config: ["ASR_DAILY_SECONDS_CAP": "1800", "TTS_DAILY_CHARS_CAP": "20000"])
        let plan = SettingsSave.plan(edit: edit, placement: .keychain,
                                     current: ["ASR_DAILY_SECONDS_CAP": "3600", "TTS_DAILY_CHARS_CAP": "20000"],
                                     running: [.gateway, .taskServer], taskProbe: idle)
        XCTAssertEqual(plan.fileWrites, ["ASR_DAILY_SECONDS_CAP": "1800"])
        XCTAssertEqual(plan.change.restarts, [.gateway])
        XCTAssertFalse(plan.change.repairPhones)
        XCTAssertNil(plan.change.needsConfirm)

        let stopped = SettingsSave.plan(edit: edit, placement: .keychain, current: [:], running: [], taskProbe: nil)
        XCTAssertEqual(stopped.change.restarts, [], "没在跑的不重启")
    }

    func testKeychainSecretGoesToKeychainAndBlanksTheFileLine() {
        let edit = SettingsEdit(secrets: ["VOLC_ACCESS_TOKEN": "new-token"])
        let plan = SettingsSave.plan(edit: edit, placement: .keychain, current: ["VOLC_ACCESS_TOKEN": "old-in-file"],
                                     running: [.gateway], taskProbe: idle)
        XCTAssertEqual(plan.keychainWrites, ["VOLC_ACCESS_TOKEN": "new-token"])
        XCTAssertEqual(plan.fileWrites, ["VOLC_ACCESS_TOKEN": ""], "网关先读设置文件：残留的旧值要清掉，钥匙串才轮得到")
        XCTAssertEqual(plan.change.restarts, [.gateway])
        XCTAssertEqual(plan.change.writes, plan.fileWrites)

        let clean = SettingsSave.plan(edit: edit, placement: .keychain, current: [:], running: [.gateway], taskProbe: idle)
        XCTAssertEqual(clean.fileWrites, [:], "文件里本来没有就不碰文件")
        XCTAssertEqual(clean.change.restarts, [.gateway], "钥匙串改了也要重启网关")
    }

    func testClearingAKeychainSecret() {
        let cleared: [String: String?] = ["BARK_KEY": nil]
        let edit = SettingsEdit(secrets: cleared)
        let plan = SettingsSave.plan(edit: edit, placement: .keychain, current: [:], running: [.gateway], taskProbe: idle)
        XCTAssertEqual(plan.keychainWrites, cleared)
        XCTAssertFalse(plan.isEmpty)
    }

    func testRepositoryModeWritesSecretsToTheFile() {
        let edit = SettingsEdit(secrets: ["VOLC_ACCESS_TOKEN": "t2", "BARK_KEY": nil])
        let plan = SettingsSave.plan(edit: edit, placement: .configFile,
                                     current: ["VOLC_ACCESS_TOKEN": "t1", "BARK_KEY": ""], running: [.gateway], taskProbe: idle)
        XCTAssertEqual(plan.fileWrites, ["VOLC_ACCESS_TOKEN": "t2"], "清一个本来就空的：不写")
        XCTAssertEqual(plan.keychainWrites, [:], "仓库模式不碰钥匙串")
    }

    func testTaskServerRestartAsksWhenBusy() {
        let busy = TaskServerProbe(reachable: true, active: 2)
        let plan = SettingsSave.plan(edit: SettingsEdit(config: ["TASK_MODEL": "sonnet"]), placement: .keychain,
                                     current: ["TASK_MODEL": "opus"], running: [.taskServer], taskProbe: busy)
        XCTAssertEqual(plan.change.restarts, [.taskServer])
        XCTAssertEqual(plan.change.needsConfirm, TaskServerRestart.confirmation(for: busy))
        XCTAssertNotNil(plan.change.needsConfirm)
    }

    func testPairingKeysAskForARescan() {
        let plan = SettingsSave.plan(edit: SettingsEdit(config: ["WS_PORT": "18092"]), placement: .keychain,
                                     current: ["WS_PORT": "8092"], running: [.gateway, .remote], taskProbe: idle)
        XCTAssertTrue(plan.change.repairPhones)
        XCTAssertEqual(plan.change.restarts, [.gateway, .remote])
        XCTAssertEqual(SettingsSave.resultText(plan, restarted: [.gateway, .remote]),
                       "已保存。 正在重启：网关、远程服务。 iPhone 要重新扫一次配对码。")
    }

    func testResultTexts() {
        let empty = SettingsSave.plan(edit: SettingsEdit(config: ["TASK_MODEL": "opus"]), placement: .keychain,
                                      current: ["TASK_MODEL": "opus"], running: [], taskProbe: nil)
        XCTAssertTrue(empty.isEmpty)
        XCTAssertEqual(SettingsSave.resultText(empty, restarted: []), "没有改动。")
        let token = SettingsSave.plan(edit: AdvancedForm.regenerateTokenEdit("NEW"), placement: .keychain,
                                      current: ["WS_AUTH_TOKEN": "OLD"], running: [], taskProbe: nil)
        XCTAssertEqual(token.fileWrites, ["WS_AUTH_TOKEN": "NEW"])
        XCTAssertTrue(token.change.repairPhones)
        let text = SettingsSave.resultText(token, restarted: [], tokenRegenerated: true)
        XCTAssertTrue(text.contains("所有 iPhone 都要重新配对"), text)
        XCTAssertTrue(text.contains("没在运行的服务下次启动时用新设置"), text)
    }

    func testFileNoteNamesTheRepoEnvOnlyInRepositoryMode() {
        XCTAssertEqual(SettingsSave.fileNote(.repository, path: "/r/.env"), "这里改的是仓库里的 .env（/r/.env），只改动到的那几行，别的不碰。")
        XCTAssertNil(SettingsSave.fileNote(.bundled, path: "/x/.env"))
    }

    // ── 「云端语音…」 ─────────────────────────────────────

    func testCloudVoiceFormLoadAndEdit() {
        var form = CloudVoiceForm.load(config: ["VOLC_APP_ID": "123", "ASR_DAILY_SECONDS_CAP": "3600.0"])
        XCTAssertEqual(form.asrCap, "3600")
        XCTAssertEqual(form.ttsCap, "20000", "没写 = 代码默认")
        XCTAssertTrue(form.edit().isEmpty, "打开就保存 = 什么都不改")
        form.ttsCap = "5000"
        form.tokenDraft = "  tok  "
        XCTAssertNil(form.problem())
        XCTAssertEqual(form.edit(), SettingsEdit(config: ["TTS_DAILY_CHARS_CAP": "5000"], secrets: ["VOLC_ACCESS_TOKEN": "tok"]))
        form.tokenDraft = ""
        form.clearToken = true
        let cleared: [String: String?] = ["VOLC_ACCESS_TOKEN": nil]
        XCTAssertEqual(form.edit().secrets, cleared)
    }

    func testCloudVoiceValidation() {
        var form = CloudVoiceForm.load(config: [:])
        form.asrCap = "abc"
        XCTAssertEqual(form.problem(), "「每日识别上限」要填一个整数（0 = 不设上限）。")
        form.asrCap = "-1"
        XCTAssertNotNil(form.problem())
        form.asrCap = "0"
        XCTAssertNil(form.problem())
        form.tokenDraft = "bad token"
        XCTAssertNotNil(form.problem())
        form.tokenDraft = ""
        form.appID = "a\nb"
        XCTAssertNotNil(form.problem())
    }

    func testCloudVoiceStatusLine() {
        XCTAssertEqual(CloudVoiceForm.statusLine(nil, gatewayOn: true), "网关没在运行，看不到云端语音的状态。")
        XCTAssertEqual(CloudVoiceForm.statusLine(CloudSpeechReport(configured: true), gatewayOn: false),
                       "网关没在运行，看不到云端语音的状态。")
        XCTAssertEqual(CloudVoiceForm.statusLine(CloudSpeechReport(configured: true), gatewayOn: true),
                       "云端语音已开：网关这边能听能说。")
        XCTAssertEqual(CloudVoiceForm.statusLine(CloudSpeechReport(configured: false, missing: ["VOLC_APP_ID", "VOLC_ACCESS_TOKEN"]),
                                                 gatewayOn: true),
                       "云端语音没开：缺 App ID、Access Token。")
    }

    // ── 「高级设置…」 ─────────────────────────────────────

    func testNetworkRange() {
        XCTAssertEqual(NetworkRange.from(wsHost: nil), .lan, "没写 = 代码默认 0.0.0.0")
        XCTAssertEqual(NetworkRange.from(wsHost: "0.0.0.0"), .lan)
        XCTAssertEqual(NetworkRange.from(wsHost: "127.0.0.1"), .keep("127.0.0.1"))
        XCTAssertEqual(NetworkRange.options(current: .lan), [.lan], "phase 1 只提供一种")
        XCTAssertEqual(NetworkRange.options(current: .keep("100.1.2.3")), [.lan, .keep("100.1.2.3")], "现在的值不偷偷改掉")
        XCTAssertEqual(NetworkRange.keep("127.0.0.1").label, "保持现在的设置：只在这台 Mac 上")
        XCTAssertTrue(NetworkRange.cleartextNote.contains("明文"))
    }

    func testAdvancedFormEditsOnlyWhatChanged() {
        let config = ["WS_HOST": "127.0.0.1", "LOG_CONVERSATION": "false", "TASK_MODEL": "opus",
                      "WS_PORT": "8092", "TASK_SERVER_URL": "http://127.0.0.1:8091"]
        var form = AdvancedForm.load(config: config)
        XCTAssertEqual(form.taskPort, "8091", "没写 TASK_SERVER_PORT：从 URL 里看")
        XCTAssertTrue(form.edit().isEmpty)
        XCTAssertNil(form.problem())

        form.network = .lan
        form.logConversation = true
        form.taskPort = "18091"
        XCTAssertEqual(form.edit().config, [
            "WS_HOST": "0.0.0.0", "LOG_CONVERSATION": "true",
            "TASK_SERVER_PORT": "18091", "TASK_SERVER_URL": "http://127.0.0.1:18091",
        ])
        XCTAssertEqual(form.changedPorts(), [18091])
    }

    func testAdvancedFormKeepingNetworkWritesNothing() {
        var form = AdvancedForm.load(config: ["WS_HOST": "127.0.0.1"])
        form.network = .keep("127.0.0.1")
        XCTAssertNil(form.edit().config["WS_HOST"])
    }

    func testTaskURLFollowsOnlyLoopback() {
        XCTAssertEqual(AdvancedForm.taskURL("http://127.0.0.1:8091", port: 9000), "http://127.0.0.1:9000")
        XCTAssertEqual(AdvancedForm.taskURL("http://localhost:8091/", port: 9000), "http://localhost:9000/")
        XCTAssertNil(AdvancedForm.taskURL("http://10.0.0.5:8091", port: 9000), "指着别处的不动")
    }

    func testAdvancedValidation() {
        var form = AdvancedForm.load(config: [:])
        XCTAssertEqual(form.wsPort, "8092")
        XCTAssertEqual(form.taskPort, "8091")
        XCTAssertEqual(form.taskModel, "opus")
        form.wsPort = "80"
        XCTAssertEqual(form.problem(), "网关端口要填 1024 到 65535 之间的数。")
        form.wsPort = "8091"
        XCTAssertEqual(form.problem(), "两个端口不能一样。")
        form.wsPort = "8092"
        form.barkURL = "api.day.app"
        XCTAssertEqual(form.problem(), "Bark 地址要是 https:// 开头的网址。")
        form.barkURL = "https://api.day.app"
        XCTAssertNil(form.problem())
        form.taskModel = " "
        XCTAssertNotNil(form.problem())
        form.taskModel = "sonnet"
        form.barkKeyDraft = "k1"
        XCTAssertEqual(form.edit().secrets, ["BARK_KEY": "k1"])
        XCTAssertEqual(form.edit().config, ["TASK_MODEL": "sonnet", "BARK_URL": "https://api.day.app"])
    }

    func testBoolParsingMatchesPydantic() {
        for yes in ["true", "1", "yes", "on", "True"] { XCTAssertTrue(AdvancedForm.boolValue(yes), yes) }
        for no in ["false", "0", "", "no", nil] { XCTAssertFalse(AdvancedForm.boolValue(no)) }
    }

    // ── 仓库模式里 Mac 自己那条连接 ──────────────────────────

    func testRepositoryFollowOnlyWhenTheyMatched() {
        let before = ["WS_AUTH_TOKEN": "old", "WS_PORT": "8092"]
        let follow = OwnConnectionTarget.repositoryFollow(
            settingsURL: "ws://127.0.0.1:8092", settingsToken: "old",
            before: before, after: ["WS_AUTH_TOKEN": "new", "WS_PORT": "18092"])
        XCTAssertEqual(follow.token, "new")
        XCTAssertEqual(follow.url, "ws://127.0.0.1:18092")

        let mismatch = OwnConnectionTarget.repositoryFollow(
            settingsURL: "ws://100.64.0.1:8092", settingsToken: "other",
            before: before, after: ["WS_AUTH_TOKEN": "new", "WS_PORT": "18092"])
        XCTAssertNil(mismatch.token, "原来就对不上的不动")
        XCTAssertNil(mismatch.url, "不是本机地址不动")

        let noPort = OwnConnectionTarget.repositoryFollow(
            settingsURL: "ws://localhost", settingsToken: "old", before: [:], after: ["WS_PORT": "9000"])
        XCTAssertEqual(noPort.url, "ws://localhost:9000", "没写端口 = 默认 8092")
        XCTAssertNil(noPort.token)
    }
}
