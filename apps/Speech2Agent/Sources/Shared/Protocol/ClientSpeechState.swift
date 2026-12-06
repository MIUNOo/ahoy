// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 手机本机播报（2026-10-21）的纯状态：网关发来的 `say`、一句话从「收到」到「播完」的账、
// 回给网关的 `say_ack`、合成出来的 PCM 怎么切块交给播放引擎。
//
// 只 import Foundation（单测直接编进来）。真正合成、播放的在 `Audio/ClientSpeech.swift`。

/// 网关发来的一句「请你念这个」（`say {speech_id, text, priority, kind, topic?, fixed}`）。
struct SayRequest: Equatable, Sendable {
    let speechID: String
    let text: String
    /// 话筒那一档：5 confirm > 4 reply > 3 request > 2 report > 1 recall（网关 `SpeechPriority`）。
    let priority: Int
    let kind: String
    /// 网关 `tts_cache.is_fixed`：固定句（问候、回执、确认……），云端合成的音频可以缓存。
    let fixed: Bool
    let topicTaskID: String?

    init(speechID: String, text: String, priority: Int = 4, kind: String = "reply", fixed: Bool = false, topicTaskID: String? = nil) {
        self.speechID = speechID
        self.text = text
        self.priority = priority
        self.kind = kind
        self.fixed = fixed
        self.topicTaskID = topicTaskID
    }

    init?(json root: [String: JSONValue]) {
        guard let id = root["speech_id"]?.stringValue, !id.isEmpty,
              let text = root["text"]?.stringValue
        else { return nil }
        self.init(
            speechID: id,
            text: text,
            priority: root["priority"]?.intValue ?? 4,
            kind: root["kind"]?.stringValue ?? "reply",
            fixed: root["fixed"]?.boolValue ?? false,
            topicTaskID: root["topic"]?.objectValue?["task_id"]?.stringValue
        )
    }
}

/// 回给网关的 `say_ack`。
struct SayAckFrame: Equatable, Sendable {
    enum Event: String, Sendable {
        /// 第一块音频交给了播放引擎。
        case started
        /// 整句从硬件播完了（网关以此判「念完」）。
        case done
        /// 手机自己停了（`say_abort` 到了、按住说话清了播放、被下一句顶掉）。
        case aborted
        /// 一个字都合成不出来。
        case failed
    }

    let speechID: String
    let event: Event
    var provider: SpeechProviderKind?
    var firstAudioMs: Int?
    var playedMs: Int?
    var cloudChars: Int = 0
    var fallback: String?
    var reason: String?

    var json: [String: JSONValue] {
        var fields: [String: JSONValue] = [
            "type": .string("say_ack"),
            "speech_id": .string(speechID),
            "event": .string(event.rawValue),
        ]
        if let provider { fields["provider"] = .string(provider.rawValue) }
        if let firstAudioMs { fields["first_audio_ms"] = .number(Double(firstAudioMs)) }
        if let playedMs { fields["played_ms"] = .number(Double(playedMs)) }
        if cloudChars > 0 { fields["cloud_chars"] = .number(Double(cloudChars)) }
        if let fallback, !fallback.isEmpty { fields["fallback"] = .string(fallback) }
        if let reason, !reason.isEmpty { fields["reason"] = .string(reason) }
        return fields
    }
}

/// 手机上实际出声的是哪个合成器（`say_ack.provider`，和网关 `client_speech.PROVIDER_*` 一字不差）。
enum SpeechProviderKind: String, Sendable {
    case system
    case volcano

    var label: String {
        switch self {
        case .system: return "系统语音"
        case .volcano: return "火山直连"
        }
    }
}

