// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 远程服务（iroh 桥）在 Mac 控制台这一侧的纯判断（2026-10-30）──────────
//
// 方案见 `docs/2026-10-30-远程连接iroh.md`。桥是个独立的常驻进程（`apps/IrohBridge`，
// LaunchAgent `com.speech2agent.irohbridge`），它把自己的状态写进
// `~/Library/Application Support/speech2agent/iroh-status.json`；控制台只在要用时读一眼
// （打开「…」菜单、按「显示配对码」），不轮询。这里放：状态文件怎么读、读出来怎么说、
// 中继地址和 endpoint id 怎么校验、`.env` 里只改一个键怎么改。都编进单测。

/// 自建中继地址的规整与校验。只收 `https://主机[:端口][/路径]`。和桥那边
/// （`apps/IrohBridge/Sources/IrohBridgeCore/BridgeConfig.swift` 的 `RelayAddress`）同一套规矩：
/// 这个值会写进 `.env`、塞进配对码，不能让引号、空格、`#` 混进去。
enum RelayAddress {
    enum Check: Equatable {
        /// 空：用 n0 公共中继。
        case publicRelay
        case custom(String)
        case invalid
    }

    static func check(_ raw: String) -> Check {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return .publicRelay }
        guard text.count <= 200,
              !text.contains(where: { $0.isWhitespace || $0 == "\"" || $0 == "'" || $0 == "#" }),
              let components = URLComponents(string: text),
              components.scheme?.lowercased() == "https",
              let host = components.host, !host.isEmpty,
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil
        else { return .invalid }
        return .custom(text)
    }

    /// 给人看的短名：`https://relay.example.hk/` → `relay.example.hk`；n0 的
    /// `https://aps1-1.relay.n0.iroh.link./` → `aps1-1.relay.n0.iroh.link`。
    static func host(of url: String) -> String {
        guard var host = URLComponents(string: url)?.host, !host.isEmpty else { return url }
        while host.hasSuffix(".") { host.removeLast() }
        return host
    }
}

/// iroh 的 endpoint id：32 字节 ed25519 公钥的 64 位小写十六进制（iroh-ffi 1.2.0 /
/// iroh 1.4.1 的 `EndpointId.description`，2026-10-30 实测）。
enum IrohEndpointID {
    static func normalize(_ raw: String) -> String? {
        let text = raw.trimmingCharacters(in: .whitespaces).lowercased()
        guard text.count == 64, text.allSatisfy({ $0.isHexDigit && $0.isASCII }) else { return nil }
        return text
    }

    /// 界面上的短名：前 10 位，和 iroh 自己的 `fmtShort()` 一样长。
    static func short(_ id: String) -> String { String(id.prefix(10)) }
}

/// 桥写的状态文件。键名是和桥的约定（`BridgeStatus.jsonData()`），改一边要改另一边。
struct IrohServiceStatus: Equatable, Sendable {
    var endpointID: String
    /// `.env` 里配的自建中继；空 = n0 公共中继。
    var relayURL: String
    /// 此刻真正连着的中继。
    var homeRelay: String
    var online: Bool
    var directAddrs: [String]
    var updatedAt: Date
    var pid: Int32
    /// 桥没开张的原因（比如没设 token）。
    var error: String
    /// 写这个文件的桥是哪一版、哪次构建（2026-12-06，`BridgeVersion`；老桥不写 = nil）。打包模式拿它和包里的比
    /// （`ServiceVersionCheck`）。
    var serviceVersion: String? = nil
    var serviceBuild: String? = nil

    static func parse(_ data: Data) -> IrohServiceStatus? {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let id = (root["endpoint_id"] as? String).flatMap(IrohEndpointID.normalize) ?? ""
        return IrohServiceStatus(
            endpointID: id,
            relayURL: root["relay_url"] as? String ?? "",
            homeRelay: root["home_relay"] as? String ?? "",
            online: root["online"] as? Bool ?? false,
            directAddrs: root["direct_addrs"] as? [String] ?? [],
            updatedAt: Date(timeIntervalSince1970: TimeInterval(root["updated_at"] as? Int ?? 0)),
            pid: Int32(root["pid"] as? Int ?? 0),
            error: root["error"] as? String ?? "",
            serviceVersion: root["service_version"] as? String,
            serviceBuild: root["service_build"] as? String
        )
    }
}

