// SPDX-License-Identifier: AGPL-3.0-only
#if os(iOS)
import Foundation
import PushKit
import UIKit

/// 真推送（2026-12-05，设计 §3.2 / §3.7 / §3.8）：向系统要令牌、拿令牌去中继换 handle、把 handle
/// 存进钥匙串，并把 PushKit 收到的 VoIP 推送交给 `AppModel.handleVoipPush`。
///
/// **只在编进了推送的包里存在**（`BuildFlavor.hasPush`，由 `AppRuntime` 决定建不建）：默认的包里
/// 没有这个对象，于是没有 `PKPushRegistry`、不 `registerForRemoteNotifications`、不找中继。
///
/// **必须在 `didFinishLaunching` 里建好**（`PhoneAppDelegate` → `AppRuntime.didFinishLaunching`）：
/// 被 VoIP 推送冷启动时，系统等的就是那一刻起存在的 `PKPushRegistry` + delegate，晚了这条推送就
/// 没人报来电，进程被杀，屡次如此系统就不再投递。`onVoipPush` 在建 registry 之前接好。
///
/// 要什么令牌由 `PushRegistrationPolicy.system` 定（`apply`）：VoIP 只在 CallKit 地区闸开着、选了来电时要；
/// alert 在没关时要（不弹权限框）。闸关掉 = `desiredPushTypes = []` 并删掉 VoIP 那份登记。
///
/// 钥匙串：service `com.speech2agent.push`，account `push.voip` / `push.alert`，值是 `PushCredential` 的 JSON
/// （handle、secret、令牌的 SHA-256、env、中继、bundle、iat）。`AfterFirstUnlockThisDeviceOnly`
/// （`KeychainSecretStore`）：锁屏后照样读得到（被推送叫醒时要拿它核对 `g`）；开机后还没解过锁时读不到——
/// 那时不核对 `g`、也不去中继（`isProtectedDataAvailable` 为假就等它变真）。
@MainActor
final class PushRegistrar: NSObject, ObservableObject {
    /// 中继那边手上有效的 handle 种类（钥匙串里有、且是这个中继 / 环境 / bundle 的）。
    @Published private(set) var heldKinds: Set<PushHandleKind> = []
    /// 最近一次去中继登记失败的原因；成功后清掉。设置页诊断用。
    @Published private(set) var lastRelayError: RelayError?

    /// 包里配的中继地址；nil = 没配（`PushRegistrationPolicy.Inputs.relayConfigured` 为假）。
    let relay: URL?
    let bundle: String
    let environment: ApsEnvironment.Detection

    /// 收到一条 VoIP 推送。**实现方必须在返回前报来电，并在报完的回调里调 completion。**
    var onVoipPush: ((_ payload: [AnyHashable: Any], _ completion: @escaping () -> Void) -> Void)?
    /// 手上的 handle 变了（登记上了 / 删掉了）：`AppModel` 据此重发 `push_register`。
    var onCredentialsChanged: (() -> Void)?

    private let store: SecretStore
    private let client: RelayClient
    private var registry: PKPushRegistry?
    /// `registry` 建在 `blockingQueue` 上（而不是主队列）。
    private var registryBlocks = false
    /// 报来电是 async 的后端（LiveCommunicationKit）用：PushKit 在这条队列上回调，堵住它等报完，主线程空着。
    private let blockingQueue = DispatchQueue(label: "ahoy.pushkit", qos: .userInitiated)
    /// 系统这次启动给的令牌（只在内存里，不落盘）。
    private var tokens: [PushHandleKind: Data] = [:]
    private var credentials: [PushHandleKind: PushCredential] = [:]
    private var wanted = PushRegistrationPolicy.SystemRegistration.none
    /// 不管手上的新不新都要重新登记的种类（网关 `reregister`、换了 Mac）。
    private var forced: Set<PushHandleKind> = []
    private var inFlight: Set<PushHandleKind> = []
    private var retryTasks: [PushHandleKind: Task<Void, Never>] = [:]
    private var attempts: [PushHandleKind: Int] = [:]
    /// 新鲜登记后中继连着回 `bad_token`（环境配错）的次数，到 2 就把日志写响（§3.8，不自动换环境）。
    private var badTokenStreak = 0
    private var credentialsLoaded = false
    private var protectedDataObserver: NSObjectProtocol?

    init(relay: URL?, bundle: String, environment: ApsEnvironment.Detection,
         store: SecretStore = KeychainSecretStore(service: PushCredential.keychainService),
         client: RelayClient = RelayClient()) {
        self.relay = relay
        self.bundle = bundle
        self.environment = environment
        self.store = store
        self.client = client
        super.init()
    }