/// 一句话在手机上的账：收到 → 合成出第一块 → 合成完 → 硬件播完（或停了 / 失败）。
///
/// **同一时刻只有一句**（网关的话筒保证一次只发一句；万一上一句还没播完下一句就到了——
/// 比如 ack 在路上——上一句当场作废，回 `aborted`）。每句的终态（done / aborted / failed）
/// **只回一次**；晚到的事件（停了之后又来的「播完了」、上一句的合成回调）一律不认。
struct ClientSpeechQueue: Equatable, Sendable {
    struct Entry: Equatable, Sendable {
        let request: SayRequest
        let receivedAt: TimeInterval
        var provider: SpeechProviderKind = .system
        var fallback: String?
        var startedAt: TimeInterval?
        var sealedAt: TimeInterval?
        /// 合成出来、交给播放引擎的音频一共多长（毫秒）。
        var audioMs: Int = 0
        var cloudChars: Int = 0
    }

    private(set) var current: Entry?

    var currentID: String? { current?.request.speechID }
    /// 正在念（含合成中、播放中）。本机识别的半双工看它。
    var isActive: Bool { current != nil }

    /// 收到一帧 `say`。返回要回给网关的 ack（上一句被顶掉的 `aborted`）。
    mutating func receive(_ request: SayRequest, now: TimeInterval) -> [SayAckFrame] {
        var acks: [SayAckFrame] = []
        if let old = current {
            acks.append(terminal(old, .aborted, now: now, reason: "被下一句顶掉"))
        }
        current = Entry(request: request, receivedAt: now)
        return acks
    }

    /// 这一句决定用哪个合成器（以及没用上云端的原因）。云端的字数在**发出请求那一刻**就算花了。
    mutating func plan(_ id: String, provider: SpeechProviderKind, fallback: String?, cloudChars: Int = 0) {
        guard current?.request.speechID == id else { return }
        current?.provider = provider
        if let fallback { current?.fallback = fallback }
        current?.cloudChars += max(0, cloudChars)
    }

    /// 云端没念出来、这一句改用系统语音（字数照样算花了）。
    mutating func fellBack(_ id: String, reason: String) {
        guard current?.request.speechID == id else { return }
        current?.provider = .system
        current?.fallback = reason
    }

    /// 合成出一块音频、交给了播放引擎。第一块时回 `started`。
    mutating func audio(_ id: String, milliseconds: Int, now: TimeInterval) -> [SayAckFrame] {
        guard var entry = current, entry.request.speechID == id, entry.sealedAt == nil else { return [] }
        entry.audioMs += max(0, milliseconds)
        var acks: [SayAckFrame] = []
        if entry.startedAt == nil {
            entry.startedAt = now
            var ack = SayAckFrame(speechID: id, event: .started)
            ack.provider = entry.provider
            ack.firstAudioMs = Self.ms(now - entry.receivedAt)
            ack.fallback = entry.fallback
            acks.append(ack)
        }
        current = entry
        return acks
    }

    /// 合成完了（最后一块已经交出去）。返回「最晚什么时候该播完」——硬件的「播完」回调要是
    /// 一直不来（兜底文件播放那条路没有这个回调），到点按时长当播完了。合成一块都没出来就是失败。
    mutating func sealed(_ id: String, now: TimeInterval) -> (acks: [SayAckFrame], deadline: TimeInterval?) {
        guard var entry = current, entry.request.speechID == id, entry.sealedAt == nil else { return ([], nil) }
        guard entry.startedAt != nil, entry.audioMs > 0 else {
            current = nil
            return ([terminal(entry, .failed, now: now, reason: "合成出来是空的")], nil)
        }
        entry.sealedAt = now
        current = entry
        let started = entry.startedAt ?? now
        let deadline = max(now, started + Double(entry.audioMs) / 1000) + Self.drainSlack
        return ([], deadline)
    }

    /// 硬件说「这一句播完了」（`PlaybackTally` 的收尾那一下）。
    mutating func drained(now: TimeInterval) -> [SayAckFrame] {
        guard let entry = current, entry.sealedAt != nil else { return [] }
        current = nil
        return [terminal(entry, .done, now: now)]
    }

    /// 「播完」回调没来、到了按时长估的那一刻。
    mutating func deadlinePassed(_ id: String, now: TimeInterval) -> [SayAckFrame] {
        guard let entry = current, entry.request.speechID == id, entry.sealedAt != nil else { return [] }
        current = nil
        var ack = terminal(entry, .done, now: now)
        ack.reason = "按时长估计播完（没等到硬件的回调）"
        return [ack]
    }

