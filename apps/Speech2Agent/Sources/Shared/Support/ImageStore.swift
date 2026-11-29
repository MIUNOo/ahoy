// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 图片字节的取用和缓存（2026-11-01，`docs/2026-11-01-发图片.md`）。
///
/// transcript 里「▶ 你：…」下面那排缩略图、托盘里别的设备传的图、点开看的大图，都按
/// `ImageKey`（会话 + 图片 id + 缩略 / 原图）来这里要。三层：
///
/// 1. **内存**（`loads`，视图盯着它）；
/// 2. **磁盘**（`Caches/speech2agent-images/<会话>/<id>.<thumb|full>.jpg`）：图片按 id 永不变，
///    取过一次就一直有效——App 重启、归档的会话再点开都不用再从 Mac 拉。系统空间紧了会清
///    Caches，清了就再取一次；
/// 3. **网关**：`image_fetch` → `image` 帧。同一张同时只发一次，20 秒没回来算失败（下次再要再发）。
///
/// 自己传的图在收到 `image_ack` 时直接 `seed` 进来（本机本来就有字节），不再取。
///
/// 单独一个 ObservableObject（不挂在 AppModel 的 @Published 上）：缩略图一张张到，只该
/// 刷新那几张缩略图，不该把整个会话页连同 transcript 都重算一遍。
@MainActor
final class ImageStore: ObservableObject {
    @Published private(set) var loads: [ImageKey: ImageLoad] = [:]

    /// 发帧（AppModel 接到 `GatewayClient.send`）。返回 false = 没连上。
    var send: (ClientFrame) -> Bool = { _ in false }

    private var timeouts: [ImageKey: Task<Void, Never>] = [:]
    private static let fetchTimeoutSeconds = 20

    private let directory: URL? = {
        guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
        else { return nil }
        return caches.appendingPathComponent("speech2agent-images", isDirectory: true)
    }()

    func load(_ key: ImageKey) -> ImageLoad? { loads[key] }

    /// 要一张。已经有了 / 正在取就什么都不做。
    func request(_ key: ImageKey) {
        switch loads[key] {
        case .loaded, .loading: return
        case .failed, nil: break
        }
        if let data = readDisk(key) {
            loads[key] = .loaded(data)
            return
        }
        guard !key.sessionID.isEmpty, !key.imageID.isEmpty else {
            loads[key] = .failed(String(localized: "不知道是哪张图"))
            return
        }
        guard send(.imageFetch(sessionID: key.sessionID, imageID: key.imageID, variant: key.variant)) else {
            loads[key] = .failed(String(localized: "没连上 Mac，连上之后再点一次"))
            return
        }
        loads[key] = .loading
        timeouts[key]?.cancel()
        timeouts[key] = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(Self.fetchTimeoutSeconds))
            guard !Task.isCancelled, let self, self.loads[key] == .loading else { return }
            self.loads[key] = .failed(String(localized: "等了 \(Self.fetchTimeoutSeconds) 秒没取到，稍后再试"))
            self.timeouts[key] = nil
        }
    }

    /// 失败的那张再试一次（点一下占位格）。
    func retry(_ key: ImageKey) {
        if case .failed = loads[key] { loads[key] = nil }
        request(key)
    }

    /// `image` 帧到了。base64 解码放后台（原图几百 KB），回主线程再落表。
    func receive(_ result: ImageFetchResult) {
        let key = result.key
        guard !key.imageID.isEmpty else { return }
        timeouts[key]?.cancel()
        timeouts[key] = nil
        if let error = result.error {
            AppLog.warn("取图片 \(key.imageID)（\(key.variant.rawValue)）失败：\(error)")
            loads[key] = .failed(error)
            return
        }
        guard let base64 = result.base64 else {
            loads[key] = .failed(String(localized: "网关回的图片是空的"))
            return
        }
        let directory = directory
        Task.detached(priority: .userInitiated) { [weak self] in
            let data = Data(base64Encoded: base64)
            if let data { Self.writeDisk(directory: directory, key: key, data: data) }
            await MainActor.run {
                guard let self else { return }
                self.loads[key] = data.map(ImageLoad.loaded) ?? .failed(String(localized: "图片数据坏了"))
            }
        }
    }

    /// 自己传上去的图：回执拿到 id 时把本机的字节直接放进来（缩略图 + 原图），不用再取。
    func seed(sessionID: String, imageID: String, thumb: Data, full: Data) {
        for (variant, data) in [(ImageVariant.thumb, thumb), (.full, full)] {
            let key = ImageKey(sessionID: sessionID, imageID: imageID, variant: variant)
            loads[key] = .loaded(data)
            let directory = directory
            Task.detached(priority: .utility) { Self.writeDisk(directory: directory, key: key, data: data) }
        }
    }

    /// 离开会话页：内存里的原图放掉（缩略图小，留着；磁盘缓存都留着）。
    func trimMemory() {
        for (key, _) in loads where key.variant == .full { loads[key] = nil }
    }

    // MARK: - 磁盘

    private func readDisk(_ key: ImageKey) -> Data? {
        guard let url = Self.fileURL(directory: directory, key: key) else { return nil }
        return try? Data(contentsOf: url)
    }

    nonisolated private static func fileURL(directory: URL?, key: ImageKey) -> URL? {
        guard let directory, Self.safe(key.sessionID), Self.safe(key.imageID) else { return nil }
        return directory.appendingPathComponent(key.sessionID, isDirectory: true)
            .appendingPathComponent("\(key.imageID).\(key.variant.rawValue).jpg")
    }

    nonisolated private static func writeDisk(directory: URL?, key: ImageKey, data: Data) {
        guard let url = fileURL(directory: directory, key: key) else { return }
        do {
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: url, options: .atomic)
        } catch {
            AppLog.warn("图片缓存写不进去：\(error.localizedDescription)")
        }
    }

    /// id 会拼进文件路径：只收字母数字和 `-_`。
    nonisolated private static func safe(_ id: String) -> Bool {
        !id.isEmpty && id.count <= 64 && id.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }
    }
}
