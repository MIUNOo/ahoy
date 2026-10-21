// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import Security

// 手机直连云端合成的 key 放哪（2026-10-21）：**钥匙串**，不进 UserDefaults、不进日志。
//
// `SecretStore` 是个小协议：App 里用 `KeychainSecretStore`，单测用 `MemorySecretStore`
// （CI 上的钥匙串可能锁着 / 要弹框）。读写的都是「某个账号名 → 一串字」，不关心是什么 key。

protocol SecretStore: AnyObject {
    func read(_ account: String) -> String?
    /// 空串 = 删掉。返回有没有写成功。
    @discardableResult func write(_ value: String, for account: String) -> Bool
}

/// 钥匙串里的通用密码（`kSecClassGenericPassword`），service 固定、account 区分是哪一项。
///
/// `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`：锁屏后（开机解过一次锁）照样读得到——
/// 锁屏接回拨、通话里念汇报都要用它；不跟着 iCloud 钥匙串同步到别的设备。
final class KeychainSecretStore: SecretStore {
    let service: String

    init(service: String = "com.speech2agent.cloud-tts") {
        self.service = service
    }

    private func query(_ account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    func read(_ account: String) -> String? {
        var q = query(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: AnyObject?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data, let text = String(data: data, encoding: .utf8), !text.isEmpty
        else { return nil }
        return text
    }

    @discardableResult
    func write(_ value: String, for account: String) -> Bool {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        let q = query(account)
        guard !trimmed.isEmpty else {
            let status = SecItemDelete(q as CFDictionary)
            return status == errSecSuccess || status == errSecItemNotFound
        }
        let data = Data(trimmed.utf8)
        let update: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let status = SecItemUpdate(q as CFDictionary, update as CFDictionary)
        if status == errSecSuccess { return true }
        guard status == errSecItemNotFound else { return false }
        var add = q
        add.merge(update) { _, new in new }
        return SecItemAdd(add as CFDictionary, nil) == errSecSuccess
    }
}

/// 单测 / 预览用：只在内存里。
final class MemorySecretStore: SecretStore {
    private(set) var values: [String: String] = [:]
    private(set) var writes = 0

    init(_ values: [String: String] = [:]) { self.values = values }

    func read(_ account: String) -> String? { values[account] }

    @discardableResult
    func write(_ value: String, for account: String) -> Bool {
        writes += 1
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        values[account] = trimmed.isEmpty ? nil : trimmed
        return true
    }
}

/// 火山（手机直连）的 App ID / Access Token。音色、上限这些不是秘密，放 `AppSettings`。
struct VolcanoTTSCredentials: Equatable {
    static let appIDAccount = "volcano.app_id"
    static let tokenAccount = "volcano.access_token"

    var appID: String
    var accessToken: String

    var isComplete: Bool { !appID.isEmpty && !accessToken.isEmpty }

    static func load(from store: SecretStore) -> VolcanoTTSCredentials? {
        let creds = VolcanoTTSCredentials(
            appID: store.read(appIDAccount) ?? "",
            accessToken: store.read(tokenAccount) ?? ""
        )
        return creds.isComplete ? creds : nil
    }

    /// 存进去（空串 = 删掉那一项）。
    @discardableResult
    static func save(appID: String, accessToken: String, to store: SecretStore) -> Bool {
        let a = store.write(appID, for: appIDAccount)
        let b = store.write(accessToken, for: tokenAccount)
        return a && b
    }

    /// 设置页那一栏显示的样子：**只露尾巴四位**，别把整串 token 画在屏幕上 / 截图里。
    static func masked(_ secret: String?) -> String {
        guard let secret, !secret.isEmpty else { return "" }
        guard secret.count > 4 else { return String(repeating: "•", count: secret.count) }
        return String(repeating: "•", count: 6) + secret.suffix(4)
    }
}
