// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
#if os(iOS)
import PhotosUI
import UIKit
#else
import AppKit
import UniformTypeIdentifiers
#endif

// 发图片的界面部分（2026-11-01，`docs/2026-11-01-发图片.md`）：
//
//   ▶ 你：看看这个报错
//     [缩略图][缩略图]          ← transcript 里，点开看大图（iPhone 全屏可缩放，Mac 弹一个窗）
//   ……
//   [小图 ✕][小图 ✕]  下一句话会带上这 2 张图    ← 托盘，紧贴在按钮上面
//   [ 通话派活 ][ 按住说话 ][ 图片 ]             ← iPhone；Mac 是拖进窗口 / ⌘V 粘贴

#if os(iOS)
typealias PlatformImage = UIImage
#else
typealias PlatformImage = NSImage
#endif

extension Image {
    init(platformImage: PlatformImage) {
        #if os(iOS)
        self.init(uiImage: platformImage)
        #else
        self.init(nsImage: platformImage)
        #endif
    }
}

/// 解码过的图（一张缩略图每次重画都从 JPEG 解一遍不值当）。按字节数量级缓存，内存紧了系统清。
@MainActor
enum DecodedImages {
    private static let cache: NSCache<NSData, PlatformImage> = {
        let cache = NSCache<NSData, PlatformImage>()
        cache.countLimit = 200
        return cache
    }()

    static func image(_ data: Data) -> PlatformImage? {
        let key = data as NSData
        if let hit = cache.object(forKey: key) { return hit }
        guard let image = PlatformImage(data: data) else { return nil }
        cache.setObject(image, forKey: key)
        return image
    }
}

/// 点开看大图要的东西。
struct ImageViewerTarget: Identifiable, Equatable {
    var sessionID: String
    var image: ImageRef
    var id: String { "\(sessionID)/\(image.id)" }
}

/// 一张缩略图：有字节就画，没有就去要（`ImageStore`），取不到画个可点的重试格。
struct ImageThumb: View {
    let key: ImageKey
    var localData: Data? = nil
    var side: CGFloat = 64
    @EnvironmentObject private var images: ImageStore

    var body: some View {
        content
            .frame(width: side, height: side)
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(.quaternary))
            .onAppear { if localData == nil { images.request(key) } }
    }

    @ViewBuilder
    private var content: some View {
        if let data = localData ?? loadedData, let image = DecodedImages.image(data) {
            Image(platformImage: image).resizable().scaledToFill()
        } else if case .failed = images.load(key) {
            Button { images.retry(key) } label: {
                Image(systemName: "arrow.clockwise").foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(.quaternary.opacity(0.5))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("图片没取到，点一下重试")
        } else {
            ProgressView().controlSize(.small)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(.quaternary.opacity(0.3))
        }
    }

    private var loadedData: Data? {
        if case .loaded(let data) = images.load(key) { return data }
        return nil
    }
}

/// transcript 里「▶ 你：…」下面那一排缩略图。
struct UserImagesRow: View {
    let sessionID: String
    let refs: [ImageRef]
    var onOpen: (ImageViewerTarget) -> Void

