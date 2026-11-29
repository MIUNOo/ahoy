// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import ImageIO
import UniformTypeIdentifiers

/// 挑好的一张图在传出去之前的加工（2026-11-01，`docs/2026-11-01-发图片.md`）。
///
/// 三件事，全用 ImageIO 做（iOS / macOS 一套代码，HEIC、PNG、JPEG、TIFF 截图都认）：
///
/// 1. **缩到长边 ≤ 1568 px**：Claude 看图的建议上限，再大模型那边也是先缩再看，白白多传。
///    用 `CGImageSourceCreateThumbnailAtIndex` 一步解码 + 缩放（不先解出一张 4800 万像素的
///    原图），顺带按 EXIF 方向转正（`WithTransform`）——不然竖着拍的照片到模型那里是躺着的。
/// 2. **转 JPEG（质量 0.8）**：服务端只认 JPEG（看魔数），模型那边的 `media_type` 也就不用猜。
/// 3. **去掉元数据**：新写一张只有像素的 JPEG，EXIF / GPS / 设备型号一样都不带过去。
///    写的时候不传任何 properties（除了压缩质量），ImageIO 就不会写 EXIF / GPS 段。
///
/// 原图压不到 `maxBytes` 以内就逐级降质量、再缩尺寸；还不行就报错（网关单帧有上限）。
/// 同时做一张长边 320 的缩略图一起传上去（服务端不装图像库）。
///
/// 纯 Foundation + ImageIO，编进单测 bundle。
enum ImagePrep {
    struct Prepared: Equatable, Sendable {
        var full: Data
        var thumb: Data
        var width: Int
        var height: Int
    }

    enum Failure: Error, Equatable {
        case unreadable
        case tooLarge

        var message: String {
            switch self {
            case .unreadable: return String(localized: "这张图打不开（不是图片，或者格式不认识）")
            case .tooLarge: return String(localized: "这张图压缩之后还是太大，换一张试试")
            }
        }
    }

    static let maxLongEdge = 1568
    static let thumbLongEdge = 320
    static let quality: Double = 0.8
    /// 原图上限。服务端收 3 MiB，这里留余量（base64 之后 ~2.7 MiB，网关单帧 6 MiB）。
    static let maxBytes = 2 * 1024 * 1024

    static func prepare(_ data: Data) throws -> Prepared {
        guard let source = CGImageSourceCreateWithData(data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              CGImageSourceGetCount(source) > 0
        else { throw Failure.unreadable }

        // 逐级退：先降质量，再缩尺寸。绝大多数照片第一档就过了。
        let attempts: [(edge: Int, quality: Double)] = [
            (maxLongEdge, quality), (maxLongEdge, 0.65), (maxLongEdge, 0.5), (1200, 0.6), (1000, 0.5),
        ]
        var full: (data: Data, width: Int, height: Int)?
        for attempt in attempts {
            guard let image = scaled(source, longEdge: attempt.edge) else { throw Failure.unreadable }
            guard let jpeg = encodeJPEG(image, quality: attempt.quality) else { throw Failure.unreadable }
            if jpeg.count <= maxBytes {
                full = (jpeg, image.width, image.height)
                break
            }
        }
        guard let full else { throw Failure.tooLarge }
        guard let thumbImage = scaled(source, longEdge: thumbLongEdge),
              let thumb = encodeJPEG(thumbImage, quality: 0.7)
        else { throw Failure.unreadable }
        return Prepared(full: full.data, thumb: thumb, width: full.width, height: full.height)
    }

    /// 解码 + 缩放 + 按 EXIF 方向转正。原图比目标小时不放大。
    private static func scaled(_ source: CGImageSource, longEdge: Int) -> CGImage? {
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceThumbnailMaxPixelSize: longEdge,
        ]
        return CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
    }

    /// 只有像素的 JPEG：不传 metadata，ImageIO 就不写 EXIF / GPS。
    static func encodeJPEG(_ image: CGImage, quality: Double) -> Data? {
        let out = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil)
        else { return nil }
        CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return out as Data
    }
}