/// 远程服务此刻怎么样。控制台「…」菜单、配对卡片那一行都只看它。
enum IrohRemote: Equatable, Sendable {
    /// 从没跑过（没有状态文件）。
    case absent
    /// 进程在、还没拿到中继（刚启动的 1–4 秒）。
    case starting(id: String)
    /// 在线：手机在外面找得到它。
    case online(id: String, homeRelay: String)
    /// 没在跑。`why`：桥自己留下的原因（没设 token 之类），没有就是 nil。
    case down(id: String?, why: String?)

    /// `processAlive`：状态文件里那个 pid 还活着（Mac 端 `kill(pid, 0)`）。文件本身可能是
    /// 一个早就死了的进程留下的——被 `kill -9`、断电——所以光看 `online` 不算数。
    static func evaluate(status: IrohServiceStatus?, processAlive: Bool) -> IrohRemote {
        guard let status else { return .absent }
        let id = status.endpointID.isEmpty ? nil : status.endpointID
        guard processAlive, let id else {
            return .down(id: id, why: status.error.isEmpty ? nil : status.error)
        }
        if status.online, !status.homeRelay.isEmpty { return .online(id: id, homeRelay: status.homeRelay) }
        return .starting(id: id)
    }

    var isOnline: Bool {
        if case .online = self { return true }
        return false
    }

    /// 配对码里放的 endpoint id。**只要知道就放**（私钥固定，id 不变）：服务暂时没在跑，
    /// 码照样能用，等它起来手机自己就走得通，不用重扫。从没跑过 / 没开张过就没有。
    var endpointID: String? {
        switch self {
        case .absent: return nil
        case .starting(let id), .online(let id, _): return id
        case .down(let id, _): return id
        }
    }

    /// 「…」菜单「远程连接」里那一行。
    var statusLine: String {
        switch self {
        case .absent: return String(localized: "远程服务：没装")
        case .starting(let id): return String(localized: "远程服务：正在上线… · \(IrohEndpointID.short(id))")
        case .online(let id, _): return String(localized: "远程服务：已上线 · \(IrohEndpointID.short(id))")
        case .down: return String(localized: "远程服务：没在跑")
        }
    }

    /// 同一行，按模式说（2026-12-07）。仓库模式和上面一字不差。打包模式里远程服务一直带在 App 包里，没有「没装」
    /// 这回事：没有状态文件（`.absent`）只说明它还没跑起来过，所以按服务此刻的状态说——
    /// `busy`（App 正在启动 / 重启它）→ 正在启动；`failed`（上一次启动没成，`AppModel.irohProblem`）→ 没能启动；
    /// 其余 → 没在跑。
    func statusLine(mode: ServiceMode, busy: Bool = false, failed: Bool = false) -> String {
        guard mode == .bundled else { return statusLine }
        switch self {
        case .starting, .online:
            return statusLine
        case .absent, .down:
            if busy { return String(localized: "远程服务：正在启动…") }
            if failed { return String(localized: "远程服务：没能启动") }
            return String(localized: "远程服务：没在跑")
        }
    }

    /// 「…」菜单里中继那一行。
    func relayLine(configured: String) -> String {
        if case .online(_, let home) = self { return String(localized: "中继：\(RelayAddress.host(of: home))") }
        if case .custom(let url) = RelayAddress.check(configured) { return String(localized: "中继：\(RelayAddress.host(of: url))（自建）") }
        return String(localized: "中继：n0 公共中继")
    }

