import AVFoundation
import Foundation
import os

/// 麦克风采集 + TTS 播放，两头都收敛到 8kHz / 16bit / mono。
///
/// **为什么是 8k**：`ws_server.py` 顶上写着 —— M1 沿用电话链路的 8k，16k 升级
/// 和火山 ASR/TTS 的采样率参数纠缠在一起，留到后面一并做。App 这边跟着走，
/// 不自作主张（发 16k 过去，服务端会把它当 8k 播，听起来是慢放）。
/// 一帧 20ms = 160 采样 = 320 字节，和 `constants.BYTES_PER_FRAME` 对齐。
///
/// **回声**：Mac 上不开 voice-processing IO —— 它会重设输入节点的格式、在部分
/// 外接声卡上直接起不来，而我们本来就靠「未按住不收音频」堵住了回声环路
/// （服务端同样按这个假设写的）。iOS 上走 `AVAudioSession` 的 `.voiceChat`
/// 模式，AEC 是白送的，开着没有坏处。
final class AudioIO: @unchecked Sendable {
    static let sampleRate: Double = 8000
    static let frameSamples = 160
    static let frameBytes = frameSamples * 2

    /// 攒够一帧就调一次。**在音频实时线程上调**，里面别做重活。
    var onFrame: ((Data) -> Void)?

    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    #if os(iOS)
    /// 后台保活专用的第二个播放节点，一直循环播一段静音（M6）。
    ///
    /// **为什么要第二个节点**：保活的静音和真正的播报共用一个节点的话，
    /// 静音块会插在播报的音频块中间，听起来一卡一卡的。各占一个节点，
    /// 混音器把它们叠在一起，互不干扰。
    ///
    /// **为什么要保活**：免费账号没有 PushKit，App 进程一死就再也叫不醒。
    /// `audio` 后台模式 + 一个活着的音频会话 = 进程不死、WS 不断，那声铃
    /// 才响得出来。代价是耗电，所以挂在「值班开关」后面（见 AppSettings）。
    private let keepAlivePlayer = AVAudioPlayerNode()
    private let keepingAlive = OSAllocatedUnfairLock(initialState: false)
    #endif
    /// 播放端的格式：8k 单声道 float。播放节点只吃 float，而引擎会替我们把
    /// 8k 升到输出设备的原生采样率，不用自己写升采样。
    private let playFormat = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
    /// 上行格式：8k / 16bit / mono 交错，就是要发到 WS 上的那串字节。
    private let wireFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16, sampleRate: sampleRate, channels: 1, interleaved: true
    )!

    private var converter: AVAudioConverter?
    /// 转换出来的字节先攒着，只吐整帧。转换器给的块大小不保证是 160 采样。
    private let pending = OSAllocatedUnfairLock(initialState: Data())
    private let talking = OSAllocatedUnfairLock(initialState: false)
    /// 引擎起来了没、装上麦克风了没。两个都要跨线程读（播放在 MainActor，
    /// 起停在 `queue`），所以都上锁。
    private let ready = OSAllocatedUnfairLock(initialState: false)
    private let hasInput = OSAllocatedUnfairLock(initialState: false)
    /// 进过会话页、要采集了。授权弹窗是异步的，用户点「允许」的时候
    /// `startInput()` 早就返回了 —— 靠这个标记让授权回调把 tap 补上。
    private let wantsInput = OSAllocatedUnfairLock(initialState: false)
    /// 引擎的起停全在这条队列上。理由见 `start()`。
    private let queue = DispatchQueue(label: "audio-io")

    var isReady: Bool { ready.withLock { $0 } }

    /// 麦克风的系统授权状态。给 UI 层（会话页顶部横幅、说话按钮置灰）用的
    /// 一个只读入口 —— 状态查询本身很便宜（读 TCC 缓存，不碰音频图），
    /// 不需要经过 `queue`，也不用像 `installInputIfPossible()` 那样等音频
    /// 引擎的事。这里只是不想让 `AVCaptureDevice.authorizationStatus(for:)`
    /// 这一句在文件内外散着抄好几份。
    static var microphoneAuthorization: AVAuthorizationStatus {
        AVCaptureDevice.authorizationStatus(for: .audio)
    }

    /// 按住说话期间为真。为假时 tap 拿到的音频直接扔掉 —— 这是回声环路的
    /// 那道闸，M1 时撞过一次，服务端也按这个前提写的。
    var isTalking: Bool {
        get { talking.withLock { $0 } }
        set {
            talking.withLock { $0 = newValue }
            if newValue { pending.withLock { $0.removeAll(keepingCapacity: true) } }
        }
    }

    // ── 起停 ────────────────────────────────────────────

    /// App 启动时调一次：**只起播放**，外加把麦克风授权先问掉。
    ///
    /// **为什么播放要这么早起**：服务端可能在用户还没进会话页的时候就往下推
    /// 音频（问候语、以后 M6 的播报）。引擎没起来那几帧就被 `play()` 的
    /// `guard isReady` 直接吞掉，表现是「它明明说了，我一个字没听见」。
    ///
    /// **整段都在自己的串行队列上跑，绝不占主线程。** 这不是洁癖：
    /// `AVAudioEngine.inputNode` 内部是一次 dispatch_sync 到 CoreAudio 的
    /// IO 队列，而首次访问麦克风时那条队列会一直卡在 TCC 授权弹窗上 ——
    /// 在主线程上碰它，App 整个界面就冻住，连会话列表都画不出来（本次
    /// 实测过：主线程停在 `AVAudioEngineImpl::UpdateInputNode`，屏幕全白）。
    ///
    /// 失败只记日志不抛：没有麦克风也该能看 transcript，整个 App 因为音频
    /// 起不来而白屏是最差的结果。
    func start() {
        queue.async { [self] in
            configureSession()
            startOutput()
            requestMicrophoneAccess()
        }
    }

    /// 进会话页时调：装麦克风 tap。
    ///
    /// **为什么不和播放一起起**：装 tap 会改音频图，引擎必须停一次再起
    /// （见 `installInput()`），而那一停会把已经排进播放队列的音频丢掉。
    /// 放在进会话这一刻，它先于问候语的 TTS 首包发生（合成要几百毫秒），
    /// 不会把「你好，我在」拦腰截断。
    ///
    /// 幂等：进出会话页会反复调，装过就不再动音频图。
    func startInput() {
        wantsInput.withLock { $0 = true }
        queue.async { [self] in installInputIfPossible() }
    }

    /// 三个条件都满足才动音频图：有人要采集、还没装过、权限拿到了。
    /// 从 `startInput()` 和授权回调两处进来，所以写成一个判断。
    private func installInputIfPossible() {
        guard wantsInput.withLock({ $0 }), !hasInput.withLock({ $0 }) else { return }
        guard Self.microphoneAuthorization == .authorized else {
            AppLog.warn("麦克风还没授权，这次进会话只能听不能说")
            return
        }
        installInput()
    }

    /// 播放这半边。不碰 inputNode，所以不需要任何权限，先起来。
    private func startOutput() {
        do {
            engine.attach(player)
            engine.connect(player, to: engine.mainMixerNode, format: playFormat)
            #if os(iOS)
            engine.attach(keepAlivePlayer)
            engine.connect(keepAlivePlayer, to: engine.mainMixerNode, format: playFormat)
            #endif
            engine.prepare()
            try engine.start()
            player.play()
            ready.withLock { $0 = true }
            AppLog.info("音频引擎就绪（播放 \(Int(Self.sampleRate))Hz，一帧 \(Self.frameBytes) 字节）")
        } catch {
            AppLog.error("音频引擎启动失败：\(error.localizedDescription)")
        }
    }

    /// 只问授权，**不碰音频图**。真正装 tap 是 `startInput()` 的事。
    ///
    /// 拆开是因为这两件事的时机不同：授权弹窗越早越好（用户按住说话时才弹，
    /// 那一句必丢），而改音频图越晚越好（会打断正在播的音频）。
    private func requestMicrophoneAccess() {
        switch Self.microphoneAuthorization {
        case .authorized:
            break
        case .notDetermined:
            AppLog.info("麦克风未授权，弹窗询问中（用户点掉之前采集这半边不启动）")
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                AppLog.info("麦克风权限：\(granted ? "已授权" : "被拒绝")")
                guard granted, let self else { return }
                // 用户可能是在会话页里才点的「允许」，那就现在把 tap 补上。
                queue.async { self.installInputIfPossible() }
            }
        default:
            AppLog.warn("麦克风被拒或受限，只做播放。到「系统设置 → 隐私与安全性 → 麦克风」里打开")
        }
    }

    private func installInput() {
        let input = engine.inputNode
        let inputFormat = input.inputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0, inputFormat.channelCount > 0 else {
            // 没有输入设备时就是这个形状（不是抛错，是给一个 0Hz 的格式）。
            // 硬往下走会在 installTap 里崩。
            AppLog.warn("没有可用的音频输入设备（格式 \(inputFormat)），只做播放")
            return
        }
        guard let converter = AVAudioConverter(from: inputFormat, to: wireFormat) else {
            AppLog.error("建不出 \(Int(inputFormat.sampleRate))→\(Int(Self.sampleRate)) 的转换器")
            return
        }
        self.converter = converter
        // bufferSize 只是个请求值，系统会给它认为合适的（Mac 上常是 4800）。
        input.installTap(onBus: 0, bufferSize: 1024, format: inputFormat) { [weak self] buffer, _ in
            self?.capture(buffer)
        }
        do {
            // 装 tap 改了图，引擎要重启一次才认。
            engine.stop()
            engine.prepare()
            try engine.start()
            player.play()
            ready.withLock { $0 = true }
            hasInput.withLock { $0 = true }
            AppLog.info(
                "音频输入就绪，输入 \(Int(inputFormat.sampleRate))→\(Int(Self.sampleRate))，"
                + "\(inputFormat.channelCount) 声道，一帧 \(Self.frameBytes) 字节"
            )
        } catch {
            AppLog.error("装上麦克风后引擎重启失败：\(error.localizedDescription)")
        }
    }

    func stop() {
        queue.async { [self] in
            if hasInput.withLock({ $0 }) { engine.inputNode.removeTap(onBus: 0) }
            player.stop()
            engine.stop()
            ready.withLock { $0 = false }
        }
    }

    /// 值班保活：退到后台时保持音频会话活着，进程不死、WS 不断（M6）。
    ///
    /// macOS 上是空操作——那边没有后台限制，App 挂着就一直活着，这正是
    /// 「Mac 常驻是保证送达的那条通道」的由来。
    func setKeepAlive(_ on: Bool) {
        #if os(iOS)
        queue.async { [self] in
            guard isReady else { return }
            let already = keepingAlive.withLock { $0 }
            guard already != on else { return }
            keepingAlive.withLock { $0 = on }
            if on {
                // 一秒静音，循环播。缓冲区本身全是 0，混进去听不见，
                // 但对系统来说这个 App「正在播放音频」，于是不被挂起。
                let frames = AVAudioFrameCount(Self.sampleRate)
                guard let buffer = AVAudioPCMBuffer(
                    pcmFormat: playFormat, frameCapacity: frames
                ) else { return }
                buffer.frameLength = frames
                if let channel = buffer.floatChannelData?[0] {
                    channel.update(repeating: 0, count: Int(frames))
                }
                keepAlivePlayer.scheduleBuffer(buffer, at: nil, options: .loops)
                keepAlivePlayer.play()
                AppLog.info("值班保活已开启（静音音频会话挂着）")
            } else {
                keepAlivePlayer.stop()
                AppLog.info("值班保活已关闭")
            }
        }
        #else
        _ = on
        #endif
    }

    private func configureSession() {
        #if os(iOS)
        do {
            let session = AVAudioSession.sharedInstance()
            // .voiceChat 换来 AEC / AGC；.defaultToSpeaker 免得声音只从
            // 听筒出（playAndRecord 的默认行为，用户会以为没声音）。
            try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetooth])
            try session.setActive(true)
            AppLog.info("AVAudioSession 就绪：playAndRecord / voiceChat")
        } catch {
            AppLog.error("AVAudioSession 配置失败：\(error.localizedDescription)")
        }
        #endif
    }

    // ── 上行 ────────────────────────────────────────────

    private func capture(_ buffer: AVAudioPCMBuffer) {
        guard isTalking, let converter else { return }
        // 8k 目标下，输入多少采样就出多少 × (8000/inFs)，向上取整留一点余量。
        let ratio = Self.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: wireFormat, frameCapacity: capacity) else { return }

        var supplied = false
        var error: NSError?
        converter.convert(to: out, error: &error) { _, status in
            // 一次 convert 只喂这一个输入 buffer。再被要就说没有了，
            // 否则转换器会拿同一块数据重复转，出来的是结巴的音频。
            if supplied {
                status.pointee = .noDataNow
                return nil
            }
            supplied = true
            status.pointee = .haveData
            return buffer
        }
        if let error {
            AppLog.warn("重采样失败：\(error.localizedDescription)")
            return
        }
        guard out.frameLength > 0, let channel = out.int16ChannelData else { return }
        let bytes = Int(out.frameLength) * 2
        let chunk = Data(bytes: channel[0], count: bytes)

        // 攒够 320 字节吐一帧。服务端其实也会自己攒（WsTransport._pcm），
        // 但按帧发能让「按住期间发了多少帧」在两边对得上，排查时省事。
        // 切帧在锁里做，回调在锁外调：`onFrame` 会一路走到 WS 发送，
        // 拿着锁做那件事就是在实时线程上等 I/O。
        let frames: [Data] = pending.withLock { buf in
            buf.append(chunk)
            var out: [Data] = []
            while buf.count >= Self.frameBytes {
                out.append(buf.prefix(Self.frameBytes))
                buf.removeFirst(Self.frameBytes)
            }
            return out
        }
        for frame in frames { onFrame?(frame) }
    }

    // ── 下行 ────────────────────────────────────────────

    /// 收到一段下行 PCM（8k/16bit/mono）就排进播放队列。
    func play(_ pcm: Data) {
        guard isReady, pcm.count >= 2 else { return }
        let samples = pcm.count / 2
        guard let buffer = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: AVAudioFrameCount(samples)),
              let out = buffer.floatChannelData
        else { return }
        buffer.frameLength = AVAudioFrameCount(samples)
        pcm.withUnsafeBytes { raw in
            let ints = raw.bindMemory(to: Int16.self)
            for i in 0..<samples {
                // 小端 Int16 → [-1, 1]。服务端发的就是小端（Python 的
                // struct 默认、火山 TTS 的输出都是），Apple 平台也是小端，
                // 不用换字节序。
                out[0][i] = Float(ints[i]) / 32768.0
            }
        }
        player.scheduleBuffer(buffer, completionHandler: nil)
    }

    /// 本地立刻停播。按下说话按钮时调 —— 服务端那边会打断 TTS，但已经在路上
    /// 和已经排进播放队列的那几百毫秒还会响，不清就是「我都开口了它还在说」。
    func flushPlayback() {
        guard isReady else { return }
        player.stop()
        player.play()
    }
}
