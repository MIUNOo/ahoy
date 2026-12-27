# SPDX-License-Identifier: AGPL-3.0-only
"""voice-gateway 配置。所有值来自进程环境变量或仓库根目录的 .env。"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path:
    """从本文件向上找到仓库根（含 .env.example 的目录）。"""
    override = os.environ.get("SPEECH2AGENT_ROOT")
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        if (parent / ".env.example").exists():
            return parent
    return Path.cwd()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_repo_root() / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # AudioSocket 服务端
    audiosocket_host: str = "0.0.0.0"
    audiosocket_port: int = 8090

    # WebSocket 服务端（原生 App 直连，替代 SIP/AudioSocket 那条链路）。
    # 独立进程，launchd 托管 com.speech2agent.wsgateway，联调不需要 Asterisk。
    #
    # 这里的默认值故意保持 0.0.0.0，和 .env.example 里的 127.0.0.1 不一样：
    # 没在 .env 里就绑定地址表过态的机器，宁可被下面那道闸拦下来响亮地报错，
    # 也好过被悄悄改成回环 —— 那样手机连不上，而且报错发生在手机那头，
    # 在服务端日志里什么都看不出来。
    ws_host: str = "0.0.0.0"
    ws_port: int = 8092
    # hello 帧里的鉴权令牌。留空 = 不校验，只在回环地址上允许；绑对外地址却
    # 留空的，ws_server 启动时直接拒绝（见 ws_server._insecure_bind_reason）。
    ws_auth_token: str = ""
    # 远程服务用的自建中继（https://…），空 = n0 公共中继。网关自己不用，
    # 只有 Windows 上的 voice_gateway.iroh_bridge 读（Mac 的桥自己读 .env）。
    iroh_relay_url: str = ""

    # Asterisk ARI —— 网关独占话务控制面：呼入接管、鉴权、呼出回拨都走这里
    ari_url: str = "http://127.0.0.1:8088/ari"
    ari_user: str = "speech2agent"
    ari_password: str = ""
    # 回拨播报时要拨的分机
    sip_user_ext: str = "1000"

    # 火山引擎 豆包语音（可选，2026-11-29）。两个都填 = 网关这边能听能说（云端识别 /
    # 合成，中文）；留空（或只填一个）= 云端语音关着：网关照常起、照常干活，只有开了手机
    # 本机识别和本机播报的 iPhone 有声音，别的连接只有文字（见 :func:`volc_missing`）。
    volc_app_id: str = ""
    volc_access_token: str = ""
    volc_asr_cluster: str = "volcengine_streaming_common"
    volc_asr_ws_url: str = "wss://openspeech.bytedance.com/api/v2/asr"
    volc_tts_ws_url: str = "wss://openspeech.bytedance.com/api/v1/tts/ws_binary"
    volc_tts_cluster: str = "volcano_tts"
    # 2.0 音色（2026-10-03）。资源 id 跟着音色的代际走（tts.resource_id_for_voice）：
    # 1.0 那份终身试用额度已经用完，换回 *_moon_bigtts 就会撞 45000292。
    volc_tts_voice_type: str = "zh_female_xiaohe_uranus_bigtts"
    volc_tts_speed_ratio: float = 1.0

    # 等多久算「服务端不吐音频了」，超过就断开重连重念。
    # 实测首包最慢 11.31 秒（通话第 100 秒），期间通话完全正常，就是没声音。
    # 电话里 15 秒静默和掉线没有区别，宁可早点重连 —— 重连一次通常一秒内出声，
    # 比干等着强。调低的代价是网络抖动时会多几次无谓重连。
    volc_tts_response_timeout: float = 6.0

    # 决定「一句话说完了」多久被判定，也就直接决定了回复延迟。
    # force_to_speech_time 服务端默认 10000ms，不显式配置的话前 10 秒不判停，
    # 第一句回复必然等十秒以上 —— 必须覆盖掉。
    volc_asr_end_window_ms: int = 800
    volc_asr_force_to_speech_ms: int = 1000

    # Bark 推送（App 不在线时的兜底回拨，M6）。
    #
    # 留空 = 未启用，分发器直接跳过这条通道。自建服务器填自己那个地址，
    # 官方服务填 https://api.day.app。key 是 Bark App 首页那串。
    bark_url: str = ""
    bark_key: str = ""
    # 铃声与优先级。默认留空 = 用 Bark 自己的默认值。想穿透静音/勿扰时
    # 填 level=critical（需要 Bark 里先给这个 key 开权限），
    # 或者退一步 level=timeSensitive。
    bark_sound: str = ""
    bark_level: str = ""

    # 真推送（2026-12-05，见 docs/2026-12-05-真推送设计.md §2.6）：经无状态中继发 APNs /
    # PushKit，叫醒后台或被杀掉的 iPhone。要装了带推送的 App 版本、手机自己去中继登记过
    # 才会真的发；没有手机登记过时网关的行为和以前一样，只是多报一个 ``push_v1`` 能力。
    # 中继地址网关这边不配：handle 只在签发它的那个中继上能用，所以由手机报（App 构建时定）。
    #
    # false = 从不推送，也不报 push_v1。
    push_enabled: bool = True
    # 留空 = 手机报的任何 https 中继都认；填了（逗号分隔的主机名，或 主机:端口）就只认这几个。
    push_relay_allowed_hosts: str = ""
    # 设备表放哪。留空 = 仓库下的 data/push（data/ 整个在 .gitignore 里）。
    push_store_dir: str = ""
    # 一次中继请求的超时（秒）。
    push_timeout: float = 5.0
    # 一台手机多少天没连上来就把它的推送登记删掉。
    push_device_ttl_days: int = 30
    # 只给测试用：允许 http://127.0.0.1 这种回环地址的中继。
    push_allow_insecure_relay: bool = False

    # 下游 task-server
    task_server_url: str = "http://127.0.0.1:8091"

    # 通话录音（留空表示不录）
    recordings_dir: str = ""

    # 接通后先推多久静音再开口。用于预热 RTP 通路，避免开头被吃掉。
    answer_delay_seconds: float = 5.0

    # VAD 参数。默认值来自对真实电话录音的实测（scripts/check_vad.py）：
    # Silero 在 8kHz 窄带上概率整体偏低，底噪约 0.28，语音峰值 0.5-0.8，
    # 所以阈值定在 0.3 而不是通行的 0.5。真机调打断时可在这里微调。
    # 打断（barge-in）默认关闭。
    #
    # 手机听筒的声音会被自己的麦克风拾回来，VAD 分不清那是回声还是用户在说话。
    # 实测两通电话里所有「播放中检测到说话」全部是回声，无一真阳性 —— 每次都把
    # AI 自己的回复掐断，表现为"回复被截断"。
    #
    # 要真正开启它需要回声消除（AEC）或者拿出向信号做相关性判别，那是另一个
    # 量级的工程。在此之前，宁可不能打断，也不要每句话都被自己掐掉。
    barge_in_enabled: bool = False

    vad_start_threshold: float = 0.3
    vad_end_threshold: float = 0.2
    vad_start_windows: int = 2
    vad_min_silence_ms: int = 600
    # 持续通话里喂 VAD 之前最多放大多少 dB（自动增益，见 vad.InputLevel；2026-10-03）。
    # 只影响「像不像人声」的判断，送进 ASR 的音频不动。0 = 不做。
    vad_input_max_gain_db: float = 20.0

    # 安全边界
    allowed_caller_ids: str = ""
    voice_pin: str = ""

    log_level: str = "INFO"
    # 日志里记不记对话内容（2026-11-30，开源前）：听到的话、念的稿子、派的活、会话标题。
    # 默认不记，只记长度（`<hidden, 42 chars>`），见 :mod:`voice_gateway.logredact`。
    # 排查「识别错了 / 念错了」时临时打开（LOG_CONVERSATION=true），用完关掉。
    log_conversation: bool = False

    # ── 花费上限（2026-09-28，见 docs/2026-09-28-持续通话与花费门控.md）──
    # 按本地时区的自然日累计，<= 0 表示不设上限。依据见 .env.example。
    asr_daily_seconds_cap: float = 3600
    tts_daily_chars_cap: int = 20000
    # 单价，只用来估算金额给人看（控制台「今日 ≈ ¥…」）。
    asr_yuan_per_hour: float = 4.5
    tts_yuan_per_10k_chars: float = 5.0
    # 用量账本与 TTS 固定句缓存放哪。留空 = 仓库下的 data/usage、data/tts-cache
    # （data/ 整个在 .gitignore 里）。
    usage_dir: str = ""
    tts_cache_dir: str = ""

    # ── 持续通话的门控（Mac 上的 VAD 决定哪几秒送给火山）──
    # 开口前保留多少毫秒（别吞第一个字）、停顿多久算这句说完、
    # agent 念完之后再闭门多久（手机端播放有缓冲，回声会比服务端晚一点结束）。
    # 预录 300ms → 1000ms（2026-10-03）：VAD 晚认出人声时开头那几个字靠它补回来。
    # 门关着时它只在内存里滚动、不送 ASR；agent 说话 / 回声保护期的帧不进。
    # 停顿 800ms → 1500ms（2026-12-22）：说两三句的指令，句子之间喘口气就被当成说完、
    # 半句派出去。手机本机识别那头是同一个数（ClientUtteranceTracker.Config.hangover）。
    call_preroll_ms: int = 1000
    call_hangover_ms: int = 1500
    call_unmute_guard_ms: int = 600

    @property
    def volc_missing(self) -> list[str]:
        """火山凭据里哪几个是空的（环境变量名）。空列表 = 配齐了。只报名字，从不碰值。"""
        missing = []
        if not self.volc_app_id.strip():
            missing.append("VOLC_APP_ID")
        if not self.volc_access_token.strip():
            missing.append("VOLC_ACCESS_TOKEN")
        return missing

    @property
    def volc_configured(self) -> bool:
        """云端语音（火山）能不能用：两个都填了才算。只填一个当没配。"""
        return not self.volc_missing

    @property
    def allowed_callers(self) -> set[str]:
        return {c.strip() for c in self.allowed_caller_ids.split(",") if c.strip()}

    @property
    def recordings_path(self) -> Path | None:
        return Path(self.recordings_dir) if self.recordings_dir else None

    @property
    def usage_path(self) -> Path:
        return Path(self.usage_dir) if self.usage_dir else _repo_root() / "data" / "usage"

    @property
    def push_store_path(self) -> Path:
        """推送设备表文件（0600）。"""
        base = Path(self.push_store_dir) if self.push_store_dir else _repo_root() / "data" / "push"
        return base / "devices.json"

    @property
    def push_relay_hosts(self) -> list[str]:
        return [h.strip().lower() for h in self.push_relay_allowed_hosts.split(",") if h.strip()]

    @property
    def tts_cache_path(self) -> Path:
        return (
            Path(self.tts_cache_dir)
            if self.tts_cache_dir
            else _repo_root() / "data" / "tts-cache"
        )


settings = Settings()
