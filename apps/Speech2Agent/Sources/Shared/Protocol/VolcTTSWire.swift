// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// 火山引擎语音合成（豆包 2.0，`seed-tts-2.0`）双向流式接口的帧格式（2026-10-21，手机直连）。
//
// **逐字照搬网关那一份**：`voice_gateway/volc_protocol.py`（帧头、事件码、gzip）和
// `voice_gateway/tts.py`（请求头、事件顺序、资源 id 跟音色同代）。那一份对真实服务验证过
// （`scripts/probe_volc.py`），这里的单测拿 Python 拼出来的字节当金标准对照。
//
//     StartConnection(1)  → ConnectionStarted(50)
//     StartSession(100)   → SessionStarted(150)
//     TaskRequest(200)    → SentenceStart(350) → 音频帧… → SentenceEnd(351)
//     FinishSession(102)  → SessionFinished(152)
//
// 只 import Foundation（单测直接编进来）。连 WebSocket、收发的在 `Audio/SpeechSynthesizerProvider.swift`。

enum VolcTTS {
    static let url = URL(string: "wss://openspeech.bytedance.com/api/v3/tts/bidirection")!
    static let namespace = "BidirectionalTTS"
    /// 豆包语音合成 2.0 / 1.0 的资源 id（`tts.TTS_RESOURCE_ID` / `TTS_RESOURCE_ID_V1`）。
    static let resourceV2 = "seed-tts-2.0"
    static let resourceV1 = "volc.service_type.10029"
    /// 「小何 2.0」（`tts.DEFAULT_VOICE`）。
    static let defaultVoice = "zh_female_xiaohe_uranus_bigtts"
    /// 和电话链路 / 网关一样要 8k PCM：拿到就能直接交给播放引擎，不用转。
    static let sampleRate = 8000

    /// 音色是哪一代，就用哪一代的资源 id（`tts.resource_id_for_voice`）：2.0 资源配 1.0 音色
    /// 会被拒（`55000000 resource ID is mismatched with speaker related resource`）。
    static func resourceID(forVoice voice: String) -> String {
        let v = voice.lowercased()
        if v.contains("_uranus_") || v.hasPrefix("saturn_") { return resourceV2 }
        if v.contains("_moon_") || v.contains("_mars_") { return resourceV1 }
        return resourceV2
    }

    /// 握手的请求头（`volc_protocol.Credentials.headers`）。**值是凭据，别打进日志。**
    static func headers(appID: String, accessToken: String, resourceID: String, requestID: String, connectID: String) -> [String: String] {
        [
            "X-Api-App-Key": appID,
            "X-Api-Access-Key": accessToken,
            "X-Api-Resource-Id": resourceID,
            "X-Api-Request-Id": requestID,
            "X-Api-Connect-Id": connectID,
        ]
    }

    enum MessageType: UInt8 {
        case fullClientRequest = 0b0001
        case audioOnlyRequest = 0b0010
        case fullServerResponse = 0b1001
        case audioOnlyResponse = 0b1011
        case errorResponse = 0b1111
    }

    enum Event: Int32 {
        case startConnection = 1
        case finishConnection = 2
        case connectionStarted = 50
        case connectionFailed = 51
        case startSession = 100
        case finishSession = 102
        case sessionStarted = 150
        case sessionFinished = 152
        case sessionFailed = 153
        case taskRequest = 200
        case sentenceStart = 350
        case sentenceEnd = 351
        case ttsResponse = 352
    }

    static let flagWithEvent: UInt8 = 0b0100

    /// 拼一帧客户端请求（JSON、gzip，和网关 `volc_protocol.build` 一字不差）。
    static func clientFrame(event: Event, payload: [String: JSONValue], sessionID: String? = nil) -> Data {
        let json = (try? JSONEncoder.volc.encode(payload)) ?? Data("{}".utf8)
        let body = Gzip.compress(json)
        var out = Data([
            0x11,
            (MessageType.fullClientRequest.rawValue << 4) | flagWithEvent,
            (0b0001 << 4) | 0b0001,  // JSON + gzip
            0x00,
        ])
        out.appendBE(UInt32(bitPattern: event.rawValue))
        if let sessionID {
            let bytes = Data(sessionID.utf8)
            out.appendBE(UInt32(bytes.count))
            out.append(bytes)
        }
        out.appendBE(UInt32(body.count))
        out.append(body)
        return out
    }

    /// 解一帧服务端消息（`volc_protocol.parse`）。
    struct Message: Equatable {
        var type: UInt8
        var flags: UInt8
        var payload: Data
        var event: Int32?
        var sessionID: String?
        var errorCode: UInt32?

        var isError: Bool { type == MessageType.errorResponse.rawValue }
        var isAudio: Bool { type == MessageType.audioOnlyResponse.rawValue }

        /// 错误帧整理成一句话（`Message.error_text`）。
        var errorText: String {
            let detail = String(data: payload, encoding: .utf8) ?? ""
            return "[\(errorCode.map(String.init) ?? "-")] \(detail)".trimmingCharacters(in: .whitespaces)
        }
    }

    enum WireError: Error, Equatable {
        case truncated(String)
        case badGzip
    }

