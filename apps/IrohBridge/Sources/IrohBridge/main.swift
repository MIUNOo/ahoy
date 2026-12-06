// SPDX-License-Identifier: AGPL-3.0-only
import Foundation
import IrohBridgeCore
import IrohLib

// speech2agent-iroh：让手机在任何网络下都连得上这台 Mac 的 WS 网关（2026-10-30）。
//
//   speech2agent-iroh serve [--env <.env 路径>] [--key <私钥>] [--status <状态文件>] [--gateway-port N]
//                           [--root <目录>] [--bundled] [--log <日志文件>]
//   speech2agent-iroh version                       打印版本和构建号
//   speech2agent-iroh id    [--key <私钥>]          打印这台 Mac 的 endpoint id
//   speech2agent-iroh dial <endpoint id> [--relay URL] [--local 18092]
//                                                   自测：像手机那样拨过去，本机 18092 → 远端网关
//
// 平时由 LaunchAgent `com.speech2agent.irohbridge` 跑（`scripts/install-launchagents.sh iroh`），
// 工作目录是仓库根，`.env` 就在当前目录。后面几个参数只给本机联调用：换一个私钥 / 状态文件，
// 不碰正在用的那一份。
//
// Ahoy.app 包里的 `com.speech2agent.app.irohbridge` 带 `--bundled`（2026-12-06）：配置、私钥、状态在
// `~/Library/Application Support/Ahoy/` 下，日志自己写进 `~/Library/Logs/speech2agent/<label>.log`。
// 规则见 `BridgeLaunch`；不带这些参数时和以前一字不差。
//
// 做的事很少：用固定私钥绑一个 iroh endpoint（id 因此固定，配对码里放的就是它），只收
// ALPN `speech2agent/1`，每条 bi-stream 接一条 TCP 到网关，两边原样搬字节。WS 协议、token
// 校验、心跳全在两头，桥不懂也不碰——**token 校验在网关**，桥只负责在没设 token 时拒绝开张
// （理由见 `BridgeConfig.from`）。

let alpn = Data("speech2agent/1".utf8)
let args = Array(CommandLine.arguments.dropFirst())

func opt(_ name: String) -> String? { BridgeLaunch.option(name, in: args) }

let launch = BridgeLaunch.resolve(arguments: args, environment: ProcessInfo.processInfo.environment,
                                  home: FileManager.default.homeDirectoryForCurrentUser,
                                  currentDirectory: FileManager.default.currentDirectoryPath)
let keyURL = launch.keyFile
let statusURL = launch.statusFile
let envURL = launch.envFile
let serviceVersion = BridgeVersion.version
let serviceBuild = BridgeVersion.build(environment: ProcessInfo.processInfo.environment,
                                       executablePath: Bundle.main.executableURL?.path ?? CommandLine.arguments[0])

/// `--bundled` / `--log`：stdout / stderr 接到文件，启动时超了先轮转，之后每 10 分钟看一眼。
/// 接不上就照旧写 stderr（launchd 那边至少还有 `last exit code`），桥不能因为日志停摆。
var logRotation: DispatchSourceTimer?
if args.first == "serve", let logURL = launch.logFile {
    BridgeLogFile.rotateIfNeeded(logURL)
    do {
        try BridgeLogFile.redirectStandardStreams(to: logURL)
        let timer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
        timer.schedule(deadline: .now() + 600, repeating: 600)
        timer.setEventHandler {
            if BridgeLogFile.rotateIfNeeded(logURL) { try? BridgeLogFile.redirectStandardStreams(to: logURL) }
        }
        timer.resume()
        logRotation = timer
    } catch {
        log("日志文件 \(logURL.path) 打不开，照旧写 stderr：\(error)")
    }
}

/// 读或生成 32 字节私钥，0600。已有文件权限不对也收紧一次。
func loadOrCreateKey(at url: URL) throws -> Data {
    if let d = try? Data(contentsOf: url), d.count == 32 {
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        return d
    }
    let key = SecretKey.generate().toBytes()
    try BridgePaths.ensureDirectory(url.deletingLastPathComponent())
    // 先建一个 0600 的空文件再写：别让私钥有哪怕一瞬间是 0644。
    FileManager.default.createFile(atPath: url.path, contents: nil, attributes: [.posixPermissions: 0o600])
    try key.write(to: url)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    log("生成了新的私钥 \(url.path)（endpoint id 从此固定；删掉它手机就得重新扫码）")
    return key
}

