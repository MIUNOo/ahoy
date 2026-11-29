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
    /// 范围很宽、等用户确认的那个文件夹（显示名 + 绝对路径）。nil = 没在问。
    @Published var confirmBroad: (display: String, path: String, message: String)?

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
        case .noToken: loadError = String(localized: "读不到本机口令（data/console_token）。任务服务启动过一次才会生成；数据目录改过的话检查「仓库路径」。")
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
                confirmBroad = (display, path, String(localized: "「\(display)」范围很大，里面什么都有。手机上的会话能读写这里的所有文件。确定要允许吗？"))
                return
            }
            await commit(path: path, confirmBroad: false)
        case .failed(let failure):
            // 预检时 broad 也可能直接回 409 needs_confirm。
            if failure.needsConfirm {
                confirmBroad = (path, path, String(localized: "这个文件夹范围很大，里面什么都有。手机上的会话能读写这里的所有文件。确定要允许吗？"))
            } else {
                actionError = failure.text
            }
        case .unreachable: actionError = String(localized: "连不上任务服务（它在跑吗？）")
        case .noToken: actionError = String(localized: "读不到本机口令（data/console_token）")
        }
    }

    /// 用户在确认框里点了「仍然允许」。
    func confirmBroadAdd() async {
        guard let pending = confirmBroad else { return }
        confirmBroad = nil
        busy = true
        defer { busy = false }
        await commit(path: pending.path, confirmBroad: true)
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
        case .noToken: actionError = String(localized: "读不到本机口令（data/console_token）")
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
        case .noToken: actionError = String(localized: "读不到本机口令（data/console_token）")
        }
    }

    func clearError() { actionError = nil }
}
#endif