    var body: some View {
        HStack(spacing: 6) {
            ForEach(refs) { ref in
                Button { onOpen(ImageViewerTarget(sessionID: sessionID, image: ref)) } label: {
                    ImageThumb(key: ImageKey(sessionID: sessionID, imageID: ref.id, variant: .thumb), side: 72)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("你发的图片，点开看大图")
            }
        }
        .padding(.leading, 18)
        .padding(.top, 2)
    }
}

/// 会话页底部的「待发」托盘：小图带 ✕，旁边一句「下一句话会带上这 N 张图」。
struct PendingTrayView: View {
    let tray: PendingTray
    let sessionID: String
    var onRemove: (String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if !tray.isEmpty {
                HStack(spacing: 8) {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            ForEach(tray.entries) { entry in cell(entry) }
                        }
                        .padding(.top, 6).padding(.trailing, 6)
                    }
                    .fixedSize(horizontal: true, vertical: false)
                    Text(tray.caption)
                        .font(.caption).foregroundStyle(.secondary)
                        .lineLimit(2)
                    Spacer(minLength: 0)
                }
            }
            if let notice = tray.notice {
                Text(notice).font(.caption).foregroundStyle(.orange)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func cell(_ entry: PendingTray.Entry) -> some View {
        ImageThumb(
            key: ImageKey(sessionID: sessionID, imageID: entry.imageID ?? entry.id, variant: .thumb),
            localData: entry.localThumb ?? (entry.uploading ? Data() : nil),
            side: 48
        )
        .overlay {
            if entry.uploading {
                ProgressView().controlSize(.small)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(.black.opacity(0.25), in: RoundedRectangle(cornerRadius: 8))
            }
        }
        .overlay(alignment: .topTrailing) {
            Button { onRemove(entry.id) } label: {
                Image(systemName: "xmark.circle.fill")
                    .symbolRenderingMode(.palette)
                    .foregroundStyle(.white, .black.opacity(0.65))
                    .font(.system(size: 18))
                    // 命中区比图标大一圈，手机上点得中。
                    .frame(width: 28, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .offset(x: 9, y: -9)
            .accessibilityLabel("不带这张图")
        }
    }
}

/// 看大图：先显示缩略图（马上有东西看），原图到了换上。iPhone 上双指缩放、双击放大 / 复原、
/// 放大后拖动；Mac 上是个能拉大的窗口。
struct ImageViewer: View {
    let target: ImageViewerTarget
    @EnvironmentObject private var images: ImageStore
    @Environment(\.dismiss) private var dismiss
    @State private var scale: CGFloat = 1
    @State private var lastScale: CGFloat = 1
    @State private var offset: CGSize = .zero
    @State private var lastOffset: CGSize = .zero

    private var fullKey: ImageKey { ImageKey(sessionID: target.sessionID, imageID: target.image.id, variant: .full) }
    private var thumbKey: ImageKey { ImageKey(sessionID: target.sessionID, imageID: target.image.id, variant: .thumb) }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            picture
            VStack {
                HStack {
                    Spacer()
                    Button { dismiss() } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 30))
                            .symbolRenderingMode(.palette)
                            .foregroundStyle(.white, .white.opacity(0.25))
                    }
                    .buttonStyle(.plain)
                    .keyboardShortcut(.cancelAction)
                    .accessibilityLabel("关闭")
                    .padding()
                }
                Spacer()
                if case .failed(let message) = images.load(fullKey) {
                    Button("原图没取到：\(message)（点一下重试）") { images.retry(fullKey) }
                        .buttonStyle(.bordered).tint(.white)
                        .padding(.bottom, 24)
                }
            }
        }
        .onAppear { images.request(fullKey); images.request(thumbKey) }
        #if os(macOS)
        .frame(minWidth: 520, idealWidth: 900, minHeight: 400, idealHeight: 700)
        #endif
    }

    @ViewBuilder
    private var picture: some View {
        if let image = best {
            Image(platformImage: image)
                .resizable()
                .scaledToFit()
                .scaleEffect(scale)
                .offset(offset)
                #if os(iOS)
                .gesture(zoom.simultaneously(with: pan))
                .onTapGesture(count: 2) {
                    withAnimation(.spring(duration: 0.3)) {
                        if scale > 1 { reset() } else { scale = 2.5; lastScale = 2.5 }
                    }
                }
                #endif
                .accessibilityLabel("图片")
        } else {
            ProgressView().tint(.white)
        }
    }

    private var best: PlatformImage? {
        for key in [fullKey, thumbKey] {
            if case .loaded(let data) = images.load(key), let image = DecodedImages.image(data) { return image }
        }
        return nil
    }

    #if os(iOS)
    private var zoom: some Gesture {
        MagnifyGesture()
            .onChanged { value in scale = min(max(lastScale * value.magnification, 1), 6) }
            .onEnded { _ in
                lastScale = scale
                if scale <= 1.01 { withAnimation(.spring(duration: 0.3)) { reset() } }
            }
    }

    private var pan: some Gesture {
        DragGesture()
            .onChanged { value in
                guard scale > 1 else { return }
                offset = CGSize(width: lastOffset.width + value.translation.width,
                                height: lastOffset.height + value.translation.height)
            }
            .onEnded { value in
                // 没放大时往下一拉就关（看完图最顺手的动作）。
                if scale <= 1, value.translation.height > 120 { dismiss(); return }
                lastOffset = offset
            }
    }
    #endif

    private func reset() {
        scale = 1; lastScale = 1; offset = .zero; lastOffset = .zero
    }
}

#if os(iOS)
/// 「图片」按钮：系统相册选择器（PhotosPicker 跑在系统进程里，**不用申请相册权限**），
/// 多选，最多选到托盘装满。选完把原始字节交给 `AppModel.addImages`（HEIC 也行，那边统一处理）。
struct ImagePickerButton: View {
    let remaining: Int
    let enabled: Bool
    var onPicked: ([Data]) -> Void
    @State private var selection: [PhotosPickerItem] = []

