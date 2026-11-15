// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 多接口（2026-11-05，docs/2026-11-05-多接口.md）。
///
/// 钉住几件事：`session_open new` 带上选的接口（没选择器时不带）；会话行和 `providers` 帧
/// 的解码对老网关宽容（不带 = nil / 空）；控制台那一行的字；钥匙串命令里 Key 的字符限死、
/// ACL 信任 /usr/bin/security。
final class AIProvidersTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let text = try frame.jsonString()
        let data = try XCTUnwrap(text.data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func decode(_ text: String) -> ServerFrame? { ServerFrame.decode(text) }

    // ── C→S ──

    func testSessionOpenNewCarriesTheProvider() throws {
        let fields = try json(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil, provider: "deepseek"))
        XCTAssertEqual(fields["provider"] as? String, "deepseek")
    }

    func testSessionOpenWithoutProviderHasNoKey() throws {
        let fields = try json(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil))
        XCTAssertNil(fields["provider"])
    }

    func testProvidersFetch() throws {
        XCTAssertEqual(try ClientFrame.providersFetch.jsonString(), #"{"type":"providers_fetch"}"#)
    }

    // ── S→C ──

    func testProvidersFrame() {
        let frame = decode(#"{"type":"providers","default":"glm","providers":[{"id":"claude","name":"Claude","vision":true},{"id":"glm","name":"智谱 GLM","vision":false},{"name":"没有 id"}]}"#)
        guard case .providers(let menu) = frame else { return XCTFail("\(String(describing: frame))") }
        XCTAssertEqual(menu.defaultID, "glm")
        XCTAssertEqual(menu.choices.map(\.id), ["claude", "glm"])
        XCTAssertEqual(menu.choices[1], ProviderChoice(id: "glm", name: "智谱 GLM", vision: false))
        XCTAssertTrue(menu.showsPicker)
        XCTAssertEqual(menu.initialSelection, "glm")
    }

    func testOldTaskServerMeansNoPicker() {
        guard case .providers(let menu) = decode(#"{"type":"providers","default":"claude","providers":[]}"#)
        else { return XCTFail() }
        XCTAssertFalse(menu.showsPicker)
        XCTAssertNil(menu.providerToSend(selected: "claude"))
    }

    func testDefaultThatVanishedFallsBackToFirst() {
        let menu = ProviderMenu(defaultID: "kimi", choices: [
            ProviderChoice(id: "claude", name: "Claude", vision: true),
            ProviderChoice(id: "deepseek", name: "DeepSeek", vision: true),
        ])
        XCTAssertEqual(menu.initialSelection, "claude")
        XCTAssertEqual(menu.providerToSend(selected: "deepseek"), "deepseek")
        // 选中的那家已经不在列表里（Key 刚被删）：不带，让服务端用默认那家
        XCTAssertNil(menu.providerToSend(selected: "kimi"))
    }

    func testSessionRowCarriesTheProviderName() {
        let row = AgentSessionInfo(json: [
            "id": .string("s1"), "provider": .string("deepseek"), "provider_name": .string("DeepSeek"),
        ])
        XCTAssertEqual(row.provider, "deepseek")
        XCTAssertEqual(row.providerLine(time: "11-05 14:20"), "DeepSeek · 11-05 14:20")
    }

    func testOldGatewaySessionRowHasNoLabel() {
        let row = AgentSessionInfo(json: ["id": .string("s1")])
        XCTAssertNil(row.provider)
        XCTAssertNil(row.providerName)
        XCTAssertEqual(row.providerLine(time: "11-05 14:20"), "11-05 14:20")
    }

    // ── 控制台 ──

    func testBoardRows() throws {
        let body = #"{"default":"claude","providers":[{"id":"claude","name":"Claude","needs_key":false,"configured":true},{"id":"deepseek","name":"DeepSeek","needs_key":true,"configured":true,"model":"deepseek-flash[1m]","preset_model":"deepseek-flash[1m]"},{"id":"kimi","name":"Kimi","needs_key":true,"configured":false},{"id":"custom","name":"自定义","needs_key":true,"configured":false,"base_url":""}]}"#
        let board = try XCTUnwrap(ProviderBoard(body: Data(body.utf8)))
        XCTAssertEqual(board.rows.map(\.statusText), ["本机登录", "sk-••••", "未填", "地址+Key"])
        XCTAssertEqual(board.rows.map(\.actionLabel), ["", "测试", "填写", "添加"])
        XCTAssertEqual(board.defaultChoices.map(\.id), ["claude", "deepseek"])
    }

    /// Codex 那一行（2026-11-14）：本机登录 ✓ / 未登录 / 未安装 / 填了 Key；有编辑器（模型名可改）。
    func testCodexRows() throws {
        let body = #"{"default":"claude","providers":[{"id":"codex","name":"Codex (GPT)","kind":"codex","needs_key":false,"configured":true,"login":"chatgpt","key_optional":true,"model":"gpt-6.1-sol"},{"id":"codex","name":"Codex (GPT)","kind":"codex","needs_key":false,"configured":false,"login":"","key_optional":true},{"id":"codex","name":"Codex (GPT)","kind":"codex","needs_key":false,"configured":false,"login":"missing","key_optional":true},{"id":"codex","name":"Codex (GPT)","kind":"codex","needs_key":false,"configured":true,"login":"","key_optional":true}]}"#
        let board = try XCTUnwrap(ProviderBoard(body: Data(body.utf8)))
        XCTAssertEqual(board.rows.map(\.statusText), ["本机登录 ✓", "未登录", "未安装", "sk-••••"])
        XCTAssertEqual(board.rows.map(\.actionLabel), ["测试", "填写", "填写", "测试"])
        XCTAssertTrue(board.rows.allSatisfy { $0.isCodex && $0.isEditable && $0.keyOptional })
    }

    /// 一键「连接」（2026-11-15）：带 local 的 Claude / Codex 行。
    func testLocalRowsStatesAndActions() throws {
        func row(_ id: String, _ local: String, configured: Bool = true) -> String {
            let kind = id == "codex" ? "codex" : "claude_code"
            return #"{"id":"\#(id)","name":"\#(id)","kind":"\#(kind)","needs_key":false,"configured":\#(configured),"key_optional":\#(id == "codex"),"local":\#(local)}"#
        }
        let connected = #"{"state":"connected","account":"Pro 账号","email":"me@example.com","path":"/opt/homebrew/bin/claude","version":"2.1.325","install":[],"login":{"state":"idle"}}"#
        let loggedOut = #"{"state":"logged_out","path":"/opt/homebrew/bin/codex","version":"0.160.0","login":{"state":"idle"}}"#
        let running = #"{"state":"logged_out","login":{"state":"running","message":"浏览器里登录中…","url":"https://auth.openai.com/oauth/authorize?x=1"}}"#
        let missing = #"{"state":"missing","install":["npm install -g @openai/codex","brew install --cask codex"],"login":{"state":"idle"}}"#
        let unknown = #"{"state":"unknown","login":{"state":"idle"}}"#
        let body = "{\"providers\":[" + [
            row("claude", connected),
            row("codex", loggedOut, configured: false),
            row("codex", running, configured: false),
            row("codex", missing, configured: false),
            row("claude", unknown),
            row("codex", loggedOut, configured: true),  // 没登录但填了 Key
        ].joined(separator: ",") + "]}"
        let board = try XCTUnwrap(ProviderBoard(body: Data(body.utf8)))
        XCTAssertEqual(board.rows.map(\.statusText), ["✓ 已连接", "未登录", "浏览器里登录中…", "未安装", "已安装", "sk-••••"])
        XCTAssertEqual(board.rows.map(\.localAction), [.test, .connect, .cancel, .redetect, .connect, .test])
        XCTAssertEqual(board.rows.map(\.actionLabel), ["测试", "连接", "取消", "重新检测", "连接", "测试"])
        XCTAssertEqual(board.rows[0].accountText, "Pro 账号")
        XCTAssertEqual(board.rows[1].accountText, "")
        XCTAssertEqual(board.rows[0].local?.whereText, "/opt/homebrew/bin/claude · 2.1.325")
        XCTAssertEqual(board.rows[3].local?.install, ["npm install -g @openai/codex", "brew install --cask codex"])
        XCTAssertEqual(board.rows[2].local?.login.browserURL?.host, "auth.openai.com")
        XCTAssertTrue(board.anyLoginRunning)
        XCTAssertNil(board.rows[2].local?.login.note)
    }

    func testLoginNotes() {
        XCTAssertEqual(LoginProgress(state: "succeeded", message: "已连接：ChatGPT 账号").note?.text, "已连接：ChatGPT 账号")
        XCTAssertEqual(LoginProgress(state: "succeeded").note?.ok, true)
        XCTAssertEqual(LoginProgress(state: "failed", message: "登录被取消了").note?.ok, false)
        XCTAssertEqual(LoginProgress(state: "failed").note?.text, "登录没成功")
        XCTAssertEqual(LoginProgress(state: "cancelled").note?.text, "已取消")
        XCTAssertNil(LoginProgress(state: "idle").note)
        // 只认 https 的地址
        XCTAssertNil(LoginProgress(state: "running", url: "javascript:alert(1)").browserURL)
    }

    /// 老 task-server 不带 local：Claude / Codex 两行照旧（没有「连接」）。
    func testRowsWithoutLocalKeepOldBehaviour() throws {
        let body = #"{"providers":[{"id":"claude","name":"Claude","needs_key":false,"configured":true},{"id":"codex","name":"Codex (GPT)","kind":"codex","needs_key":false,"configured":false,"login":"","key_optional":true}]}"#
        let board = try XCTUnwrap(ProviderBoard(body: Data(body.utf8)))
        XCTAssertEqual(board.rows.map(\.localAction), [nil, nil])
        XCTAssertEqual(board.rows.map(\.statusText), ["本机登录", "未登录"])
        XCTAssertFalse(board.anyLoginRunning)
    }

    /// 老 task-server 不带 kind / login：照旧是 Claude Code 那一类。
    func testOldRowsDefaultToClaudeCode() throws {
        let body = #"{"providers":[{"id":"kimi","name":"Kimi","needs_key":true,"configured":true}]}"#
        let row = try XCTUnwrap(ProviderBoard(body: Data(body.utf8))?.rows.first)
        XCTAssertFalse(row.isCodex)
        XCTAssertEqual(row.kind, "claude_code")
        XCTAssertTrue(row.isEditable)
    }

    // ── 钥匙串 ──

    func testKeyValidation() {
        XCTAssertEqual(try? ProviderKeychain.validate("  sk-abc_DEF.123  \n").get(), "sk-abc_DEF.123")
        XCTAssertEqual(ProviderKeychain.validate(""), .failure(.empty))
        XCTAssertEqual(ProviderKeychain.validate("sk abc"), .failure(.badCharacters))
        XCTAssertEqual(ProviderKeychain.validate("sk-\"abc\""), .failure(.badCharacters))
        XCTAssertEqual(ProviderKeychain.validate("sk-“abc”"), .failure(.badCharacters))
        XCTAssertEqual(ProviderKeychain.validate(String(repeating: "a", count: 600)), .failure(.tooLong))
    }

    func testAddCommandTrustsSecurityAndUpdates() throws {
        let command = try XCTUnwrap(ProviderKeychain.addCommand(providerID: "deepseek", key: "sk-1"))
        XCTAssertTrue(command.hasPrefix("add-generic-password -U -s speech2agent.provider -a deepseek "))
        XCTAssertTrue(command.contains(" -T /usr/bin/security "))
        XCTAssertTrue(command.hasSuffix(" -w sk-1\n"))
    }

    func testBadInputsBuildNoCommand() {
        XCTAssertNil(ProviderKeychain.addCommand(providerID: "deep seek", key: "sk-1"))
        XCTAssertNil(ProviderKeychain.addCommand(providerID: "deepseek", key: "sk 1; rm"))
        XCTAssertNil(ProviderKeychain.deleteArguments(providerID: "../x"))
        XCTAssertEqual(ProviderKeychain.existsArguments(providerID: "kimi"),
                       ["find-generic-password", "-s", "speech2agent.provider", "-a", "kimi"])
    }
}

/// 选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）。
///
/// 钉住：`session_open new` / `session_model` / `models_fetch` 的字段；`models` 帧和会话行上的
/// 模型字段对老网关宽容（不带 = 没胶囊、没选择器）；和默认一样的选择不发（服务端存 NULL）。
final class ModelPickTests: XCTestCase {
    private func json(_ frame: ClientFrame) throws -> [String: Any] {
        let text = try frame.jsonString()
        let data = try XCTUnwrap(text.data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private let codexFrame = #"""
    {"type":"models","provider":"codex","default_model":"gpt-6.1-sol","source":"online","effort":true,
     "models":[{"id":"gpt-6.1-sol","name":"GPT-6.1-Sol","efforts":[{"id":"low","label":"低"},{"id":"high","label":"高"},{"id":"ultra","label":"超高"}],"default_effort":"low"},
               {"id":"gpt-6-luna","name":"GPT-6-Luna","efforts":[{"id":"medium"},{"id":"max"}],"default_effort":"medium"},
               {"name":"没有 id"}]}
    """#

    private var menu: ModelMenu {
        guard case .models(let menu) = ServerFrame.decode(codexFrame) else { fatalError("models 帧解不出来") }
        return menu
    }

    // ── C→S ──

    func testSessionOpenNewCarriesModelAndEffort() throws {
        let fields = try json(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil, provider: "codex",
                                           model: "gpt-6-luna", effort: "max"))
        XCTAssertEqual(fields["model"] as? String, "gpt-6-luna")
        XCTAssertEqual(fields["effort"] as? String, "max")
        let plain = try json(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil))
        XCTAssertNil(plain["model"])
        XCTAssertNil(plain["effort"])
    }

    func testModelsFetchAndSessionModel() throws {
        XCTAssertEqual(try json(.modelsFetch(provider: "kimi")) as NSDictionary,
                       ["type": "models_fetch", "provider": "kimi"] as NSDictionary)
        let change = try json(.sessionModel(sessionID: "s1", model: nil, effort: "high"))
        XCTAssertEqual(change["type"] as? String, "session_model")
        XCTAssertEqual(change["session_id"] as? String, "s1")
        XCTAssertTrue(change["model"] is NSNull, "nil = 回到默认，要显式发 null")
        XCTAssertEqual(change["effort"] as? String, "high")
    }

    // ── S→C ──

    func testModelsFrame() {
        let menu = self.menu
        XCTAssertEqual(menu.provider, "codex")
        XCTAssertEqual(menu.models.map(\.id), ["gpt-6.1-sol", "gpt-6-luna"])
        XCTAssertEqual(menu.models[1].efforts.map(\.label), ["中", "最高"], "没带 label 用兜底的中文名")
        XCTAssertEqual(menu.initialModel, "gpt-6.1-sol")
        XCTAssertEqual(menu.initialEffort(for: "gpt-6-luna"), "medium")
        XCTAssertFalse(menu.offersDefaultEffort(for: "gpt-6.1-sol"))
        // 自己敲的模型名：借默认模型那几档
        XCTAssertEqual(menu.efforts(for: "gpt-custom").map(\.id), ["low", "high", "ultra"])
    }

    func testOldGatewayListIsEmpty() {
        let menu = ModelMenu(json: [:])
        XCTAssertEqual(menu.initialModel, ModelMenu.customTag)
        XCTAssertTrue(menu.efforts(for: "x").isEmpty)
    }

    func testDefaultsAreNotSent() {
        let menu = self.menu
        XCTAssertNil(ModelPick.modelToSend(menu: menu, selected: "gpt-6.1-sol", custom: ""))
        XCTAssertEqual(ModelPick.modelToSend(menu: menu, selected: "gpt-6-luna", custom: ""), "gpt-6-luna")
        XCTAssertEqual(ModelPick.modelToSend(menu: menu, selected: ModelMenu.customTag, custom: " my-model "), "my-model")
        XCTAssertNil(ModelPick.modelToSend(menu: menu, selected: ModelMenu.customTag, custom: "  "))
        XCTAssertNil(ModelPick.effortToSend(menu: menu, modelID: "gpt-6.1-sol", selected: "low"), "默认档不发")
        XCTAssertEqual(ModelPick.effortToSend(menu: menu, modelID: "gpt-6.1-sol", selected: "ultra"), "ultra")
        XCTAssertNil(ModelPick.effortToSend(menu: menu, modelID: "gpt-6-luna", selected: "ultra"), "这个模型没有这一档")
        XCTAssertNil(ModelPick.effortToSend(menu: nil, modelID: "x", selected: "high"))
    }

    func testClaudeWithoutKnownDefaultOffersDefault() {
        let menu = ModelMenu(provider: "claude", defaultModel: "opus",
                             models: [ModelChoice(id: "opus", efforts: [EffortChoice(id: "low"), EffortChoice(id: "max")])],
                             effortSupported: true)
        XCTAssertTrue(menu.offersDefaultEffort(for: "opus"))
        XCTAssertNil(menu.initialEffort(for: "opus"))
        XCTAssertEqual(ModelPick.effortToSend(menu: menu, modelID: "opus", selected: "max"), "max")
    }

    func testSessionRowChip() {
        let row = AgentSessionInfo(json: [
            "id": .string("s1"), "provider": .string("codex"), "model": .string("gpt-6.1-sol"),
            "model_label": .string("gpt-6.1-sol"), "effort": .string("high"), "effort_label": .string("高"),
            "effort_supported": .bool(true), "model_custom": .bool(true),
        ])
        XCTAssertEqual(row.modelChipText, "gpt-6.1-sol · 高")
        XCTAssertTrue(row.modelCustom)
        let noEffort = AgentSessionInfo(json: ["id": .string("s2"), "model": .string("qwen3.7-max"),
                                               "model_label": .string("Qwen3.7 Max")])
        XCTAssertEqual(noEffort.modelChipText, "Qwen3.7 Max")
        XCTAssertNil(AgentSessionInfo(json: ["id": .string("s3")]).modelChipText, "老网关：不出胶囊")
    }

    // ── 通话时点开胶囊一直闪（2026-11-14）──

    /// 胶囊只认这几样：会话行别的字段（状态、未读、活跃时间）变了，`ModelChipState` 不变 → 不重画。
    func testChipStateIgnoresUnrelatedSessionFields() throws {
        var fields: [String: JSONValue] = ["id": .string("s1"), "provider": .string("codex"),
                                           "model": .string("gpt-6.1-sol"), "model_label": .string("gpt-6.1-sol"),
                                           "effort": .string("high"), "effort_label": .string("高"),
                                           "effort_supported": .bool(true), "status": .string("idle")]
        let before = try XCTUnwrap(ModelChipState(session: AgentSessionInfo(json: fields)))
        fields["status"] = .string("running")
        fields["unread_reports"] = .number(3)
        fields["last_active_at"] = .string("2026-11-14T22:00:00")
        XCTAssertEqual(ModelChipState(session: AgentSessionInfo(json: fields)), before)
        fields["effort"] = .string("low")
        fields["effort_label"] = .string("低")
        XCTAssertNotEqual(ModelChipState(session: AgentSessionInfo(json: fields)), before)
        XCTAssertEqual(before.chipText, "gpt-6.1-sol · 高")
        XCTAssertNil(ModelChipState(session: AgentSessionInfo(json: ["id": .string("s2")])), "老网关：不出胶囊")
    }

    func testModelFetchGateDedupesInFlightAndCaches() {
        var gate = ModelFetchGate()
        XCTAssertTrue(gate.shouldSend(provider: "codex", now: 0))
        XCTAssertFalse(gate.shouldSend(provider: "codex", now: 0.25), "正在问：不重问")
        XCTAssertFalse(gate.shouldSend(provider: "codex", now: 1, force: true), "force 也不重问正在问的")
        XCTAssertTrue(gate.shouldSend(provider: "kimi", now: 1), "别家照问")
        gate.received(provider: "codex", now: 2)
        XCTAssertFalse(gate.shouldSend(provider: "codex", now: 3), "10 分钟内问到过：用手上那份")
        XCTAssertFalse(gate.shouldSend(provider: "codex", now: 2 + ModelFetchGate.cacheTTL - 1))
        XCTAssertTrue(gate.shouldSend(provider: "codex", now: 2 + ModelFetchGate.cacheTTL), "过期了再问")
    }

    func testModelFetchGateForceSkipsCacheAndTimesOut() {
        var gate = ModelFetchGate()
        XCTAssertTrue(gate.shouldSend(provider: "claude", now: 0))
        gate.received(provider: "claude", now: 1)
        XCTAssertTrue(gate.shouldSend(provider: "claude", now: 5, force: true), "新建会话页点「+」：跳过缓存")
        // 问出去没回（断线了）：超时后放行，不会卡死。
        XCTAssertFalse(gate.shouldSend(provider: "claude", now: 5 + ModelFetchGate.inFlightTimeout - 1, force: true))
        XCTAssertTrue(gate.shouldSend(provider: "claude", now: 5 + ModelFetchGate.inFlightTimeout, force: true))
    }
}