    /// 停下这一句。`id == nil` = 不管是哪句（按住说话、挂断、切回网关合成）。
    mutating func abort(_ id: String?, reason: String, now: TimeInterval) -> [SayAckFrame] {
        guard let entry = current else { return [] }
        if let id, id != entry.request.speechID { return [] }
        current = nil
        return [terminal(entry, .aborted, now: now, reason: reason)]
    }

    /// 合成彻底失败（系统语音也不行）。已经出过声的按停了算。
    mutating func failed(_ id: String, reason: String, now: TimeInterval) -> [SayAckFrame] {
        guard let entry = current, entry.request.speechID == id else { return [] }
        current = nil
        return [terminal(entry, entry.startedAt == nil ? .failed : .aborted, now: now, reason: reason)]
    }

    private func terminal(_ entry: Entry, _ event: SayAckFrame.Event, now: TimeInterval, reason: String? = nil) -> SayAckFrame {
        var ack = SayAckFrame(speechID: entry.request.speechID, event: event)
        ack.provider = entry.startedAt == nil && event == .failed ? nil : entry.provider
        if let started = entry.startedAt {
            ack.playedMs = event == .done ? max(entry.audioMs, 0) : Self.ms(now - started)
        }
        ack.cloudChars = entry.cloudChars
        ack.fallback = entry.fallback
        ack.reason = reason
        return ack
    }

    /// 按时长估播完时多给的余量（播放引擎起播、抖动缓冲那几百毫秒）。
    static let drainSlack: TimeInterval = 1.5

    static func ms(_ seconds: TimeInterval) -> Int { max(0, Int((seconds * 1000).rounded())) }
}

/// 合成出来的 8k / 16bit / mono PCM 按什么大小交给播放引擎。
///
/// 合成比实时快几十倍（Mac 实测系统语音整句 30–50 毫秒合成完），一块 256 帧地交过去就是几百次
/// 调度、还会把播放那边的 stash（上限 400 段）挤爆。第一块要快（60 毫秒就交，首包延迟），
/// 之后攒到 200 毫秒一块。
struct PCMChunker: Equatable, Sendable {
    static let bytesPerMillisecond = 16
    var firstBytes = 60 * PCMChunker.bytesPerMillisecond
    var chunkBytes = 200 * PCMChunker.bytesPerMillisecond
    private(set) var pending = Data()
    private(set) var emitted = 0

    mutating func append(_ pcm: Data) -> [Data] {
        pending.append(pcm)
        var out: [Data] = []
        while true {
            let want = emitted == 0 ? firstBytes : chunkBytes
            guard pending.count >= want else { break }
            out.append(Data(pending.prefix(want)))
            pending.removeFirst(want)
            emitted += 1
        }
        return out
    }

    /// 合成完了：剩下的不足一块的也交出去（奇数字节去掉最后一个）。
    mutating func flush() -> Data? {
        let usable = pending.count - pending.count % 2
        guard usable > 0 else {
            pending.removeAll()
            return nil
        }
        let out = Data(pending.prefix(usable))
        pending.removeAll()
        emitted += 1
        return out
    }

    static func milliseconds(of pcm: Data) -> Int { pcm.count / bytesPerMillisecond }
}

// ── 长稿分段（2026-12-06）────────────────────────────────

/// 交给系统语音之前，把一整段长稿切成几段、一段一段合成（同一个 `speech_id`，对网关还是一句）。
///
/// **为什么**（2026-12-06 真机，`say_ack.played_ms` 对字数）：手机系统语音把一整段几百字的汇报
/// 当成**一个** `AVSpeechUtterance` 合成时，合成出来的音频比字数该有的短一大截——335 字只出了
/// 32.6 秒、298 字只出了 12.7 秒（正常一秒 4–6 个字），手机照样回「念完」，结尾那句
/// 「汇报完毕」「后面还有，看屏幕吧」就没了。150 字以内的从没出过这事；同一个框架在 Mac 上
/// 294 字整段合成是完整的，所以毛病在 iPhone 上「一个超长 utterance」这件事本身（具体是哪种
/// 截法见 `SystemSynthesisTail` 和那几行合成日志）。切成句子大小的几段，任何一段出事都只丢
/// 那一段，**最后一句（结束语）永远单独成段**——它最短、最不会出事，也最不能丢。
///
/// 只给系统语音用：火山直连是流式的，没见过这毛病。不超过 `maxChars` 的稿子原样一段（平常的
/// 短句一点都不变）。
enum SpeechSegmenter {
    /// 一段最多多少字。真机上 150 字以内都是完整的，留点余量。
    static let maxChars = 120

