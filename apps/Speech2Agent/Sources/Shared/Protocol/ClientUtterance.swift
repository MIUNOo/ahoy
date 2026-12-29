// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 手机本机识别的「一句话」（2026-10-20）：什么时候算开始、什么时候算说完、定稿是什么、
// 延迟多少。和识别器无关的纯状态机，只 import Foundation，单测直接喂时间戳。
//
// 两个时间轴，别混：
// - `now`（墙钟秒，`ProcessInfo.systemUptime`）：延迟、停顿多久，都按它算；
// - `audio`（送进识别器的音频秒数）：识别结果的 `range` 是按它给的。识别器只在网关说
//   「在听」/ 按着按钮时才喂音频，所以这条轴是「喂过的音频首尾相接」，不是墙钟。

/// 识别器吐出来的一件事（provider 无关）。
enum RecognizerEvent: Equatable, Sendable {
    /// 一条识别结果。`isFinal` = 这一段定了，不会再改；否则是会变的临时结果。
    case text(String, isFinal: Bool, start: Double, end: Double)
    /// 人声检测（`SpeechDetector`）：`start…end` 这一段有没有人声。
    case speech(detected: Bool, start: Double, end: Double)
    /// 识别器跑不下去了。
    case failed(String)
}

/// 一句话的识别延迟（毫秒）。字段名和网关 `latency.LatencyBook.client` 认的一字不差。
struct UtteranceLatency: Equatable, Sendable {
    /// 开始听这一句 → 第一个字出来。
    var firstPartialMs: Int?
    /// 判定说完了（停顿够久 / 松手 / 门要关）→ 定稿。
    var endpointToFinalMs: Int?
    /// 最后一次有人声（按住说话是松手那一刻）→ 定稿。比上一个多出的就是收尾停顿。
    var voiceToFinalMs: Int?

    var json: [String: JSONValue] {
        var fields: [String: JSONValue] = [:]
        if let firstPartialMs { fields["first_partial_ms"] = .number(Double(firstPartialMs)) }
        if let endpointToFinalMs { fields["endpoint_to_final_ms"] = .number(Double(endpointToFinalMs)) }
        if let voiceToFinalMs { fields["voice_to_final_ms"] = .number(Double(voiceToFinalMs)) }
        return fields
    }

    var logText: String {
        func ms(_ v: Int?) -> String { v.map { "\($0)" } ?? "-" }
        return "首字 \(ms(firstPartialMs)) 毫秒 · 说完到定稿 \(ms(endpointToFinalMs)) 毫秒 · 末尾人声到定稿 \(ms(voiceToFinalMs)) 毫秒"
    }
}

/// 一通电话 / 一段时间里的延迟样本，挂断时打一行 p50 / p90。
struct LatencyStats: Equatable, Sendable {
    private(set) var samples: [UtteranceLatency] = []

    mutating func add(_ latency: UtteranceLatency) { samples.append(latency) }
    mutating func reset() { samples.removeAll() }
    var isEmpty: Bool { samples.isEmpty }

    /// 最近秩法（和网关 `latency.percentile` 同一个算法：十句里的 p90 就是第九慢的）。
    static func percentile(_ values: [Int], _ pct: Double) -> Int? {
        guard !values.isEmpty else { return nil }
        let ordered = values.sorted()
        let rank = max(1, Int((Double(ordered.count) * pct / 100).rounded(.up)))
        return ordered[rank - 1]
    }

    var summary: String {
        func line(_ name: String, _ values: [Int]) -> String {
            let p50 = Self.percentile(values, 50).map(String.init) ?? "-"
            let p90 = Self.percentile(values, 90).map(String.init) ?? "-"
            return "\(name) p50 \(p50) / p90 \(p90) 毫秒"
        }
        return "本机识别延迟汇总：\(samples.count) 句，"
            + line("首字", samples.compactMap(\.firstPartialMs)) + "，"
            + line("说完到定稿", samples.compactMap(\.endpointToFinalMs)) + "，"
            + line("末尾人声到定稿", samples.compactMap(\.voiceToFinalMs))
    }
}

