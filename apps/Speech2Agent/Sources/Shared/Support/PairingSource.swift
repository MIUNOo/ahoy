// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import CoreImage
import CoreImage.CIFilterBuiltins
import Foundation
import SystemConfiguration

/// 出配对码要的那几样东西从哪来（Mac 控制台，2026-09-24）。
///
/// 判断都在 `PairingReadiness`（编进单测），这里只干有副作用的事：
/// 跑 Tailscale CLI、读 `.env`、读网卡和 Bonjour 名字（`probeLAN`，2026-10-25，D9）。走法和 `GatewayCtl` 一样：`Process()`、显式
/// `PATH`、**先读干管道再 `waitUntilExit()`**（控制台方案风险 7 的两个坑）。
enum PairingSource {
    /// Tailscale 官方给 Mac 的 CLI 用法就是这条路径（独立版和 App Store 版都在
    /// 这儿）。这台机器上 `tailscale` 不在 `PATH` 里，**必须用绝对路径**。
    static let tailscaleCLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

    /// 只在按「显示配对码」时跑一次（约 0.5 秒），不进轮询。顺带读一眼远程服务的状态
    /// （2026-10-30）：码里要不要带 iroh id、卡片上那一行怎么说，都看它。
    @MainActor
    static func offer(settings: AppSettings) async -> (PairingOffer, IrohRemote) {
        let repoRoot = settings.repoRoot
        let appToken = settings.token
        return await Task.detached(priority: .userInitiated) {
            let env = readEnv(repoRoot: repoRoot, keys: PairingReadiness.envKeys)
            let iroh = irohRemote()
            let offer = PairingReadiness.evaluate(
                tailscale: probeTailscale(),
                lan: probeLAN(),
                env: env,
                appToken: appToken,
                iroh: iroh
            )
            return (offer, iroh)
        }.value
    }

    // ── 远程服务（iroh 桥，2026-10-30）──────────────────────