/// 状态文件的唯一写口。写失败只记日志：控制台看不到状态是小事，桥不能因此停摆。
actor StatusBoard {
    private var status: BridgeStatus
    private let url: URL

    init(url: URL, status: BridgeStatus) {
        self.url = url
        self.status = status
    }

    func update(_ change: (inout BridgeStatus) -> Void) {
        change(&status)
        status.updatedAt = Date()
        status.pid = getpid()
        do { try status.write(to: url) } catch { log("写状态文件失败：\(error)") }
    }

    func current() -> BridgeStatus { status }
}

/// endpoint 地址变了（拿到 / 换了 home relay、网卡变了）就记一笔。
final class AddrWatcher: AddrChangeCallback, @unchecked Sendable {
    let board: StatusBoard
    init(board: StatusBoard) { self.board = board }

    func onChange(addr: EndpointAddr) async throws {
        let relay = addr.relayUrl() ?? ""
        let direct = addr.directAddresses()
        let before = await board.current()
        await board.update {
            $0.homeRelay = relay
            $0.directAddrs = direct
            $0.online = !relay.isEmpty
        }
        if before.homeRelay != relay {
            log(relay.isEmpty ? "和中继断了，暂时只有直连地址" : "home relay：\(relay)")
        }
    }
}

func pathSummary(_ c: Connection) -> String {
    let selected = c.paths().first(where: \.isSelected)
    guard let p = selected else { return "还没选定路径" }
    return p.isRelay ? "中继 \(p.remoteAddr)" : "直连 \(p.remoteAddr)"
}

func serve() async throws {
    let envText = (try? String(contentsOf: envURL, encoding: .utf8)) ?? ""
    let env = DotEnv.values(in: envText, keys: BridgeConfig.envKeys)
    var config: BridgeConfig
    switch BridgeConfig.from(env: env) {
    case .success(let c): config = c
    case .failure(let why):
        log("不开张：\(why.message)")
        try? BridgeStatus(relayURL: env["IROH_RELAY_URL"] ?? "", error: why.message,
                          serviceVersion: serviceVersion, serviceBuild: serviceBuild).write(to: statusURL)
        // 退 0：LaunchAgent 的 KeepAlive 只在非正常退出时重来。配置错了重来一百次也是错，
        // 还会每 5 秒刷一遍日志。改好 .env 之后从控制台「启动远程服务」。
        exit(0)
    }
    if let port = opt("--gateway-port").flatMap(UInt16.init) { config.gatewayPort = port }

    let key = try loadOrCreateKey(at: keyURL)
    let relayMode = try config.relayURL.map { try RelayMode.customFromUrls(urls: [$0]) } ?? RelayMode.defaultMode()
    let options = EndpointOptions(preset: presetN0(), secretKey: key, alpns: [alpn], relayMode: relayMode)
    // **endpoint 要一直被引用着**：它一释放，所有连接当场断（spike 踩过）。这里它活在
    // serve() 的栈上，serve() 永不返回。
    let endpoint = try await Endpoint.bind(options: options)
    let id = endpoint.id().description
    let board = StatusBoard(url: statusURL, status: BridgeStatus(endpointID: id, relayURL: config.relayURL ?? "",
                                                                 serviceVersion: serviceVersion, serviceBuild: serviceBuild))
    await board.update { _ in }
    log("speech2agent-iroh \(serviceVersion) (\(serviceBuild))，配置 \(envURL.path)，状态 \(statusURL.path)")
    log("已绑定 endpoint \(endpoint.id().fmtShort())，中继：\(config.relayURL ?? "n0 公共中继")，网关 \(config.gatewayHost):\(config.gatewayPort)")

    let watcher = AddrWatcher(board: board)
    let watch = endpoint.watchAddr(callback: watcher)
    _ = watch  // 句柄释放就不再回调，留着。

    Task {
        await endpoint.online()
        let addr = endpoint.addr()
        await board.update {
            $0.online = true
            $0.homeRelay = addr.relayUrl() ?? $0.homeRelay
            $0.directAddrs = addr.directAddresses()
        }
        log("已上线，home relay：\(addr.relayUrl() ?? "-")")
    }

    // 退出时把「在线」摘掉：控制台另外还会看进程在不在，这只是让文件本身别撒谎。
    let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())
    signal(SIGTERM, SIG_IGN)
    term.setEventHandler {
        let sem = DispatchSemaphore(value: 0)
        Task {
            await board.update { $0.online = false; $0.homeRelay = "" }
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 1)
        log("收到 SIGTERM，退出")
        exit(0)
    }
    term.resume()

    let host = config.gatewayHost, port = config.gatewayPort
    while let incoming = await endpoint.acceptNext() {
        Task {
            do {
                let accepting = try await incoming.accept()
                let conn = try await accepting.connect()
                let who = conn.remoteId().fmtShort()
                log("手机 \(who) 连上来了（\(pathSummary(conn))）")
                while true {
                    let bi = try await conn.acceptBi()
                    Task {
                        do {
                            let tcp = try await TCPConn.connect(host: host, port: port)
                            await StreamPipe.run(tcp: tcp, bi: bi, tag: who)
                        } catch {
                            log("[\(who)] 连不上网关 \(host):\(port)：\(error)（网关开着吗？）")
                            try? await bi.send().reset(errorCode: 2)
                        }
                    }
                }
            } catch {
                log("一条连接结束：\(error)")
            }
        }
    }
    log("endpoint 关了，退出")
}