/// 一句话从开始到定稿的状态机。
///
/// **持续通话**：网关说「在听」时手机一直喂识别器；识别器吐出第一个字 = 这句开始了
/// （发 `utterance_start`，网关按它的门判许不许）。说完 = 连着 `hangover` 秒没有人声
/// （电平或 `SpeechDetector`），或者字一直不变、环境又吵（`noisyQuietCap`）。说完那一刻
/// 让识别器把结果定到那里（`endpoint` → `SpeechAnalyzer.finalize(through:)`），定好了
/// （或等够 `finalizeTimeout`）发定稿。
///
/// **按住说话 / 按住打断**：按下就开始、松手就是说完，不看停顿。
///
/// **丢弃**：静音、挂断、网关说不认（`utterance_drop`）、强制松手：这一句的字一律不发。
struct ClientUtteranceTracker {
    struct Config: Equatable {
        /// 停顿多久算说完。和网关 `CALL_HANGOVER_MS`（1500ms）同一个口径。
        /// 0.8 → 1.5（2026-12-22）：说两三句的指令，句子之间喘口气就被当成说完、半句派出去。
        var hangover: Double = 1.5
        /// 一直有声音（环境吵、电平降不下来）、字却这么久没变：也当说完。
        /// 必须比 `hangover` 长出一截（留 1.7 秒，和以前 2.5 对 0.8 一样）：停顿里字本来就不变，
        /// 接着说之后识别器还要一秒上下才出新字——卡得太紧，刚接上的后半句就被它切了。
        var noisyQuietCap: Double = 3.2
        /// 一句话最长这么久，到了强制收尾（网关那道 120 秒的闸之前先收）。
        var maxUtterance: Double = 60
        /// 叫识别器定稿之后最多等这么久，到了就用手上的字。
        var finalizeTimeout: Double = 3.0
        /// 一块音频的峰值（16bit 绝对值）到这么大才算「有人声」（≈ -38 dBFS）。
        var voicedPeak: Int = 400
        /// 定稿的范围比最后一次人声多留这么一点，别把最后一个字的尾音切掉。
        var tail: Double = 0.2
        /// 中间结果最多这么频繁发一次。SpeechTranscriber 的临时结果是一秒一批、一批里
        /// 逐字吐（本机实测几毫秒十几条），每条都发就是一串没用的帧；剩下的由 `tick` 补发。
        var partialInterval: Double = 0.15
    }

    enum Output: Equatable {
        /// 这一句开始了：发 `utterance_start`、挂字幕。
        case begin(id: String, ptt: Bool)
        /// 字变了：发 `transcript {final: false}`、更新字幕。
        case partial(id: String, text: String)
        /// 说完了：叫识别器把结果定到 `throughAudio`，定好了调 `finalized(id:now:)`。
        case endpoint(id: String, throughAudio: Double)
        /// 定稿（可能是空的 = 什么都没听到）：发 `transcript {final: true}`。
        case final(id: String, text: String, latency: UtteranceLatency)
        /// 作废了：撤字幕。是网关不认的那种就不用再告诉网关。
        case dropped(id: String, reason: String)
    }

    struct Utterance: Equatable {
        var id: String
        var ptt: Bool
        var audioStart: Double
        var beganAt: Double
        var segments: [String] = []
        /// 最后一段是从临时结果里救回来的（定稿坏了）：它可能多带了下一段的字，见 `dedupe`。
        var lastSegmentRescued = false
        var volatile = ""
        var firstPartialAt: Double?
        var lastVoicedAt: Double?
        var lastVoicedAudio: Double?
        var lastDetectorSpeechEnd: Double?
        var lastTextChangeAt: Double
        var sentPartial = ""
        var sentPartialAt: Double?
        var endpointAt: Double?
        var endpointAudio: Double?