    /// 句末：中文句号类 + 英文句末标点（英文的要后面跟空白或到结尾，`api.py` 的点不算）。
    private static let hardEnds: Set<Character> = ["。", "！", "？", "；", "…", "!", "?", ";"]
    /// 一句话本身就超长时退一步：在逗号、顿号、冒号处断。
    private static let softEnds: Set<Character> = ["，", "、", "：", ",", ":"]

    static func segments(_ text: String, maxChars: Int = SpeechSegmenter.maxChars) -> [String] {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count > maxChars, maxChars > 0 else { return trimmed.isEmpty ? [] : [trimmed] }
        let sentences = split(trimmed, at: { isHardEnd($0, next: $1) })
            .flatMap { $0.count > maxChars ? splitLong($0, maxChars: maxChars) : [$0] }
        guard sentences.count > 1 else { return sentences }
        // 前面的短句攒到 maxChars 一段；最后一句（结束语）单独一段。
        var out: [String] = []
        var current = ""
        for sentence in sentences.dropLast() {
            if !current.isEmpty, current.count + 1 + sentence.count > maxChars {
                out.append(current)
                current = ""
            }
            current = current.isEmpty ? sentence : current + " " + sentence
        }
        if !current.isEmpty { out.append(current) }
        out.append(sentences[sentences.count - 1])
        return out
    }

    private static func isHardEnd(_ ch: Character, next: Character?) -> Bool {
        if hardEnds.contains(ch) { return true }
        // 英文句号：后面是空白或到结尾才算。
        return ch == "." && (next == nil || next!.isWhitespace)
    }

    /// 在每个断点**之后**切开；各段去掉首尾空白，空段不要。
    private static func split(_ text: String, at isEnd: (Character, Character?) -> Bool) -> [String] {
        var out: [String] = []
        var current = ""
        let chars = Array(text)
        for (i, ch) in chars.enumerated() {
            current.append(ch)
            let next: Character? = i + 1 < chars.count ? chars[i + 1] : nil
            // 连着的标点（「？！」「……」）跟在一起，不单独成段。
            if isEnd(ch, next), !(next.map { hardEnds.contains($0) || softEnds.contains($0) } ?? false) {
                let piece = current.trimmingCharacters(in: .whitespacesAndNewlines)
                if !piece.isEmpty { out.append(piece) }
                current = ""
            }
        }
        let tail = current.trimmingCharacters(in: .whitespacesAndNewlines)
        if !tail.isEmpty { out.append(tail) }
        return out
    }

    /// 一句本身超过 `maxChars`：先按逗号类断、再攒回不超过 `maxChars` 的块；一个逗号都没有的硬切。
    private static func splitLong(_ sentence: String, maxChars: Int) -> [String] {
        var out: [String] = []
        var current = ""
        for piece in split(sentence, at: { ch, _ in softEnds.contains(ch) }) {
            var rest = piece
            while rest.count > maxChars {
                if !current.isEmpty { out.append(current); current = "" }
                out.append(String(rest.prefix(maxChars)))
                rest = String(rest.dropFirst(maxChars))
            }
            if !current.isEmpty, current.count + rest.count > maxChars {
                out.append(current)
                current = ""
            }
            current += rest
        }
        if !current.isEmpty { out.append(current) }
        return out
    }
}

/// 一句话分成几段之后合成到第几段了（`ClientSpeech` 用）。
struct SpeechSegmentPlan: Equatable, Sendable {
    let segments: [String]
    private(set) var index = 0

