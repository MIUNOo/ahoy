// SPDX-License-Identifier: AGPL-3.0-only
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers
import XCTest

/// 发图片（2026-11-01）：帧的编解码、transcript 里的图片引用、待发托盘的规则、本机图片加工。
final class ImageAttachmentTests: XCTestCase {
    // ── 帧 ────────────────────────────────────────────

    func testUploadFrameCarriesEverythingTheGatewayNeeds() throws {
        let frame = ClientFrame.imageUpload(uploadID: "up-1", sessionID: "s1", data: "AAA", thumb: "BB",
                                            width: 1568, height: 1176)
        XCTAssertEqual(try frame.jsonString(),
                       #"{"data":"AAA","height":1176,"session_id":"s1","thumb":"BB","type":"image_upload","upload_id":"up-1","width":1568}"#)
        // 日志里只认得出是哪种帧，不带字节。
        XCTAssertEqual(frame.kindForLog, "image_upload")
    }

    func testDiscardAndFetchFrames() throws {
        XCTAssertEqual(try ClientFrame.imageDiscard(sessionID: "s1", imageID: "a").jsonString(),
                       #"{"image_id":"a","session_id":"s1","type":"image_discard"}"#)
        XCTAssertEqual(try ClientFrame.imageFetch(sessionID: "s1", imageID: "a", variant: .full).jsonString(),
                       #"{"image_id":"a","session_id":"s1","type":"image_fetch","variant":"full"}"#)
    }

    func testAckDecodes() {
        let ok = ServerFrame.decode(#"{"type":"image_ack","upload_id":"up-1","session_id":"s1","ok":true,"image":{"id":"a","width":4,"height":3}}"#)
        XCTAssertEqual(ok, .imageAck(uploadID: "up-1", sessionID: "s1", ok: true,
                                     image: ImageRef(id: "a", width: 4, height: 3), message: nil))
        let bad = ServerFrame.decode(#"{"type":"image_ack","upload_id":"up-1","session_id":"s1","ok":false,"message":"一次最多带 4 张图"}"#)
        XCTAssertEqual(bad, .imageAck(uploadID: "up-1", sessionID: "s1", ok: false, image: nil, message: "一次最多带 4 张图"))
    }

    func testPendingAndImageDecode() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"image_pending","session_id":"s1","images":[{"id":"a","width":4,"height":3},{"bad":1}]}"#),
            .imagePending(sessionID: "s1", images: [ImageRef(id: "a", width: 4, height: 3)])
        )
        guard case .image(let result)? = ServerFrame.decode(
            #"{"type":"image","session_id":"s1","image_id":"a","variant":"full","width":4,"height":3,"data":"QUJD"}"#
        ) else { return XCTFail("没解出 image 帧") }
        XCTAssertEqual(result.key, ImageKey(sessionID: "s1", imageID: "a", variant: .full))
        XCTAssertEqual(result.base64, "QUJD")
        XCTAssertNil(result.error)
        guard case .image(let failed)? = ServerFrame.decode(
            #"{"type":"image","session_id":"s1","image_id":"a","variant":"thumb","error":"这张图已经不在了"}"#
        ) else { return XCTFail("没解出 image 帧") }
        XCTAssertEqual(failed.error, "这张图已经不在了")
        XCTAssertNil(failed.base64)
    }

    func testUserInstructionCarriesImageRefs() {
        let event = TranscriptEvent(sessionID: "s1", seq: 7, event: [
            "kind": .string("user_instruction"), "ts": .string("t"),
            "payload": .object([
                "text": .string("看看这个报错"),
                "images": .array([.object(["id": .string("a"), "width": .number(4), "height": .number(3)])]),
            ]),
        ])
        let line = TerminalRenderer().line(for: event)
        XCTAssertEqual(line?.images, [ImageRef(id: "a", width: 4, height: 3)])
        XCTAssertEqual(line?.text, "看看这个报错")
        // 老 task-server 没有这个键：照旧一行字。
        let old = TranscriptEvent(sessionID: "s1", seq: 8, event: [
            "kind": .string("user_instruction"), "payload": .object(["text": .string("x")]),
        ])
        XCTAssertEqual(TerminalRenderer().line(for: old)?.images, [])
    }

    // ── agent 发来的图（2026-11-01 下半篇）────────────────

    func testAgentImageBecomesAThumbnailRow() {
        let event = TranscriptEvent(sessionID: "s1", seq: 9, event: [
            "kind": .string("agent_image"), "ts": .string("t"), "task_id": .string("t1"),
            "payload": .object([
                "images": .array([
                    .object(["id": .string("g1"), "width": .number(1568), "height": .number(980)]),
                    .object(["id": .string("g2"), "width": .number(640), "height": .number(480)]),
                ]),
                "caption": .string("  首页改完的样子 "),
                "name": .string("home.png"),
                "origin": .string("tool"),
            ]),
        ])
        let line = TerminalRenderer().line(for: event)
        XCTAssertEqual(line?.style, .agentImages)
        XCTAssertEqual(line?.id, 9)
        XCTAssertEqual(line?.images.map(\.id), ["g1", "g2"])
        XCTAssertEqual(line?.text, "首页改完的样子")
        XCTAssertEqual(line?.toolName, "home.png")
    }

    func testAgentImageWithoutImagesIsNotShown() {
        let empty = TranscriptEvent(sessionID: "s1", seq: 10, event: [
            "kind": .string("agent_image"), "payload": .object(["caption": .string("x")]),
        ])
        XCTAssertNil(TerminalRenderer().line(for: empty))
        // 没附说明也照样一排图
        let bare = TranscriptEvent(sessionID: "s1", seq: 11, event: [
            "kind": .string("agent_image"),
            "payload": .object(["images": .array([.object(["id": .string("g")])])]),
        ])
        XCTAssertEqual(TerminalRenderer().line(for: bare)?.text, "")
    }

    func testUnknownKindsStayInvisible() {
        // 老 App 看到新 kind 就是这条路：不显示、不崩。新 App 看到更新的 kind 也一样。
        let future = TranscriptEvent(sessionID: "s1", seq: 12, event: [
            "kind": .string("agent_video"), "payload": .object([:]),
        ])
        XCTAssertNil(TerminalRenderer().line(for: future))
    }

    func testImageToolGetsAShortName() {
        let event = TranscriptEvent(sessionID: "s1", seq: 13, event: [
            "kind": .string("tool_use"),
            "payload": .object([
                "tool_use_id": .string("u1"), "name": .string("mcp__speech2agent__send_image_to_user"),
                "input": .object(["path": .string("shot.png")]),
            ]),
        ])
        let line = TerminalRenderer().line(for: event)
        XCTAssertEqual(line?.toolName, "发图")
        XCTAssertEqual(line?.text, "shot.png")
        XCTAssertEqual(TerminalRenderer.displayToolName("Read"), "Read")
    }

    // ── 「+」菜单 ─────────────────────────────────────────

    func testPlusIsHiddenWhenTheGatewayCannotDoImages() {
        let state = AttachMenuState.make(imagesSupported: false, sessionBound: true, connected: true,
                                         remaining: 4, cameraAvailable: true)
        XCTAssertFalse(state.visible)
        XCTAssertFalse(state.enabled)
    }

    func testPlusIsGreyWhenFullOffOrUnbound() {
        let full = AttachMenuState.make(imagesSupported: true, sessionBound: true, connected: true,
                                        remaining: 0, cameraAvailable: true)
        XCTAssertTrue(full.visible)
        XCTAssertFalse(full.enabled)
        XCTAssertTrue(full.accessibilityLabel.contains("满"))
        for (bound, connected) in [(false, true), (true, false)] {
            let state = AttachMenuState.make(imagesSupported: true, sessionBound: bound, connected: connected,
                                             remaining: 4, cameraAvailable: true)
            XCTAssertTrue(state.visible)
            XCTAssertFalse(state.enabled)
        }
    }

    func testPlusOffersWhatFits() {
        let state = AttachMenuState.make(imagesSupported: true, sessionBound: true, connected: true,
                                         remaining: 3, cameraAvailable: false)
        XCTAssertTrue(state.enabled)
        XCTAssertEqual(state.remaining, 3)
        XCTAssertFalse(state.offersCamera)  // 模拟器：菜单里只有「相册」
        XCTAssertTrue(AttachMenuState.make(imagesSupported: true, sessionBound: true, connected: true,
                                           remaining: 4, cameraAvailable: true).offersCamera)
        XCTAssertEqual(AttachMenuState.make(imagesSupported: true, sessionBound: true, connected: true,
                                            remaining: -1, cameraAvailable: true).remaining, 0)
    }

    func testPlusFollowsTheTray() {
        var tray = tray()
        for i in 0..<PendingTray.limit {
            tray.beginUpload(uploadID: "u\(i)", width: 1, height: 1, thumb: nil, now: 0)
        }
        let state = AttachMenuState.make(imagesSupported: true, sessionBound: true, connected: true,
                                         remaining: tray.remaining, cameraAvailable: true)
        XCTAssertFalse(state.enabled)
    }

    // ── 托盘 ──────────────────────────────────────────

    private func tray(_ session: String = "s1") -> PendingTray {
        var tray = PendingTray()
        tray.bind(session)
        return tray
    }

    func testUploadThenAckBecomesReady() {
        var t = tray()
        XCTAssertTrue(t.beginUpload(uploadID: "u1", width: 4, height: 3, thumb: Data([1]), now: 0))
        XCTAssertEqual(t.caption, "图片上传中…")
        t.ack(uploadID: "u1", image: ImageRef(id: "a", width: 4, height: 3))
        XCTAssertEqual(t.entries.map(\.imageID), ["a"])
        XCTAssertEqual(t.entries.first?.localThumb, Data([1]))
        XCTAssertEqual(t.caption, "下一句话会带上这 1 张图")
    }

    func testServerListArrivingBeforeTheAckDoesNotDuplicate() {
        var t = tray()
        t.beginUpload(uploadID: "u1", width: 4, height: 3, thumb: Data([1]), now: 0)
        t.reconcile(sessionID: "s1", images: [ImageRef(id: "a", width: 4, height: 3)])
        t.ack(uploadID: "u1", image: ImageRef(id: "a", width: 4, height: 3))
        XCTAssertEqual(t.count, 1)
        XCTAssertEqual(t.entries.first?.imageID, "a")
        XCTAssertEqual(t.entries.first?.localThumb, Data([1]), "本机的缩略图留着，不用再取")
    }

    func testServerTruthReplacesReadyEntriesButKeepsUploading() {
        var t = tray()
        t.beginUpload(uploadID: "u1", width: 1, height: 1, thumb: nil, now: 0)
        t.ack(uploadID: "u1", image: ImageRef(id: "a", width: 1, height: 1))
        t.beginUpload(uploadID: "u2", width: 1, height: 1, thumb: nil, now: 0)
        // 派活带走了 a；别的设备又传了 b。
        t.reconcile(sessionID: "s1", images: [ImageRef(id: "b", width: 2, height: 2)])
        XCTAssertEqual(t.entries.map(\.imageID), ["b", nil])
        XCTAssertEqual(t.caption, "下一句话会带上这 1 张图（还有 1 张在传）")
        // 别的会话的列表不认。
        t.reconcile(sessionID: "s2", images: [])
        XCTAssertEqual(t.count, 2)
    }

    func testDispatchClearsTheTray() {
        var t = tray()
        t.reconcile(sessionID: "s1", images: [ImageRef(id: "a", width: 1, height: 1)])
        t.reconcile(sessionID: "s1", images: [])
        XCTAssertTrue(t.isEmpty)
        XCTAssertEqual(t.caption, "")
    }

    func testLimitIsFour() {
        var t = tray()
        for i in 0..<4 { XCTAssertTrue(t.beginUpload(uploadID: "u\(i)", width: 1, height: 1, thumb: nil, now: 0)) }
        XCTAssertEqual(t.remaining, 0)
        XCTAssertFalse(t.beginUpload(uploadID: "u5", width: 1, height: 1, thumb: nil, now: 0))
        XCTAssertEqual(t.notice, "一次最多带 4 张图")
    }

    func testFailureAndTimeoutRemoveTheCell() {
        var t = tray()
        t.beginUpload(uploadID: "u1", width: 1, height: 1, thumb: nil, now: 0)
        t.beginUpload(uploadID: "u2", width: 1, height: 1, thumb: nil, now: 30)
        t.fail(uploadID: "u1", message: "图片太大了")
        XCTAssertEqual(t.notice, "图片太大了")
        XCTAssertEqual(t.expire(now: 60), [])
        XCTAssertEqual(t.expire(now: 30 + PendingTray.uploadTimeout + 1), ["u2"])
        XCTAssertTrue(t.isEmpty)
    }

    func testRemoveReturnsTheServerIDOnlyForReadyOnes() {
        var t = tray()
        t.reconcile(sessionID: "s1", images: [ImageRef(id: "a", width: 1, height: 1)])
        t.beginUpload(uploadID: "u1", width: 1, height: 1, thumb: nil, now: 0)
        XCTAssertEqual(t.remove(entryID: "a"), "a")
        XCTAssertNil(t.remove(entryID: "u1"))
        XCTAssertTrue(t.isEmpty)
        // 拿掉的那格回执晚到：什么都不做。
        t.ack(uploadID: "u1", image: ImageRef(id: "b", width: 1, height: 1))
        XCTAssertTrue(t.isEmpty)
    }

    func testSwitchingSessionsEmptiesTheTray() {
        var t = tray()
        t.reconcile(sessionID: "s1", images: [ImageRef(id: "a", width: 1, height: 1)])
        t.bind("s1")
        XCTAssertEqual(t.count, 1, "重连回同一个会话不清")
        t.bind("s2")
        XCTAssertTrue(t.isEmpty)
    }

    // ── 本机加工 ──────────────────────────────────────

    /// 一张带 GPS 和「方向 = 右转 90°」的大 JPEG。
    private func sampleJPEG(width: Int, height: Int, orientation: Int = 6, noisy: Bool = false) -> Data {
        let space = CGColorSpaceCreateDeviceRGB()
        let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                            space: space, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        ctx.setFillColor(CGColor(red: 0.2, green: 0.5, blue: 0.8, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
        if noisy, let pixels = ctx.data?.assumingMemoryBound(to: UInt32.self) {
            var seed: UInt32 = 12345
            for i in 0..<(ctx.bytesPerRow / 4 * height) {
                seed = seed &* 1_103_515_245 &+ 12345
                pixels[i] = seed
            }
        }
        let image = ctx.makeImage()!
        let out = NSMutableData()
        let dest = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil)!
        let props: [CFString: Any] = [
            kCGImagePropertyOrientation: orientation,
            kCGImagePropertyGPSDictionary: [kCGImagePropertyGPSLatitude: 31.23, kCGImagePropertyGPSLongitude: 121.47],
            kCGImagePropertyTIFFDictionary: [kCGImagePropertyTIFFModel: "iPhone 15"],
            kCGImageDestinationLossyCompressionQuality: 0.95,
        ]
        CGImageDestinationAddImage(dest, image, props as CFDictionary)
        XCTAssertTrue(CGImageDestinationFinalize(dest))
        return out as Data
    }

    private func properties(_ data: Data) -> [CFString: Any] {
        let source = CGImageSourceCreateWithData(data as CFData, nil)!
        return CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any] ?? [:]
    }

    func testPrepareDownscalesRotatesAndStripsMetadata() throws {
        let original = sampleJPEG(width: 4000, height: 3000)
        XCTAssertNotNil(properties(original)[kCGImagePropertyGPSDictionary], "样本里确实有 GPS")
        let prepared = try ImagePrep.prepare(original)
        // 方向 6 = 竖拍：转正之后宽高对调。
        XCTAssertEqual(prepared.width, 1176)
        XCTAssertEqual(prepared.height, 1568)
        XCTAssertTrue(prepared.full.starts(with: [0xFF, 0xD8, 0xFF]))
        XCTAssertTrue(prepared.thumb.starts(with: [0xFF, 0xD8, 0xFF]))
        let props = properties(prepared.full)
        XCTAssertNil(props[kCGImagePropertyGPSDictionary], "GPS 必须去掉")
        XCTAssertNil((props[kCGImagePropertyTIFFDictionary] as? [CFString: Any])?[kCGImagePropertyTIFFModel])
        XCTAssertNil(props[kCGImagePropertyOrientation].flatMap { ($0 as? Int) == 1 ? nil : $0 }, "像素已经转正，不该再带方向")
        let thumbProps = properties(prepared.thumb)
        XCTAssertEqual(max(thumbProps[kCGImagePropertyPixelWidth] as? Int ?? 0,
                           thumbProps[kCGImagePropertyPixelHeight] as? Int ?? 0), ImagePrep.thumbLongEdge)
        XCTAssertLessThanOrEqual(prepared.full.count, ImagePrep.maxBytes)
    }

    func testSmallImagesAreNotUpscaled() throws {
        let prepared = try ImagePrep.prepare(sampleJPEG(width: 300, height: 200, orientation: 1))
        XCTAssertEqual(prepared.width, 300)
        XCTAssertEqual(prepared.height, 200)
    }

    func testNoisyImageStillFitsUnderTheCap() throws {
        let prepared = try ImagePrep.prepare(sampleJPEG(width: 3000, height: 3000, orientation: 1, noisy: true))
        XCTAssertLessThanOrEqual(prepared.full.count, ImagePrep.maxBytes)
    }

    func testGarbageIsRejected() {
        XCTAssertThrowsError(try ImagePrep.prepare(Data("not an image".utf8))) { error in
            XCTAssertEqual(error as? ImagePrep.Failure, .unreadable)
        }
    }
}
