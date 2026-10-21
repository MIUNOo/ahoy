// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 手机直连云端合成的固定句缓存（2026-10-21）：和网关 `tts_cache.py` 同一个想法——
/// 「在呢，你说。」「收到，我这就去办…」这类一字不差的句子合成一次存下来，之后命中不花钱、
/// 也不用等首包。
///
/// - **哪些句子算固定**：手机不自己判，听网关的（`say.fixed`，网关 `tts_cache.is_fixed`）。
/// - **键** = 文本 + 音色 + 语速 + 采样率（一改就不再命中，旧文件按最久没用的淘汰）。
/// - **只有整句完整合成完才写**：半截音频存下来以后每次都只念半句。
/// - 系统语音不缓存（本来就不花钱，合成也只要几十毫秒）。
///
/// 只 import Foundation（单测直接编进来）。文件 IO 在调用方的串行队列上做。
final class TTSPhraseCache {
    let directory: URL
    let maxEntries: Int
    private let fileManager = FileManager.default

    init(directory: URL, maxEntries: Int = 200) {
        self.directory = directory
        self.maxEntries = maxEntries
    }

    /// App 用的那一份：Caches 目录下（系统空间紧时可以清掉，不影响功能）。
    static func appDefault() -> TTSPhraseCache? {
        guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else { return nil }
        return TTSPhraseCache(directory: caches.appendingPathComponent("tts-phrases", isDirectory: true))
    }

    static func key(text: String, voice: String, speechRate: Int, sampleRate: Int) -> String {
        // FNV-1a 64 位：不是安全用途，只要稳定、分布均匀。
        var hash: UInt64 = 0xCBF2_9CE4_8422_2325
        for byte in "\(voice)|\(speechRate)|\(sampleRate)|\(text)".utf8 {
            hash ^= UInt64(byte)
            hash = hash &* 0x100_0000_01B3
        }
        return String(format: "%016llx", hash)
    }

    private func url(_ key: String) -> URL { directory.appendingPathComponent(key + ".pcm") }

    func load(_ key: String) -> Data? {
        let file = url(key)
        guard let data = try? Data(contentsOf: file), !data.isEmpty else { return nil }
        // 「最近用过」：碰一下修改时间，淘汰时按它排。
        try? fileManager.setAttributes([.modificationDate: Date()], ofItemAtPath: file.path)
        return data
    }

    func store(_ pcm: Data, for key: String) {
        guard !pcm.isEmpty else { return }
        try? fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        try? pcm.write(to: url(key), options: .atomic)
        prune()
    }

    var count: Int {
        (try? fileManager.contentsOfDirectory(atPath: directory.path).filter { $0.hasSuffix(".pcm") }.count) ?? 0
    }

    private func prune() {
        guard let names = try? fileManager.contentsOfDirectory(at: directory, includingPropertiesForKeys: [.contentModificationDateKey]) else { return }
        let files = names.filter { $0.pathExtension == "pcm" }
        guard files.count > maxEntries else { return }
        let dated = files.map { file -> (URL, Date) in
            let date = (try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            return (file, date)
        }.sorted { $0.1 < $1.1 }
        for (file, _) in dated.prefix(files.count - maxEntries) {
            try? fileManager.removeItem(at: file)
        }
    }
}