    /// 包里的配置：中继地址（Info.plist）、bundle id、APNs 环境（描述文件）。
    static func fromBundle(_ bundle: Bundle = .main) -> PushRegistrar {
        let provision = bundle.url(forResource: "embedded", withExtension: "mobileprovision")
            .flatMap { try? Data(contentsOf: $0) }
        #if targetEnvironment(simulator)
        let isSimulator = true
        #else
        let isSimulator = false
        #endif
        let env = ApsEnvironment.inspect(provisionData: provision, isSimulator: isSimulator)
        return PushRegistrar(
            relay: PushRelayConfig.url(fromInfo: bundle.infoDictionary),
            bundle: bundle.bundleIdentifier ?? "",
            environment: env
        )
    }

    /// `didFinishLaunching` 里调一次：建 `PKPushRegistry`（默认主队列回调，和 `MainThread` 的规矩一致；
    /// `blocking` 见 `apply`）、设好 delegate。此刻 `desiredPushTypes` 先不设——等 `apply` 按地区闸 / 模式决定。
    func startAtLaunch(blocking: Bool) {
        guard registry == nil else { return }
        AppLog.info("推送：中继 \(relay.map { LogPrivacy.address($0.host ?? "") } ?? "（包里没配）")，APNs 环境 \(environment.logText)")
        makeRegistry(blocking: blocking)
        loadCredentialsIfPossible()
        if !credentialsLoaded {
            protectedDataObserver = NotificationCenter.default.addObserver(
                forName: UIApplication.protectedDataDidBecomeAvailableNotification, object: nil, queue: .main
            ) { [weak self] _ in
                MainThread.run {
                    guard let self else { return }
                    AppLog.info("推送：设备解锁了，读钥匙串里的登记")
                    self.loadCredentialsIfPossible()
                    self.evaluateAll()
                }
            }
        }
    }

    private func makeRegistry(blocking: Bool) {
        let made = PKPushRegistry(queue: blocking ? blockingQueue : .main)
        made.delegate = self
        registry?.delegate = nil
        registry = made
        registryBlocks = blocking
        AppLog.info("推送：PushKit 在\(blocking ? "自己的队列" : "主队列")上回调")
    }

    /// 按策略要令牌（`PushRegistrationPolicy.system` 的结果）。幂等，地区闸 / 模式 / 通知权限一变就再调。
    /// `blocking`：VoIP 推送要在主线程以外收、等来电报完再返回（`SystemCallBackend.needsBlockingPushDelivery`）。
    /// 队列只能在建的时候定，所以变了就换一个 registry。
    func apply(_ system: PushRegistrationPolicy.SystemRegistration, blocking: Bool) {
        let previous = wanted
        wanted = system
        if registry != nil, registryBlocks != blocking { makeRegistry(blocking: blocking) }
        if let registry {
            let types: Set<PKPushType> = system.voip ? [.voIP] : []
            if registry.desiredPushTypes != types {
                registry.desiredPushTypes = types
                AppLog.info("推送：PushKit desiredPushTypes = \(system.voip ? "[voIP]" : "[]")")
            }
        }
        if system.alert, !previous.alert {
            // 不弹权限框：这一句只是要一个 APNs 令牌（通知能不能显示另由权限管）。
            UIApplication.shared.registerForRemoteNotifications()
        }
        var dropped = false
        for kind in PushHandleKind.allCases where !system.kinds.contains(kind) {
            if dropCredential(kind, why: "这个包 / 地区 / 模式此刻不要 \(kind.rawValue)") { dropped = true }
            tokens[kind] = kind == .voip ? nil : tokens[kind]
        }
        if dropped { onCredentialsChanged?() }
        evaluateAll()
    }

    // ── 给 AppModel 的 ───────────────────────────────

    /// 推送里的 `g` 要和这些之一对上；空 = 不知道（钥匙串读不出来），不核对。
    var fingerprints: Set<String> {
        Set(credentials.values.compactMap(\.fingerprint))
    }

    /// `push_register.handles`：只给 `kinds` 里、手上真有的。
    func handles(for kinds: [PushHandleKind]) -> [PushHandleCredential] {
        kinds.compactMap { credentials[$0]?.handleForGateway }
    }

    /// 网关说 `reregister`（某个 handle 在中继那边失效了）或换了一台 Mac（老 Mac 的 `g` 要对不上）：
    /// 手上要的几种全部重新登记。令牌还在内存里就马上去；不在就等系统回调。
    func renewAll(why: String) {
        AppLog.info("推送：全部重新去中继登记（\(why)）")
        for kind in wanted.kinds {
            forced.insert(kind)
            attempts[kind] = 0
            retryTasks[kind]?.cancel()
            retryTasks[kind] = nil
        }
        if wanted.alert, tokens[.alert] == nil { UIApplication.shared.registerForRemoteNotifications() }
        evaluateAll()
    }