    init(text: String, segmented: Bool) {
        // 空稿也留一段：照旧交给合成器、照旧按「合成出来是空的」失败，别变成一声不吭地挂着。
        let pieces = segmented ? SpeechSegmenter.segments(text) : []
        segments = pieces.isEmpty ? [text] : pieces
    }

    var current: String? { index < segments.count ? segments[index] : nil }
    var isLast: Bool { index + 1 >= segments.count }
    var count: Int { segments.count }

    /// 这一段合成完了：还有下一段就返回它。
    mutating func advance() -> String? {
        guard index + 1 < segments.count else { return nil }
        index += 1
        return segments[index]
    }
}

// ── 系统语音一次合成的收尾（2026-12-06）──────────────────────

/// `AVSpeechSynthesizer.write(_:toBufferCallback:)` 一次合成「什么时候算完」。
///
/// 以前：**第一个**空块（`frameLength == 0`）或代理的 `didFinish` / `didCancel`，哪个先到就收尾，
/// 之后再来的块一律扔掉。这在 Mac 上没问题（空块只在最后、`didFinish` 紧跟其后），可它押的是
/// 「收尾信号一定排在最后一块音频之后」——iPhone 上要是不守这个顺序（代理比最后几块先到、
/// 或者中途冒出空块），尾巴就被悄悄扔了，正好是结束语。现在：
///
/// - 空块**不再直接算完**：只是一个弱信号，等 `emptyOnlySettle` 秒还没有代理回调、也没有新块，才算完；
/// - 代理回调之后再等 `delegateSettle` 秒（期间来了新块就接着等）——晚到的块照收；
/// - `didCancel`（系统把这次合成掐了）单独记一笔，不和正常念完混在一起；
/// - 收尾之后还来的块记数（日志里看得见「收尾之后又来了 N 块」），不再无声无息。
struct SystemSynthesisTail: Equatable, Sendable {
    enum Signal: String, Sendable {
        case finished = "didFinish"
        case cancelled = "didCancel"
        case emptyBuffer = "空块后没动静"
    }

    enum Check: Equatable, Sendable {
        /// 收尾（带上是哪个信号）。
        case end(Signal)
        /// 又来了块：从现在起再等这么久。
        case wait(TimeInterval)
        /// 早就收过尾 / 没有收尾信号：什么都不做。
        case nothing
    }

    static let delegateSettle: TimeInterval = 0.15
    static let emptyOnlySettle: TimeInterval = 1.0

    private(set) var signal: Signal?
    private(set) var ended = false
    private(set) var audioBlocks = 0
    private(set) var emptyBlocks = 0
    /// 收尾信号（空块 / 代理）之后又来的有内容的块。
    private(set) var blocksAfterSignal = 0
    /// 收尾之后才来、只好扔掉的块。
    private(set) var droppedAfterEnd = 0

    /// 一块有内容的音频。返回收不收。
    mutating func audio() -> Bool {
        guard !ended else {
            droppedAfterEnd += 1
            return false
        }
        audioBlocks += 1
        if signal != nil { blocksAfterSignal += 1 }
        return true
    }

    /// 一个空块。返回要不要排一次 `check`、等多久（已经有收尾信号了就不用再排）。
    mutating func empty() -> TimeInterval? {
        guard !ended else { return nil }
        emptyBlocks += 1
        guard signal == nil else { return nil }
        signal = .emptyBuffer
        return Self.emptyOnlySettle
    }

    /// 代理说合成完了 / 被取消了。返回要等多久再 `check`。
    mutating func delegate(cancelled: Bool) -> TimeInterval? {
        guard !ended else { return nil }
        signal = cancelled ? .cancelled : .finished
        return Self.delegateSettle
    }

    /// 排的那一次到点了。`armedAt` = 排的时候的 `audioBlocks`。
    mutating func check(armedAt: Int) -> Check {
        guard !ended, let signal else { return .nothing }
        if audioBlocks != armedAt {
            return .wait(signal == .emptyBuffer ? Self.emptyOnlySettle : Self.delegateSettle)
        }
        ended = true
        return .end(signal)
    }
}
