// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 发图片给 agent（2026-11-01，`docs/2026-11-01-发图片.md`）——协议这一层的纯数据和纯状态。
//
// 走向：挑图（iPhone 相册 / Mac 拖进来、⌘V）→ 本机缩到长边 ≤1568、转 JPEG、去掉 EXIF/GPS
// （`ImagePrep`）→ 立刻 `image_upload` 传上去（不等说话，说完松手时图早就在 Mac 上了）→
// task-server 把它挂在**会话**上「待发」→ 这个会话下一句派活的话把待发的整批带走，交给模型。
//
// 托盘（会话页底部那排小图）显示的是**服务端的真相**：网关在绑定会话时、以及每次待发变了
// （传上来、✕、跟着话发出去，哪台设备干的都算）推一帧 `image_pending {images}`，整份替换。
// 本机多出来的只有「还在传」的那几张（还没拿到 id）。这样断线重连、换设备、App 重启之后
// 托盘都对得上，不会出现「屏幕上显示待发、其实早发出去了」。

/// 一张图在协议里的样子：服务端给的 id + 尺寸。**不带字节**——字节按需 `image_fetch`。
struct ImageRef: Equatable, Hashable, Sendable, Identifiable {
    var id: String
    var width: Int
    var height: Int

    init(id: String, width: Int, height: Int) {
        self.id = id
        self.width = width
        self.height = height
    }

    init?(json: [String: JSONValue]) {
        guard let id = json["id"]?.stringValue, !id.isEmpty else { return nil }
        self.init(id: id, width: json["width"]?.intValue ?? 0, height: json["height"]?.intValue ?? 0)
    }

    static func list(_ value: JSONValue?) -> [ImageRef] {
        (value?.arrayValue ?? []).compactMap { $0.objectValue.flatMap(ImageRef.init(json:)) }
    }

    /// 宽高比（缩略图占位用）；不知道尺寸时当正方形。
    var aspect: Double { width > 0 && height > 0 ? Double(width) / Double(height) : 1 }
}

/// 取哪一份：缩略图（长边 320，托盘和 transcript 里那排小图）还是原图（点开看大图）。
enum ImageVariant: String, Sendable {
    case thumb
    case full
}

/// 缓存 / 取图的键。图片 id 只在会话内有意义（服务端按会话校验），所以带上会话。
struct ImageKey: Hashable, Sendable {
    var sessionID: String
    var imageID: String
    var variant: ImageVariant
}

/// `image` 帧（答 `image_fetch`）。`base64` 和 `error` 二选一。
struct ImageFetchResult: Equatable, Sendable {
    var key: ImageKey
    var width: Int
    var height: Int
    var base64: String?
    var error: String?

    init(json root: [String: JSONValue]) {
        key = ImageKey(
            sessionID: root["session_id"]?.stringValue ?? "",
            imageID: root["image_id"]?.stringValue ?? "",
            variant: ImageVariant(rawValue: root["variant"]?.stringValue ?? "") ?? .thumb
        )
        width = root["width"]?.intValue ?? 0
        height = root["height"]?.intValue ?? 0
        error = root["error"]?.stringValue
        base64 = error == nil ? root["data"]?.stringValue : nil
    }
}

/// 一张图的加载状态（缩略图 / 大图共用）。
enum ImageLoad: Equatable {
    case loading
    case loaded(Data)
    case failed(String)
}

/// 会话页底部的「待发」托盘。纯状态，规则全在这里、被单测钉住。
///
/// 一格 = 一张图：
/// - **传着**：本机刚处理完、`image_upload` 发出去了、还没收到 `image_ack`。只有本机知道它，
///   显示本机做好的缩略图 + 转圈。
/// - **待发**：服务端已经存下（有 id）。
///
/// 收到服务端的整份列表（`image_pending`）时：待发那几格**整份换成服务端的**（服务端没有的 =
/// 已经跟着话发出去了 / 在别的设备上 ✕ 掉了），传着的那几格留着。
struct PendingTray: Equatable {
    struct Entry: Equatable, Identifiable {
        /// 传着的时候是本机的 upload_id，待发之后还是它（列表里不跳动）；服务端推来的、
        /// 本机没传过的（别的设备 / App 重启前传的）用服务端的 id。
        var id: String
        /// 服务端的图片 id；nil = 还在传。
        var imageID: String?
        var width: Int
        var height: Int
        /// 本机做好的缩略图（自己传的才有）。没有就按 id 去取。
        var localThumb: Data?
        /// 传出去的时刻（`ProcessInfo.systemUptime`），超时判据。
        var startedAt: Double = 0

        var uploading: Bool { imageID == nil }
    }

    /// 和服务端 `MAX_PENDING_IMAGES` 一致。
    static let limit = 4
    /// 传出去这么久还没回执就算失败（连接半路断了，回执不会来了）。
    static let uploadTimeout: Double = 45

    /// 这个托盘属于哪个会话（换会话就清空）。
    private(set) var sessionID: String?
    private(set) var entries: [Entry] = []
    /// 最近一次失败的人话（满了 / 不是图 / 太大 / 网络）。显示几秒，视图负责清。
    var notice: String?

    var isEmpty: Bool { entries.isEmpty }
    var count: Int { entries.count }
    /// 还能再挑几张。
    var remaining: Int { max(0, Self.limit - entries.count) }
    var uploadingCount: Int { entries.filter(\.uploading).count }