    // ── 系统回调（PhoneAppDelegate 转进来）──────────────────

    func didRegisterAlertToken(_ token: Data) {
        let changed = tokens[.alert] != token
        tokens[.alert] = token
        if changed { AppLog.info("推送：拿到 APNs 令牌（\(token.count) 字节）") }
        evaluate(.alert)
    }

    func didFailAlertRegistration(_ error: Error) {
        AppLog.warn("推送：要 APNs 令牌失败：\(error.localizedDescription)")
    }

    // ── 内部 ─────────────────────────────────────────

    private func loadCredentialsIfPossible() {
        guard !credentialsLoaded, UIApplication.shared.isProtectedDataAvailable else { return }
        credentialsLoaded = true
        for kind in PushHandleKind.allCases {
            guard let text = store.read(PushCredential.keychainAccount(kind)),
                  let data = text.data(using: .utf8),
                  let credential = try? JSONDecoder().decode(PushCredential.self, from: data),
                  credential.kind == kind
            else { continue }
            credentials[kind] = credential
        }
        refreshHeld()
        if let observer = protectedDataObserver {
            NotificationCenter.default.removeObserver(observer)
            protectedDataObserver = nil
        }
    }

    private func refreshHeld() {
        let held = Set(credentials.keys)
        if held != heldKinds { heldKinds = held }
    }

    @discardableResult
    private func dropCredential(_ kind: PushHandleKind, why: String) -> Bool {
        retryTasks[kind]?.cancel()
        retryTasks[kind] = nil
        forced.remove(kind)
        guard credentials[kind] != nil || store.read(PushCredential.keychainAccount(kind)) != nil else { return false }
        credentials[kind] = nil
        store.write("", for: PushCredential.keychainAccount(kind))
        refreshHeld()
        AppLog.info("推送：删掉 \(kind.rawValue) 的登记（\(why)）")
        return true
    }

    private func evaluateAll() {
        for kind in wanted.kinds { evaluate(kind) }
    }

    private func evaluate(_ kind: PushHandleKind) {
        guard wanted.kinds.contains(kind), let relay, credentialsLoaded else { return }
        guard !inFlight.contains(kind), retryTasks[kind] == nil else { return }
        let decision = RelayRenewal.decide(
            stored: credentials[kind], token: tokens[kind], env: environment.environment, relay: relay,
            bundle: bundle, now: Int(Date().timeIntervalSince1970), forced: forced.contains(kind))
        switch decision {
        case .keep:
            return
        case .waitForToken(let reason):
            AppLog.info("推送：\(kind.rawValue) 要（重新）登记（\(reason)），等系统给令牌")
        case .register(let reason):
            guard let token = tokens[kind] else { return }
            register(kind, token: token, relay: relay, reason: reason)
        }
    }

    private func register(_ kind: PushHandleKind, token: Data, relay: URL, reason: String) {
        guard let request = RelayRegisterRequest(token: token, kind: kind, env: environment.environment, bundle: bundle)
        else {
            AppLog.warn("推送：\(kind.rawValue) 令牌长度不对（\(token.count) 字节），不去中继")
            return
        }
        inFlight.insert(kind)
        AppLog.info("推送：去中继登记 \(kind.rawValue)（\(environment.environment.rawValue)，原因 \(reason)）")
        let client = self.client
        Task { @MainActor [weak self] in
            let result = await client.register(request, relay: relay)
            self?.finish(kind, result: result, token: token, relay: relay, reason: reason)
        }
    }