func printID() async throws {
    let key = try loadOrCreateKey(at: keyURL)
    let endpoint = try await Endpoint.bind(options: EndpointOptions(preset: presetN0(), secretKey: key, alpns: []))
    print(endpoint.id().description)
    try? await endpoint.close()
}

/// 自测用：做手机做的事——拨 endpoint id，本机开一个 TCP 口，每条接入开一条 bi-stream。
/// 然后 `scripts/ws-client.py` 之类的连 ws://127.0.0.1:18092 就是经 iroh 连网关。
func dial() async throws {
    guard args.count >= 2 else { throw NSError(domain: "用法: dial <endpoint id>", code: 2) }
    let local = UInt16(opt("--local") ?? "18092") ?? 18092
    let relay = try opt("--relay").map { try RelayMode.customFromUrls(urls: [$0]) } ?? RelayMode.defaultMode()
    let endpoint = try await Endpoint.bind(options: EndpointOptions(preset: presetN0(), alpns: [], relayMode: relay))
    let addr = EndpointAddr(id: try EndpointId.fromString(s: args[1]), relayUrl: opt("--relay"), addresses: [])
    let t0 = Date()
    let conn = try await endpoint.connect(addr: addr, alpn: alpn)
    log(String(format: "连上了，%.0f ms（%@）", Date().timeIntervalSince(t0) * 1000, pathSummary(conn)))
    let listener = try TCPListener(port: local) { tcp in
        Task {
            do {
                try await tcp.start(timeout: 5)
                let bi = try await conn.openBi()
                await StreamPipe.run(tcp: tcp, bi: bi, tag: "dial")
            } catch { log("dial 管道失败：\(error)") }
        }
    }
    listener.start()
    print("127.0.0.1:\(local) → iroh \(conn.remoteId().fmtShort())")
    fflush(stdout)
    _ = await conn.closed()
    log("iroh 连接关了：\(conn.closeReason() ?? "-")")
    listener.cancel()
    try? await endpoint.close()
}

setLogLevel(level: ProcessInfo.processInfo.environment["IROH_LOG"] == "debug" ? .debug : .warn)
let done = DispatchSemaphore(value: 0)
Task {
    do {
        switch args.first {
        case "serve": try await serve()
        case "id": try await printID()
        case "dial": try await dial()
        case "version": print("\(serviceVersion) (\(serviceBuild))")
        default:
            print("用法: speech2agent-iroh serve [--env PATH] [--key PATH] [--status PATH] [--gateway-port N] [--root DIR] [--bundled] [--log PATH] | id [--key PATH] [--root DIR] [--bundled] | dial <endpoint id> [--relay URL] [--local PORT] | version")
        }
    } catch {
        log("错误：\(error)")
        done.signal()
        exit(1)
    }
    done.signal()
}
done.wait()
