// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI
#if os(iOS)
import Photos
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
//   (+) [ 通话派活 ][ 按住说话 ]                ← iPhone：+ 弹「相册 / 拍照」（2026-11-01 下半篇）
//   (+) [ 按住说话 ]                            ← Mac：+ 弹「选择图片…」，也能拖进窗口 / ⌘V 粘贴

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
            .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous).strokeBorder(.quaternary))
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

/// transcript 里「▶ 你：…」下面那一排缩略图；agent 发来的图（2026-11-01 下半篇）也用它，
/// 只是缩进和读屏文字不同。
struct UserImagesRow: View {
    let sessionID: String
    let refs: [ImageRef]
    var leading: CGFloat = 18
    var accessibilityText = String(localized: "你发的图片，点开看大图")
    var onOpen: (ImageViewerTarget) -> Void

    var body: some View {
        // agent 一轮最多发 6 张：窄屏上一行放不下，横着滑。
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(refs) { ref in
                    Button { onOpen(ImageViewerTarget(sessionID: sessionID, image: ref)) } label: {
                        ImageThumb(key: ImageKey(sessionID: sessionID, imageID: ref.id, variant: .thumb), side: 72)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(accessibilityText)
                }
            }
            .padding(.leading, leading)
        }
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
                Label(notice, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(StatusTone.waiting.color)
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
                    .background(.black.opacity(0.25), in: RoundedRectangle(cornerRadius: Theme.Radius.medium, style: .continuous))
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
    /// 「存到相册 / 存储…」之后的那一句（几秒后消失）。
    @State private var saveNote: String?
    @State private var saving = false

    private var fullKey: ImageKey { ImageKey(sessionID: target.sessionID, imageID: target.image.id, variant: .full) }
    private var thumbKey: ImageKey { ImageKey(sessionID: target.sessionID, imageID: target.image.id, variant: .thumb) }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            picture
            VStack {
                HStack {
                    saveButton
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
                if let saveNote {
                    Text(saveNote)
                        .font(.callout).foregroundStyle(.white)
                        .padding(.horizontal, 14).padding(.vertical, 8)
                        .background(.black.opacity(0.6), in: Capsule())
                        .padding(.bottom, 12)
                        .transition(.opacity)
                }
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

    /// 原图到了才能存（缩略图存下来没意义）。
    private var fullData: Data? {
        if case .loaded(let data) = images.load(fullKey) { return data }
        return nil
    }

    /// 左上角：iPhone「存到相册」（只要「添加照片」权限，读不到相册里别的东西）；Mac「存储…」
    /// 弹系统存储面板（2026-11-01 下半篇：agent 发来的图要能留下来，你自己发的也一样）。
    @ViewBuilder
    private var saveButton: some View {
        if let data = fullData {
            Button {
                guard !saving else { return }
                saving = true
                Task {
                    #if os(iOS)
                    let note = await ImageSaving.saveToPhotos(data)
                    #else
                    let note = ImageSaving.saveWithPanel(data, suggestedName: ImageSaving.fileName(target.image.id))
                    #endif
                    saving = false
                    guard let note else { return }
                    withAnimation { saveNote = note }
                    try? await Task.sleep(for: .seconds(2.5))
                    withAnimation { if saveNote == note { saveNote = nil } }
                }
            } label: {
                #if os(iOS)
                Label("存到相册", systemImage: "square.and.arrow.down")
                #else
                Label("存储…", systemImage: "square.and.arrow.down")
                #endif
            }
            .buttonStyle(.bordered)
            .tint(.white)
            .disabled(saving)
            .padding()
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

/// 把看大图页里那张原图存下来（2026-11-01 下半篇）。
enum ImageSaving {
    /// 存储面板里默认的文件名。
    static func fileName(_ imageID: String) -> String { "speech2agent-\(imageID).jpg" }

    #if os(iOS)
    /// 存进相册。只申请**添加**权限（`addOnly`）：能往里存，看不到相册里原有的照片。
    /// 返回给人看的一句话。
    static func saveToPhotos(_ data: Data) async -> String? {
        let status = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
        guard status == .authorized || status == .limited else {
            return String(localized: "没有相册权限：到「设置 › Ahoy › 照片」里允许「仅添加照片」")
        }
        do {
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetCreationRequest.forAsset().addResource(with: .photo, data: data, options: nil)
            }
            AppLog.info("看大图：存到相册了（\(data.count) 字节）")
            return String(localized: "已存到相册")
        } catch {
            AppLog.warn("看大图：存相册失败 \(error.localizedDescription)")
            return String(localized: "没存上：\(error.localizedDescription)")
        }
    }
    #else
    /// 弹系统存储面板。点了取消返回 nil（什么都不说）。
    @MainActor
    static func saveWithPanel(_ data: Data, suggestedName: String) -> String? {
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.jpeg]
        panel.nameFieldStringValue = suggestedName
        panel.canCreateDirectories = true
        guard panel.runModal() == .OK, let url = panel.url else { return nil }
        do {
            try data.write(to: url, options: .atomic)
            AppLog.info("看大图：存到 \(url.lastPathComponent)")
            return String(localized: "已存好")
        } catch {
            AppLog.warn("看大图：存储失败 \(error.localizedDescription)")
            return String(localized: "没存上：\(error.localizedDescription)")
        }
    }
    #endif
}

/// 会话页底部左边那个小圆「+」（2026-11-01 下半篇，取代原来最右边那个宽的「图片」按钮）。
///
/// iPhone：点开是系统菜单，往上弹「相册」「拍照」。相册走 `PhotosPicker`（跑在系统进程里，
/// **不用申请相册权限**），多选、最多选到托盘装满；拍照走系统相机（`UIImagePickerController`，
/// 第一次会问相机权限），拍完那张走同一套 `ImagePrep` + 上传 + 托盘。没有摄像头（模拟器）就没有「拍照」。
///
/// Mac：点开是「选择图片…」（系统打开面板，可多选）。拖进窗口、⌘V 粘贴照旧。
struct AttachMenuButton: View {
    let state: AttachMenuState
    var onPicked: ([Data]) -> Void
    @State private var showLibrary = false
    @State private var showCamera = false
    @State private var showImporter = false
    #if os(iOS)
    @State private var selection: [PhotosPickerItem] = []
    #endif

    /// 圆的直径 = 最小点按区域 44pt（2026-11-28 从 40 调上来）。iPhone SE（320pt 宽）上通话中
    /// 两个大按钮也还剩 ~80pt，装得下「按住打断」。
    static let side: CGFloat = Theme.Size.minTap

    var body: some View {
        Menu {
            #if os(iOS)
            Button { showLibrary = true } label: { Label("相册", systemImage: "photo.on.rectangle") }
            if state.offersCamera {
                Button { showCamera = true } label: { Label("拍照", systemImage: "camera") }
            }
            #else
            Button("选择图片…") { showImporter = true }
            #endif
        } label: {
            Image(systemName: "plus")
                .font(.system(size: 18, weight: .semibold))
                .frame(width: Self.side, height: Self.side)
                .background(Circle().fill(Color.secondary.opacity(state.enabled ? 0.18 : 0.08)))
                .foregroundStyle(state.enabled ? Color.primary : Color.secondary)
                .contentShape(Circle())
        }
        .menuIndicator(.hidden)
        .menuStyle(.button)
        .buttonStyle(.plain)
        .fixedSize()
        .disabled(!state.enabled)
        .accessibilityLabel(state.accessibilityLabel)
        #if os(iOS)
        .photosPicker(
            isPresented: $showLibrary,
            selection: $selection,
            maxSelectionCount: max(1, state.remaining),
            selectionBehavior: .ordered,
            matching: .images,
            preferredItemEncoding: .current
        )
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
        .fullScreenCover(isPresented: $showCamera) {
            CameraPicker { data in
                showCamera = false
                if let data { onPicked([data]) }
            }
            .ignoresSafeArea()
        }
        #else
        .fileImporter(isPresented: $showImporter, allowedContentTypes: [.image],
                      allowsMultipleSelection: true) { result in
            guard case .success(let urls) = result else { return }
            let datas: [Data] = urls.prefix(state.remaining).compactMap { url in
                let scoped = url.startAccessingSecurityScopedResource()
                defer { if scoped { url.stopAccessingSecurityScopedResource() } }
                return MacImageInput.imageFile(url)
            }
            if datas.count < min(urls.count, state.remaining) {
                AppLog.warn("选的图里有 \(min(urls.count, state.remaining) - datas.count) 张读不出来")
            }
            if !datas.isEmpty { onPicked(datas) }
        }
        #endif
    }

    /// 这台设备有没有能拍照的摄像头。
    static var cameraAvailable: Bool {
        #if os(iOS)
        UIImagePickerController.isSourceTypeAvailable(.camera)
        #else
        false
        #endif
    }
}

#if os(iOS)
/// 系统相机（`UIImagePickerController`）包一层给 SwiftUI。拍完回 JPEG 字节（之后照常走
/// `ImagePrep`：缩到 1568、转正、去掉元数据），取消回 nil。
struct CameraPicker: UIViewControllerRepresentable {
    var onDone: (Data?) -> Void

    func makeUIViewController(context: Context) -> UIImagePickerController {
        let picker = UIImagePickerController()
        picker.sourceType = .camera
        picker.cameraCaptureMode = .photo
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ controller: UIImagePickerController, context: Context) {}

    func makeCoordinator() -> Coordinator { Coordinator(onDone: onDone) }

    final class Coordinator: NSObject, UIImagePickerControllerDelegate, UINavigationControllerDelegate {
        let onDone: (Data?) -> Void
        init(onDone: @escaping (Data?) -> Void) { self.onDone = onDone }

        func imagePickerController(_ picker: UIImagePickerController,
                                   didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]) {
            // 高质量 JPEG 交给 ImagePrep 再压一遍：两次有损压缩，但第一次 0.95 几乎无损，
            // 换来和相册那条路完全同一套处理（方向、尺寸、去元数据）。
            let data = (info[.originalImage] as? UIImage)?.jpegData(compressionQuality: 0.95)
            if data == nil { AppLog.warn("拍照：没拿到照片") }
            onDone(data)
        }

        func imagePickerControllerDidCancel(_ picker: UIImagePickerController) {
            onDone(nil)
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