        /// 这句到此刻的字。一个字母、数字都没有（「.....」）= 什么都没听到，给空串。
        var text: String {
            var parts = segments
            if lastSegmentRescued, let last = parts.popLast() {
                parts.append(ClientUtteranceTracker.dedupe(last, before: volatile))
            }
            let joined = ClientUtteranceTracker.join(parts + [volatile]).trimmingCharacters(in: .whitespacesAndNewlines)
            return ClientUtteranceTracker.hasWords(joined) ? joined : ""
        }
    }

    var config = Config()
    /// 持续通话里网关说「在听」（并且没静音）：识别器出字就自动开一句。
    private(set) var listening = false
    /// 正在说的这一句。
    private(set) var current: Utterance?
    /// 说完了、等识别器定稿的那一句。
    private(set) var finishing: Utterance?
    /// 这个时刻之前的音频属于已经结束的句子：晚到的结果不再开新句。
    private(set) var consumedUntil: Double = 0
    /// 还没开句时最近一次有人声（开句那一刻接上，别让第一段停顿算错）。
    private var idleVoicedAt: Double?
    private var idleVoicedAudio: Double?
    /// 还没开句时检测器最近一次听到人声到哪（音频时刻）。字比声音晚到一秒上下，开句时
    /// 这句开头的人声检测器早报过了——不接上的话，开句后第一个「没人声」会从句子开头
    /// 算停顿，话音刚落就收尾（2026-12-22）。
    private var idleDetectorSpeechEnd: Double?
    private var counter = 0
    private let prefix: String

    init(config: Config = Config(), idPrefix: String = UUID().uuidString.prefix(6).lowercased()) {
        self.config = config
        self.prefix = idPrefix
    }

    private mutating func nextID() -> String {
        counter += 1
        return "\(prefix)-\(counter)"
    }

    var openID: String? { current?.id }
    var isBusy: Bool { current != nil || finishing != nil }

    // ── 按住说话 ────────────────────────────────────────

    /// 按下：这一句开始（不看网关的「在听」）。持续通话里正有一句在说（不该发生：
    /// 在听的时候右边按钮是灰的）就先把它收尾。
    mutating func press(audioNow: Double, now: Double) -> [Output] {
        var out: [Output] = []
        if current != nil { out += endpoint(throughAudio: audioNow, now: now) }
        let id = nextID()
        current = Utterance(id: id, ptt: true, audioStart: audioNow, beganAt: now,
                            lastVoicedAt: now, lastVoicedAudio: audioNow, lastTextChangeAt: now)
        consumedUntil = max(consumedUntil, audioNow)
        out.append(.begin(id: id, ptt: true))
        return out
    }

    /// 松手：按钮就是端点。
    mutating func release(audioNow: Double, now: Double) -> [Output] {
        guard let utt = current, utt.ptt else { return [] }
        current?.lastVoicedAt = now
        current?.lastVoicedAudio = audioNow
        return endpoint(throughAudio: audioNow, now: now)
    }

    // ── 持续通话 ────────────────────────────────────────

    /// 网关说的「在听」变了。变成不听：正在说的那句收尾（照常发定稿——网关已经认了它）。
    /// 丢弃（静音 / 挂断）走 `drop`，不走这里。
    mutating func setListening(_ on: Bool, audioNow: Double, now: Double) -> [Output] {
        guard listening != on else { return [] }
        listening = on
        idleVoicedAt = nil
        idleVoicedAudio = nil
        idleDetectorSpeechEnd = nil
        guard !on, let utt = current, !utt.ptt else {
            if !on { consumedUntil = max(consumedUntil, audioNow) }
            return []
        }
        return endpoint(throughAudio: audioNow, now: now)
    }

