// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 选项目（2026-11-28，`docs/2026-11-28-选项目.md`）：列表分组 / 搜索 / 默认、申请访问的状态机、
/// 帧的编解码、老网关退回文本框；Mac 控制台那边的名单解码、申请队列、口令路径。
final class ProjectPickerTests: XCTestCase {
    private func fields(_ frame: ClientFrame) throws -> [String: Any] {
        let data = try XCTUnwrap(try frame.jsonString().data(using: .utf8))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private let listJSON = """
    {"type":"projects","default_id":"p_aaaaaaaaaaaaaaaa","items":[
      {"id":"p_aaaaaaaaaaaaaaaa","name":"speech2agent","path":"~/Projects/speech2agent","allowed":true,"access":"listed","branch":"main","last_used":1795939200,"sources":["session"],"favorite":true},
      {"id":"p_bbbbbbbbbbbbbbbb","name":"blog-site","path":"~/Projects/blog-site","allowed":true,"access":"listed","branch":null,"last_used":1795930000,"sources":["claude"],"favorite":false},
      {"id":"p_cccccccccccccccc","name":"api","path":"~/Projects/api","allowed":true,"access":"listed","branch":"dev","last_used":null,"sources":["git"],"favorite":false},
      {"id":"p_dddddddddddddddd","name":"foo","path":"~/code/foo","allowed":false,"access":"none","branch":null,"last_used":1795900000,"sources":["claude"],"favorite":false},
      {"name":"没有 id 的丢掉"}
    ]}
    """

    private func list() throws -> ProjectList {
        guard case .projects(let list) = try XCTUnwrap(ServerFrame.decode(listJSON)) else { throw XCTSkip("not projects") }
        return list
    }

    // ── 帧 ──

    func testProjectsFrameDecode() throws {
        let list = try list()
        XCTAssertEqual(list.items.map(\.id), ["p_aaaaaaaaaaaaaaaa", "p_bbbbbbbbbbbbbbbb", "p_cccccccccccccccc", "p_dddddddddddddddd"])
        XCTAssertEqual(list.defaultID, "p_aaaaaaaaaaaaaaaa")
        XCTAssertEqual(list.items[0].branch, "main")
        XCTAssertNil(list.items[1].branch)
        XCTAssertFalse(list.items[3].allowed)
        XCTAssertEqual(list.items[0].lastUsed, 1795939200)
    }

    func testEmptyProjectsFrameIsOldTaskServer() throws {
        guard case .projects(let list) = ServerFrame.decode(#"{"type":"projects","items":[],"default_id":null}"#) else { return XCTFail() }
        XCTAssertTrue(list.items.isEmpty)
        XCTAssertNil(list.defaultID)
    }

    func testProjectAccessFrame() throws {
        guard case .projectAccess(let access) = ServerFrame.decode(
            #"{"type":"project_access","request_id":"r1","id":"p_dddddddddddddddd","state":"allowed_once","message":"ok"}"#
        ) else { return XCTFail() }
        XCTAssertEqual(access, ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: .allowedOnce, message: "ok"))
    }

    func testDirectoryErrorsBecomeProjectErrors() throws {
        guard case .projectError(let error) = ServerFrame.decode(
            #"{"type":"error","message":"不在名单里","code":"workdir_not_allowed","project_id":"p_dddddddddddddddd","can_request":true}"#
        ) else { return XCTFail() }
        XCTAssertTrue(error.offersRequest)
        XCTAssertEqual(error.projectID, "p_dddddddddddddddd")
        // 别的 code 还是普通 error。
        guard case .error(let message, let code) = ServerFrame.decode(#"{"type":"error","message":"x","code":"no_audio"}"#) else { return XCTFail() }
        XCTAssertEqual(message, "x"); XCTAssertEqual(code, "no_audio")
        // 申请被限流：普通 error（AppModel 认 access_ 前缀）。
        guard case .error(_, let rate) = ServerFrame.decode(#"{"type":"error","message":"慢点","code":"access_rate"}"#) else { return XCTFail() }
        XCTAssertEqual(rate, "access_rate")
    }

    func testClientFramesEncode() throws {
        XCTAssertEqual(try ClientFrame.projectsFetch().jsonString(), #"{"type":"projects_fetch"}"#)
        XCTAssertEqual(try ClientFrame.projectsFetch(refresh: true).jsonString(), #"{"refresh":true,"type":"projects_fetch"}"#)
        XCTAssertEqual(try ClientFrame.projectFavorite(id: "p_a", on: true).jsonString(), #"{"id":"p_a","on":true,"type":"project_favorite"}"#)
        XCTAssertEqual(try ClientFrame.projectAccessRequest(id: "p_a", path: nil).jsonString(), #"{"id":"p_a","type":"project_access_request"}"#)
        XCTAssertEqual(try ClientFrame.projectAccessRequest(id: nil, path: "~/x").jsonString(), #"{"path":"~/x","type":"project_access_request"}"#)
    }

    func testSessionOpenCarriesProjectIDAndRawWorkdir() throws {
        let byID = try fields(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: nil, projectID: "p_aaaaaaaaaaaaaaaa"))
        XCTAssertEqual(byID["project_id"] as? String, "p_aaaaaaaaaaaaaaaa")
        XCTAssertNil(byID["workdir"])
        // 手输的 `~` 原样发，不在手机上展开。
        let manual = try fields(.sessionOpen(sessionID: "new", afterSeq: 0, workdir: "~/code/foo"))
        XCTAssertEqual(manual["workdir"] as? String, "~/code/foo")
        XCTAssertNil(manual["project_id"])
    }

    // ── 列表：分组 / 搜索 / 默认 ──

    func testSectionsGroupFavoritesRecentAndRest() throws {
        let sections = try list().sections()
        XCTAssertEqual(sections.map(\.kind), [.favorites, .recent, .onMac])
        XCTAssertEqual(sections[0].items.map(\.name), ["speech2agent"])
        // 「最近」里不重复收藏的；没权限但用过的（foo）在最近里，灰着。
        XCTAssertEqual(sections[1].items.map(\.name), ["blog-site", "foo"])
        XCTAssertEqual(sections[2].items.map(\.name), ["api"])
    }

    func testSearchMatchesNamePathBranchAllWords() throws {
        let list = try list()
        XCTAssertEqual(list.sections(matching: "BLOG").flatMap(\.items).map(\.name), ["blog-site"])
        XCTAssertEqual(list.sections(matching: "code foo").flatMap(\.items).map(\.name), ["foo"])
        XCTAssertEqual(list.sections(matching: "dev").flatMap(\.items).map(\.name), ["api"])
        XCTAssertTrue(list.sections(matching: "nope").isEmpty)
        XCTAssertEqual(list.sections(matching: "  ").flatMap(\.items).count, 4)
    }

    func testDefaultSelectionIsDefaultID() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(list: try list())
        XCTAssertEqual(state.choice, .project("p_aaaaaaaaaaaaaaaa"))
        XCTAssertTrue(state.canStart)
        XCTAssertEqual(state.openTarget.projectID, "p_aaaaaaaaaaaaaaaa")
        XCTAssertEqual(state.openTarget.workdir, "")
    }

    func testPrepareKeepsExistingChoiceElseDefault() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(list: try list())
        state.select("p_bbbbbbbbbbbbbbbb")
        state.prepareForNewSession()
        XCTAssertEqual(state.choice, .project("p_bbbbbbbbbbbbbbbb"))
        state.choice = .project("p_gone")
        state.prepareForNewSession()
        XCTAssertEqual(state.choice, .project("p_aaaaaaaaaaaaaaaa"))
    }

    func testSelectedProjectDisappearingFallsBack() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(list: try list())
        state.select("p_bbbbbbbbbbbbbbbb")
        var smaller = try list()
        smaller.items.removeAll { $0.id == "p_bbbbbbbbbbbbbbbb" }
        state.receive(list: smaller)
        XCTAssertEqual(state.choice, .project("p_aaaaaaaaaaaaaaaa"))
    }

    func testFavoriteIsOptimistic() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(list: try list())
        state.setFavoriteLocally("p_cccccccccccccccc", on: true)
        XCTAssertEqual(state.list?.sections().first?.items.map(\.name), ["speech2agent", "api"])
    }

    func testManualPathIsSentRaw() {
        var state = ProjectPickerState(supported: true)
        state.selectManual("  ~/code/foo ")
        XCTAssertEqual(state.choice, .manual("~/code/foo"))
        XCTAssertTrue(state.canStart)
        XCTAssertEqual(state.openTarget.workdir, "~/code/foo")
        XCTAssertNil(state.openTarget.projectID)
    }

    func testCanStartRules() throws {
        var state = ProjectPickerState(supported: true)
        // 还没拿到列表 / 列表空（锁着、老 task-server）：让服务端用默认目录说话。
        XCTAssertTrue(state.canStart)
        state.receive(list: .empty)
        XCTAssertTrue(state.isEmptyList)
        XCTAssertTrue(state.canStart)
        // 有列表：没选不能开始；选了没权限的不能开始。
        var full = try list()
        full.defaultID = nil
        state = ProjectPickerState(supported: true)
        state.receive(list: full)
        XCTAssertEqual(state.choice, .none)
        XCTAssertFalse(state.canStart)
        state.select("p_dddddddddddddddd")
        XCTAssertFalse(state.canStart)
        state.select("p_cccccccccccccccc")
        XCTAssertTrue(state.canStart)
    }

    // ── 老网关 ──

    func testOldGatewayKeepsTheTextField() {
        XCTAssertEqual(GatewayProjectsCapability.supports(["images", "mute"]), false)
        XCTAssertEqual(GatewayProjectsCapability.supports(["images", "projects"]), true)
        XCTAssertNil(GatewayProjectsCapability.supports(nil))
        XCTAssertFalse(ProjectPickerState(supported: false).usesPicker)
        XCTAssertFalse(ProjectPickerState(supported: nil).usesPicker)
        XCTAssertTrue(ProjectPickerState(supported: true).usesPicker)
    }

    // ── 申请访问的状态机 ──

    private func lockedState() throws -> ProjectPickerState {
        var state = ProjectPickerState(supported: true)
        var full = try list()
        full.defaultID = "p_dddddddddddddddd"
        state.receive(list: full)
        return state
    }

    func testRequestPendingThenAllowedOnceSelectsAndEnables() throws {
        var state = try lockedState()
        XCTAssertFalse(state.canStart)
        XCTAssertTrue(state.access.begin(projectID: "p_dddddddddddddddd"))
        XCTAssertEqual(state.access.phase, .sending)
        // 重复点不重发。
        XCTAssertFalse(state.access.begin(projectID: "p_dddddddddddddddd"))
        state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: .pending, message: ""))
        XCTAssertEqual(state.access.phase, .pending)
        XCTAssertTrue(state.access.isWaiting)
        XCTAssertFalse(state.canStart)
        state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: .allowedOnce, message: ""))
        XCTAssertEqual(state.access.phase, .granted(persistent: false))
        XCTAssertEqual(state.choice, .project("p_dddddddddddddddd"))
        XCTAssertTrue(state.canStart)
        XCTAssertEqual(state.selectedItem?.access, "once")
    }

    func testAddedIsPersistent() throws {
        var state = try lockedState()
        _ = state.access.begin(projectID: "p_dddddddddddddddd")
        state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: .added, message: ""))
        XCTAssertEqual(state.access.phase, .granted(persistent: true))
        XCTAssertEqual(state.selectedItem?.access, "listed")
    }

    func testDeniedAndExpiredShowMessage() throws {
        for (raw, text) in [(ProjectAccess.State.denied, "Mac 拒绝了"), (.expired, "超时了")] {
            var state = try lockedState()
            _ = state.access.begin(projectID: "p_dddddddddddddddd")
            state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: raw, message: text))
            XCTAssertEqual(state.access.phase, .refused(text))
            XCTAssertFalse(state.canStart)
            // 被拒之后可以再申请。
            XCTAssertTrue(state.access.begin(projectID: "p_dddddddddddddddd"))
        }
    }

    func testFramesForAnotherRequestAreIgnored() throws {
        var state = try lockedState()
        _ = state.access.begin(projectID: "p_dddddddddddddddd")
        state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_dddddddddddddddd", state: .pending, message: ""))
        state.receive(access: ProjectAccess(requestID: "r2", projectID: "p_dddddddddddddddd", state: .denied, message: "别人的"))
        XCTAssertEqual(state.access.phase, .pending)
        state.receive(access: ProjectAccess(requestID: "r1", projectID: "p_other", state: .denied, message: "别的项目"))
        XCTAssertEqual(state.access.phase, .pending)
    }

    func testRateLimitFailsTheWaitingRequest() throws {
        var state = try lockedState()
        _ = state.access.begin(projectID: "p_dddddddddddddddd")
        state.receiveAccessFailure("申请太频繁")
        XCTAssertEqual(state.access.phase, .refused("申请太频繁"))
        // 没在等的时候来一句失败不改状态。
        var idle = ProjectAccessFlow()
        idle.fail("x")
        XCTAssertEqual(idle.phase, .idle)
    }

    func testSessionCreationDeniedOffersRequestThenGrantClearsDenial() throws {
        var state = try lockedState()
        state.receive(error: ProjectError(message: "不在名单里", code: "workdir_not_allowed",
                                          projectID: "p_dddddddddddddddd", canRequest: true))
        XCTAssertEqual(state.denial?.offersRequest, true)
        // 没有 can_request（比如手输的路径不存在）不给申请按钮。
        XCTAssertFalse(ProjectError(message: "x", code: "workdir_not_allowed", projectID: nil, canRequest: true).offersRequest)
        XCTAssertFalse(ProjectError(message: "x", code: "workdir_missing", projectID: "p_a", canRequest: true).offersRequest)
        _ = state.access.begin(projectID: "p_dddddddddddddddd")
        state.receive(access: ProjectAccess(requestID: "r", projectID: "p_dddddddddddddddd", state: .allowedOnce, message: ""))
        XCTAssertNil(state.denial)
    }

    func testNoAllowedDirsShowsLockedMessageUntilListArrives() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(error: ProjectError(message: "Mac 上没有允许的文件夹", code: "no_allowed_dirs"))
        XCTAssertEqual(state.lockedMessage, "Mac 上没有允许的文件夹")
        state.receive(list: try list())
        XCTAssertNil(state.lockedMessage)
    }

    func testUnknownProjectClearsSelection() throws {
        var state = ProjectPickerState(supported: true)
        state.receive(list: try list())
        state.receive(error: ProjectError(message: "", code: "project_unknown"))
        XCTAssertEqual(state.choice, .none)
    }

    func testRelativeTime() {
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        XCTAssertEqual(ProjectTime.relative(1_800_000_000 - 7200, now: now, locale: Locale(identifier: "en_US")), "2 hr. ago")
        XCTAssertNotNil(ProjectTime.relative(1_800_000_000 - 7200, now: now, locale: Locale(identifier: "zh_CN"))?.contains("小时"))
        XCTAssertNil(ProjectTime.relative(nil))
    }

    // ── Mac 控制台 ──

    func testAllowedDirsBoardDecode() throws {
        let body = Data("""
        {"dirs":[{"path":"/Users/me/Projects","display":"~/Projects","name":"Projects","source":"env","removable":false,"exists":true,"added_at":1,"broad":false},
                 {"path":"/Users/me/code","display":"~/code","name":"code","source":"managed","removable":true,"exists":false,"added_at":2,"broad":true},
                 {"nope":1}],"count":2,"locked":false}
        """.utf8)
        let board = try XCTUnwrap(AllowedDirsBoard(body: body))
        XCTAssertEqual(board.dirs.count, 2)
        XCTAssertEqual(board.dirs[0].source, .env)
        XCTAssertFalse(board.dirs[0].removable)
        XCTAssertTrue(board.dirs[1].removable)
        XCTAssertFalse(board.dirs[1].exists)
        XCTAssertFalse(board.locked)
        XCTAssertNil(AllowedDirsBoard(body: Data(#"{"detail":"Not Found"}"#.utf8)))
        XCTAssertTrue(try XCTUnwrap(AllowedDirsBoard(body: Data(#"{"dirs":[],"locked":true}"#.utf8))).locked)
    }

    func testConsoleFailures() {
        let broad = ConsoleFailure(status: 409, body: Data(#"{"detail":"范围很大","code":"path_is_broad","needs_confirm":true}"#.utf8))
        XCTAssertTrue(broad.needsConfirm)
        let hard = ConsoleFailure(status: 403, body: Data(#"{"detail":"不能加主目录","code":"path_is_home_or_above"}"#.utf8))
        XCTAssertFalse(hard.needsConfirm)
        XCTAssertEqual(hard.text, "不能加主目录")
        // 旧版任务服务：框架自带的 404（没有 code）→ 不显示英文原话。
        let old = ConsoleFailure(status: 404, body: Data(#"{"detail":"Not Found"}"#.utf8))
        XCTAssertEqual(old.message, "")
        XCTAssertFalse(old.text.isEmpty)
        XCTAssertNotEqual(old.text, "Not Found")
    }

    /// 2026-12-07 真机（打包模式）：在「允许的文件夹」里加文件夹，看到服务端那句「这个操作只能在这台 Mac 的控制台上做」。
    /// 发请求的就是这台 Mac 的控制台——那句话照搬出来是错的；真实原因是应答的进程不认我们的口令。
    func testConsoleOnlyIsNeverShownVerbatimToTheConsoleItself() {
        let body = Data(#"{"detail":"这个操作只能在这台 Mac 的控制台上做","code":"console_only"}"#.utf8)
        let rejected = ConsoleFailure(status: 403, body: body)
        XCTAssertTrue(rejected.consoleRejected)
        XCTAssertEqual(rejected.code, "console_only")
        XCTAssertFalse(rejected.text.contains("只能在这台 Mac 的控制台上做"), rejected.text)
        XCTAssertTrue(rejected.text.contains("口令"), rejected.text)
        XCTAssertFalse(rejected.needsConfirm)
        // 不带 code 的 403（别的程序回的）同样算。
        XCTAssertTrue(ConsoleFailure(status: 403, body: Data(#"{"detail":"Forbidden"}"#.utf8)).consoleRejected)
        // 真的硬拒绝（主目录、系统目录、读不了）不算：原因照服务端说的原样显示。
        for code in ["path_is_home_or_above", "path_is_system", "path_is_sensitive", "path_no_access"] {
            let hard = ConsoleFailure(status: 403, body: Data(#"{"detail":"原因","code":"\#(code)"}"#.utf8))
            XCTAssertFalse(hard.consoleRejected, code)
            XCTAssertEqual(hard.text, "原因")
        }
    }

    func testConsoleRejectionSaysWhichServerAnswered() {
        // 自己这份任务服务没在跑、端口上却有人应答：是别人的任务服务。
        let foreign = ConsoleRejection.text(ownServiceRunning: false, port: 8091, mode: .bundled)
        XCTAssertTrue(foreign.contains("8091"), foreign)
        XCTAssertTrue(foreign.contains("不是 Ahoy 自己的任务服务"), foreign)
        XCTAssertTrue(foreign.contains("高级设置"), foreign)
        XCTAssertFalse(foreign.contains(".env"), foreign)
        let foreignRepo = ConsoleRejection.text(ownServiceRunning: false, port: 8091, mode: .repository)
        XCTAssertTrue(foreignRepo.contains("TASK_SERVER_PORT"), foreignRepo)
        // 自己这份在跑 / 不知道：口令过期或端口上另有其人，重启任务服务。
        for running in [true, nil] as [Bool?] {
            let stale = ConsoleRejection.text(ownServiceRunning: running, port: 18091, mode: .bundled)
            XCTAssertTrue(stale.contains("18091") && stale.contains("重启任务服务"), stale)
        }
        XCTAssertFalse(ConsoleRejection.text(ownServiceRunning: nil, port: nil, mode: .repository).isEmpty)
        XCTAssertEqual(ConsoleRejection.port(of: "http://127.0.0.1:18091"), 18091)
        XCTAssertNil(ConsoleRejection.port(of: "http://127.0.0.1"))
        // 日志那一行：只有端口和状态。
        let line = ConsoleRejection.logLine(ownServiceRunning: false, port: 8091)
        XCTAssertTrue(line.contains("8091") && line.contains("没在跑"), line)
        XCTAssertFalse(line.contains("/"), line)
    }

    func testAccessRequestDecodeAndStale() throws {
        let body = Data("""
        {"requests":[{"id":"r1","state":"pending","name":"foo","path":"~/code/foo","full_path":"/Users/x/code/foo","project_id":"p_dddddddddddddddd","requested_at":1000,"expires_at":1300},{"id":"r2","state":"denied","name":"bar","path":"~/bar","requested_at":1000,"expires_at":1300}]}
        """.utf8)
        let requests = try XCTUnwrap(AccessRequest.list(body: body))
        XCTAssertEqual(requests.count, 2)
        XCTAssertEqual(requests[0].path, "~/code/foo")
        XCTAssertFalse(requests[0].isStale(now: Date(timeIntervalSince1970: 1299)))
        XCTAssertTrue(requests[0].isStale(now: Date(timeIntervalSince1970: 1300)))
        XCTAssertTrue(requests[1].isStale(now: Date(timeIntervalSince1970: 1001)))
        XCTAssertNil(AccessRequest.list(body: Data("[]".utf8)))
    }

    func testQueueAnnouncesOnceAndDropsStale() {
        func request(_ id: String, expires: TimeInterval = 1300) -> AccessRequest {
            AccessRequest(id: id, name: id, path: "~/\(id)", requestedAt: 1000, expiresAt: expires)
        }
        var queue = AccessRequestQueue()
        let t0 = Date(timeIntervalSince1970: 1100)
        XCTAssertEqual(queue.update(with: [request("a")], now: t0).map(\.id), ["a"])
        // 同一条下一轮不再弹，但还在待处理里。
        XCTAssertTrue(queue.update(with: [request("a"), request("b")], now: t0).map(\.id) == ["b"])
        XCTAssertEqual(queue.pending.map(\.id), ["a", "b"])
        // 过期的从待处理里没了；本地时钟先到点也收。
        XCTAssertTrue(queue.update(with: [request("a"), request("b")], now: Date(timeIntervalSince1970: 1400)).isEmpty)
        XCTAssertTrue(queue.pending.isEmpty)
        var local = AccessRequestQueue()
        _ = local.update(with: [request("a")], now: t0)
        local.expire(now: Date(timeIntervalSince1970: 1301))
        XCTAssertTrue(local.pending.isEmpty)
        local.remove("zzz")
    }

    func testDecisionWireNames() {
        XCTAssertEqual(AccessDecision.allCases.map(\.rawValue), ["deny", "allow_once", "add_to_list"])
    }

    func testConsoleTokenLocation() {
        XCTAssertEqual(ConsoleToken.fileURL(repoRoot: "/r/x", taskDBPath: nil).path, "/r/x/data/console_token")
        XCTAssertEqual(ConsoleToken.fileURL(repoRoot: "/r/x", taskDBPath: "./var/t.db").path, "/r/x/var/console_token")
        XCTAssertEqual(ConsoleToken.fileURL(repoRoot: "/r/x", taskDBPath: "/abs/d/t.db").path, "/abs/d/console_token")
        XCTAssertEqual(ConsoleToken.fileURL(repoRoot: "/r/x", taskDBPath: "  ").path, "/r/x/data/console_token")
        XCTAssertNil(ConsoleToken.parse("short"))
        XCTAssertEqual(ConsoleToken.parse(String(repeating: "a", count: 43) + "\n"), String(repeating: "a", count: 43))
    }

    func testConsoleLanguageHeaderOnlyForEnglish() {
        XCTAssertEqual(ConsoleLanguageHeader.value(for: .en), "en")
        XCTAssertNil(ConsoleLanguageHeader.value(for: .zh))
    }
}

/// 管理接口的地址要拼得出来（2026-11-28 真机：baseURL 不带路径时拼出 nil，面板一直说「连不上任务服务」）。
final class ConsoleAPIURLTests: XCTestCase {
    func testBaseURLWithoutPathStillBuildsAURL() {
        let url = ConsoleEndpoint.url(baseURL: "http://127.0.0.1:8091", path: "allowed-dirs")
        XCTAssertEqual(url?.absoluteString, "http://127.0.0.1:8091/allowed-dirs")
    }

    func testNestedPathAndQuery() {
        let url = ConsoleEndpoint.url(baseURL: "http://127.0.0.1:8091/", path: "projects/access-requests/abc/resolve")
        XCTAssertEqual(url?.absoluteString, "http://127.0.0.1:8091/projects/access-requests/abc/resolve")
        let withQuery = ConsoleEndpoint.url(baseURL: "http://127.0.0.1:8091", path: "allowed-dirs",
                                       query: [URLQueryItem(name: "path", value: "/a b")])
        XCTAssertEqual(withQuery?.absoluteString, "http://127.0.0.1:8091/allowed-dirs?path=/a%20b")
    }
}
