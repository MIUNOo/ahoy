// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import Foundation

/// 控制台「允许的文件夹」那一页背后的活（2026-11-28）。名单 = `.env ALLOWED_DIRS`（只读，标「来自 .env」）
/// + 这里加的（`data/allowed_dirs.json`，可删）。**加 / 删立刻生效，不用重启任务服务。**
@MainActor
final class AllowedDirsConsole: ObservableObject {
    @Published private(set) var board: AllowedDirsBoard?
    /// 拉不到名单时给人看的那句（任务服务没在跑 / 是旧版 / 口令对不上）。
    @Published private(set) var loadError: String?
    /// 添加 / 移除没成的那句（硬拒绝的原因原样来自服务端）。
    @Published private(set) var actionError: String?
    @Published private(set) var busy = false
    /// 范围很宽、等用户确认的文件夹，按来的顺序排着（`BroadConfirmQueue`，2026-12-07：一次拖进来几个时一个个问，
    /// 不再后来的盖掉先来的）。页面上显示最前面那个。**只有用户在这台 Mac 上点「仍然允许」才会真的加。**
    @Published private(set) var broadQueue = BroadConfirmQueue()

    /// 现在该问的那个；nil = 没在问。
    var confirmBroad: BroadConfirmQueue.Item? { broadQueue.current }

    private var api: ConsoleAPI?

    func load(_ api: ConsoleAPI) async {
        self.api = api
        await reload()
    }

    func reload() async {
        guard let api else { return }
        switch await api.request("GET", "allowed-dirs") {
        case .ok(let data):
            if let board = AllowedDirsBoard(body: data) {
                self.board = board
                loadError = nil
            } else {
                loadError = String(localized: "任务服务的回复看不懂")
            }
        case .unreachable: loadError = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: loadError = ServiceTexts.consoleTokenMissingLong(api.mode)
        case .failed(let failure): loadError = failure.text
        }
    }

    /// 添加一个文件夹：先预检（硬拒绝直接说原因；范围很宽的弹确认），再加。
    func add(path: String) async {
        guard let api, !busy else { return }
        busy = true
        defer { busy = false }
        actionError = nil
        switch await api.request("POST", "allowed-dirs/check", body: ["path": .string(path)]) {
        case .ok(let data):
            let object = (try? JSONDecoder().decode(JSONValue.self, from: data))?.objectValue
            let warnings = (object?["warnings"]?.arrayValue ?? []).compactMap(\.stringValue)
            let display = object?["display"]?.stringValue ?? path
            if warnings.contains("broad") {
                broadQueue.enqueue(.init(path: path, display: display))
                return
            }
            await commit(path: path, confirmBroad: false)
        case .failed(let failure):
            // 预检时 broad 也可能直接回 409 needs_confirm。
            if failure.needsConfirm {
                broadQueue.enqueue(.init(path: path))
            } else {
                actionError = failure.text
            }
        case .unreachable: actionError = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: actionError = ServiceTexts.consoleTokenMissing(api.mode)
        }
    }

    /// 用户在确认卡片里点了「仍然允许」：加最前面那个，然后轮到下一个（还有的话）。
    func confirmBroadAdd() async {
        guard !busy, let pending = broadQueue.resolveCurrent() else { return }
        busy = true
        defer { busy = false }
        await commit(path: pending.path, confirmBroad: true)
    }

    /// 用户点了「取消」：最前面那个不加，轮到下一个。
    func cancelBroad() {
        broadQueue.resolveCurrent()
    }

    private func commit(path: String, confirmBroad: Bool) async {
        guard let api else { return }
        var body: [String: JSONValue] = ["path": .string(path)]
        if confirmBroad { body["confirm_broad"] = .bool(true) }
        switch await api.request("POST", "allowed-dirs", body: body) {
        case .ok(let data):
            if let board = AllowedDirsBoard(body: data) { self.board = board }
            AppLog.info("允许的文件夹：加了一个")
        case .failed(let failure): actionError = failure.text
        case .unreachable: actionError = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: actionError = ServiceTexts.consoleTokenMissing(api.mode)
        }
    }

    func remove(_ dir: AllowedDir) async {
        guard let api, !busy, dir.removable else { return }
        busy = true
        defer { busy = false }
        actionError = nil
        switch await api.request("DELETE", "allowed-dirs", query: [URLQueryItem(name: "path", value: dir.path)]) {
        case .ok(let data):
            if let board = AllowedDirsBoard(body: data) { self.board = board }
            AppLog.info("允许的文件夹：移了一个")
        case .failed(let failure): actionError = failure.text
        case .unreachable: actionError = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: actionError = ServiceTexts.consoleTokenMissing(api.mode)
        }
    }

    func clearError() { actionError = nil }
}
#endif