    /// 一块音频喂进了识别器：`peak` 是它的峰值，`audioEnd` 是喂完之后的音频时刻。
    mutating func voice(peak: Int, audioEnd: Double, now: Double) -> [Output] {
        if peak >= config.voicedPeak {
            if current != nil {
                current?.lastVoicedAt = now
                current?.lastVoicedAudio = audioEnd
            } else {
                idleVoicedAt = now
                idleVoicedAudio = audioEnd
            }
        }
        return tick(now: now, audioNow: audioEnd)
    }

    /// 识别器的一件事。
    mutating func recognizer(_ event: RecognizerEvent, now: Double, audioNow: Double) -> [Output] {
        switch event {
        case .failed:
            return []
        case .speech(let detected, let start, let end):
            return detector(detected: detected, start: start, end: end, now: now, audioNow: audioNow)
        case .text(let text, let isFinal, let start, let end):
            return result(text: text, isFinal: isFinal, start: start, end: end, now: now, audioNow: audioNow)
        }
    }

    private mutating func detector(detected: Bool, start: Double, end: Double, now: Double, audioNow: Double) -> [Output] {
        if current == nil, detected, listening, end > consumedUntil {
            idleDetectorSpeechEnd = max(idleDetectorSpeechEnd ?? end, end)
            return []
        }
        guard var utt = current, !utt.ptt else { return [] }
        if detected {
            utt.lastDetectorSpeechEnd = max(utt.lastDetectorSpeechEnd ?? end, end)
            current = utt
            return []
        }
        // 检测器说这一段没有人声、而且离它最后一次听到人声已经够久：说完了（电平因为
        // 环境吵一直降不下来时，靠这一条收尾）。
        let lastSpeech = max(utt.lastDetectorSpeechEnd ?? utt.audioStart, utt.audioStart)
        guard end - lastSpeech >= config.hangover else { return [] }
        return endpoint(throughAudio: min(audioNow, lastSpeech + config.tail), now: now)
    }

    private mutating func result(text: String, isFinal: Bool, start: Double, end: Double, now: Double, audioNow: Double) -> [Output] {
        var out: [Output] = []
        // 1. 正在定稿的那一句：它范围里的结果归它。
        if var done = finishing, let through = done.endpointAudio, start < through - 0.01 {
            apply(text: text, isFinal: isFinal, to: &done, now: now)
            finishing = done
            if isFinal, end >= through - 0.05 {
                out += finish(now: now)
            }
            return out
        }
        // 2. 正在说的这一句。
        if var utt = current {
            guard end > utt.audioStart - 0.3 else { return [] }
            apply(text: text, isFinal: isFinal, to: &utt, now: now)
            current = utt
            return out + tick(now: now, audioNow: audioNow)
        }
        // 3. 还没开句：在听、出了字（只有标点不算）、又不是上一句剩下的 → 开一句。
        guard listening, end > consumedUntil + 0.01,
              Self.hasWords(text)
        else { return [] }
        let id = nextID()
        var utt = Utterance(id: id, ptt: false, audioStart: max(start, consumedUntil), beganAt: now,
                            lastVoicedAt: idleVoicedAt ?? now, lastVoicedAudio: idleVoicedAudio ?? end,
                            lastDetectorSpeechEnd: idleDetectorSpeechEnd,
                            lastTextChangeAt: now)
        apply(text: text, isFinal: isFinal, to: &utt, now: now)
        utt.sentPartial = utt.text
        utt.sentPartialAt = now
        current = utt
        idleVoicedAt = nil
        idleVoicedAudio = nil
        idleDetectorSpeechEnd = nil
        out.append(.begin(id: id, ptt: false))
        out.append(.partial(id: id, text: utt.text))
        return out
    }

