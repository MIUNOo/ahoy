// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// 控制台「…」›「允许的文件夹…」弹出来的这一页（2026-11-28，选项目）。
///
/// 会话只能在这里列出的文件夹里干活（安全边界）。点「添加文件夹…」选，或者把文件夹拖进来，
/// **立刻生效，不用改 `.env`、不用重启**。`.env` 里 `ALLOWED_DIRS` 写的是初始名单，这里标「来自 .env」、只读。
/// 系统目录、主目录、密钥目录会被拒绝（原因照服务端说的原样显示）；`~/code` 这类范围很大的会先问一句。
struct AllowedDirsSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @StateObject private var console = AllowedDirsConsole()
    @State private var dropTargeted = false

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            SheetHeader(title: String(localized: "允许的文件夹"),
                        detail: String(localized: "手机上的会话只能在这些文件夹里读写。添加后立刻生效；移除后，里面已有的会话下一句话起就不能再用。"))

            if let error = console.loadError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.callout).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true)
            } else if let board = console.board {
                if board.locked {
                    Label("还没有允许的文件夹：手机现在建不了会话。先添加一个。", systemImage: "lock.fill")
                        .font(.callout).foregroundStyle(StatusTone.waiting.color)
                        .fixedSize(horizontal: false, vertical: true)
                }
                list(board)
            } else {
                HStack(spacing: Theme.Space.m) {
                    ProgressView().controlSize(.small)
                    Text("正在读名单…").font(.callout).foregroundStyle(.secondary)
                }
            }

            if let error = console.actionError {
                Label(error, systemImage: "xmark.octagon.fill")
                    .font(.callout).foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }

            // 范围很大的文件夹要再确认一次。直接写在这一页里，不弹 alert：
            // 2026-12-06 真机上 alert 弹不出来（预检过了却没有下一步），绑定的 set 还在视图更新里改状态。
            // 2026-12-07：桌面 / 文稿 / 下载里的任何文件夹都会走到这里（任务服务的规矩），所以这张卡片读起来得是
            // 「再确认一次」而不是「不让加」：说清允许的是哪个、允许了会怎样、为什么问；主按钮就是「仍然允许」。
            // 一次拖进来几个就排着队一个个问（`BroadConfirmQueue`）。
            if let pending = console.confirmBroad {
                VStack(alignment: .leading, spacing: Theme.Space.m) {
                    Label(pending.title, systemImage: "questionmark.folder.fill")
                        .font(.headline)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(pending.message)
                        .font(.callout)
                        .fixedSize(horizontal: false, vertical: true)
                    HStack {
                        if let note = console.broadQueue.waitingNote {
                            Text(note).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("取消", role: .cancel) { console.cancelBroad() }
                            .disabled(console.busy)
                        Button("仍然允许") { Task { await console.confirmBroadAdd() } }
                            .buttonStyle(.borderedProminent)
                            .disabled(console.busy)
                    }
                }
                .padding(Theme.Space.l)
                .cardBackground()
            }

            HStack {
                Button { chooseFolder() } label: { Label("添加文件夹…", systemImage: "plus") }
                    .disabled(console.busy || console.loadError != nil || console.confirmBroad != nil)
                Text("或把文件夹拖进来").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(Theme.Space.xl)
        .frame(minWidth: 460, idealWidth: 520, minHeight: 320)
        .overlay {
            if dropTargeted {
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [6]))
                    .padding(Theme.Space.s)
                    .allowsHitTesting(false)
            }
        }
        .dropDestination(for: URL.self) { urls, _ in
            let folders = urls.filter { $0.isFileURL && isDirectory($0) }
            guard !folders.isEmpty else {
                return false
            }
            // 访达拖进来的可能是「文件引用」写法的地址（file:///.file/id=…），`path` 不是真路径：先换成路径写法。
            let paths = folders.map { DroppedFolder.path(of: $0) }
            Task { for path in paths { await console.add(path: path) } }
            return true
        } isTargeted: { dropTargeted = $0 }
        .task { await console.load(model.consoleAPI()) }
        // 名单在别处变了也跟上（2026-11-28 真机：在申请小窗里点了「加入名单」，这一页过一会才出现）：
        // 小窗处理完会发通知，立刻重拉；另外开着的时候每 3 秒拉一次（改 .env、别的窗口加的也算）。
        .onReceive(NotificationCenter.default.publisher(for: .allowedDirsChanged)) { _ in
            Task { await console.reload() }
        }
        .task {
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(3))
                if !console.busy { await console.reload() }
            }
        }
    }

    private func list(_ board: AllowedDirsBoard) -> some View {
        VStack(spacing: 0) {
            ForEach(board.dirs) { dir in
                row(dir)
                if dir.id != board.dirs.last?.id { Divider() }
            }
            if board.dirs.isEmpty {
                Text("（空）").font(.callout).foregroundStyle(.secondary).padding(Theme.Space.l)
            }
        }
        .padding(.horizontal, Theme.Space.l)
        .cardBackground()
    }

    private func row(_ dir: AllowedDir) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Image(systemName: dir.exists ? "folder.fill" : "folder.badge.questionmark")
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                Text(dir.display).font(.body).lineLimit(1).truncationMode(.middle)
                if dir.source == .env {
                    // 打包模式说「来自设置文件」（2026-12-06，§1.3 F）。
                    Text(ServiceTexts.fromConfigFile(model.serviceHome.mode)).font(.caption).foregroundStyle(.secondary)
                } else if !dir.exists {
                    Text("这个文件夹找不到了").font(.caption).foregroundStyle(StatusTone.waiting.color)
                }
            }
            Spacer(minLength: Theme.Space.s)
            if dir.removable {
                Button("移除") { Task { await console.remove(dir) } }
                    .disabled(console.busy)
            }
        }
        .padding(.vertical, Theme.Space.m)
        .accessibilityElement(children: .combine)
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        panel.canCreateDirectories = false
        panel.prompt = String(localized: "允许")
        panel.message = String(localized: "选要让手机上的会话读写的文件夹")
        guard panel.runModal() == .OK else { return }
        let urls = panel.urls
        Task { for url in urls { await console.add(path: DroppedFolder.path(of: url)) } }
    }

    private func isDirectory(_ url: URL) -> Bool {
        (try? url.resourceValues(forKeys: [.isDirectoryKey]))?.isDirectory == true
    }
}

/// 拖进来 / 选中的文件夹 → 发给任务服务的绝对路径（2026-12-07）。
enum DroppedFolder {
    static func path(of url: URL) -> String {
        ((url as NSURL).filePathURL ?? url).standardizedFileURL.path
    }
}
#endif