    var body: some View {
        PhotosPicker(
            selection: $selection,
            maxSelectionCount: max(1, remaining),
            selectionBehavior: .ordered,
            matching: .images,
            preferredItemEncoding: .current
        ) {
            VStack(spacing: 4) {
                Image(systemName: "photo.on.rectangle.angled").font(.title2)
                Text("图片").font(.headline).lineLimit(1).minimumScaleFactor(0.8)
            }
            .frame(width: 64)
            .frame(minHeight: 64)
            .background(enabled ? Color.indigo : Color.gray, in: RoundedRectangle(cornerRadius: 14))
            .foregroundStyle(.white)
            .opacity(enabled ? 1 : 0.6)
        }
        .disabled(!enabled)
        .accessibilityLabel("选图片，跟下一句话一起发")
        .onChange(of: selection) { _, items in
            guard !items.isEmpty else { return }
            selection = []
            Task {
                var datas: [Data] = []
                for item in items {
                    if let data = try? await item.loadTransferable(type: Data.self) { datas.append(data) }
                }
                if datas.count < items.count {
                    AppLog.warn("相册里有 \(items.count - datas.count) 张图没读出来（iCloud 没下载下来？）")
                }
                await MainActor.run { onPicked(datas) }
            }
        }
    }
}
#endif

#if os(macOS)
/// Mac 上加图的两条路：拖进会话窗口、⌘V 粘贴（截图最常见：⌃⇧⌘4 截到剪贴板再 ⌘V）。
enum MacImageInput {
    /// 剪贴板 / 拖拽里能认的图：图片数据（PNG / TIFF / JPEG…）或者图片文件。
    static func images(from pasteboard: NSPasteboard) -> [Data] {
        var out: [Data] = []
        if let urls = pasteboard.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL] {
            out += urls.compactMap(imageFile)
        }
        if out.isEmpty {
            for item in pasteboard.pasteboardItems ?? [] {
                for type in [NSPasteboard.PasteboardType.png, .tiff, NSPasteboard.PasteboardType("public.jpeg"),
                             NSPasteboard.PasteboardType("public.heic")] {
                    if let data = item.data(forType: type) { out.append(data); break }
                }
            }
        }
        return out
    }

    static func imageFile(_ url: URL) -> Data? {
        guard url.isFileURL,
              let type = UTType(filenameExtension: url.pathExtension), type.conforms(to: .image)
        else { return nil }
        return try? Data(contentsOf: url)
    }

    static func hasImage(_ pasteboard: NSPasteboard) -> Bool {
        if let urls = pasteboard.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL],
           urls.contains(where: { UTType(filenameExtension: $0.pathExtension)?.conforms(to: .image) == true }) {
            return true
        }
        return pasteboard.availableType(from: [.png, .tiff, NSPasteboard.PasteboardType("public.jpeg"),
                                               NSPasteboard.PasteboardType("public.heic")]) != nil
    }
}

/// ⌘V 粘贴图片：会话页开着时装一个本地键盘监视器。
///
/// **为什么不用 `.onPasteCommand`**：它要求这个视图在响应链上（有焦点），而会话页上焦点
/// 常在别处（空格键说话那块、滚动区），按 ⌘V 没反应还看不出为什么。监视器只在剪贴板里
/// **有图**、且焦点**不在文字输入框**里时接手这一下 ⌘V，别的情况原样放过（设置页、
/// 搜索框里粘贴文字一点不受影响）。
struct PasteImageMonitor: ViewModifier {
    var onImages: ([Data]) -> Void
    @State private var monitor: Any?

    func body(content: Content) -> some View {
        content
            .onAppear { install() }
            .onDisappear { remove() }
    }

    private func install() {
        guard monitor == nil else { return }
        let handler = onImages
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            guard event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command,
                  event.charactersIgnoringModifiers?.lowercased() == "v",
                  !(NSApp.keyWindow?.firstResponder is NSText),
                  MacImageInput.hasImage(.general)
            else { return event }
            let datas = MacImageInput.images(from: .general)
            guard !datas.isEmpty else { return event }
            handler(datas)
            return nil
        }
    }

    private func remove() {
        if let monitor { NSEvent.removeMonitor(monitor) }
        monitor = nil
    }
}
#endif