    private func apply(text: String, isFinal: Bool, to utt: inout Utterance, now: Double) {
        let before = utt.text
        let raw = Self.normalize(text)
        let previous = utt.segments.last ?? ""
        if isFinal {
            let (piece, rescued) = Self.settle(final: raw, volatile: utt.volatile, after: previous)
            if !piece.isEmpty {
                if utt.lastSegmentRescued, let last = utt.segments.popLast() {
                    let kept = Self.dedupe(last, before: piece)
                    if !kept.isEmpty { utt.segments.append(kept) }
                }
                utt.segments.append(piece)
                utt.lastSegmentRescued = rescued
            }
            utt.volatile = ""
        } else {
            utt.volatile = Self.stripHead(raw, after: previous).text
        }
        if utt.text != before { utt.lastTextChangeAt = now }
        if utt.firstPartialAt == nil, !utt.text.isEmpty { utt.firstPartialAt = now }
    }

    /// 定时看一眼：字变了该不该发、持续通话里停顿够久了没有、定稿等太久了没有。
    mutating func tick(now: Double, audioNow: Double) -> [Output] {
        var out: [Output] = []
        if let done = finishing, let endpointAt = done.endpointAt,
           now - endpointAt >= config.finalizeTimeout {
            out += finish(now: now)
        }
        if let utt = current, utt.text != utt.sentPartial,
           now - (utt.sentPartialAt ?? -Double.infinity) >= config.partialInterval {
            current?.sentPartial = utt.text
            current?.sentPartialAt = now
            out.append(.partial(id: utt.id, text: utt.text))
        }
        guard let utt = current, !utt.ptt else { return out }
        let lastVoiced = utt.lastVoicedAt ?? utt.beganAt
        if now - lastVoiced >= config.hangover {
            let through = min(audioNow, (utt.lastVoicedAudio ?? audioNow) + config.tail)
            return out + endpoint(throughAudio: through, now: now)
        }
        if now - utt.lastTextChangeAt >= config.noisyQuietCap || now - utt.beganAt >= config.maxUtterance {
            return out + endpoint(throughAudio: audioNow, now: now)
        }
        return out
    }

    /// 识别器说「定到那里了」（`finalize(through:)` 返回了）。
    mutating func finalized(id: String, now: Double) -> [Output] {
        guard finishing?.id == id else { return [] }
        return finish(now: now)
    }

    /// 作废：`id` 为 nil = 不管是哪一句（静音、挂断），否则只作废那一句（网关不认它）。
    mutating func drop(id: String? = nil, reason: String, audioNow: Double) -> [Output] {
        var out: [Output] = []
        if let utt = current, id == nil || id == utt.id {
            current = nil
            out.append(.dropped(id: utt.id, reason: reason))
        }
        if let utt = finishing, id == nil || id == utt.id {
            finishing = nil
            out.append(.dropped(id: utt.id, reason: reason))
        }
        consumedUntil = max(consumedUntil, audioNow)
        idleVoicedAt = nil
        idleVoicedAudio = nil
        idleDetectorSpeechEnd = nil
        return out
    }

    // ── 内部 ────────────────────────────────────────────

    private mutating func endpoint(throughAudio: Double, now: Double) -> [Output] {
        guard var utt = current else { return [] }
        var out: [Output] = []
        if finishing != nil {
            // 上一句还在等定稿又要收这一句（极少见）：上一句用手上的字先发了。
            out += finish(now: now)
        }
        let through = max(throughAudio, utt.audioStart)
        utt.endpointAt = now
        utt.endpointAudio = through
        current = nil
        finishing = utt
        consumedUntil = max(consumedUntil, through)
        out.append(.endpoint(id: utt.id, throughAudio: through))
        return out
    }

    private mutating func finish(now: Double) -> [Output] {
        guard let utt = finishing else { return [] }
        finishing = nil
        let endpointAt = utt.endpointAt ?? now
        let voicedAt = utt.ptt ? endpointAt : (utt.lastVoicedAt ?? endpointAt)
        let latency = UtteranceLatency(
            firstPartialMs: utt.firstPartialAt.map { Self.ms($0 - utt.beganAt) },
            endpointToFinalMs: Self.ms(now - endpointAt),
            voiceToFinalMs: Self.ms(now - min(voicedAt, endpointAt))
        )
        return [.final(id: utt.id, text: utt.text, latency: latency)]
    }