    private func finish(_ kind: PushHandleKind, result: RelayRegisterResult, token: Data, relay: URL, reason: String) {
        inFlight.remove(kind)
        // 等结果的时候策略变了（地区闸关了 / 用户关了）：作废。
        guard wanted.kinds.contains(kind), relay == self.relay else { return }
        switch result {
        case .success(let response):
            let credential = PushCredential(response: response, token: token, relay: relay, bundle: bundle)
            if let data = try? JSONEncoder().encode(credential), let text = String(data: data, encoding: .utf8) {
                if !store.write(text, for: PushCredential.keychainAccount(kind)) {
                    AppLog.warn("推送：\(kind.rawValue) 的登记写不进钥匙串（只在内存里用到下次启动）")
                }
            }
            credentials[kind] = credential
            forced.remove(kind)
            attempts[kind] = 0
            lastRelayError = nil
            badTokenStreak = 0
            refreshHeld()
            AppLog.info("推送：中继登记成功 \(kind.rawValue)（kid \(response.kid)，\(response.reregisterAfter / 86_400) 天后重登）")
            onCredentialsChanged?()
        case .failure(let error):
            lastRelayError = error
            if error.code == "bad_token" {
                badTokenStreak += 1
                if badTokenStreak >= 2 {
                    AppLog.error("推送：中继连着两次说令牌不对（bad_token）——多半是 APNs 环境配错了（\(environment.logText)）")
                }
            }
            guard error.isTransient else {
                AppLog.warn("推送：中继拒了 \(kind.rawValue) 的登记（HTTP \(error.status) \(error.code)），不再重试，等配置变了再说")
                return
            }
            let attempt = (attempts[kind] ?? 0) + 1
            attempts[kind] = attempt
            let delay = RelayBackoff.delay(attempt: attempt, retryAfter: error.retryAfter)
            AppLog.warn("推送：中继登记 \(kind.rawValue) 没成（HTTP \(error.status) \(error.code)），\(delay) 秒后第 \(attempt) 次重试")
            retryTasks[kind] = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(delay))
                guard !Task.isCancelled, let self else { return }
                self.retryTasks[kind] = nil
                self.evaluate(kind)
            }
        }
    }
}

extension PushRegistrar: PKPushRegistryDelegate {
    nonisolated func pushRegistry(_ registry: PKPushRegistry, didUpdate pushCredentials: PKPushCredentials, for type: PKPushType) {
        guard type == .voIP else { return }
        let token = pushCredentials.token
        MainThread.run {
            let changed = self.tokens[.voip] != token
            self.tokens[.voip] = token
            if changed { AppLog.info("推送：拿到 PushKit 令牌（\(token.count) 字节）") }
            self.evaluate(.voip)
        }
    }

    nonisolated func pushRegistry(_ registry: PKPushRegistry, didInvalidatePushTokenFor type: PKPushType) {
        guard type == .voIP else { return }
        MainThread.run {
            self.tokens[.voip] = nil
            if self.dropCredential(.voip, why: "系统作废了 PushKit 令牌") { self.onCredentialsChanged?() }
        }
    }

    /// **每一条都要在这里报来电**（`AppModel.handleVoipPush` → `CallProvider.reportPushCall`），
    /// completion 在报完的回调里调。registry 建在主队列上时，`MainThread.run` 是同步跑完的；
    /// 建在自己的队列上时（LiveCommunicationKit）走 `deliverBlocking`。
    nonisolated func pushRegistry(
        _ registry: PKPushRegistry, didReceiveIncomingPushWith payload: PKPushPayload, for type: PKPushType,
        completion: @escaping () -> Void
    ) {
        let dictionary = payload.dictionaryPayload
        if Thread.isMainThread {
            deliver(dictionary, type: type, completion: completion)
        } else {
            deliverBlocking(dictionary, type: type, completion: completion)
        }
    }

    /// **LiveCommunicationKit 的被杀问题就躲在这里**：PushKit 在 delegate 方法返回时查「报了来电没有」，没报就以
    /// 「never posted an incoming call to the system」杀掉进程；而 `reportNewIncomingConversation` 是 async 的。
    /// 所以活儿照样交给主线程，这条（PushKit 自己的）队列堵着等到系统回话，再 completion、再返回。
    /// 主线程不能跟着等：处理推送、系统回话都要它。
    private nonisolated func deliverBlocking(
        _ dictionary: [AnyHashable: Any], type: PKPushType, completion: @escaping () -> Void
    ) {
        let settled = DispatchSemaphore(value: 0)
        deliver(dictionary, type: type) { settled.signal() }
        // 到点还没回话也只能返回（多半会被杀）：一直堵着，后面的推送也收不到。
        if settled.wait(timeout: .now() + .seconds(10)) == .timedOut {
            AppLog.error("推送：报来电 10 秒没回话，先从 PushKit 的回调返回")
        }
        completion()
    }

    private nonisolated func deliver(
        _ dictionary: [AnyHashable: Any], type: PKPushType, completion: @escaping () -> Void
    ) {
        MainThread.run {
            guard type == .voIP else {
                completion()
                return
            }
            guard let handler = self.onVoipPush else {
                // 照理不可能（`AppRuntime` 先接线再建 registry）。真走到这里也只能如实记下。
                AppLog.error("推送：收到 VoIP 推送但没人处理（没接线），报不了来电")
                completion()
                return
            }
            handler(dictionary, completion)
        }
    }
}
#endif
