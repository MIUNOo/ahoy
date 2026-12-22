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

        var text: String {
            ClientUtteranceTracker.join(segments + [volatile]).trimmingCharacters(in: .whitespacesAndNewlines)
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
        // 3. 还没开句：在听、出了字、又不是上一句剩下的 → 开一句。
        guard listening, end > consumedUntil + 0.01,
              !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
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
        let piece = Self.normalize(text)
        if isFinal {
            if !piece.isEmpty { utt.segments.append(piece) }
            utt.volatile = ""
        } else {
            utt.volatile = piece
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