    // ── 坏定稿的保险（2026-12-29）─────────────────────────
    //
    // 真机上定稿出过「.....」「., what's up? All good?」「, to., hello to me.」，而同一段的临时结果是好的。
    // 病根在硬截（见 `AppleSpeechProvider.finalize`），那边已经改了；这几条是万一再来时的保险。

    /// 有没有字母或数字（任何文字都算）。和网关 `heard.has_words` 同一个口径。
    static func hasWords(_ text: String) -> Bool {
        text.unicodeScalars.contains { CharacterSet.alphanumerics.contains($0) }
    }

    private static let headMarks: Set<Character> = [",", ".", "?", "!", ";", ":", "…", "，", "。", "？", "！", "、", "；", "："]

    /// 去掉一段开头的杂标点。`junk` = 开头确实是坏的（不是正常接在前一段后面的一个标点）。
    ///
    /// 不动的：`.env`、`.5`、`./run`、`../x`（点紧贴着后面的字）；前一段以字结尾时开头那**一个**标点
    /// （`, and then`、单独一个 `。`）；`'s`、引号、`--help` 本来就不在表里。
    static func stripHead(_ text: String, after previous: String) -> (text: String, junk: Bool) {
        let head = text.prefix { headMarks.contains($0) || $0.isWhitespace }
        let marks = head.filter { !$0.isWhitespace }
        guard !marks.isEmpty else { return (text, false) }
        let rest = text.dropFirst(head.count)
        if marks.count == 1 || marks == "...", let last = previous.last, hasWords(String(last)) { return (text, false) }
        guard let next = rest.first else { return ("", true) }
        // 紧贴着后面那个字的最后一截：`.env` 的点、`../x` 的两个点。
        let glued = head.split(whereSeparator: \.isWhitespace).last.map(String.init) ?? ""
        let attached = head.last?.isWhitespace == false
        if attached, (glued == "." && next.isASCII && (next.isLetter || next.isNumber)) || ((glued == "." || glued == "..") && next == "/") {
            return (glued + rest, marks != glued)
        }
        var body = String(rest)
        // 「, to., hello to me.」：坏开头里还夹着一个凭空多出来的词，后面又是一串标点。
        if let more = body.range(of: #"^[A-Za-z']+[,.…]{2,}\s+(?=[^\s])"#, options: .regularExpression) {
            body.removeSubrange(more)
        }
        return (body, true)
    }

    /// 一段定稿和它要顶替的临时结果，用哪个。平时就用定稿；只有定稿明显坏了才用临时结果：
    ///
    /// 1. 定稿没有字、临时结果有字 → 临时结果；
    /// 2. 定稿开头是杂标点 → 头几个字不可信：在它前三个词里找临时结果的第一个词，找到就从那里起用定稿；
    ///    找不到（开头的词丢了、变了）就用临时结果——除非临时结果少了不止两个词（那是它落后了）；
    /// 3. 定稿正好是临时结果去掉开头几个词 → 开头丢了，用临时结果；
    /// 4. 临时结果三个词以上、定稿不到一半、头一个词还不一样 → 大半丢了，用临时结果。头一个词一样的
    ///    不算：一段临时结果分成两次定稿是正常的，剩下的下一段会来。
    static func settle(final: String, volatile: String, after previous: String) -> (text: String, rescued: Bool) {
        let (clean, junk) = stripHead(final, after: previous)
        let spoken = words(volatile)
        guard !spoken.isEmpty else { return (clean, false) }
        let got = words(clean)
        guard !got.isEmpty else { return (volatile, true) }
        let heard = spoken.map(\.key), final = got.map(\.key)
        if junk {
            if let at = final.prefix(3).firstIndex(of: heard[0]),
               at == 0 || heard.count == 1 || final.dropFirst(at + 1).first == heard[1] {
                return (at == 0 ? clean : String(clean[got[at].range.lowerBound...]), false)
            }
            return heard.count + 2 >= final.count ? (volatile, true) : (clean, false)
        }
        if final.count < heard.count, heard.suffix(final.count).elementsEqual(final) { return (volatile, true) }
        if heard.count >= 3, final.count * 2 <= heard.count, final[0] != heard[0] { return (volatile, true) }
        return (clean, false)
    }

