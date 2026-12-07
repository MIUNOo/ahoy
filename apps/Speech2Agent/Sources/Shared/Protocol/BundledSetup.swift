// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 打包模式的首启和自己那条连接（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1.2 / §1.3 H / §2.5 / §3.1，WP7）──
//
// 纯逻辑，编进单测。收集事实、真写文件、真注册在 `Support/BundledServiceHome.swift`。

/// App 包里的运行时清单（`Contents/Resources/ahoy-runtime/ahoy-runtime.json`，`scripts/release-mac.sh` 第 5 步写的）。
/// **模式只看它在不在**（`ServiceModeChoice`）；这里解析出来的版本号给 `ServiceVersionCheck` 用。
struct RuntimeManifest: Equatable, Sendable {
    var format: Int
    var version: String
    var build: String
    /// `entry_points` 里每个服务的 label（ws / task / iroh → label）。
    var labels: [String: String]

    static func parse(_ data: Data) -> RuntimeManifest? {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let version = root["version"] as? String, !version.isEmpty,
              let build = (root["build"] as? String) ?? (root["build"] as? Int).map(String.init), !build.isEmpty
        else { return nil }
        var labels: [String: String] = [:]
        for (name, value) in root["entry_points"] as? [String: Any] ?? [:] {
            if let label = (value as? [String: Any])?["label"] as? String { labels[name] = label }
        }
        return RuntimeManifest(format: root["format"] as? Int ?? 0, version: version, build: build, labels: labels)
    }
}

extension ServiceModeChoice {
    /// 和 `resolve(override:hasRuntimeManifest:)` 同一条规则，只是「清单在不在」从 `Contents/Resources` 现看
    /// （`fileExists` 单测换成假的，也可以指到一个临时的假包）。`resources == nil`（拿不到资源目录）= 没有清单。
    static func resolve(override: String?, resources: URL?, fileExists: (String) -> Bool) -> ServiceMode {
        let has = resources.map { fileExists(manifestURL(resources: $0).path) } ?? false
        return resolve(override: override, hasRuntimeManifest: has)
    }

    /// 开发者覆盖要存的值：开 = "repository"，关 = 不存（nil，删掉这个键）。**从不存「打包」**（见类型注释）。
    static func storedOverride(repositoryMode: Bool) -> String? {
        repositoryMode ? repositoryOverride : nil
    }
}

/// `<根>/service-state.json`（§2.5）：上次是哪一份 App 注册的服务、首启走完没有。0600，在 0700 的根目录里。
struct ServiceState: Codable, Equatable, Sendable {
    static let fileName = "service-state.json"

    /// 注册服务的那一份 App 的路径。
    var registeredBundlePath: String?
    /// 三个服务都注册成功过一次（首启走完）。之后用户「停止」某个服务（注销）不会在下次启动时被偷偷注册回来。
    var setupCompleted: Bool

    init(registeredBundlePath: String? = nil, setupCompleted: Bool = false) {
        self.registeredBundlePath = registeredBundlePath
        self.setupCompleted = setupCompleted
    }

    static func parse(_ data: Data) -> ServiceState? {
        try? JSONDecoder().decode(ServiceState.self, from: data)
    }

    func encoded() -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        return (try? encoder.encode(self)) ?? Data("{}".utf8)
    }
}

/// 首启 / 每次启动时打包模式要做什么（§3.1 / §3.2 第 0–3 步，没有界面：只把结论交给 `SetupProgress`）。
struct FirstRunPlan: Equatable, Sendable {
    enum Blocker: Equatable, Sendable {
        /// App 放的位置不对（§2.5）：什么都不做。
        case location(BundleLocation)
        /// 发现了仓库模式的老安装（§5）：**不生成配置、不换端口、不注册**，等以后的迁移界面。
        /// `MigrationPlan` 为 nil = 端口被老服务占着，但找不到它的仓库在哪。
        case existingInstall(MigrationPlan?)
        /// 候选端口全被占了。
        case portsExhausted
        /// 拿不到随机数生成口令。
        case noRandomness
    }

    enum Registration: Equatable, Sendable {
        case none
        /// 三个都注册（首启，或上次没走完）。
        case all
        /// App 被挪过（`.moved`）：注册着的那些注销再从这里注册。
        case reRegister
    }

    /// 要新建的配置全文（`ServiceConfigSchema.firstRun`）。nil = 不建。
    var createConfig: String?
    var ports: PortPlan?
    /// 配置在、口令却是空的：补一个（只写这一行）。
    var fillToken: String?
    var registration: Registration
    var blocker: Blocker?

    init(createConfig: String? = nil, ports: PortPlan? = nil, fillToken: String? = nil,
         registration: Registration = .none, blocker: Blocker? = nil) {
        self.createConfig = createConfig
        self.ports = ports
        self.fillToken = fillToken
        self.registration = registration
        self.blocker = blocker
    }

