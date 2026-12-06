// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 桥是哪一版、哪次构建（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §2.3 / §6.3）。
///
/// 写进状态文件（`service_version` / `service_build`），Mac App 拿它和自己包里的比，不一样就重启桥。
public enum BridgeVersion {
    /// 和仓库根的 `VERSION` 同一个号。**别手改**：`scripts/bump-version.sh` 改它，
    /// `scripts/check-version.sh` 查它（§7.5）。
    public static let version = "0.1.0"

    /// 没有任何来源时的构建号：仓库里编的、`install-launchagents.sh` 装的。
    public static let defaultBuild = "dev"

    /// 构建号从哪来，按顺序：
    /// 1. 环境变量 `AHOY_SERVICE_BUILD`（和 Python 服务同一个名字）；
    /// 2. 桥在某个 `*.app/Contents/…` 里时，那个 App 的 `Contents/Info.plist` 的 `CFBundleVersion`
    ///    ——包里的 plist 是静态的，launchd 直接拉起桥，没有启动器替它设环境变量；
    /// 3. `dev`。
    /// 只收短的安全字符：它会进状态文件、日志。
    public static func build(environment: [String: String], executablePath: String,
                             readPlist: (URL) -> [String: Any]? = BridgeVersion.plist) -> String {
        if let env = clean(environment["AHOY_SERVICE_BUILD"]) { return env }
        if let app = enclosingAppBundle(of: executablePath),
           let info = readPlist(app.appendingPathComponent("Contents/Info.plist")),
           let build = clean(info["CFBundleVersion"] as? String) {
            return build
        }
        return defaultBuild
    }

    /// `/Applications/Ahoy.app/Contents/Helpers/speech2agent-iroh` → `/Applications/Ahoy.app`。不在 App 里 = nil。
    public static func enclosingAppBundle(of executablePath: String) -> URL? {
        var url = URL(fileURLWithPath: executablePath).standardizedFileURL
        while url.pathComponents.count > 1 {
            url.deleteLastPathComponent()
            if url.pathExtension == "app" { return url }
        }
        return nil
    }

    static func clean(_ raw: String?) -> String? {
        guard let text = raw?.trimmingCharacters(in: .whitespaces), !text.isEmpty, text.count <= 64,
              text.unicodeScalars.allSatisfy({ CharacterSet.alphanumerics.contains($0) && $0.isASCII || "._+-".unicodeScalars.contains($0) })
        else { return nil }
        return text
    }

    public static func plist(_ url: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return (try? PropertyListSerialization.propertyList(from: data, format: nil)) as? [String: Any]
    }
}