    /// 救回来的那段（整条临时结果）可能多带了下一段的字：下一段来了，把末尾重复的去掉。
    /// 只重复一个词时，要整段就是那个词才去（别把真说了两遍的去掉）。
    static func dedupe(_ rescued: String, before next: String) -> String {
        let a = words(rescued), b = words(next).map(\.key)
        guard !a.isEmpty, !b.isEmpty else { return rescued }
        for count in stride(from: min(a.count, b.count), through: 1, by: -1)
        where a.suffix(count).map(\.key) == Array(b.prefix(count)) && (count >= 2 || a.count == 1 || b.count == 1) {
            return String(rescued[..<a[a.count - count].range.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return rescued
    }

    /// 拆成词（小写，不带标点）：中日文一个字算一个，别的按连着的字母数字（含词里的 `'`）。
    private static func words(_ text: String) -> [(key: String, range: Range<String.Index>)] {
        var result: [(key: String, range: Range<String.Index>)] = []
        var start: String.Index?
        func close(_ end: String.Index) {
            if let from = start { result.append((text[from..<end].lowercased(), from..<end)) }
            start = nil
        }
        for index in text.indices {
            let c = text[index]
            if c.unicodeScalars.contains(where: { $0.properties.isIdeographic }) {
                close(index)
                result.append((String(c), index..<text.index(after: index)))
            } else if c.isLetter || c.isNumber || (start != nil && (c == "'" || c == "’")) {
                if start == nil { start = index }
            } else {
                close(index)
            }
        }
        close(text.endIndex)
        return result
    }

    private static func ms(_ seconds: Double) -> Int { Int((seconds * 1000).rounded()) }

    /// 几段识别结果接成一句（2026-11-28，英文）：中文段之间直接接（老样子）；两头都是
    /// 拉丁字母 / 数字、中间又没有空白时补一个空格——不然英文的两段会粘成「fileand」。
    /// 后一段以标点开头（`.`、`,`、`'s`……）不补。
    static func join(_ parts: [String]) -> String {
        var result = ""
        for part in parts where !part.isEmpty {
            if let last = result.unicodeScalars.last, let first = part.unicodeScalars.first,
               !CharacterSet.whitespacesAndNewlines.contains(last),
               !CharacterSet.whitespacesAndNewlines.contains(first),
               isLatinWordEnd(last), isLatinWordStart(first) {
                result += " "
            }
            result += part
        }
        return result
    }

    private static func isLatinWordEnd(_ s: Unicode.Scalar) -> Bool {
        s.isASCII && (CharacterSet.alphanumerics.contains(s) || ".,!?;:)\"".unicodeScalars.contains(s))
    }

    private static func isLatinWordStart(_ s: Unicode.Scalar) -> Bool {
        s.isASCII && CharacterSet.alphanumerics.contains(s)
    }

    /// 识别器的字收拾一下：首尾空白去掉，中文标点前面的空格去掉（实测会出
    /// 「有哪些文件 ，然后」这种）。英文词之间的空格不动。
    static func normalize(_ text: String) -> String {
        var result = text.trimmingCharacters(in: .whitespacesAndNewlines)
        for mark in ["，", "。", "？", "！", "、", "；", "："] {
            while result.contains(" \(mark)") {
                result = result.replacingOccurrences(of: " \(mark)", with: mark)
            }
        }
        return result
    }
}