    /// 桥写的状态文件。路径是和 `apps/IrohBridge` 的约定（`BridgePaths.statusFile`）。
    static var irohStatusFile: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/speech2agent/iroh-status.json")
    }

    /// 远程服务此刻怎么样：读状态文件 + 看文件里那个 pid 还在不在。一次文件读 + 一次
    /// `kill(pid, 0)`，微秒级，不 fork 进程，所以菜单每次打开都可以现查。
    static func irohRemote() -> IrohRemote {
        guard let data = try? Data(contentsOf: irohStatusFile) else { return .absent }
        let status = IrohServiceStatus.parse(data)
        let alive = status.map { $0.pid > 0 && (kill($0.pid, 0) == 0 || errno == EPERM) } ?? false
        return IrohRemote.evaluate(status: status, processAlive: alive)
    }

    /// `.env` 里此刻配的中继（控制台「中转地址」输入框的初值）。
    static func configuredRelay(repoRoot: String) -> String {
        readEnv(repoRoot: repoRoot, keys: ["IROH_RELAY_URL"])["IROH_RELAY_URL"] ?? ""
    }

    enum RelayWriteError: Error, Equatable {
        case invalid
        case noEnvFile
        case writeFailed(String)

        var message: String {
            switch self {
            case .invalid: return "中转地址要写成 https://你的中继地址（不带空格和引号），留空就用公共中继。"
            case .noEnvFile: return "仓库根目录下没有 .env，先照 README 建好再来改。"
            case .writeFailed(let why): return "写不进 .env：\(why)"
            }
        }
    }

    /// 把中继地址写进 `.env`：**只动 `IROH_RELAY_URL` 这一行**，其余字节原样（`DotEnvEdit`），
    /// 文件权限也保持原样（`.env` 常是 0600，原子写会换 inode，不手动还原就成了 0644）。
    static func writeRelay(_ raw: String, repoRoot: String) -> Result<String, RelayWriteError> {
        let value: String
        switch RelayAddress.check(raw) {
        case .publicRelay: value = ""
        case .custom(let url): value = url
        case .invalid: return .failure(.invalid)
        }
        let url = URL(fileURLWithPath: repoRoot).appendingPathComponent(".env")
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return .failure(.noEnvFile) }
        let updated = DotEnvEdit.setting("IROH_RELAY_URL", to: value, in: text)
        guard updated != text else { return .success(value) }
        do {
            let mode = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.posixPermissions]
            try Data(updated.utf8).write(to: url, options: .atomic)
            if let mode {
                try? FileManager.default.setAttributes([.posixPermissions: mode], ofItemAtPath: url.path)
            }
            return .success(value)
        } catch {
            return .failure(.writeFailed(error.localizedDescription))
        }
    }

    /// 控制台「地址」那一行：问一次 Tailscale、读 `.env` 里的端口。**只读
    /// `WS_PORT`**，token 不碰。控制台出现时跑一次，不进轮询。
    @MainActor
    static func address(settings: AppSettings) async -> ConsoleAddress {
        let repoRoot = settings.repoRoot
        return await Task.detached(priority: .utility) {
            PairingReadiness.address(
                tailscale: probeTailscale(),
                lan: probeLAN(),
                env: readEnv(repoRoot: repoRoot, keys: ["WS_PORT"])
            )
        }.value
    }

    /// 读 `<repoRoot>/.env` 里指定的几个键。**只留要的键，不写日志**——
    /// 那个文件里还有别的凭据。文件不在就是空字典。
    static func readEnv(repoRoot: String, keys: Set<String>) -> [String: String] {
        let url = URL(fileURLWithPath: repoRoot).appendingPathComponent(".env")
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return [:] }
        return DotEnv.values(in: text, keys: keys)
    }

    /// 这台 Mac 在局域网里叫什么、有哪些 IPv4（2026-10-25，D9）。不跑子进程：
    /// Bonjour 名字和主网卡问 SystemConfiguration，网卡问 `getifaddrs`，都是毫秒级。
    /// 挑哪个在 `LANAddress`（纯函数，单测钉着）。
    static func probeLAN() -> LANProbe {
        let localHostName = SCDynamicStoreCopyLocalHostName(nil) as String?
        var primary: String?
        if let global = SCDynamicStoreCopyValue(nil, "State:/Network/Global/IPv4" as CFString) as? [String: Any] {
            primary = global["PrimaryInterface"] as? String
        }
        return LANProbe(localHostName: localHostName, primaryInterface: primary, interfaces: ipv4Interfaces())
    }

    private static func ipv4Interfaces() -> [NetworkInterfaceAddress] {
        var head: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&head) == 0, let first = head else { return [] }
        defer { freeifaddrs(head) }
        var result: [NetworkInterfaceAddress] = []
        for entry in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let ifa = entry.pointee
            guard let addr = ifa.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            guard getnameinfo(addr, socklen_t(addr.pointee.sa_len), &host, socklen_t(host.count),
                              nil, 0, NI_NUMERICHOST) == 0 else { continue }
            let flags = Int32(ifa.ifa_flags)
            result.append(NetworkInterfaceAddress(
                name: String(cString: ifa.ifa_name),
                ipv4: String(cString: host),
                isUp: flags & IFF_UP != 0 && flags & IFF_RUNNING != 0
            ))
        }
        return result
    }

    /// 临时测试开关：Tailscale 开着也当它不在，出局域网码（D9 真机验收用，
    /// Mac 上 Tailscale 不能关）。`defaults write com.speech2agent.mac
    /// pairing.ignoreTailscale -bool YES` 打开，`defaults delete` 关掉。
    static let ignoreTailscaleKey = "pairing.ignoreTailscale"

    static func probeTailscale() -> TailscaleProbe {
        if UserDefaults.standard.bool(forKey: ignoreTailscaleKey) {
            return .failed("测试开关 \(ignoreTailscaleKey) 开着，当作 Tailscale 不在")
        }
        guard FileManager.default.isExecutableFile(atPath: tailscaleCLI) else {
            return .notInstalled
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: tailscaleCLI)
        process.arguments = ["status", "--json"]
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        process.environment = environment
        let out = Pipe()
        process.standardOutput = out
        process.standardError = Pipe()
        do {
            try process.run()
        } catch {
            return .failed("跑不起来 Tailscale 命令行：\(error.localizedDescription)")
        }
        // Tailscale 后台卡住时别让面板永远转圈：5 秒不回就掐掉。
        let watchdog = DispatchWorkItem { if process.isRunning { process.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 5, execute: watchdog)
        let data = out.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        watchdog.cancel()
        guard let status = TailscaleSelf.parse(data) else {
            return .failed("Tailscale 没给出能读的状态（退出码 \(process.terminationStatus)），确认它在运行。")
        }
        return .status(status)
    }
}

/// 二维码。CoreImage 自带的生成器，不引第三方库；纠错级别 M。
///
/// **不缓存、不落盘**：码里就是能派活的凭据，只在面板上画一次，收起就没了。
enum QRCode {
    static func image(for text: String, side: CGFloat) -> NSImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(text.utf8)
        filter.correctionLevel = "M"
        guard let output = filter.outputImage, output.extent.width > 0 else { return nil }
        // 按整数倍放大，模块边缘才是锐利的（插值放大会糊，手机相机难对焦）。
        let scale = max(1, (side * 2 / output.extent.width).rounded(.down))
        let scaled = output.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        let context = CIContext()
        guard let cg = context.createCGImage(scaled, from: scaled.extent) else { return nil }
        return NSImage(cgImage: cg, size: NSSize(width: side, height: side))
    }
}

/// task-server 活没活着：`GET <TASK_SERVER_URL>/health`。它不健康时面板多一行
/// 警告——网关开着也派不了活（方案「为什么开关只管 WS 网关」）。
enum TaskServerHealth {
    static let defaultURL = "http://127.0.0.1:8091"

    /// 查一次。连不上 / 非 200 → `.unreachable`；200 → 解出能力清单和忙闲
    /// （`TaskServerProbe`，2026-09-28 晚：看得出「旧版，需要重启」）。
    static func check(baseURL: String) async -> TaskServerProbe {
        guard let url = URL(string: baseURL)?.appendingPathComponent("health") else { return .unreachable }
        var request = URLRequest(url: url)
        request.timeoutInterval = 2
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { return .unreachable }
            return TaskServerProbe(body: data)
        } catch {
            return .unreachable
        }
    }
}
#endif