    static func parse(_ raw: Data) throws -> Message {
        let bytes = [UInt8](raw)
        guard bytes.count >= 4 else { throw WireError.truncated("帧长不足 4 字节：\(bytes.count)") }
        let headerSize = Int(bytes[0] & 0x0F) * 4
        let type = bytes[1] >> 4
        let flags = bytes[1] & 0x0F
        let compression = bytes[2] & 0x0F
        guard headerSize >= 4, headerSize <= bytes.count else { throw WireError.truncated("头长字段不合理：\(headerSize)") }
        var cursor = headerSize

        func take(_ n: Int) throws -> ArraySlice<UInt8> {
            guard cursor + n <= bytes.count else { throw WireError.truncated("帧在偏移 \(cursor) 处提前结束，还需 \(n) 字节") }
            defer { cursor += n }
            return bytes[cursor..<(cursor + n)]
        }
        func u32(_ slice: ArraySlice<UInt8>) -> UInt32 {
            slice.reduce(0) { ($0 << 8) | UInt32($1) }
        }

        var message = Message(type: type, flags: flags, payload: Data())
        if type == MessageType.errorResponse.rawValue {
            message.errorCode = u32(try take(4))
        } else if flags & flagWithEvent != 0 {
            message.event = Int32(bitPattern: u32(try take(4)))
            // 部分事件后面跟着 session id（4 字节长度 + 内容）——和网关同一个探法。
            if cursor + 4 <= bytes.count {
                let probe = Int(u32(bytes[cursor..<(cursor + 4)]))
                if probe > 0, probe <= 128, cursor + 4 + probe + 4 <= bytes.count {
                    cursor += 4
                    message.sessionID = String(decoding: try take(probe), as: UTF8.self)
                }
            }
        } else if flags == 0b0001 || flags == 0b0011 {
            _ = try take(4)  // 序列号，TTS 用不上
        }
        let size = Int(u32(try take(4)))
        var body = size > 0 ? Data(try take(size)) : Data()
        if compression == 0b0001, !body.isEmpty {
            guard let inflated = Gzip.decompress(body) else { throw WireError.badGzip }
            body = inflated
        }
        message.payload = body
        return message
    }

    /// `req_params`（`tts._synthesize_once`）。`speechRate`：-50…100（0 = 正常）。
    static func requestParams(voice: String, speechRate: Int) -> [String: JSONValue] {
        [
            "speaker": .string(voice),
            "audio_params": .object([
                "format": .string("pcm"),
                "sample_rate": .number(Double(sampleRate)),
                "speech_rate": .number(Double(speechRate)),
            ]),
        ]
    }

    static func sessionPayload(event: Event, uid: String, params: [String: JSONValue]?, text: String? = nil) -> [String: JSONValue] {
        var payload: [String: JSONValue] = [
            "user": .object(["uid": .string(uid)]),
            "event": .number(Double(event.rawValue)),
            "namespace": .string(namespace),
        ]
        if var params {
            if let text { params["text"] = .string(text) }
            payload["req_params"] = .object(params)
        }
        return payload
    }

    /// 这条报错是不是「再试也没用」（`tts.is_permanent_tts_error`）：额度、鉴权字眼。
    static func isPermanent(_ detail: String) -> Bool {
        let text = detail.lowercased()
        if text.contains("quota") || text.contains("exceeded") { return true }
        return ["unauthorized", "authenticat", "access denied", "invalid token"].contains { text.contains($0) }
    }
}

extension JSONEncoder {
    /// 紧凑、不转义中文（`volc_protocol.json_payload`：`ensure_ascii=False, separators=(",", ":")`）。
    static var volc: JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return encoder
    }
}

extension Data {
    mutating func appendBE(_ value: UInt32) {
        append(contentsOf: [UInt8(value >> 24 & 0xFF), UInt8(value >> 16 & 0xFF), UInt8(value >> 8 & 0xFF), UInt8(value & 0xFF)])
    }
}

/// gzip 的最小实现：Foundation 的 `.zlib` 压缩是裸 deflate，外面套 gzip 的头尾（RFC 1952）。
enum Gzip {
    static func compress(_ data: Data) -> Data {
        guard !data.isEmpty, let deflated = try? (data as NSData).compressed(using: .zlib) as Data else {
            return data
        }
        var out = Data([0x1F, 0x8B, 0x08, 0x00, 0, 0, 0, 0, 0x00, 0x03])
        out.append(deflated)
        var crc = crc32(data).littleEndian
        var size = UInt32(truncatingIfNeeded: data.count).littleEndian
        withUnsafeBytes(of: &crc) { out.append(contentsOf: $0) }
        withUnsafeBytes(of: &size) { out.append(contentsOf: $0) }
        return out
    }

    static func decompress(_ data: Data) -> Data? {
        let b = [UInt8](data)
        guard b.count >= 18, b[0] == 0x1F, b[1] == 0x8B, b[2] == 0x08 else { return nil }
        let flags = b[3]
        var cursor = 10
        if flags & 0x04 != 0 {  // FEXTRA
            guard cursor + 2 <= b.count else { return nil }
            cursor += 2 + (Int(b[cursor]) | (Int(b[cursor + 1]) << 8))
        }
        if flags & 0x08 != 0 { while cursor < b.count, b[cursor] != 0 { cursor += 1 }; cursor += 1 }  // FNAME
        if flags & 0x10 != 0 { while cursor < b.count, b[cursor] != 0 { cursor += 1 }; cursor += 1 }  // FCOMMENT
        if flags & 0x02 != 0 { cursor += 2 }  // FHCRC
        guard cursor <= b.count - 8 else { return nil }
        let deflated = Data(b[cursor..<(b.count - 8)])
        return try? (deflated as NSData).decompressed(using: .zlib) as Data
    }

    private static let table: [UInt32] = (0..<256).map { n -> UInt32 in
        var c = UInt32(n)
        for _ in 0..<8 { c = c & 1 != 0 ? 0xEDB8_8320 ^ (c >> 1) : c >> 1 }
        return c
    }

    static func crc32(_ data: Data) -> UInt32 {
        var crc: UInt32 = 0xFFFF_FFFF
        for byte in data { crc = table[Int((crc ^ UInt32(byte)) & 0xFF)] ^ (crc >> 8) }
        return crc ^ 0xFFFF_FFFF
    }
}
