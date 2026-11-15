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