    /// 首启默认的网络开放方式（§3.1 / §10 第 1 条推荐：同一个 Wi-Fi + 任何地方；「只走加密远程」要配对码支持，phase 2）。
    static let defaultExposure = NetworkExposure.lan

    /// - `configExists` / `configToken`：配置文件在不在、里面的 `WS_AUTH_TOKEN`。
    /// - `state`：`service-state.json`（没有 = nil）。
    /// - `migration`：`MigrationPlan.make` 的结果（没老安装 = nil）。
    /// - `scriptAgentsLoaded`：仓库模式的 LaunchAgent 有加载着的。
    /// - `busyPorts`：候选端口里被占的。
    /// - `newToken`：新口令（`ServiceConfigSchema.randomToken()`，拿不到随机数 = nil）。
    static func decide(configExists: Bool, configToken: String?, location: BundleLocation, state: ServiceState?,
                       migration: MigrationPlan?, scriptAgentsLoaded: Bool, busyPorts: Set<Int>,
                       newToken: String?, exposure: NetworkExposure = defaultExposure) -> FirstRunPlan {
        guard location.mayRegister else { return FirstRunPlan(blocker: .location(location)) }
        let setupDone = state?.setupCompleted == true
        if !configExists {
            if let migration { return FirstRunPlan(blocker: .existingInstall(migration)) }
            switch PortPlan.choose(busy: busyPorts, heldByScriptAgents: scriptAgentsLoaded) {
            case .migrate: return FirstRunPlan(blocker: .existingInstall(nil))
            case .exhausted: return FirstRunPlan(blocker: .portsExhausted)
            case .ports(let ports):
                guard let newToken else { return FirstRunPlan(blocker: .noRandomness) }
                return FirstRunPlan(
                    createConfig: ServiceConfigSchema.firstRun(token: newToken, ports: ports, exposure: exposure),
                    ports: ports,
                    registration: .all
                )
            }
        }
        var plan = FirstRunPlan()
        if (configToken ?? "").isEmpty {
            if let newToken { plan.fillToken = newToken } else { plan.blocker = .noRandomness }
        }
        if case .moved = location {
            plan.registration = .reRegister
        } else if !setupDone {
            // 没走完的首启：老服务还加载着就别注册（注册了也会被「另一种模式占着」挡回来），等迁移。
            if scriptAgentsLoaded {
                plan.blocker = .existingInstall(migration)
            } else {
                plan.registration = .all
            }
        }
        return plan
    }

    /// 交给 `SetupProgress` 的事实（没界面，只放进模型）。`registration` 是三个服务汇总起来的注册状态。
    static func facts(plan: FirstRunPlan, location: BundleLocation, configExists: Bool,
                      registrations: [ServiceID: ServiceRegistration]) -> SetupFacts {
        var facts = SetupFacts()
        facts.location = location
        if case .existingInstall = plan.blocker { facts.existingInstallFound = true }
        facts.configExists = configExists
        // 网络选择 phase 1 不问：配置一生成就按默认（`defaultExposure`）算答过了。
        facts.exposureChosen = configExists
        facts.registration = aggregate(registrations)
        return facts
    }

    /// 三个都 enabled 才算 enabled；有一个要批准就是要批准；有一个包里没有（文件真的不在）就是 notFound；其余没注册。
    static func aggregate(_ registrations: [ServiceID: ServiceRegistration]) -> ServiceRegistration {
        let all = ServiceID.allCases.map { registrations[$0] ?? .notRegistered }
        if all.allSatisfy({ $0 == .enabled }) { return .enabled }
        if all.contains(.requiresApproval) { return .requiresApproval }
        if all.contains(.notFound) { return .notFound }
        return .notRegistered
    }
}

/// Mac 自己连网关用的地址和口令（§1.3 H）。打包模式里**以配置文件为准**（不是设置页手填的那份），启动时和每次
/// 改完配置后同步；仓库模式不用它（照旧手填）。
struct OwnConnectionTarget: Equatable, Sendable {
    var url: String
    var token: String

    /// 要读的键。
    static let keys: Set<String> = ["WS_AUTH_TOKEN", "WS_PORT"]

    /// 没口令 = nil（不动设置）。端口不合法就用默认的 8092。永远连本机回环。
    static func from(config env: [String: String]) -> OwnConnectionTarget? {
        guard let token = env["WS_AUTH_TOKEN"]?.trimmingCharacters(in: .whitespaces), !token.isEmpty else { return nil }
        var port = PairingReadiness.defaultPort
        if let raw = env["WS_PORT"]?.trimmingCharacters(in: .whitespaces), let value = Int(raw), (1...65535).contains(value) {
            port = value
        }
        return OwnConnectionTarget(url: "ws://127.0.0.1:\(port)", token: token)
    }
}