    /// 「下一句话会带上这 N 张图」——只数已经传好的；还在传的另说。
    var caption: String {
        let ready = entries.count - uploadingCount
        if ready == 0 { return uploadingCount > 0 ? String(localized: "图片上传中…") : "" }
        let base = String(localized: "下一句话会带上这 \(ready) 张图")
        return uploadingCount > 0 ? base + String(localized: "（还有 \(uploadingCount) 张在传）") : base
    }

    /// 换到另一个会话（或离开会话页）：托盘清空，等那个会话的 `image_pending`。
    mutating func bind(_ sessionID: String?) {
        guard sessionID != self.sessionID else { return }
        self.sessionID = sessionID
        entries.removeAll()
        notice = nil
    }

    /// 本机开始传一张。满了返回 false（视图那边按钮本来就该置灰，这是兜底）。
    @discardableResult
    mutating func beginUpload(uploadID: String, width: Int, height: Int, thumb: Data?, now: Double) -> Bool {
        guard entries.count < Self.limit else {
            notice = String(localized: "一次最多带 \(Self.limit) 张图")
            return false
        }
        entries.append(Entry(id: uploadID, imageID: nil, width: width, height: height,
                             localThumb: thumb, startedAt: now))
        return true
    }

    /// `image_ack ok=true`：这一格有 id 了。服务端的整份列表可能先到（事件流比 HTTP 回复
    /// 快一步），那时已经有一格是这个 id——合并成一格，留着本机的缩略图。
    mutating func ack(uploadID: String, image: ImageRef) {
        guard let index = entries.firstIndex(where: { $0.id == uploadID }) else { return }
        if let dup = entries.firstIndex(where: { $0.imageID == image.id && $0.id != uploadID }) {
            if entries[dup].localThumb == nil { entries[dup].localThumb = entries[index].localThumb }
            entries.remove(at: index)
            return
        }
        entries[index].imageID = image.id
        entries[index].width = image.width
        entries[index].height = image.height
    }

    /// `image_ack ok=false`（或本机就发不出去）：这一格撤掉，挂一句为什么。
    mutating func fail(uploadID: String, message: String) {
        entries.removeAll { $0.id == uploadID }
        notice = message
    }

    /// 传了太久没回执的那几格算失败。返回撤掉的 upload_id（日志用）。
    mutating func expire(now: Double) -> [String] {
        let stale = entries.filter { $0.uploading && now - $0.startedAt > Self.uploadTimeout }.map(\.id)
        guard !stale.isEmpty else { return [] }
        entries.removeAll { stale.contains($0.id) }
        notice = String(localized: "有图片没传上去，再选一次试试")
        return stale
    }

    /// 托盘上点 ✕（乐观：先拿掉，服务端的整份列表随后会确认）。还在传的那格点 ✕ 也拿掉——
    /// 回执来了找不到它，`ack` 什么都不做；服务端那边多出来的一张会在下一份列表里重新出现，
    /// 再点一次 ✕ 就好（这种竞争窗口只有几百毫秒）。返回服务端 id（要发 `image_discard` 的话）。
    mutating func remove(entryID: String) -> String? {
        guard let index = entries.firstIndex(where: { $0.id == entryID }) else { return nil }
        let imageID = entries[index].imageID
        entries.remove(at: index)
        return imageID
    }

    /// 服务端的整份「待发」（`image_pending`）。不是这个会话的不认。
    mutating func reconcile(sessionID: String, images: [ImageRef]) {
        guard sessionID == self.sessionID else { return }
        var kept: [Entry] = []
        for image in images {
            if let mine = entries.first(where: { $0.imageID == image.id }) {
                var entry = mine
                entry.width = image.width
                entry.height = image.height
                kept.append(entry)
            } else {
                kept.append(Entry(id: image.id, imageID: image.id, width: image.width, height: image.height))
            }
        }
        // 还在传的排在后面（它们是最后挑的）。
        kept.append(contentsOf: entries.filter(\.uploading))
        entries = kept
    }
}

/// 会话页底部那个小「+」（2026-11-01 下半篇，用户确认过的线框）：
///
///   iPhone：(+)  [ 通话派活 ]  [ 按住说话 ]      点 + 往上弹「相册 / 拍照」
///   Mac：   (+)  [ 按住说话（空格）]              点 + 弹「选择图片…」；拖进来、⌘V 照旧
///
/// 什么时候出现、能不能点、菜单里有什么——纯逻辑，单测钉住。
struct AttachMenuState: Equatable {
    /// 网关不认图片（老网关）：整个 + 不出现，免得点了才告诉你「不支持」。
    var visible: Bool
    /// 没绑会话 / 没连上 / 托盘满了（4 张）：+ 还在，但是灰的、点不动。
    var enabled: Bool
    /// 相册选择器最多还能选几张（托盘剩几格）。
    var remaining: Int
    /// 菜单里有没有「拍照」（模拟器、没摄像头的设备上没有）。
    var offersCamera: Bool

    static func make(
        imagesSupported: Bool,
        sessionBound: Bool,
        connected: Bool,
        remaining: Int,
        cameraAvailable: Bool
    ) -> AttachMenuState {
        let room = max(0, remaining)
        return AttachMenuState(
            visible: imagesSupported,
            enabled: imagesSupported && sessionBound && connected && room > 0,
            remaining: room,
            offersCamera: cameraAvailable
        )
    }

    /// 读屏念的那句：满了就说满了，不然说能干什么。
    var accessibilityLabel: String {
        if enabled { return String(localized: "加图片，跟下一句话一起发") }
        return remaining == 0 ? String(localized: "图片已经带满 \(PendingTray.limit) 张了") : String(localized: "加图片（现在不可用）")
    }
}
