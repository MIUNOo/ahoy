// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// 服务端作废正在念的这句（`say_abort`，2026-09-29）。
///
/// 「要你批准」念到一半你已经批了：网关停发，App 这边已经缓冲的也要立刻清掉——
/// 通话里只清通话播放那一侧，主 rig 不动（音频铁律）。
final class SayAbortTests: XCTestCase {
    private final class RecordingPlayer: PlaybackFlushing {
        var flushes: [Bool] = []
        func flushPlayback(inCall: Bool) { flushes.append(inCall) }
    }

    func testDecodesTheFrame() {
        XCTAssertEqual(
            ServerFrame.decode(#"{"type":"say_abort","reason":"已经决定（allow）"}"#),
            .sayAbort(reason: "已经决定（allow）")
        )
        XCTAssertEqual(ServerFrame.decode(#"{"type":"say_abort"}"#), .sayAbort(reason: ""))
    }

    func testInACallOnlyTheCallSideIsFlushed() {
        let player = RecordingPlayer()
        let line = SayAbort.apply(reason: "已经决定", inCall: true, to: player)
        XCTAssertEqual(player.flushes, [true], "通话里清的是 CallPlaybackEngine 那一侧，不碰主 rig")
        XCTAssertTrue(line.contains("主 rig 不动"))
    }

    func testOutsideACallTheLocalPlaybackIsFlushed() {
        let player = RecordingPlayer()
        SayAbort.apply(reason: "已经决定", inCall: false, to: player)
        XCTAssertEqual(player.flushes, [false])
    }

    // ── 通话里第一句还没攒够就作废 ─────────────────────

    func testAbortBeforeThePrimeFillsDropsWhatWasHeld() {
        var primer = CallPlaybackPrimer()
        let half = CallPlaybackPrimer.primeBytes / 2
        XCTAssertEqual(primer.accept(Data(count: half)), .hold)
        XCTAssertEqual(primer.discardPending(), half)
        // 紧跟着的 say_end 那一下 flush：没有可开播的，作废那段不许播出去
        XCTAssertEqual(primer.flush(), .hold)
        XCTAssertFalse(primer.started)
        // 下一句（决定确认）照常重新攒、开播
        let confirm = Data(repeating: 7, count: CallPlaybackPrimer.primeBytes)
        XCTAssertEqual(primer.accept(confirm), .start(confirm))
    }

    func testAbortAfterStartKeepsTheEngineStarted() {
        var primer = CallPlaybackPrimer()
        _ = primer.accept(Data(count: CallPlaybackPrimer.primeBytes))
        XCTAssertTrue(primer.started)
        XCTAssertEqual(primer.discardPending(), 0)
        XCTAssertTrue(primer.started, "开没开播是引擎级的，作废一句不回退")
    }
}
