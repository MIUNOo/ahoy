// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import AppKit
import CoreImage
import CoreImage.CIFilterBuiltins
import Foundation

/// 出配对码要的那几样东西从哪来（Mac 控制台，2026-09-24）。
///
/// 判断都在 `PairingReadiness`（编进单测），这里只干两件有副作用的事：
/// 跑 Tailscale CLI、读 `.env`。走法和 `GatewayCtl` 一样：`Process()`、显式
/// `PATH`、**先读干管道再 `waitUntilExit()`**（控制台方案风险 7 的两个坑）。
enum PairingSource {
    /// Tailscale 官方给 Mac 的 CLI 用法就是这条路径（独立版和 App Store 版都在
    /// 这儿）。这台机器上 `tailscale` 不在 `PATH` 里，**必须用绝对路径**。
    static let tailscaleCLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

    /// 只在按「显示配对码」时跑一次（约 0.5 秒），不进轮询。
    @MainActor
    static func offer(settings: AppSettings) async -> PairingOffer {
        let repoRoot = settings.repoRoot
        let appToken = settings.token
        return await Task.detached(priority: .userInitiated) {
            let env = readEnv(repoRoot: repoRoot, keys: PairingReadiness.envKeys)
            return PairingReadiness.evaluate(
                tailscale: probeTailscale(),
                env: env,
                appToken: appToken
            )
        }.value
    }

    /// 控制台「地址」那一行：问一次 Tailscale、读 `.env` 里的端口。**只读
    /// `WS_PORT`**，token 不碰。控制台出现时跑一次，不进轮询。
    @MainActor
    static func address(settings: AppSettings) async -> ConsoleAddress {
        let repoRoot = settings.repoRoot
        return await Task.detached(priority: .utility) {
            PairingReadiness.address(
                tailscale: probeTailscale(),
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

    static func probeTailscale() -> TailscaleProbe {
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