    /// 配对卡片上那一行（**只有一行**，用户定的，2026-10-30）。`tailnet`：码里的地址是
    /// Tailscale 的名字（不是局域网码）。
    /// `mode`（2026-12-07）：打包模式不说「没装」（它一直带着），说「没在跑」。
    func pairingSummary(tailnet: Bool, mode: ServiceMode = .repository) -> PairingSummary {
        if isOnline { return PairingSummary(text: String(localized: "同一 Wi-Fi 和在外面都能连"), ok: true) }
        let why: String
        switch self {
        case .absent where mode == .bundled: why = String(localized: "远程服务没在跑")
        case .absent: why = String(localized: "远程服务没装")
        case .starting: why = String(localized: "远程服务正在上线")
        case .online, .down: why = String(localized: "远程服务没在跑")
        }
        if tailnet {
            return PairingSummary(text: String(localized: "在外面要手机开着 Tailscale 才能连（\(why)）"), ok: true)
        }
        return PairingSummary(text: String(localized: "只在同一个 Wi-Fi 下能用（\(why)）"), ok: false)
    }
}

struct PairingSummary: Equatable, Sendable {
    var text: String
    /// 绿勾还是橙色提醒。
    var ok: Bool
}

/// `.env` 里只改一个键（控制台「中转地址」，2026-10-30）。
///
/// **其余内容一个字节都不动**：那个文件里躺着火山的凭据、SIP 密码、用户自己的注释和
/// 排版，整份解析再重写一遍迟早弄丢点什么。做法：按 `\n` 切行（`\r` 留在行尾原样带回），
/// 找到**最后一次**定义这个键的那一行（python-dotenv 和桥都是后出现的覆盖先出现的，
/// 改最后一行才是改生效的那个值），只换那一行；没定义过就在末尾补一行。
enum DotEnvEdit {
    static func setting(_ key: String, to value: String, in text: String) -> String {
        var lines = text.components(separatedBy: "\n")
        let newLine = "\(key)=\(value)"
        if let index = lines.lastIndex(where: { definesKey($0, key) }) {
            // 保住这一行原来的 `export ` 前缀和 `\r` 行尾。
            let old = lines[index]
            let trimmed = old.trimmingCharacters(in: .whitespaces)
            let export = trimmed.hasPrefix("export ") ? "export " : ""
            let cr = old.hasSuffix("\r") ? "\r" : ""
            lines[index] = export + newLine + cr
            return lines.joined(separator: "\n")
        }
        if text.isEmpty { return newLine + "\n" }
        let crlf = text.contains("\r\n")
        let eol = crlf ? "\r\n" : "\n"
        // 按字节看末尾：Swift 把 `\r\n` 当成一个字符，`hasSuffix("\n")` 对它是 false。
        let lead = text.utf8.last == UInt8(ascii: "\n") ? "" : eol
        return text + lead + newLine + eol
    }

    /// 一次改几个键（2026-12-06，`ServiceConfigFile` 用）：按键名排序逐个 `setting`，结果和顺序无关、可复现。
    static func setting(_ changes: [String: String], in text: String) -> String {
        changes.keys.sorted().reduce(text) { setting($1, to: changes[$1] ?? "", in: $0) }
    }

    /// 值能不能原样写成一行 `KEY=value`：不能带换行（会把一行拆成两行，下一行变成别的键）。
    static func isWritable(_ value: String) -> Bool {
        !value.contains(where: { $0 == "\n" || $0 == "\r" || $0 == "\r\n" })
    }

    /// 键名能不能写：和 python-dotenv / 桥认的一样，字母数字下划线，不以数字开头。
    static func isValidKey(_ key: String) -> Bool {
        guard let first = key.unicodeScalars.first, !CharacterSet.decimalDigits.contains(first) else { return false }
        return key.unicodeScalars.allSatisfy { $0 == "_" || ($0.isASCII && CharacterSet.alphanumerics.contains($0)) }
    }

    private static func definesKey(_ line: String, _ key: String) -> Bool {
        var trimmed = line.trimmingCharacters(in: .whitespaces)
        guard !trimmed.hasPrefix("#") else { return false }
        if trimmed.hasPrefix("export ") { trimmed = String(trimmed.dropFirst("export ".count)) }
        guard let eq = trimmed.firstIndex(of: "=") else { return false }
        return trimmed[..<eq].trimmingCharacters(in: .whitespaces) == key
    }
}
