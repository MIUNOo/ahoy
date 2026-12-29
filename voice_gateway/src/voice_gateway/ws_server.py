# SPDX-License-Identifier: AGPL-3.0-only
"""原生 App 的 WebSocket 接入。

替代 SIP + AudioSocket 那条链路：App 与网关直连一条 WSS，音频与控制信令
同走一条连接。一条连接，两种帧：

- **二进制帧**：裸 PCM，8kHz / 16bit / mono。M1 沿用电话链路的 8k —— 16k
  升级和火山 ASR/TTS 的采样率参数纠缠在一起，留到 M2 一并做。上行只在按住
  按钮期间到达，下行是 TTS 音频。
- **文本帧**：JSON，``type`` 字段区分：

  =========  =====================================  ===================================
  方向       消息                                   语义
  =========  =====================================  ===================================
  C→S        ``hello {token, platform?, device_token?, device_id?, presence?, asr?, tts?, app?}`` 鉴权 + 报平台（ios/macos）+ ``device_token``（从没填过，不用）；``device_id`` = 每次安装一个的随机 id（``^[A-Za-z0-9-]{8,64}$``，2026-12-05 真推送，不合规当没带），``presence {fg, keep}`` 同下面那帧；``asr="client"`` = 想用手机本机识别（2026-10-20），网关认就回 ``asr_mode {mode: "client"}``；``tts="client"`` = 想用手机本机播报（2026-10-21），网关认就回 ``tts_mode {mode: "client"}``；``app {version, build, protocol}`` = App 自己是哪一版（2026-12-06，协议版本，见 :mod:`voice_gateway.protocol_version`；老 App 不带 = protocol 0，一律放行）
  C→S        ``talk_start`` / ``talk_end {reason?}`` 按住说话按钮按下 / 松开；``reason=forced`` = App 替用户松的手（切后台），这句丢弃不派活
  C→S        ``hotkey {key}``                        1/2/3/5/0 等热键，等价于电话按键
  C→S        ``session_open {session_id, after_seq, workdir?, provider?, model?, effort?}`` 绑定这条连接的当前 agent 会话；``session_id="new"`` 时 ``provider`` 是新会话钉哪家 AI 接口（2026-11-05，不带 = 默认那家），``model`` / ``effort`` 是选的模型和强度（2026-11-14，不带 = 那家的默认）
  C→S        ``projects_fetch {refresh?}``            要「选项目」的列表（2026-11-28，见 docs/2026-11-28-选项目.md），网关回 ``projects``；``project_favorite {id, on}`` 收藏 / 取消收藏；``project_access_request {id | path}`` 申请访问白名单之外的项目，回 ``project_access {state: pending}``，Mac 上处理后再推一帧最终结果。**没有任何帧能加白名单或批准申请**——那只能在 Mac 控制台上做
  S→C        ``projects {items, default_id}``         答 ``projects_fetch``：``items`` 每项 ``{id, name, path(~/…缩写), allowed, access, branch, last_used, sources, favorite, pinned}``
  S→C        ``project_access {request_id, id, state, message}`` 申请的进展 / 结果：state = pending / allowed_once / added / denied / expired；只发给发起申请的那条连接
  C→S        ``providers_fetch``                     问一句新建会话页能选哪几家 AI 接口（2026-11-05），网关回 ``providers``
  C→S        ``models_fetch {provider}``             问一句这家有哪些模型、每个有哪几档强度（2026-11-14），网关回 ``models``
  C→S        ``session_model {session_id, model?, effort?}`` 会话里换模型 / 强度（2026-11-14）：整份，空 = 回到默认；从下一句起生效。网关回 ``session_op {op: "model"}``
  C→S        ``session_close``                       退出会话页，解绑（连接不断）
  C→S        ``permission {request_id, decision}``   权限按钮：allow / deny / allow_always
  C→S        ``answer {request_id, choice}``         回答 agent 的多选提问
  C→S        ``report_accept {task_id, hold?}``      接听一条播报，在这条连接上念。``hold=true``（2026-12-29）= 念完我就挂，有别的在等就接着念、念完了告诉我（见 S→C ``report_call``）
  C→S        ``report_decline {task_id, ringing?}``  「稍后」，或者接了又挂。``ringing=true``（2026-12-29）= 响铃时按的「稍后」（做完 / 出错的那条不再响，手机自己留通知）；老 App 不带
  C→S        ``status``                             查这个网关进程此刻谁连着（Mac 控制台）
  C→S        ``call_start {greet?}`` / ``call_end``  进出持续通话（iOS「通话派活」，2026-09-28）
  C→S        ``mute {muted}``                        持续通话里临时静音 / 恢复（2026-10-13）：静音时 App 不送麦克风音频；网关丢掉门还开着的那半句（还按着按住打断的也丢）、清空 VAD 和预录缓冲；取消静音时不再清（2026-10-15）
  C→S        ``talk_interrupt``                      「按住打断」按下：停掉当前任务 + 停 TTS + 开始录音；松开照旧 ``talk_end``
  C→S        ``diff_fetch {diff_id, session_id?}``   取一次文件改动的完整 diff（「全屏查看」，2026-10-02）；session_id 缺省用这条连接绑着的会话
  C→S        ``session_pin {session_id}`` / ``session_unpin {session_id}`` 置顶 / 取消置顶（2026-10-05）
  C→S        ``session_archive {session_id, stop?}``  归档；``stop=true`` 先停掉会话里在跑 / 等批准 / 排队的活（2026-10-05）
  C→S        ``session_unarchive {session_id}``      取消归档（「撤销」和已归档页的「恢复」，2026-10-05）
  C→S        ``asr_mode {mode}``                     识别在哪做（2026-10-20）：``client`` = 手机本机识别（手机不送音频、改送下面两帧）、``server`` = 回到火山（手机本机识别出错时 App 自动切回来）。网关回一帧 ``asr_mode`` 确认
  C→S        ``utterance_start {utterance_id, ptt?}`` 本机识别：一句话开始。通话里 = 请网关开门，网关按半双工 / 接通中 / agent 在干活 / 等你 / 静音判，不许就回 ``utterance_drop``；``ptt=true`` = 跟在 ``talk_start`` / ``talk_interrupt`` 后面，只是把编号绑到按着的这一句
  C→S        ``transcript {utterance_id, text, final, latency?}`` 本机识别出的字：``final=false`` 是中间结果（只记日志），``final=true`` 是这一句的定稿兼结束；``latency {first_partial_ms, endpoint_to_final_ms, voice_to_final_ms}`` 是手机量的延迟
  C→S        ``tts_mode {mode}``                     播报在哪合成（2026-10-21）：``client`` = 手机本机（网关不调火山 TTS、不推音频，改发 ``say``）、``server`` = 回到火山（手机合成坏了 / 设置改了时 App 切回来）。网关回一帧 ``tts_mode`` 确认
  C→S        ``say_ack {speech_id, event, provider?, first_audio_ms?, played_ms?, cloud_chars?, fallback?, reason?}`` 手机本机播报的回执：``started`` 第一块音频出去了 / ``done`` 硬件播完了（网关以此判「念完」，半双工、回声保护期从这一刻算）/ ``aborted`` 手机自己停了 / ``failed`` 合成不出来
  C→S        ``image_upload {upload_id, session_id?, data, thumb, width, height}`` 发图片（2026-11-01）：挑完图立刻传，``data`` / ``thumb`` 是 base64 JPEG（原图长边 ≤1568、缩略图 ≤320），挂在会话上「待发」，下一句派活的话一起带走。网关回 ``image_ack``
  C→S        ``image_discard {session_id?, image_id}`` 托盘上点 ✕：删一张待发的
  C→S        ``image_fetch {session_id?, image_id, variant}`` 取一张图（``variant`` = ``thumb`` / ``full``），托盘、transcript 缩略图、点开看大图都走它
  C→S        ``set_language {lang}``                 换这条连接的语言（2026-11-28，``zh`` / ``en``）：之后网关说的话、意图规则、给 task-server 的请求头都跟着换。网关回 ``language``。``hello.lang`` 是同一个意思，连上时就定
  C→S        ``presence {fg, keep}``                 真推送（2026-12-05，需 ``push_v1``）：``fg`` = App 在前台，``keep`` = 进程在后台也一直活着（值守 / 通话中 / CallKit 在响）。后台且不保活、登记了推送的手机改走推送响铃
  C→S        ``push_register {relay, env, mode, alert_ok, handles, app?}`` 真推送登记（需 ``push_v1``，每次连上都发、幂等）：``relay`` = 中继地址（https），``env`` = sandbox / production，``mode`` = ring / notify / off，``alert_ok`` = 有没有通知权限，``handles`` = ``[{kind: "voip"|"alert", handle, secret}]``。整条替换这台设备（``hello.device_id``）的记录，回 ``push_state``
  C→S        ``push_unregister``                     撤销这台设备的推送登记（关了回拨 / 解除配对）
  C→S        ``ringing {task_id, ring_id}``          「这通铃我在响」：收到 WS ``report`` 时的回执，或被推送叫醒连上来之后。这一轮还在就补发 ``report``（推送叫醒的那条），已经结束了回 ``report_taken {reason: "stale"}``
  C→S        ``push_test {what}``                    设置页「发一条试试」：``what`` = ``notice``（``call`` 暂不支持）。回 ``push_test {what, ok, code?}``
  C→S        ``bye``                                 主动结束会话
  S→C        ``asr_partial {text}`` / ``asr_final``  实时字幕（只在火山识别时有；本机识别时字幕手机自己就有）
  S→C        ``capabilities {capabilities}``         握手后一帧：这个网关认哪些能力（2026-10-20，见 :data:`GATEWAY_CAPABILITIES`）。老 App 不认这一帧，忽略。2026-11-29 起还带 ``cloud_speech``（这台 Mac 配没配火山凭据）：``false`` 时网关这边听不了也说不了，只有手机本机识别 + 本机播报有声音；真用到时紧跟一帧 ``error {code: "cloud_speech_unavailable"}``（一条连接只发一次）。2026-12-06 起还带 ``server {version, build, protocol, min_client_protocol}``：网关是哪一版、协议几、最低认几（App 据此提示更新哪一边）
  S→C        ``language {lang, client_speech_required}`` 确认这条连接的语言（答 ``hello.lang`` 和 ``set_language``；老 App 没报过语言就不发）。``client_speech_required=true`` = 这门语言网关这边的火山识别 / 合成说不好，要用手机本机的（英文就是），没开的话紧跟一帧 ``error {code: "lang_needs_client_speech"}``
  S→C        ``asr_mode {mode}``                     确认这条连接的识别在哪做（``client`` / ``server``），答 ``hello.asr`` 和 C→S ``asr_mode``
  S→C        ``utterance_drop {utterance_id, reason}`` 本机识别：这一句网关不认 / 作废了（不在听、静音、挂断、切换识别方式），App 撤掉字幕、别再送它的字
  S→C        ``say_start {text}`` / ``say_end``      agent 回复的文字版，随 TTS 音频同步
  S→C        ``say_abort {reason, speech_id?}``      这句作废（说的事已经过去了）：已经缓冲的音频立刻清掉，紧接着 ``say_end``；手机本机播报时带 ``speech_id``，手机只停这一句（合成和播放一起停）
  S→C        ``tts_mode {mode}``                     确认这条连接的播报在哪合成（``client`` / ``server``），答 ``hello.tts`` 和 C→S ``tts_mode``
  S→C        ``say {speech_id, text, priority, kind, topic?, fixed}`` 手机本机播报（2026-10-21）：替掉这句的下行音频，夹在 ``say_start`` 和 ``say_end`` 之间。``priority`` / ``kind`` 是话筒那一档（5 confirm > 4 reply > 3 request > 2 report > 1 recall），``topic {task_id, status, kind}`` 是这句说的是哪件事，``fixed`` = 固定句（手机可以缓存云端合成的音频）
  S→C        ``session_list {sessions}``             握手后的会话列表快照（2026-10-05 起含已归档的，每行带 ``archived`` / ``pinned``，App 自己分开；2026-11-05 起每行带 ``provider`` / ``provider_name``，老 task-server 不带）
  S→C        ``providers {default, providers}``      答 ``providers_fetch``：``[{id, name, vision}]``，只有填好了 Key 的（Claude 永远在）。**没有 Key**。老 task-server = 空列表
  S→C        ``models {provider, default_model, source, effort, models}`` 答 ``models_fetch``（2026-11-14）：``models`` 每行 ``{id, name, efforts: [{id, label}], default_effort, vision?}``，``efforts`` 空 = 这个模型没有强度；``source`` = ``online`` / ``builtin`` / ``none``（老 task-server，空列表）。会话行（``session_list`` / ``session_event``）从此带 ``model / model_label / model_custom / effort / effort_label / effort_supported``
  S→C        ``session_event {session}``             单个会话的状态变化（全量推；置顶 / 归档 / 恢复也走它，所有设备一起变）
  S→C        ``session_op {op, session_id, ok, session?, message?}`` 答上面四个会话操作帧：``ok=false`` 带中文 ``message``，App 据此回滚乐观更新
  S→C        ``transcript {session_id, seq, event}`` 终端式逐条事件（只推当前会话）。文件改动是 ``kind=file_diff``（摘要 + 十几行预览）和 ``kind=change_summary``（一轮的净改动），完整 diff 按需走 ``diff_fetch``；agent 发给用户的图是 ``kind=agent_image``（``{images:[{id,width,height}], caption, name, origin}``，字节按需走 ``image_fetch``，通话里实时来一条念一句「发来一张图」）
  S→C        ``diff {diff_id, session_id, path, name, dir, change, added, removed, truncated, omitted_rows, notebook, rows}`` 答 ``diff_fetch``；``rows`` 每行 ``[kind, old_no, new_no, text]``。取不到时 ``diff {diff_id, error}``
  S→C        ``image_ack {upload_id, session_id, ok, image?, message?}`` 答 ``image_upload``：``ok=true`` 带 ``image {id, width, height}``；``ok=false`` 带中文 ``message``（满 4 张、不是图、太大、任务服务太旧）
  S→C        ``image_pending {session_id, images}``  这个会话此刻「待发」的图（``[{id, width, height}]``，整份）：绑定会话时一帧，之后每次变（传上来、✕、跟着话发出去，哪台设备干的都算）一帧。App 的托盘照它显示
  S→C        ``image {session_id, image_id, variant, width, height, data}`` 答 ``image_fetch``；取不到时 ``image {session_id, image_id, variant, error}``
  S→C        ``permission_request {...}``            agent 卡在一次要授权的调用上（全量推）
  S→C        ``task_event {task}``                   任务状态变化
  S→C        ``report {session_id, task_id, text, kind, ring_id?}`` 有播报要念，响铃。``ring_id``（2026-12-05）只发给报了 ``device_id`` 的连接：同一轮的 WS 铃和推送铃共用它，App 拿它去重
  S→C        ``report_call {task_id, now?}``         只发给接听时带了 ``hold`` 的（2026-12-29）：``task_id`` = 接起来的那条。带 ``now`` = 马上念 ``now`` 这条，念完先别挂；不带 = 都念完了，可以挂了
  S→C        ``report_taken {task_id, reason}``      别人接走了 / 超时 / 被拒，收铃（``reason=stale``：``ringing`` 来的时候这一轮已经结束了，``ended`` 是它怎么结束的）
  S→C        ``push_state {status, kinds, reason?}`` 真推送登记的状态（2026-12-05）：答 ``push_register``，以及连上时这台设备的记录不可用时发一次。``status`` = active / reregister（中继说某个 handle 失效了，去中继重新登记）/ disabled（网关关了推送）/ relay_refused（``reason`` = not_https / host_not_allowed）；``kinds`` = 网关手上还有的 handle 种类
  S→C        ``push_test {what, ok, code?}``         答 ``push_test``
  S→C        ``status {count, clients, usage, version, build}`` 状态快照，答上面那一帧（每行带 platform，报了 ``hello.app`` 的行还带 ``app {version, build, protocol}``；usage 是今日花费；``version`` / ``build`` 是这个网关进程的版本和构建号，2026-12-06）
  S→C        ``call_state {active, phase, auto_approve?, capabilities?}`` 持续通话状态：phase = connecting / listening / thinking / speaking / working / waiting；auto_approve = 自动批准开着没（查不到就不带）；capabilities = 这个网关认的通话能力（通话中才带，见 :data:`GATEWAY_CAPABILITIES`）
  S→C        ``auto_state {enabled}``               自动批准开关的真实值（2026-09-30）：连上时一帧、每次按 5 之后一帧、task-server 推 ``mode`` 事件（谁切的都算）时一帧。通话内外都有，App「自动」切换按钮照它显示
  S→C        ``error {message, code?}``              出错；``code=unauthorized`` 是 token 不对，紧接着关连接
             （``code=report_unspoken``：一条汇报重念几次都没念出来、放弃了，横幅告诉用户去看文字）
             （``code=client_too_old``，2026-12-06：``hello.app.protocol`` 低于网关认的最低版本，紧接着以 close code 4005 关、
             客户端别重试，去更新 App。没报 ``app`` 的老 App 永远不会收到）
             （``code=cloud_speech_unavailable``，2026-11-29：.env 里火山凭据空着（或只填了一个），而这条连接
             要用网关的识别 / 合成——送了音频、开了通话、要念一句。一条连接只发一次，按连接的语言和平台
             说清楚怎么办；文字、批准、汇报照常到，只是没声音。网关一条火山连接都不开）
  =========  =====================================  ===================================

``hello`` 还可以带 ``open_report {task_id, session_id?, hold?}``：Bark 通知点开、
URL scheme 冷启动那条路，等同于连上之后立刻 ``report_accept``。

**真推送（2026-12-05，见 docs/2026-12-05-真推送设计.md）**：网关报了 ``push_v1`` 能力（``PUSH_ENABLED``
默认开）App 才发 ``presence`` / ``push_register`` / ``push_unregister`` / ``ringing`` / ``push_test``。
没有手机登记过推送时网关的行为和以前一样（只是多报一个能力）。推给中继的请求只有 handle、枚举和
不透明的 id（task_id / ring_id / 配对指纹），没有标题、稿子、会话名。

``hello.platform``（2026-09-24）：``"ios"`` / ``"macos"``，存进 :class:`AppClient`，
``status`` 帧的每一行原样带出。Mac 控制台靠它回答「**手机**连上没」——
Mac app 自己也连着 127.0.0.1，不认平台就会把自己数成「1 个客户端」。
老客户端不带这个字段，那一行的 ``platform`` 就是 ``null``。

**握手失败的两种关法**（客户端据此决定要不要重试）：

- **token 不对** → 先回 ``error {code: "unauthorized", message}``，再以 close code
  :data:`CLOSE_UNAUTHORIZED`（4003）关。客户端看到二者之一就**停止自动重试**：
  同一个 token 重试多少次都是同一个结果。
- **App 太旧**（2026-12-06，``hello.app.protocol`` < ``MIN_CLIENT_PROTOCOL``，今天是 0，所以从不发生）
  → ``error {code: "client_too_old", message}`` + close code 4005
  （:data:`~voice_gateway.protocol_version.CLOSE_CLIENT_TOO_OLD`），同样**停止自动重试**。
  没报 ``app`` 的老 App（TestFlight 182/188、现在的 Mac App）一律放行。
- 其他握手失败（超时、首帧不是 hello、不是 JSON）→ ``error {message}``（不带
  ``code``）+ close code :data:`CLOSE_HANDSHAKE_FAILED`（4001），照常重试。

**持续通话（2026-09-28）**：同一条连接用 ``call_start`` / ``call_end`` 在
「按住说话」和「持续通话」之间切换。通话中 App 一直送麦克风音频，服务端用
silero-vad 当门（:mod:`voice_gateway.gate`）：有人声才开一条 ASR 请求（带
1 秒预录，2026-10-03 起；VAD 的输入先过自动增益），停顿 1500ms 收尾（2026-12-22 前是 800ms）；agent 说话时门关着（半双工）。**没人说话时
没有 ASR 请求存在**——这条性质和按住说话一样。``call_start.greet`` 缺省为
真：主动拨过来的先应一声「在呢，你说。」；接听回拨后转过来的传 false。
通话中的连接有播报时**不响铃、直接念**。``talk_start`` / ``talk_end`` 在通话
中被忽略。

**agent 干活时关语音，按住才能打断（2026-09-28 用户拍板）**：通话里门还看绑着
的 agent 会话的状态——任务在跑（``running``）门关着，Mac 不开 ASR、不花钱，
旁边的说话也不会被当成指令；空闲时开。这时 ``call_state.phase`` 是 ``working``。
**任务停下来等你（``waiting``：批准 / 选项 / 计划）门也关着**（2026-09-28 晚，
推翻了早些时候「等你时门打开、开口说批准」）：``phase`` 是 ``waiting``，决定只认
拨号键 1 / 2 / 5（``hotkey``）、屏幕上的权限按钮和自动模式；这条连接的
DialogRouter 也不再把说出口的话当成批准 / 否决（``voice_decisions=False``）。
念「要你批准」时末尾是「按 1 批准，按 2 拒绝，按 5 以后都自动批准。」
要插话发 ``talk_interrupt``（通话里、通话外都认）：服务端先
``POST /sessions/{id}/cancel`` 停掉当前任务（task-server 用 Agent SDK 的
``interrupt()`` 让模型停在当前这一步，会话保持可继续、不回拨），再停掉正在
播的 TTS，再像按住说话一样开一条 ASR 请求；松开照旧 ``talk_end``，说的话作为
新指令派进同一个会话。agent 闲着时收到它就只当按住说话。

``status.usage``：今日（本地自然日）用量与估算金额，见 :mod:`voice_gateway.usage`。
超了上限会拒绝新的付费调用，并回一帧中文的 ``error``（不念）。

**回拨（M6）**：任务有结果时，本进程的
:class:`~voice_gateway.announcer.AnnouncementDispatcher` 把 ``report`` 推给
所有能出声的连接（响铃），谁先 ``report_accept`` 谁播 —— 服务端在**那条
连接**上绑好会话、念完播报稿、再 ``POST /tasks/{id}/announced`` 销账。
"念完才销账"这套语义和电话回拨共用一份实现（``CallSession.report``）。

**命名**：task-server 的 Session 在这里一律叫 ``agent_session``。本模块里的
"session"（:class:`~voice_gateway.session.CallSession`）说的是一通电话，两者
不是一回事，混着写会让每一处 ``session_id`` 都要先猜是哪一种。

:class:`~voice_gateway.session.CallSession` 只认 :class:`~voice_gateway.transport.Transport`，
所以这里的活是四件：把 WS 帧翻译成 ``TransportEvent``（:class:`WsTransport`）、
把控制帧交给 :class:`AppClient`（会话绑定与权限按钮）、把 task-server 的 SSE
扇给所有连接（:class:`EventHub`）、再按 ``__main__`` 里那套把 ASR / TTS /
:class:`~voice_gateway.dialog.DialogRouter` 拼起来跑一次会话。

独立进程，联调不需要 Asterisk。日常由 launchd 托管
（``com.speech2agent.wsgateway``，装在 ``scripts/install-launchagents.sh`` 里，
启停走 ``scripts/gatewayctl.sh <start|stop|status> ws``）；手工起一份用
``python -m voice_gateway.ws_server``，但别和托管的实例同时开，两边抢 8092。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import structlog
import websockets
from websockets.asyncio.server import ServerConnection, serve

from .__main__ import DEFAULT_GREETING, configure_logging, install_stop_signals
from .announcer import AnnouncementDispatcher
from .asr import (
    ASR_HEALTH,
    AsrFatalError,
    AsrSession,
    Transcript,
    credentials_from_settings as asr_credentials,
)
from .config import settings
from .constants import BYTES_PER_FRAME
from .tts_cache import CALL_GREETING, CachedTts
from .usage import process_ledger
from .vad import VoiceActivityDetector
from .dialog import APP_DECISION_HELP, DialogRouter, decision_confirmation, render_announcement
from .gate import AGENT_WAITING
from .i18n import (
    LANG_EN,
    LANG_ZH,
    UNDECLARED_LANG,
    is_en,
    localize,
    localize_session,
    normalize_lang,
    t,
)
from . import keychain_secrets, servicelog
from .buildinfo import service_info
from .protocol_version import (
    CLOSE_CLIENT_TOO_OLD,
    ERROR_CODE_CLIENT_TOO_OLD,
    ClientApp,
    client_newer,
    client_too_old,
    parse_client_app,
    server_info,
)
from .logredact import said
from .push import (
    STATE_ACTIVE,
    STATE_DISABLED,
    STATE_REREGISTER,
    STATUS_INVALID,
    Presence,
    PushRinger,
    PushStore,
    RelayClient,
    auth_fingerprint,
    device_short,
    parse_presence,
    parse_register,
    relay_host,
    valid_device_id,
)
from .notifier import (
    BarkNotifier,
    ReportBroker,
    ReportCutByHangup,
    ReportSpeechFailed,
    ReportYielded,
    WsNotifier,
)
from .recall import KeyDesk, RecallBook, recall_book
from .registry import CallContext
from .session import (
    DECISION_STATUSES,
    REPORT_CUT,
    REPORT_YIELDED,
    CallSession,
    ReportTopic,
    Urgent,
)
from .speech_floor import SpeechPriority
from .speech_policy import report_category
from .taskclient import (
    AgentSession,
    PendingAnnouncement,
    ServerEvent,
    TaskClient,
    TaskServerError,
)
from .transport import (
    AsrMode,
    AudioIn,
    CallEnd,
    CallStart,
    ClientTranscript,
    DtmfIn,
    Mute,
    TalkEnd,
    TalkInterrupt,
    SayAck,
    TalkStart,
    TransportEvent,
    TtsMode,
    UtteranceStart,
)
from .tts import TTS_HEALTH, TtsClient, credentials_from_settings as tts_credentials

log = structlog.get_logger(__name__)

# 握手帧要在这么多秒内到，否则当作坏连接踢掉。
#
# 5 → 15 秒（2026-10-31，iroh 真机）：经 iroh 中继时，转接程序一拨通就连上
# 本机的网关，计时从这一刻开始；可手机的 HTTP 升级和 hello 还要在 400–1400ms
# 往返的境外中继上再走两三个来回，实测 5.8 秒才到，被 5 秒掐掉。15 秒和 App
# 的心跳超时对齐。
HANDSHAKE_TIMEOUT = 15.0

# websockets 的 keepalive（2026-10-19，远程连接不稳）。库默认 20 / 20：每 20 秒
# ping 一次、20 秒没 pong 就以 1011 关连接。手机不在家走 Tailscale DERP 中继时
# RTT 实测 330ms–1.3s、TCP 套 TCP，App 上行音频积压时 pong 又排在几秒音频后面——
# 持续通话就这么每 ~42 秒（20 秒间隔 + 20 秒超时 + 握手）被判死一次。间隔照旧
# 20 秒（真断了还是要认得出来），超时放宽到 30 秒；App 那头同时加了上行背压，
# pong 不再被音频堵住。显式写出来，免得哪天库改了默认值没人察觉。
WS_PING_INTERVAL = 20.0
WS_PING_TIMEOUT = 30.0

# 事件流断了之后隔多久重连。断线期间发生的事不会丢：重连时带 after=<seq>，
# 服务端把这中间的补齐（补不齐会先给一条 reset，见 EventHub._fanout）。
EVENT_RECONNECT_SECONDS = 2.0

# 走 AppClient 而不是 Transport 的控制帧。它们不是"通话里发生的事"，
# 和音频、按键不同路：会话绑定和权限按钮跟有没有在说话完全无关。
CONTROL_TYPES = frozenset(
    {
        "session_open",
        "session_close",
        "permission",
        "answer",
        "report_accept",
        "report_decline",
        # Mac 控制台每 3 秒一帧的状态查询（2026-09-16 起）。当初只在
        # `AppClient.handle_control` 里写了分支、忘了登记在这里，于是它一路
        # 掉进「未知的 WS 文本帧」——控制台从来没收到过回帧，今日花费也就
        # 一直是空的（2026-09-28 补上）。
        "status",
        # 「全屏查看」一次文件改动的完整 diff（2026-10-02）。
        "diff_fetch",
        # 红点「显示过就算读过」（2026-10-05）：这条连接正在前台看哪个会话；
        # 哪些汇报的文字已经显示在屏幕上了。
        "viewing",
        "reports_seen",
        # 会话置顶 / 归档 / 恢复（2026-10-05）。
        "session_pin",
        "session_unpin",
        "session_archive",
        "session_unarchive",
        # 发图片（2026-11-01）。
        "image_upload",
        "image_discard",
        "image_fetch",
        # 新建会话页能选哪几家 AI 接口（2026-11-05）。当初和 status 一样只在
        # `handle_control` 里写了分支、忘了登记在这里，手机和 Mac 发出去都掉进
        # 「未知的 WS 文本帧」，选择器从来没出来过（2026-11-08 补上）。
        "providers_fetch",
        # 选模型和强度（2026-11-14）。吸取上面两次的教训：handle_control 的分支和这里
        # 由 test_providers.py 的测试对账，漏一个就红。
        "models_fetch",
        "session_model",
        # 换语言（2026-11-28，英文支持）。
        "set_language",
        # 选项目（2026-11-28）：列表、收藏、申请访问。**没有**「批准 / 加白名单」帧——
        # 那些只能在 Mac 控制台上经本机接口做（test_project_access 盯着）。
        "projects_fetch",
        "project_favorite",
        "project_access_request",
        # 真推送（2026-12-05）：前后台、登记 / 撤销、响铃回执、设置页试推。
        "presence",
        "push_register",
        "push_unregister",
        "ringing",
        "push_test",
    }
)

# 走后台任务处理的控制帧（2026-11-01）：一张图几百 KB，转给 task-server、再把
# 原图回给 App 要几十毫秒，在读循环里 await 会让后面排着的音频帧等着。
BACKGROUND_CONTROL_TYPES = frozenset({"image_upload", "image_fetch"})

# WS 单帧上限（2026-11-01）。websockets 默认 1 MiB；发图片的那一帧是 base64 的
# 原图（≤3 MiB → ≤4 MiB 的 base64）加缩略图。App 那边会把原图压到 2 MiB 以内再传，
# 这里留到 6 MiB 的余量，超了库直接按 1009 关连接——所以 App 压不下来的图在本地
# 就拒掉，不会发上来。
WS_MAX_FRAME_BYTES = 6 * 1024 * 1024

# 会话操作帧 → 结果帧里的 ``op``（去掉 ``session_`` 前缀）。
SESSION_OPS = {
    "session_pin": "pin",
    "session_unpin": "unpin",
    "session_archive": "archive",
    "session_unarchive": "unarchive",
}


# 任务的终态。任务落到这里，它之前挂着的那条「要你批准」自然也过去了。
TERMINAL_TASK_STATUSES = frozenset({"done", "failed", "cancelled"})


class WsProtocolError(Exception):
    """收到不符合协议的帧。"""


class WsUnauthorized(WsProtocolError):
    """握手帧格式对，但 token 不对。和其他协议错误分开，是因为客户端对它
    的处理不同：这个**不该重试**（见模块文档「握手失败的两种关法」）。"""


class WsClientTooOld(WsProtocolError):
    """token 对，但 ``hello.app.protocol`` 低于 :data:`~voice_gateway.protocol_version.MIN_CLIENT_PROTOCOL`
    （2026-12-06）。和 4003 一样**不该重试**：同一个 App 重连多少次都是同一个结果，要去更新 App。
    没报 ``app`` 的老 App 永远不会走到这里。"""


# 握手失败的 close code。4000-4999 是 RFC 6455 留给应用自定义的段。
CLOSE_HANDSHAKE_FAILED = 4001
# 4003 对着 HTTP 403 取的号，好记。客户端的 `ConnectionFailure` 按它判「鉴权失败」。
CLOSE_UNAUTHORIZED = 4003
# 这个网关进程认的通话能力（2026-10-13），随通话中的 ``call_state`` 和 ``status``
# 帧带出去。和 task-server ``/health.capabilities`` 同一个用法：App 看它判断
# 「这个网关是不是老进程」。``mute``：认 ``mute {muted}`` 帧（静音时丢半句、清预录）。
# 老网关不带这个键——App 照样停发音频，只是没说完的那半句网关那边不知道要丢。
# ``client_asr``（2026-10-20）：认手机本机识别（``hello.asr`` / ``asr_mode`` /
# ``utterance_start`` / ``transcript``）。App 只在网关报了它、并且回了
# ``asr_mode {mode: "client"}`` 之后才停送音频；老网关照旧收音频、走火山。
# 握手后单独一帧 ``capabilities`` 也报一遍（按住说话不在通话里，没有 call_state）。
CLIENT_ASR = "client_asr"
# ``client_tts``（2026-10-21）：认手机本机播报（``hello.tts`` / ``tts_mode`` / ``say`` /
# ``say_ack``）。App 只在网关报了它、并且回了 ``tts_mode {mode: "client"}`` 之后才自己
# 合成；之前（和老网关）照旧收下行音频。
CLIENT_TTS = "client_tts"
# ``images``（2026-11-01）：认 ``image_upload`` / ``image_discard`` / ``image_fetch``，
# 会推 ``image_pending``。App 只在网关报了它时才显示「图片」按钮——老网关收到这些帧
# 只会记一行「未知的 WS 文本帧」，托盘永远等不到回音。
IMAGES = "images"
# ``lang_en``（2026-11-28）：认 ``hello.lang`` / ``set_language``，会回 ``language``；说英文、
# 认英文意图。App 只在网关报了它时才让用户选英文（老网关收到也不会坏，只是照旧说中文）。
LANG_EN_CAPABILITY = "lang_en"
# ``projects``（2026-11-28）：认 ``projects_fetch`` / ``project_favorite`` / ``project_access_request``、
# ``session_open.project_id``，会回 ``projects`` / ``project_access``。App 只在网关报了它时才显示项目选择器。
PROJECTS = "projects"
# ``push_v1``（2026-12-05）：认 ``hello.device_id`` / ``presence`` / ``push_register`` / ``push_unregister`` /
# ``ringing`` / ``push_test``，会发 ``push_state``、``report.ring_id``。App 只在网关报了它时才发这些帧。
# ``PUSH_ENABLED=false`` 时不报（见 :func:`gateway_capabilities`）。
PUSH_V1 = "push_v1"
GATEWAY_CAPABILITIES: tuple[str, ...] = (
    "mute", CLIENT_ASR, CLIENT_TTS, IMAGES, LANG_EN_CAPABILITY, PROJECTS, PUSH_V1,
)


def gateway_capabilities() -> list[str]:
    """这个进程此刻报的能力：:data:`GATEWAY_CAPABILITIES`，推送关着时去掉 ``push_v1``。"""
    if settings.push_enabled:
        return list(GATEWAY_CAPABILITIES)
    return [c for c in GATEWAY_CAPABILITIES if c != PUSH_V1]


def capabilities_fields(cloud_speech: bool) -> dict[str, object]:
    """握手后那帧 ``capabilities`` 的内容。

    - ``capabilities``：认哪些能力（:func:`gateway_capabilities`）；
    - ``cloud_speech``（2026-11-29）：这台 Mac 配没配火山凭据；
    - ``server``（2026-12-06）：``{version, build, protocol, min_client_protocol}``，App 据此判断两边差多少
      （见 :mod:`voice_gateway.protocol_version`）。老 App 不认这个键，忽略。
    """
    return {
        "capabilities": gateway_capabilities(),
        "cloud_speech": cloud_speech,
        "server": server_info(),
    }

# 英文需要手机本机语音时那帧 error 的 code（2026-11-28）。App 据此提示去开本机识别 / 播报。
ERROR_CODE_LANG_SPEECH = "lang_needs_client_speech"
# 云端语音（火山）没配、这条连接又要用到它时那帧 error 的 code（2026-11-29）。和上面那个同一个
# 路数：网关照常干活，这条只是提示；App 不认这个 code 也会把 message（已按连接的语言）显示成横幅。
ERROR_CODE_CLOUD_SPEECH = "cloud_speech_unavailable"
# 哪些语言网关这边的火山识别 / 合成说不好，要手机本机的（见 docs/2026-11-28-英文支持.md）。
CLIENT_SPEECH_LANGS = frozenset({LANG_EN})

# 鉴权失败那帧 error 的 code 字段。close code 在 URLSession 那边偶尔拿不到
# （连接被系统先一步收掉），所以帧里也带一份，客户端任一个看到都算数。
ERROR_CODE_UNAUTHORIZED = "unauthorized"
# 握手没走完（超时、半路断）那帧 error 的 code（2026-10-31）。这是连接这一层
# 的事，客户端照常重连就好，不该当成「服务端出故障」挂一条红横幅。
ERROR_CODE_HANDSHAKE = "handshake"


def _platform(raw: object) -> str | None:
    """``hello.platform``：只收短小写字母串，别的一律当没带。

    不做白名单（``ios`` / ``macos`` 之外将来可能有 ``watchos``），但也不能
    原样收任意字符串——它会进 status 帧、进日志。
    """
    if isinstance(raw, str) and 0 < len(raw) <= 16 and raw.isascii() and raw.isalpha():
        return raw.lower()
    return None


# 手机本机识别一句话的字数上限：一句话说两分钟也就几百字，再长就是坏帧。
MAX_CLIENT_TEXT = 2000


def _utterance_id(raw: object) -> str | None:
    """``utterance_id``：手机给的一句话的编号，短字符串。别的一律当没带。"""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    return raw[:64] or None


SAY_ACK_EVENTS = frozenset({"started", "done", "aborted", "failed"})


def _small_int(raw: object) -> int | None:
    """手机报上来的毫秒 / 字数：只收合理范围内的非负整数，别的当没带。"""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = int(raw)
    return value if 0 <= value <= 10_000_000 else None


def _short_text(raw: object, limit: int = 200) -> str | None:
    return raw.strip()[:limit] or None if isinstance(raw, str) else None


def _say_ack(msg: dict) -> SayAck | None:
    """``say_ack`` 帧 → :class:`~voice_gateway.transport.SayAck`（2026-10-21）。"""
    speech_id = _utterance_id(msg.get("speech_id"))
    event = msg.get("event")
    if speech_id is None or event not in SAY_ACK_EVENTS:
        return None
    provider = msg.get("provider")
    return SayAck(
        speech_id=speech_id,
        event=event,
        provider=provider if provider in ("system", "volcano") else None,
        first_audio_ms=_small_int(msg.get("first_audio_ms")),
        played_ms=_small_int(msg.get("played_ms")),
        cloud_chars=_small_int(msg.get("cloud_chars")) or 0,
        fallback=_short_text(msg.get("fallback")),
        reason=_short_text(msg.get("reason")),
    )


# 会话 id / 图片 id 会拼进 task-server 的 URL 路径，只收字母数字和 ``-_``（2026-11-01）。
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _image_failure(exc: TaskServerError, fallback: str) -> str:
    """task-server 的失败 → 给 App 的一句中文（2026-11-01）。

    409 / 422 的 ``detail`` 本来就是中文（「一次最多带 4 张图」「图片太大了」），
    原样给；FastAPI 自己的 404「Not Found」= 老 task-server 没有图片接口。
    """
    status = exc.status_code
    text = str(exc)
    if status in (409, 422):
        try:
            detail = json.loads(text.split("：", 1)[1]).get("detail")
        except (IndexError, ValueError, AttributeError):
            detail = None
        if isinstance(detail, str) and detail:
            return detail
    if status == 404:
        if '"Not Found"' in text:
            return "Mac 上的任务服务版本旧，不认图片：在 Mac 控制台重启一下任务服务"
        return "这张图（或这个会话）已经不在了"
    if status is None:
        return "Mac 上的任务服务没响应，稍后再试"
    return fallback


def _task_server_detail(exc: TaskServerError) -> str | None:
    """task-server 4xx 回的 ``detail``（中文）。拿不到就是 None。"""
    body = getattr(exc, "body", None)
    if isinstance(body, dict) and isinstance(body.get("detail"), str) and body["detail"]:
        return body["detail"]
    try:
        detail = json.loads(str(exc).split("：", 1)[1]).get("detail")
    except (IndexError, ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) and detail else None


_PROVIDER_ID = re.compile(r"^[a-z0-9_-]{1,32}$")


def _provider_id(raw: object) -> str | None:
    """``session_open.provider``：短小写 id，别的一律当没带（它会进日志、进 HTTP 请求体）。"""
    if isinstance(raw, str) and _PROVIDER_ID.match(raw.strip()):
        return raw.strip()
    return None


# 模型名（2026-11-14）：和 task-server 的 providers._MODEL_RE 同一套字符。它进日志、进请求体。
_MODEL_NAME = re.compile(r"^[A-Za-z0-9._\-/:~\[\]@]{1,128}$")
_EFFORT_NAME = re.compile(r"^[a-z]{1,16}$")


_PROJECT_ID = re.compile(r"^p_[0-9a-f]{16}$")


def _project_id(raw: object) -> str | None:
    """``project_id`` / ``id``：只认服务端发的那种 ``p_<16 位十六进制>``，别的当没带
    （它会进 URL 路径和日志）。"""
    if isinstance(raw, str) and _PROJECT_ID.match(raw.strip()):
        return raw.strip()
    return None


def _model_name(raw: object) -> str | None:
    if isinstance(raw, str) and _MODEL_NAME.match(raw.strip()):
        return raw.strip()
    return None


def _effort_name(raw: object) -> str | None:
    if isinstance(raw, str) and _EFFORT_NAME.match(raw.strip().lower()):
        return raw.strip().lower()
    return None


def _text_frame(type_: str, **fields: object) -> str:
    return json.dumps({"type": type_, **fields}, ensure_ascii=False)


def _open_report_task(raw: object) -> str | None:
    """``hello.open_report`` 里的 task_id。

    两种形状都认：``{"task_id": "t-1"}``（协议里写的那个）和裸字符串
    ``"t-1"``（手搓一个 hello 联调时最顺手的写法）。宽容的代价是几行，
    严格的代价是"冷启动进去了却什么都没念"，而那一刻用户在手机上，
    看不到任何日志。
    """
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, dict):
        task_id = raw.get("task_id")
        return task_id.strip() or None if isinstance(task_id, str) else None
    return None


def _open_report_hold(raw: object) -> bool:
    return isinstance(raw, dict) and raw.get("hold") is True


class WsConnection:
    """一路 App 通话的 WebSocket 连接：握手、收发、关闭。

    只管协议编解码与连接读写，语音处理全在 session.py。对应
    :class:`~voice_gateway.audiosocket.AudioSocketConnection` 在 SIP 链路里的角色。
    """

    def __init__(self, ws: ServerConnection) -> None:
        self._ws = ws
        self._closed = False
        # hello 帧带上来的 device_token。两个平台从来都没填过（真推送用的是下面的
        # device_id + 中继 handle，见 push.py），只是存着、当主叫号码的占位。
        self.device_token: str | None = None
        # hello.device_id（2026-12-05）：每次安装一个的随机 id，真推送按它认设备。老 App 没有。
        self.device_id: str | None = None
        # hello.presence {fg, keep}（2026-12-05）。None = 没报（老 App），当前台。
        self.presence: Presence | None = None
        # 冷启动直达：Bark 通知或 URL scheme 唤起 App 时，hello 会带上
        # 「我是来听这条播报的」。等同一次 report_accept，见 run_session。
        self.open_report: str | None = None
        self.open_report_hold = False
        # hello.platform：ios / macos / None（老客户端）。
        self.platform: str | None = None
        # hello.asr == "client"：App 想用手机本机识别（2026-10-20）。
        self.client_asr = False
        # hello.tts == "client"：App 想用手机本机播报（2026-10-21）。
        self.client_tts = False
        # 这条连接的语言（2026-11-28）：hello.lang / set_language。没报 = 中文。
        self.lang = LANG_ZH
        # hello 里有没有 lang 这个字段：有才回 ``language`` 帧（老 App 一帧都不多收）。
        self.lang_declared = False
        # hello.app {version, build, protocol}（2026-12-06，协议版本）。None = 没报（老 App，protocol 0）。
        self.app: ClientApp | None = None

    @property
    def peer(self) -> str:
        addr = self._ws.remote_address
        return f"{addr[0]}:{addr[1]}" if addr else "unknown"

    def handshake_error_text(self, exc: Exception) -> str:
        """握手没过时回给对面的那句话。报过语言的照它说；还没报的说 ``UNDECLARED_LANG``。"""
        lang = self.lang if self.lang_declared else UNDECLARED_LANG
        text = str(exc)
        if text.startswith("期待 hello 帧"):
            return t("handshake_not_hello", lang, type=text.rsplit(" ", 1)[-1])
        return localize(text, lang)

    async def handshake(
        self, expected_token: str, *, timeout: float = HANDSHAKE_TIMEOUT
    ) -> None:
        """等第一帧，必须是 ``hello`` 且 token 对得上。

        ``expected_token`` 为空表示不校验（仅限本机联调）。校验失败抛
        :class:`WsProtocolError`，调用方负责回一帧 ``error`` 再关连接 ——
        对应 SIP 链路里的主叫白名单。
        """
        try:
            raw = await asyncio.wait_for(self._ws.recv(), timeout)
        except TimeoutError as exc:
            raise WsProtocolError("握手超时") from exc
        except websockets.ConnectionClosed as exc:
            raise WsProtocolError("握手期间连接被关闭") from exc

        if not isinstance(raw, str):
            raise WsProtocolError("握手帧必须是文本")
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            raise WsProtocolError("握手帧不是合法 JSON") from exc
        if not isinstance(msg, dict) or msg.get("type") != "hello":
            raise WsProtocolError(f"期待 hello 帧，收到 {msg.get('type')!r}")
        # 语言先记下（2026-12-12）：token 不对时回的那句 error 也要说对面的话。它只决定那一句
        # 用哪门语言，不透露任何东西。
        if "lang" in msg:
            self.lang = normalize_lang(msg.get("lang"))
            self.lang_declared = True
        if expected_token and msg.get("token") != expected_token:
            raise WsUnauthorized("token 不匹配")

        token = msg.get("device_token")
        self.device_token = token if isinstance(token, str) and token else None
        self.open_report = _open_report_task(msg.get("open_report"))
        self.open_report_hold = _open_report_hold(msg.get("open_report"))
        self.platform = _platform(msg.get("platform"))
        self.device_id = valid_device_id(msg.get("device_id"))
        self.presence = parse_presence(msg.get("presence"))
        self.client_asr = msg.get("asr") == "client"
        self.client_tts = msg.get("tts") == "client"
        self.app = parse_client_app(msg.get("app"))
        # 放在 token 校验之后：没过鉴权的人不该知道这个网关认哪一版协议。
        if client_too_old(self.app):
            raise WsClientTooOld("App 的协议版本太旧")

    async def messages(self) -> AsyncIterator[str | bytes]:
        """迭代握手之后的所有帧，直到对端关闭连接。"""
        try:
            async for raw in self._ws:
                yield raw
        except websockets.ConnectionClosed:
            return

    async def send_frame(self, pcm_frame: bytes) -> None:
        """发一个音频帧。连接已断则静默丢弃 —— 播放器逐帧推，不该因为对端
        先挂了就抛一串异常。"""
        if self._closed:
            return
        try:
            await self._ws.send(pcm_frame)
        except websockets.ConnectionClosed:
            self._closed = True

    async def confirm_alive(self, timeout: float) -> bool:
        """对端真的还在、之前发的都收到了吗：发一个 ping，等 pong（排在前面那些帧后面）。

        连接半死不活时（手机换了网），发送照样成功，要几十秒后保活超时才知道断了。"""
        if self._closed:
            return False
        try:
            pong = await self._ws.ping()
            await asyncio.wait_for(pong, timeout)
        except (TimeoutError, websockets.ConnectionClosed, OSError):
            return False
        return True

    async def send_text(self, type_: str, **fields: object) -> None:
        if self._closed:
            return
        message = fields.get("message")
        if isinstance(message, str):
            # 横幅 / 会话操作 / 图片回执里网关自己的中文固定句按连接的语言换（2026-11-28）。
            # 中文连接在 macOS 上不碰，帧和以前逐字节一样（Windows 上把「Mac」换成「电脑」）。
            fields["message"] = localize(message, self.lang)
        if is_en(self.lang):
            # 会话那一行里给人看的字（接口名、强度名）存的是中文，英文连接在这里换（2026-12-12）。
            if "session" in fields:
                fields["session"] = localize_session(fields["session"], self.lang)
            if isinstance(fields.get("sessions"), list):
                fields["sessions"] = [localize_session(row, self.lang) for row in fields["sessions"]]
        try:
            await self._ws.send(_text_frame(type_, **fields))
        except websockets.ConnectionClosed:
            self._closed = True

    async def hangup(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(websockets.WebSocketException, OSError):
            await self._ws.close()


class WsTransport:
    """把 :class:`WsConnection` 适配成 session 面对的
    :class:`~voice_gateway.transport.Transport`。"""

    def __init__(self, conn: WsConnection, on_control=None) -> None:
        self._conn = conn
        # 会话绑定和权限按钮这类控制帧交给它。走同一个读循环而不是另开一个
        # 读者：一条 WS 只能有一个人在 recv，两个读者会互相抢帧。
        self._on_control = on_control
        # 二进制帧可能不是 20ms 对齐的。攒着，只吐整帧给 session ——
        # VAD 和 AudioSocket 路径一样期望 320 字节一帧。
        self._pcm = bytearray()
        # 后台跑着的图片控制帧（留个引用，免得任务被垃圾回收掉）。
        self._background: set[asyncio.Task] = set()

    async def events(self) -> AsyncIterator[TransportEvent]:
        async for raw in self._conn.messages():
            if isinstance(raw, bytes):
                self._pcm.extend(raw)
                while len(self._pcm) >= BYTES_PER_FRAME:
                    yield AudioIn(bytes(self._pcm[:BYTES_PER_FRAME]))
                    del self._pcm[:BYTES_PER_FRAME]
                continue

            try:
                msg = json.loads(raw)
            except ValueError:
                # 大帧多半是图片（base64），一个字都不进日志（2026-11-01），只记长度。
                log.warning("WS 文本帧不是合法 JSON", raw=said(raw, 120) if len(raw) <= 2000 else None, length=len(raw))
                continue
            if not isinstance(msg, dict):
                log.warning("WS 文本帧不是对象", raw=said(raw, 120))
                continue

            kind = msg.get("type")
            if kind == "talk_start":
                yield TalkStart()
            elif kind == "talk_end":
                # 松手：把攒着的尾巴补齐一帧吐出去，别把最后几毫秒吞掉。
                if self._pcm:
                    tail = bytes(self._pcm) + b"\x00" * (
                        BYTES_PER_FRAME - len(self._pcm)
                    )
                    self._pcm.clear()
                    yield AudioIn(tail)
                # reason=forced：App 替用户松的手（切后台 / 上滑退出），这句丢掉
                # （2026-10-01）。老 App 不带 reason，照常当松手。
                yield TalkEnd(discard=msg.get("reason") == "forced")
            elif kind == "talk_interrupt":
                yield TalkInterrupt()
            elif kind == "call_start":
                greet = msg.get("greet", True)
                yield CallStart(greet=greet is not False)
            elif kind == "call_end":
                yield CallEnd()
            elif kind == "mute":
                # 持续通话里的临时静音（2026-10-13）。只认真正的 true / false，
                # 别把 "false" 这种字符串当成真。
                muted = msg.get("muted")
                if isinstance(muted, bool):
                    yield Mute(muted=muted)
                else:
                    log.warning("mute 帧的 muted 不是布尔值，忽略", muted=str(muted)[:20])
            elif kind == "asr_mode":
                mode = msg.get("mode")
                if mode in ("client", "server"):
                    yield AsrMode(client=mode == "client")
                else:
                    log.warning("asr_mode 帧的 mode 不认识，忽略", mode=str(mode)[:20])
            elif kind == "utterance_start":
                uid = _utterance_id(msg.get("utterance_id"))
                if uid is None:
                    log.warning("utterance_start 没带 utterance_id，忽略")
                else:
                    yield UtteranceStart(utterance_id=uid, ptt=msg.get("ptt") is True)
            elif kind == "transcript":
                uid = _utterance_id(msg.get("utterance_id"))
                text = msg.get("text")
                final = msg.get("final")
                if uid is None or not isinstance(text, str) or not isinstance(final, bool):
                    log.warning("transcript 帧缺字段，忽略", utterance_id=str(uid)[:40])
                else:
                    latency = msg.get("latency")
                    yield ClientTranscript(
                        utterance_id=uid,
                        text=text[:MAX_CLIENT_TEXT],
                        final=final,
                        latency=latency if isinstance(latency, dict) else None,
                    )
            elif kind == "tts_mode":
                mode = msg.get("mode")
                if mode in ("client", "server"):
                    yield TtsMode(client=mode == "client")
                else:
                    log.warning("tts_mode 帧的 mode 不认识，忽略", mode=str(mode)[:20])
            elif kind == "say_ack":
                ack = _say_ack(msg)
                if ack is None:
                    log.warning("say_ack 帧缺字段，忽略", speech_id=str(msg.get("speech_id"))[:40])
                else:
                    yield ack
            elif kind == "hotkey":
                key = str(msg.get("key", "")).strip()
                if key:
                    yield DtmfIn(key)
                else:
                    log.warning("hotkey 帧没带 key")
            elif kind in CONTROL_TYPES:
                if self._on_control is None:
                    log.warning("这条连接没接控制面，丢弃控制帧", type=kind)
                    continue
                # 控制帧不产生 TransportEvent：它们和"通话里发生了什么"无关。
                if kind in BACKGROUND_CONTROL_TYPES:
                    # 图片帧（2026-11-01）放后台跑，读循环接着收音频。
                    job = asyncio.create_task(self._on_control(msg), name=f"ws-{kind}")
                    self._background.add(job)
                    job.add_done_callback(self._background.discard)
                    continue
                await self._on_control(msg)
            elif kind == "bye":
                log.info("App 主动结束会话")
                return
            elif kind == "hello":
                log.warning("握手之后又来一帧 hello，忽略")
            else:
                log.warning("未知的 WS 文本帧", type=kind)

    async def send_frame(self, pcm_frame: bytes) -> None:
        await self._conn.send_frame(pcm_frame)

    async def confirm_alive(self, timeout: float) -> bool:
        return await self._conn.confirm_alive(timeout)

    async def hangup(self) -> None:
        await self._conn.hangup()


def _log_replay_failure(task: asyncio.Task) -> None:
    """后台补历史的任务收尾：被掐掉是常态，别的异常记一行（没人 await 它）。"""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("后台补 transcript 失败", error=str(exc))


class AppClient:
    """一条 App 连接的控制面：绑哪个 agent 会话、收哪些事件、按钮打回哪里。

    和 :class:`WsConnection` 分工明确：那个只管帧的收发，这个管协议语义。
    分开是为了能单测——控制面的每一条规则（只收当前会话的 transcript、
    session_event 全量推、按钮打到 request_id）都不需要 ASR/TTS 就能验。

    **只收当前会话的 transcript，但 session_event 和 permission_request 全量推。**
    终端页一次只看一个会话，混进别的会话的行就是串台；而列表页要看所有会话的
    状态和红点，漏推等于用户在列表上看不到"另一个会话在等你批准"。
    """

    def __init__(
        self,
        conn: WsConnection,
        tasks: TaskClient,
        broker: ReportBroker | None = None,
        hub: EventHub | None = None,
        push: PushRinger | None = None,
    ) -> None:
        self._conn = conn
        self._tasks = tasks
        # 真推送（2026-12-05）。不传就用进程里那一个（推送关着时是 None），用到时才取。
        self._push = push
        # 扇出中心。**只为了答 status 帧**（"这个网关上还有谁连着"）——
        # 那个问题只有 hub 答得出来，它才是持有全部连接的那一个。留成可选是
        # 为了单测能不起 hub 就造一个 AppClient；没有 hub 时 status 只报自己。
        self._hub = hub
        # 连接的对端地址和建立时刻，给 Mac 控制台的 status 帧用。
        #
        # **在这里存一份，不是每次现取**：`WsConnection.peer` 读的是
        # `ServerConnection.remote_address`，连接一关就可能拿不到了；而
        # status 帧问的恰恰是"谁连着、连了多久"，值在连接建立那一刻就定了。
        # 时钟用 monotonic：算的是时长，系统时间被改（NTP 校准、用户手调）
        # 不该让一条连着的连接显示成"连了 -3 小时"。
        self.peer = conn.peer
        self.platform = conn.platform
        # hello.app（2026-12-06）：报了的连接在 status 行里带出来，Mac 控制台据此标「App 较旧」。
        self.app: ClientApp | None = getattr(conn, "app", None)
        # 真推送（2026-12-05）：哪台设备、在不在前台。getattr：单测里的假连接没有这两个。
        self.device_id: str | None = getattr(conn, "device_id", None)
        self.presence: Presence | None = getattr(conn, "presence", None)
        # 正在这条连接上念的那条汇报；手机接了又挂掉的是哪一条（2026-12-29）。
        self._playing_report: str | None = None
        self._abandoned_report: str | None = None
        # 「汇报电话」（2026-12-29）：手机接听时带了 ``hold``，念完一条不挂、等网关说念完了。
        # 值是接起来的那一条；这期间 ``in_call`` 为真，分发器把在等的接着念给它。
        self._report_call: str | None = None
        # 这条连接正在自己取一条来念（不经分发器）。
        self.fetching_report = False
        # 开念一条「要你批准」（run_session 接上：按键对准它）。
        self.on_request_read: Callable[[str], None] | None = None
        # push_test 的节流：上一次的时刻（monotonic）。
        self._last_push_test = 0.0
        # 这条连接发起的访问申请 id（选项目，2026-11-28）：结果只推给发起的那条连接。
        self._access_requests: set[str] = set()
        self.connected_at = time.monotonic()
        # 响铃与接听的会合点。默认拿进程内那一个 —— 分发器推的就是它。
        self._broker = broker if broker is not None else report_broker()
        # 念播报稿的入口，run_session 起好语音链路之后接上（CallSession.report）。
        # 没接上之前这条连接不参与响铃：用户接了却听不到声音，比没响还糟。
        self.on_report: Callable[[str, Callable], Awaitable[None]] | None = None
        # 这条连接此刻是不是在持续通话里（run_session 接到 CallSession 上）。
        # 在的话有播报就直接念，不响铃——用户就在电话上。
        self.call_probe: Callable[[], bool] | None = None
        self.agent_session_id: str | None = None
        # 这条连接此刻正在**前台**看哪个会话（App 发 ``viewing`` 帧，2026-10-05）。
        # 和 agent_session_id 不是一回事：会话页开着但 App 切到后台 / 锁屏了，
        # 绑定还在（回来要补齐），人却没在看。分发器看它决定汇报要不要响铃。
        self.viewing_session_id: str | None = None
        # 绑着的那个 agent 会话此刻的状态（idle / running / waiting）。持续通话
        # 的门和「按住打断」都看它（2026-09-28）。绑定时取一次，之后跟着
        # session 事件走；解绑清空。
        self.agent_status: str | None = None
        # 上面那个值变了（run_session 接到 CallSession.agent_state_changed，
        # 状态栏跟着变）。
        self.on_agent_status: Callable[[], Awaitable[None]] | None = None
        # 绑定变化时通知外面（run_session 用它把 DialogRouter 也对准同一个
        # 会话）。控制面和对话路由是两个对象，不接这根线的话，App 明明
        # session_open 到了 A，说出口的话却派到了别的会话里。
        #
        # **只在用户自己 session_open 进来时触发**——这是"问候语该不该念"
        # 那根线（见 run_session 的 bound()）。report_accept / open_report
        # 顶起来的绑定走 on_report_bind，不动这一个：接了一条播报却先被问候
        # 语抢走音频通道，用户听到的第一句话会是「你好，我在」而不是播报稿，
        # 两句抢着念也可能叠在一起谁都听不清。
        self.on_bind: Callable[[str], None] | None = None
        # 播报接听触发的绑定：只用来把 DialogRouter 对准这条播报所属的会话，
        # 不该牵动问候语（理由见 on_bind 的注释）。
        self.on_report_bind: Callable[[str], None] | None = None
        # session_close 触发——问候「你好，我在」是"进了一个会话"该有的
        # 反馈，不是"这条连接还活着"的证明。用户退出会话页再进下一个，还是
        # 该听到这句话；不解绑的话 bound() 只会在这条连接的生命周期里问候
        # 一次，App 反复进出同一条 WS 连接的不同会话就成了"只有第一次有人
        # 应声"。
        self.on_unbind: Callable[[], None] | None = None
        # 已经发给 App 的最大 transcript seq。断线重连、事件流 reset 之后
        # 都从它往下补。
        self.last_seq = 0
        # 进会话页补历史放后台（2026-12-22，run_session 打开）。补一段长 transcript 要一阵
        # （手机收得慢时一帧一帧堵在发送上），以前读循环就卡在这里：这期间手机发来的
        # ``session_close`` / 下一次 ``session_open`` 读不到，用户早退出去了、甚至已经
        # 进了下一个会话，网关还在给上一次补历史、念上一次的问候。现在绑定当场办完，
        # 历史在后台补，下一次绑定 / 解绑把没补完的那段掐掉。默认关着：直接调
        # ``bind`` / ``handle_control`` 的地方照旧等补完才返回。
        self.replay_in_background = False
        self._replay: asyncio.Task | None = None
        # ── 过时的播报要撤回（2026-09-29）──────────────────
        # 登记 / 撤回播报的那一头（run_session 接 CallSession）。没接上时
        # 「要你批准」照老样子念完。
        self.report_tracker: CallSession | None = None
        # 看到一个决定：(task_id, session_id, kind, local)。kind：allow / deny /
        # allow_always / choice / auto / cancel，None = 只知道那条请求不在等了。
        # local = 这条连接自己做的（按钮 / 拨号键），那样才可能要直接念确认。
        self.on_decision: Callable[[str | None, str | None, str | None, bool], Awaitable[None]] | None = None
        # 有一条汇报马上要念（task 事件先到了）：通话里先别开门、别闪「在听」。
        self.on_report_expected: Callable[[str], Awaitable[None]] | None = None
        # ── 按 3 进度 / 按 0 重听（2026-10-01 第九轮）──────────
        # 念汇报 / 请求时把它记成这个会话的「上一条」（重听用、音频念完留着）。
        self.recall: KeyDesk | None = None
        # 任务换了状态 (task_id, status)：按 3 念着的进度说的要是它，就撤回。
        self.on_task_status: Callable[[str, str], None] | None = None
        # agent 发来了 N 张图、而且在通话里（2026-11-01）：run_session 接上「念一句提示」。
        self.on_agent_image: Callable[[int], None] | None = None
        # 换语言（2026-11-28）：run_session 接上，把路由、会话、TaskClient 一起换、再回帧。
        self.on_language: Callable[[str], Awaitable[None]] | None = None

    # ── 下行 ────────────────────────────────────────────

    async def send_session_list(self) -> None:
        """握手之后的第一帧：会话列表快照。App 首页那一屏。"""
        try:
            # 带上已归档的：App 的「已归档的会话」页靠它（2026-10-05）。老 App 本来就
            # 把 archived 的滤掉，多给不出错。
            sessions = await self._tasks.list_agent_sessions(include_archived=True)
        except TaskServerError as exc:
            log.warning("拉会话列表失败", error=str(exc))
            await self._conn.send_text("error", message=t("session_list_failed", self.lang, error=exc))
            return
        await self._conn.send_text(
            "session_list", sessions=[s.as_dict() for s in sessions]
        )

    def snapshot(self, now: float | None = None) -> dict:
        """这条连接在 status 帧里长什么样。

        `peer` 是 ``IP:port``，**不是设备名**——目前没有任何字段能给出
        「你的 iPhone」这种人话标签（``hello`` 里只有不可读的 ``device_token``）。
        补一个 ``device_name`` 是另一件事，见
        ``docs/2026-09-16-Mac控制台方案.md`` 的「已知缺口」。
        """
        now = time.monotonic() if now is None else now
        row = {
            "peer": self.peer,
            # ios / macos / None。控制台据此认出哪条是手机（Mac app 自己不算）。
            "platform": self.platform,
            "agent_session_id": self.agent_session_id,
            # 取整到秒，且不让它为负：控制台显示的是"连了多久"，
            # 亚秒精度没人看，负数只会让人以为读错了。
            "connected_seconds": max(0, int(now - self.connected_at)),
        }
        if self.device_id:
            # 真推送（2026-12-05）：报了 device_id 的新 App 才多这两个键（老连接一行不变）。
            # device_id 只给前 8 位；push = 这台设备此刻能不能被推送叫醒。
            push = self.push_service
            row["device_id"] = device_short(self.device_id)
            row["push"] = bool(push is not None and push.device_ready(self.device_id))
        if self.app is not None:
            # 协议版本（2026-12-06）：报了 hello.app 的新 App 才多这个键（老连接一行不变）。
            row["app"] = self.app.as_dict()
        return row

    async def send_status(self) -> None:
        """答一帧 ``status``：这个网关进程上此刻谁连着（Mac 控制台，2026-09-16）。

        **为什么这个问题非得问服务端**：App 自己那条 WS 的状态只回答得了
        「我连上了没」，回答不了「有没有别的设备也连着」——`EventHub._clients`
        是纯进程内部状态，除了这条帧没有第二条路把它拿出来。
        """
        if self._hub is not None:
            await self._conn.send_text("status", **self._hub.snapshot(), **gateway_health())
            return
        # 没接 hub（单测，或将来某个不走 run_session 的调用方）：至少如实
        # 报自己这一条，别回一个空列表——那会让控制台显示"没有客户端连着"，
        # 而问这句话的人自己就连着。
        await self._conn.send_text(
            "status", count=1, clients=[self.snapshot()], **gateway_health()
        )

    async def send_auto_state(self) -> bool | None:
        """答一帧 ``auto_state {enabled}``：自动批准此刻开没开（2026-09-30）。

        以前这个值只在 ``call_state`` 里顺带报，通话外 App 根本拿不到——会话页
        那个标记于是「有时显示有时不显示」。现在连上时、每次按 5 之后都现问
        task-server 一次；问不到（老 task-server、连不上）就不发，App 按「不知道」
        显示，不编一个值。返回问到的值（没问到是 None）。
        """
        try:
            enabled = bool(await self._tasks.auto_enabled())
        except Exception as exc:  # noqa: BLE001 —— 问不到就不报，哪种错都一样
            log.debug("查不到自动批准开关，这次不发 auto_state", error=str(exc))
            return None
        await self._conn.send_text("auto_state", enabled=enabled)
        return enabled

    async def send_pending_permissions(self) -> None:
        """把此刻还挂着的权限请求补给刚连上来的这个 App。

        权限请求只在发生的那一刻推一次。App 是后连上来的（或者刚重连），
        那一刻它不在，于是屏幕上一个按钮都没有——而模型正阻塞在那次调用上
        等人，谁也不会再问一遍。补这一发是"按钮必达"在断线场景下的兜底。
        """
        try:
            requests = await self._tasks.pending_permissions()
        except TaskServerError as exc:
            log.warning("拉挂着的权限请求失败", error=str(exc))
            return
        for request in requests:
            await self._conn.send_text("permission_request", **request)

    async def bind(
        self, agent_session: AgentSession, after_seq: int = 0, *, announce: bool = True
    ) -> None:
        """把这条连接绑到一个 agent 会话上，并补齐它的 transcript。

        ``after_seq`` 是 App 手上已有的最大 seq —— 重连时带回来，只补漏掉的
        那几条，不用整段重传（一个会话的 transcript 可能上千行）。

        ``announce=False`` 给 :meth:`play_report` 用：接一条播报顺带把连接
        绑到它所属的会话，这不是用户"进了会话页"，问候语不该被这次绑定
        触发（见 on_bind / on_report_bind 的注释）。
        """
        # 上一次绑定没补完的历史到此为止：再补下去，那些行会顶着新会话的号发出去。
        self.stop_replay()
        self.agent_session_id = agent_session.id
        self.last_seq = after_seq
        await self._note_agent_status(agent_session.status)
        callback = self.on_bind if announce else self.on_report_bind
        if callback is not None:
            callback(agent_session.id)
        # bound=True 把"这是你刚绑上的那个"和"某个会话状态变了"区分开。
        # 不标的话客户端只能猜（比如"session_open 之后的第一条"），而列表页上
        # 别的会话随时可能在这中间变状态，猜错就绑错了页面。
        await self._conn.send_text(
            "session_event", session=agent_session.as_dict(), bound=True
        )
        if announce and self.replay_in_background:
            # 用户自己进的会话页：历史放后台补，读循环马上回去读下一帧（见 __init__ 的注释）。
            # 接播报顺带的绑定（announce=False）照旧等补完——那条路后面紧跟着念播报稿。
            self._replay = asyncio.create_task(self._replay_history(), name="ws-replay")
            self._replay.add_done_callback(_log_replay_failure)
            return
        await self._replay_history()

    async def _replay_history(self) -> None:
        await self._catch_up()
        # 托盘对一次（2026-11-01）：重连 / 换设备进同一个会话，挑好没发的图还在。
        await self.send_pending_images()

    def stop_replay(self) -> None:
        """掐掉后台还没补完的历史（换会话、退出会话页、连接收线）。没在补是空操作。"""
        task, self._replay = self._replay, None
        if task is not None and not task.done():
            task.cancel()

    async def _catch_up(self) -> None:
        if not self.agent_session_id:
            return
        try:
            events = await self._tasks.agent_session_transcript(
                self.agent_session_id, after=self.last_seq
            )
        except TaskServerError as exc:
            log.warning("补 transcript 失败", error=str(exc))
            return
        for event in events:
            await self._send_transcript(event)

    async def _send_transcript(self, event: dict) -> None:
        seq = int(event.get("seq") or 0)
        if seq <= self.last_seq:
            return  # 补齐和实时流会重叠，按 seq 去重
        self.last_seq = seq
        await self._conn.send_text(
            "transcript",
            session_id=self.agent_session_id,
            seq=seq,
            event={
                "kind": event.get("kind"),
                "ts": event.get("ts"),
                "task_id": event.get("task_id"),
                "payload": event.get("payload") or {},
            },
        )

    async def deliver(self, event: ServerEvent) -> None:
        """把 task-server 的一条事件推给这个 App。"""
        if event.type == "transcript":
            if event.data.get("session_id") != self.agent_session_id:
                return
            fresh = int(event.data.get("seq") or 0) > self.last_seq
            await self._send_transcript(event.data)
            if fresh and event.data.get("kind") == "agent_image":
                self._note_agent_image(event.data.get("payload") or {})
        elif event.type == "session":
            if event.data.get("id") == self.agent_session_id:
                await self._note_agent_status(event.data.get("status"))
            await self._note_session_decided(event.data)
            await self._conn.send_text("session_event", session=event.data)
        elif event.type == "permission_request":
            await self._conn.send_text("permission_request", **event.data)
        elif event.type == "task":
            await self._note_task_event(event.data)
            await self._conn.send_text("task_event", task=event.data)
        elif event.type == "images":
            # 「待发」图片变了（2026-11-01）：只推给绑着这个会话的连接。
            if event.data.get("session_id") == self.agent_session_id:
                await self._conn.send_text(
                    "image_pending",
                    session_id=self.agent_session_id,
                    images=event.data.get("images") or [],
                )
        elif event.type == "project_access":
            # 访问申请有了结果（选项目，2026-11-28）：只推给发起它的那条连接。
            # ``access_request``（给 Mac 看的待处理提示）网关**不转发**。
            rid = event.data.get("request_id")
            if isinstance(rid, str) and rid in self._access_requests:
                self._access_requests.discard(rid)
                await self._conn.send_text(
                    "project_access",
                    request_id=rid,
                    id=event.data.get("id"),
                    state=event.data.get("state"),
                    message=event.data.get("message") or "",
                )
        elif event.type == "mode":
            # 自动批准 / plan 开关切了（谁切的都算，2026-09-30）：App 的「自动」
            # 切换按钮照这一帧显示。事件里就是切完之后的真实值，不用再问一次。
            await self._conn.send_text(
                "auto_state", enabled=bool(event.data.get("auto_approve"))
            )
        elif event.type == "reset":
            # 事件流断得太久，补不齐了。重新拉全量而不是装作没事——装作没事
            # 的后果是会话页永远停在一个不存在的状态上。
            log.warning("事件流要求重拉全量", 原因=event.data.get("reason"))
            await self.resync()

    def _note_agent_image(self, payload: dict) -> None:
        """agent 发来了图（2026-11-01 下半篇）：通话里念一句「发来一张图」。

        只认**实时**来的那一条（``deliver`` 里 seq 是新的）：绑定会话时补齐的历史、
        事件流 reset 之后重拉的，都不念——那是旧图，不是「刚发来」。不在通话里不念
        （人在看屏幕，缩略图就在眼前）。
        """
        if self.on_agent_image is None or not self.in_call:
            return
        images = payload.get("images")
        count = len(images) if isinstance(images, list) else 1
        try:
            self.on_agent_image(max(1, count))
        except Exception:
            log.exception("on_agent_image 钩子失败")

    async def _note_agent_status(self, status: object) -> None:
        value = str(status) if status else None
        if value == self.agent_status:
            return
        log.info("绑着的会话状态变了", agent_session=self.agent_session_id, 从=self.agent_status, 到=value)
        self.agent_status = value
        if self.on_agent_status is not None:
            try:
                await self.on_agent_status()
            except Exception:
                log.exception("on_agent_status 钩子失败")

    async def _note_task_event(self, data: dict) -> None:
        """task 事件里的两件事（2026-09-29）：

        1. **决定下来了**：新 task-server 在批准 / 拒绝 / 选择 / 自动批准 / 打断
           的那一刻推一条带 ``decision`` 的 task 事件；老的没有，但任务一旦不在
           等你（做完了、出错了、取消了）也说明那条请求过去了。正在念 / 排着的
           「要你批准」据此撤回。
        2. **有汇报要念了**（做完 / 出错 / 又要批准）：通话里先把门关着、状态栏
           写「在想」，分发器几十毫秒内就开念，中间不闪「在听你说」。
        """
        task_id = str(data.get("id") or "") or None
        status = str(data.get("status") or "")
        if task_id is None:
            return
        if self.on_task_status is not None and status:
            try:
                self.on_task_status(task_id, status)
            except Exception:
                log.exception("on_task_status 钩子失败", task=task_id)
        decision = data.get("decision")
        if self.on_decision is not None:
            if isinstance(decision, str) and decision:
                await self._safe_decision(task_id, None, decision, False)
            elif status in TERMINAL_TASK_STATUSES:
                await self._safe_decision(task_id, None, None, False)
        if (
            self.on_report_expected is not None
            and self.in_call
            and report_category(status) is not None
            and (data.get("announcement") or "").strip()
            and not data.get("announced")
        ):
            if status in DECISION_STATUSES:
                # 要你批准的请求到了（2026-10-06 B3）：正在念的汇报让位，分发器先念它。
                yield_for = getattr(self.report_tracker, "yield_for_request", None)
                if callable(yield_for):
                    try:
                        yield_for(task_id)
                    except Exception:
                        log.exception("让位给请求失败", task=task_id)
            try:
                await self.on_report_expected(task_id)
            except Exception:
                log.exception("on_report_expected 钩子失败", task=task_id)

    async def _note_session_decided(self, data: dict) -> None:
        """会话不再等你了：它那条「要你批准」过时了（老 task-server 只报得出这个）。"""
        session_id = str(data.get("id") or "") or None
        status = data.get("status")
        if session_id is None or not status or status == "waiting" or self.on_decision is None:
            return
        await self._safe_decision(None, session_id, None, False)

    async def _safe_decision(
        self, task_id: str | None, session_id: str | None, kind: str | None, local: bool
    ) -> None:
        if self.on_decision is None:
            return
        try:
            await self.on_decision(task_id, session_id, kind, local)
        except Exception:
            log.exception("on_decision 钩子失败", task=task_id, kind=kind)

    async def interrupt_agent(self, agent_session_id: str | None = None) -> None:
        """按住打断：停掉这条连接绑着的会话里正在做的事。"""
        target = agent_session_id or self.agent_session_id
        if not target:
            log.info("按住打断，但没绑会话，不知道停哪个")
            return
        reply = await self._tasks.cancel_agent_session(target)
        log.info("按住打断：已请求停下", agent_session=target, task=reply.task_id, status=reply.status)

    async def resync(self) -> None:
        await self.send_session_list()
        await self._catch_up()
        await self.send_pending_permissions()

    # ── 回拨播报（M6）──────────────────────────────────

    @property
    def can_report(self) -> bool:
        """这条连接能不能把一段播报稿念出来。"""
        return self.on_report is not None

    @property
    def in_call(self) -> bool:
        if self._report_call is not None:
            return True
        return self.call_probe is not None and self.call_probe()

    async def end_report_call(self) -> None:
        """没有要念的了：告诉手机可以收线。"""
        task_id, self._report_call = self._report_call, None
        if task_id is not None:
            log.info("在等的都念完了，请手机收线", task=task_id)
            await self._conn.send_text("report_call", task_id=task_id)

    async def send_report(
        self, item: PendingAnnouncement, *, ring_id: str | None = None
    ) -> None:
        """响铃：告诉 App「有一条播报等着念给你听」。

        ``kind`` 直接用任务状态（done / failed / needs_confirm / needs_plan /
        needs_choice）—— 权限请求和回合结束走同一套通知，App 那边只是标题
        换个说法。分成两条帧会让 App 要维护两套响铃逻辑，而它们的交互
        （响铃、接听、在会话页里念）一模一样。
        """
        fields: dict[str, object] = {
            "session_id": item.agent_session_id,
            "task_id": item.task_id,
            "text": item.announcement,
            "kind": item.status,
        }
        if ring_id is not None:
            # 同一轮的 WS 铃和推送铃共用它（2026-12-05）。老连接收不到这个键。
            fields["ring_id"] = ring_id
        await self._conn.send_text("report", **fields)

    async def send_notice(self, message: str, *, code: str) -> None:
        """一条横幅（``error`` 帧带 ``code``：App 显示 message，不念、不断线）。"""
        await self._conn.send_text("error", message=message, code=code)

    async def send_report_taken(self, task_id: str, reason: str, *, ended: str | None = None) -> None:
        """收铃。``reason``：taken（别人接走了）/ timeout / declined / seen / stale。

        ``ended``：``stale`` 时带上那一轮其实是怎么结束的，手机据此决定要不要留「未接」通知。"""
        extra = {"ended": ended} if ended else {}
        await self._conn.send_text("report_taken", task_id=task_id, reason=reason, **extra)

    async def play_report(self, item: PendingAnnouncement) -> bool:
        """在这条连接上念完这条播报，念完才销账。

        先把连接绑到播报所属的会话上：用户接听之后看到的应该是那件事的
        终端页，而不是他上次停留的那一页。绑不上（会话被删了？）也照念 ——
        听见结果比看对页面重要。
        """
        if self.on_report is None:
            log.warning("这条连接还不能出声，播报没念", task=item.task_id)
            return False
        # 认领（2026-09-29）：从这一刻到念完（或撤回、或合成失败），通话的门跟着
        # 这条汇报关着——「等汇报」那个 5 秒计时器不再管它。首包慢十秒也不开门。
        tracker = self.report_tracker
        self._playing_report = item.task_id
        if self._report_call is not None or self._abandoned_report != item.task_id:
            self._abandoned_report = None
        claim = getattr(tracker, "claim_report", None)
        release = getattr(tracker, "release_report", None)
        if claim is not None:
            await claim(item.task_id)
        try:
            return await self._play_claimed_report(item)
        finally:
            self._playing_report = self._abandoned_report = None
            if release is not None:
                await release(item.task_id)

    async def _play_claimed_report(self, item: PendingAnnouncement) -> bool:
        assert self.on_report is not None
        if item.agent_session_id and self.agent_session_id != item.agent_session_id:
            try:
                await self.bind(
                    await self._tasks.get_agent_session(item.agent_session_id),
                    announce=False,
                )
            except TaskServerError as exc:
                log.warning(
                    "播报绑定会话失败，仍照念",
                    task=item.task_id,
                    agent_session=item.agent_session_id,
                    error=str(exc),
                )

        marked = False

        async def mark() -> None:
            nonlocal marked
            # 带上念的是哪一轮：念一条「要你批准」的途中任务被批掉、跑完了，
            # 服务端就不销——done 的那条汇报还得念（2026-09-28 晚真机丢过一条）。
            await self._tasks.mark_announced(item.task_id, status=item.status)
            marked = True

        # 用和电话回拨（__main__._opening）同一份规则拼稿子：结尾要有「汇报
        # 完毕」，等待类（needs_confirm/needs_plan/needs_choice）还要拼上按键
        # 提示——App 的热键排是同一套数字，念法不必分家。这里没有
        # DialogRouter.pending 可传，退化成只用 item.announcement 当 prompt
        # 的空壳（同一份退化规则，见 dialog.resolve_decision）。
        script = render_announcement(item, confirm_help=APP_DECISION_HELP, lang=self.lang)
        if not (item.announcement or "").strip() or not script.strip():
            # **这条以前是静默的**：稿子被上游清洗成空串时，用户那头的表现是
            # 「接了电话一声不吭」（或者只听见一句「汇报完毕」）——和「TTS 挂了」
            # 「连接断了」长得一模一样。在合成之前就点破，别让它退化成静默。
            #
            # 两个条件都要看：`render_announcement` 会给 done 类补上「汇报完毕」，
            # 所以原文空了成稿未必空——那种情况用户听到的是一句没头没尾的
            # 「汇报完毕」，同样是个 bug，同样得留痕。
            log.warning(
                "播报稿是空的，接听之后没有内容可念",
                task=item.task_id,
                原文长度=len((item.announcement or "").strip()),
                成稿长度=len(script.strip()),
                kind=item.status,
            )
        topic = await self._track_decision_report(item)
        if topic is not None and not topic.stale and self.on_request_read is not None:
            self.on_request_read(item.task_id)
        # 记成这个会话的「上一条」（2026-10-01）：按 0 重听的就是它；念完整了音频留着。
        memo = (
            self.recall.remember_report(item, script, self.agent_session_id)
            if self.recall is not None
            else None
        )
        if topic is not None and topic.stale:
            log.info("这条「要你批准」开念之前就已经决定了，不念", task=item.task_id)
        else:
            log.info(
                "开始合成播报稿", task=item.task_id, 字数=len(script), 稿子=said(script, 60)
            )
        extra: dict = {}
        if topic is not None:
            extra["topic"] = topic
        if memo is not None:
            extra["remember"] = memo.keep_audio
        if self._report_call is not None:
            # 赶在 say_start / say_end 之前到：手机据此知道念完这条先别挂。
            await self._conn.send_text("report_call", task_id=self._report_call, now=item.task_id)
        try:
            # 还没开念手机就挂了（绑会话、查任务那一会儿）：不念，按「没念完」处理。
            abandoned = self._abandoned_report == item.task_id
            spoken = REPORT_CUT if abandoned else await self.on_report(script, mark, **extra)
        finally:
            if topic is not None and self.report_tracker is not None:
                self.report_tracker.untrack_report(topic)
        if topic is not None and topic.stale:
            # 过时的那一轮不销账（它已经不是那个状态了），但对分发器来说这条
            # 处理完了——返回 False 的话它会转头去 Bark 推一条过时的「要你批准」。
            log.info("过时的「要你批准」已撤回", task=item.task_id, 原因=topic.reason)
            return True
        if spoken == REPORT_CUT:
            # 念到一半挂断了（2026-09-30 问题 2）：没销账，交给分发器留到下一通电话。
            raise ReportCutByHangup(item)
        if spoken == REPORT_YIELDED:
            # 给一条刚到的「要你批准」让了位（2026-10-06 B3）：没销账，分发器先念请求、
            # 再把这条从头念一遍。
            raise ReportYielded(item)
        if spoken is False:
            # 合成彻底失败（2026-09-29 第七轮）：没销账。交给分发器按退避重念——
            # 返回 False 的话它会转头去 Bark 推通知，可用户就在 App 上，缺的是声音。
            # 认领（claim_report）在 play_report 的 finally 里释放，门照规则放开。
            raise ReportSpeechFailed(item)
        if not marked:
            # 销账失败不是"没念"——用户已经听见了。如实记一行：这条会在下一轮
            # 被再念一次，而那时用户会觉得"它怎么又说一遍"。
            log.warning("播报念完了但销账失败，这条会再念一次", task=item.task_id)
        return marked

    async def _track_decision_report(self, item: PendingAnnouncement) -> ReportTopic | None:
        """「要你批准」这一类：念之前先登记，再问一次它还在不在等（2026-09-29）。

        顺序要紧：**先登记、后查**。登记之后到的决定事件会撤回它；登记之前就
        决定掉的，这一次 GET 看得出来（状态变了，或者同一个任务又挂上了一条
        新的请求、稿子不一样了）——那就一个字都不念。
        """
        if item.status not in DECISION_STATUSES or self.report_tracker is None:
            return None
        topic = ReportTopic(
            task_id=item.task_id, status=item.status, session_id=item.agent_session_id
        )
        self.report_tracker.track_report(topic)
        try:
            fresh = await self._tasks.get_task(item.task_id)
        except TaskServerError as exc:
            log.warning("念之前没查到任务现状，照念", task=item.task_id, error=str(exc))
            return topic
        if fresh.status != item.status or (
            (fresh.announcement or "").strip() != (item.announcement or "").strip()
        ):
            self.report_tracker.retract(
                task_id=item.task_id, reason=f"开念之前已经是 {fresh.status}"
            )
        return topic

    async def accept_report(self, task_id: str, *, hold: bool = False) -> None:
        """接听。抢到就由响铃那一侧去播；没有响铃在等就自己去取来念。

        后一半是冷启动直达那条路（Bark 通知点开、URL scheme）：那时分发器
        早就把这一轮结束了，没有 Future 可解，但播报稿还在队列里等着 ——
        用户点开 App 就是为了听它。
        """
        if not task_id:
            await self._conn.send_text(
                "error", message=t("frame_incomplete", self.lang, frame="report_accept", fields="task_id")
            )
            return
        # **这一行是 A 路的第一个锚点**：真机上「接听了却没声音」，第一件要
        # 分清的事就是 report_accept 到底有没有到服务端。到了就有这行，没有
        # 就说明断在 App 到网关之间（连接断了、帧被丢了），两边各查各的。
        log.info(
            "收到 report_accept",
            task=task_id,
            能出声=self.can_report,
            有响铃在等=self._broker.pending(task_id),
        )
        if not self.can_report:
            # 语音链路还没起来（ASR/TTS 正在握手）。以前这里会一路走到
            # play_report 才发现，只留一行「这条连接还不能出声」。
            log.warning("这条连接的语音链路还没起来，播报念不了", task=task_id)
        self._abandoned_report = None
        if hold and self.can_report:
            self._report_call = task_id
        if self._broker.accept(task_id, self):
            log.info("App 接听播报（响铃那一侧去念）", task=task_id, 接着念别的=hold)
            return
        log.info("App 直接取播报（冷启动或响铃已过期）", task=task_id, 接着念别的=hold)
        self.fetching_report = self._report_call is not None
        if self.fetching_report:
            self._broker.withdraw_all("taken")
        try:
            await self._fetch_and_play(task_id)
        finally:
            self.fetching_report = False
            if self._report_call is not None:
                # 在等的别的那些接着念；没有的话分发器会请手机收线。
                poke_dispatcher()

    async def _fetch_and_play(self, task_id: str) -> None:
        item = await self._tasks.get_task(task_id)
        if not item.announcement:
            log.warning("这条播报没有稿子", task=task_id)
            return
        try:
            await self.play_report(item)
        except ReportCutByHangup:
            log.info("直接取的播报念到一半挂断了，留在队列里", task=task_id)
            await hold_pending_reports()
        except ReportYielded:
            log.info("直接取的播报给请求让了位，留在队列里，分发器会再念", task=task_id)
            poke_dispatcher()
        except ReportSpeechFailed:
            # 没分发器在管这一次：稿子没销账，还在队列里，分发器下一轮会接着试。
            log.warning("直接取的播报没念出来（合成失败），留在队列里", task=task_id)

    # ── 上行：控制帧 ────────────────────────────────────

    async def handle_control(self, msg: dict) -> None:
        kind = msg.get("type")
        try:
            if kind == "session_open":
                await self._open(msg)
            elif kind == "session_close":
                self._close()
            elif kind == "permission":
                await self._permission(msg)
            elif kind == "answer":
                await self._answer(msg)
            elif kind == "report_accept":
                await self.accept_report(str(msg.get("task_id") or ""), hold=msg.get("hold") is True)
            elif kind == "report_decline":
                await self._report_decline(str(msg.get("task_id") or ""), msg.get("ringing") is True)
            elif kind == "status":
                # 不打日志：Mac 控制台的面板开着时按秒来一帧，记下来只会把
                # 日志刷成一片没有信息量的 status。
                await self.send_status()
            elif kind == "diff_fetch":
                await self._diff_fetch(msg)
            elif kind == "image_upload":
                await self._image_upload(msg)
            elif kind == "image_discard":
                await self._image_discard(msg)
            elif kind == "image_fetch":
                await self._image_fetch(msg)
            elif kind == "viewing":
                self._viewing(msg)
            elif kind == "providers_fetch":
                await self._providers_fetch()
            elif kind == "projects_fetch":
                await self._projects_fetch(msg)
            elif kind == "project_favorite":
                await self._project_favorite(msg)
            elif kind == "project_access_request":
                await self._project_access_request(msg)
            elif kind == "models_fetch":
                await self._models_fetch(msg)
            elif kind == "session_model":
                await self._session_model(msg)
            elif kind == "reports_seen":
                await self._reports_seen(msg)
            elif kind == "set_language":
                await self.set_language(msg.get("lang"))
            elif kind == "presence":
                self._presence(msg)
            elif kind == "push_register":
                await self._push_register(msg)
            elif kind == "push_unregister":
                self._push_unregister()
            elif kind == "ringing":
                await self._ringing(msg)
            elif kind == "push_test":
                await self._push_test(msg)
            elif kind in SESSION_OPS:
                await self._session_op(kind, msg)
        except TaskServerError as exc:
            log.warning("控制帧处理失败", type=kind, error=str(exc))
            # 不关连接：这不是握手失败，是一次操作没成功。关掉的话用户会
            # 以为整条链路断了，而其实再按一次就好。
            body = getattr(exc, "body", None)
            if isinstance(body, dict) and body.get("code") and isinstance(body.get("detail"), str):
                # task-server 给了带 code 的可读错误（选项目，2026-11-28）：显示它那句人话。
                await self._conn.send_text("error", message=body["detail"], code=str(body["code"]))
            else:
                # 英文连接不看「POST /x 返回 500：…」这种给开发者的原文（它在上面那行日志里）。
                await self._conn.send_text(
                    "error", message=t("request_failed", self.lang) if is_en(self.lang) else str(exc)
                )

    async def _report_decline(self, task_id: str, ringing: bool) -> None:
        log.info("App 拒接播报", task=task_id, 响铃时按的=ringing)
        if ringing and task_id and not self._broker.pending(task_id):
            # 那一轮已经结束了（网络慢，「稍后」晚到）：用户的意思照样算数。
            await decline_late(task_id)
            return
        self._broker.decline(task_id, self, traced=ringing)
        # 接了之后又挂的也发这一帧：正在这条连接上念的就停下、不销账（2026-12-29）。
        # 一通里念着好几条时，手机报的是接起来的那一条。
        held = bool(task_id) and self._report_call == task_id
        if held:
            self._report_call = None
        playing = self._playing_report
        if playing is not None and (held or playing == task_id):
            self._abandoned_report = playing
            cut = getattr(self.report_tracker, "cut_report", None)
            if cut is not None:
                cut("手机挂断了")
        elif held:
            # 刚接就挂（还没轮到念），或者正好在两条之间挂的：剩下的先留着，别马上又响。
            self._abandoned_report = task_id
            await hold_pending_reports()

    @property
    def lang(self) -> str:
        """这条连接的语言（2026-11-28）。单测里的假连接没有这个属性，当中文。"""
        return getattr(self._conn, "lang", LANG_ZH)

    async def set_language(self, raw: object) -> None:
        """``set_language {lang}``：换语言，回 ``language``（2026-11-28）。

        真正换的是 run_session 接上的 ``on_language``（DialogRouter / CallSession /
        TaskClient 一起换）；没接（单测）就只换连接上记的那个。
        """
        lang = normalize_lang(raw)
        self._conn.lang = lang
        self._conn.lang_declared = True
        log.info("换语言", lang=lang)
        if self.on_language is not None:
            await self.on_language(lang)
        else:
            await self.send_language()

    async def send_language(self, *, client_speech: bool | None = None) -> None:
        """回一帧 ``language``；要手机本机语音而这条连接没开的话，再补一帧 error。

        ``client_speech``：这条连接此刻识别和播报是不是都在手机上（None = 不知道，按没开算）。
        """
        lang = self.lang
        required = lang in CLIENT_SPEECH_LANGS
        await self._conn.send_text("language", lang=lang, client_speech_required=required)
        if required and not client_speech:
            await self._conn.send_text(
                "error", message=t("lang_needs_client_speech", lang), code=ERROR_CODE_LANG_SPEECH
            )

    async def _session_op(self, kind: str, msg: dict) -> None:
        """置顶 / 取消置顶 / 归档 / 恢复（2026-10-05）。

        成功了 task-server 会推会话事件，所有连着的设备（包括这一台）都经
        ``session_event`` 跟上；这里再回一帧 ``session_op`` 给发起的那台，让它知道
        乐观更新可以落定。失败**不走通用的 error 帧**：那条会变成会话页上的红横幅，
        而这里只是一次滑动没成功——App 回滚这一行、弹一句就够了。
        """
        op = SESSION_OPS[kind]
        session_id = str(msg.get("session_id") or "")
        if not session_id:
            await self._conn.send_text(
                "session_op", op=op, session_id="", ok=False, message="没有指明是哪个会话"
            )
            return
        try:
            if op == "pin":
                session = await self._tasks.pin_agent_session(session_id)
            elif op == "unpin":
                session = await self._tasks.unpin_agent_session(session_id)
            elif op == "archive":
                session = await self._tasks.archive_agent_session(
                    session_id, stop=bool(msg.get("stop"))
                )
            else:
                session = await self._tasks.unarchive_agent_session(session_id)
        except TaskServerError as exc:
            log.warning("会话操作失败", op=op, agent_session=session_id, error=str(exc))
            status = getattr(exc, "status_code", None)
            if status == 404:
                message = "这个会话已经不在了"
            elif status is None:
                message = "Mac 上的任务服务没响应，稍后再试"
            else:
                message = "Mac 上的任务服务出错了，稍后再试"
            await self._conn.send_text(
                "session_op", op=op, session_id=session_id, ok=False, message=message
            )
            return
        log.info("会话操作", op=op, agent_session=session_id, stop=bool(msg.get("stop")))
        await self._conn.send_text(
            "session_op", op=op, session_id=session_id, ok=True, session=session.as_dict()
        )

    async def _providers_fetch(self) -> None:
        """``providers_fetch`` → ``providers {default, providers}``（2026-11-05）。

        App 打开「新会话」时问一次。task-server 连不上时回空列表：选择器不出来，
        新会话照常建（用默认那家）——不该因为这一下挂一条红横幅。
        """
        try:
            data = await self._tasks.available_providers()
        except TaskServerError as exc:
            log.warning("取 AI 接口列表失败", status=exc.status_code)
            data = {"default": "claude", "providers": []}
        await self._conn.send_text("providers", **data)

    async def _projects_fetch(self, msg: dict) -> None:
        """``projects_fetch {refresh?}`` → ``projects {items, default_id}``（2026-11-28）。

        task-server 连不上 / 是老版本时回空列表：手机退回手输路径，不弹红横幅。路径已经是
        ``~/…`` 缩写，网关不再加工。
        """
        try:
            data = await self._tasks.list_projects(refresh=bool(msg.get("refresh")))
        except TaskServerError as exc:
            log.warning("取项目列表失败", status=exc.status_code)
            data = {"items": [], "default_id": None}
        await self._conn.send_text("projects", **data)

    async def _project_favorite(self, msg: dict) -> None:
        """``project_favorite {id, on}``：收藏 / 取消收藏。成功后回最新的 ``projects``。"""
        pid = _project_id(msg.get("id"))
        if pid is None:
            await self._conn.send_text("error", message=t("project_bad_id", self.lang), code="project_unknown")
            return
        await self._tasks.set_project_favorite(pid, bool(msg.get("on", True)))
        await self._projects_fetch({})

    async def _project_access_request(self, msg: dict) -> None:
        """``project_access_request {id | path}``：手机申请一个白名单之外的项目。

        **只是申请**：回 ``project_access {state: pending}``，Mac 上点了才有结果（再推一帧）。
        批准和加白名单没有对应的帧，也不存在转发到 task-server 本机接口的路径。
        """
        pid = _project_id(msg.get("id"))
        path = msg.get("path")
        path = path.strip() if isinstance(path, str) and path.strip() else None
        if pid is None and path is None:
            await self._conn.send_text("error", message=t("project_bad_id", self.lang), code="project_unknown")
            return
        try:
            result = await self._tasks.request_project_access(project_id=pid, path=path)
        except TaskServerError as exc:
            log.warning("访问申请失败", status=exc.status_code)
            message = _task_server_detail(exc) or t("project_access_failed", self.lang)
            body = exc.body if isinstance(getattr(exc, "body", None), dict) else {}
            await self._conn.send_text(
                "error", message=message, code=str(body.get("code") or "project_access_failed")
            )
            return
        rid = result.get("request_id")
        if isinstance(rid, str) and rid and result.get("state") == "pending":
            self._access_requests.add(rid)
            if len(self._access_requests) > 50:  # 一条连接不该攒这么多
                self._access_requests.pop()
        await self._conn.send_text(
            "project_access",
            request_id=rid,
            id=result.get("id"),
            state=result.get("state"),
            message=result.get("message") or "",
        )

    async def _models_fetch(self, msg: dict) -> None:
        """``models_fetch {provider}`` → ``models {...}``（2026-11-14）。

        task-server 连不上 / 太老：回空列表，App 只给「自定义…」，不挂红横幅。
        """
        provider = _provider_id(msg.get("provider")) or "claude"
        try:
            data = await self._tasks.provider_models(provider)
        except TaskServerError as exc:
            log.warning("取模型列表失败", provider=provider, status=exc.status_code)
            data = {"provider": provider, "default_model": "", "source": "none", "effort": False, "models": []}
        await self._conn.send_text("models", **data)

    async def _session_model(self, msg: dict) -> None:
        """``session_model {session_id, model?, effort?}``：会话里换模型 / 强度（2026-11-14）。

        和置顶那几个一样回 ``session_op``（``op="model"``）；成功时 task-server 还会推
        会话事件，别的设备的胶囊一起变。失败带中文（task-server 的 detail 原样给）。
        """
        session_id = str(msg.get("session_id") or "")
        model = _model_name(msg.get("model"))
        effort = _effort_name(msg.get("effort"))
        if not session_id:
            await self._conn.send_text(
                "session_op", op="model", session_id="", ok=False, message="没有指明是哪个会话"
            )
            return
        try:
            session = await self._tasks.set_agent_session_model(session_id, model, effort)
        except TaskServerError as exc:
            status = getattr(exc, "status_code", None)
            if status == 422:
                message = _task_server_detail(exc) or "这个模型 / 强度用不了"
            elif status == 404:
                message = "这个会话已经不在了"
            elif status is None:
                message = "Mac 上的任务服务没响应，稍后再试"
            else:
                message = "Mac 上的任务服务出错了，稍后再试"
            log.warning("换模型失败", agent_session=session_id, status=status)
            await self._conn.send_text(
                "session_op", op="model", session_id=session_id, ok=False, message=message
            )
            return
        log.info("会话换模型 / 强度", agent_session=session_id, model=model, effort=effort)
        await self._conn.send_text(
            "session_op", op="model", session_id=session_id, ok=True, session=session.as_dict()
        )

    # ── 真推送（2026-12-05）──────────────────────────────

    @property
    def push_service(self) -> PushRinger | None:
        return self._push if self._push is not None else push_service()

    def _presence(self, msg: dict) -> None:
        """``presence {fg, keep}``：前后台变了。变了就戳一下分发器（和 ``viewing`` 一样）。"""
        presence = parse_presence(msg)
        if presence is None:
            log.warning("presence 帧的 fg / keep 不是布尔值，忽略")
            return
        if presence == self.presence:
            return
        log.info(
            "App 前后台变了",
            device=device_short(self.device_id),
            前台=presence.fg,
            保活=presence.keep,
        )
        self.presence = presence
        poke_dispatcher()

    async def _send_push_state(self, status: str, kinds: list[str], reason: str | None = None) -> None:
        fields: dict[str, object] = {"status": status, "kinds": kinds}
        if reason:
            fields["reason"] = reason
        await self._conn.send_text("push_state", **fields)

    async def _push_register(self, msg: dict) -> None:
        push = self.push_service
        if push is None:
            await self._send_push_state(STATE_DISABLED, [])
            return
        if not self.device_id:
            log.warning("push_register 但 hello 里没有合规的 device_id，忽略")
            return
        registration, state, reason = parse_register(
            msg,
            allowed_hosts=settings.push_relay_hosts,
            allow_insecure=settings.push_allow_insecure_relay,
        )
        if registration is None:
            if state is None:
                # 帧本身坏了：App 的 bug，只记一行（不带帧内容，里面有凭据）。
                log.warning("push_register 帧不合规，忽略", device=device_short(self.device_id), 原因=reason)
                return
            log.warning(
                "push_register 的中继地址不被接受",
                device=device_short(self.device_id),
                原因=reason,
            )
            await self._send_push_state(state, [], reason)
            return
        record = push.register(
            self.device_id, registration, platform=self.platform, lang=self.lang
        )
        await self._send_push_state(STATE_ACTIVE, record.kinds)
        poke_dispatcher()

    def _push_unregister(self) -> None:
        push = self.push_service
        if push is None or not self.device_id:
            return
        push.unregister(self.device_id)

    async def push_hello(self) -> None:
        """连上之后：记一下这台设备又来了；它的记录不能用了就发一帧 ``push_state``。"""
        if not self.device_id:
            return
        push = self.push_service
        if push is None:
            # 推送关着：什么都不发（App 看不到 push_v1，本来就不会登记）。
            return
        record = push.store.touch(self.device_id)
        if record is not None and record.status == STATUS_INVALID:
            await self._send_push_state(STATE_REREGISTER, record.kinds)

    async def _ringing(self, msg: dict) -> None:
        """``ringing {task_id, ring_id}``：这通铃我在响（回执 / 被推送叫醒后报到）。"""
        task_id = msg.get("task_id")
        ring_id = msg.get("ring_id")
        if not isinstance(task_id, str) or not task_id.strip():
            log.warning("ringing 帧缺 task_id，忽略")
            return
        task_id = task_id.strip()[:128]
        ring_id = ring_id.strip()[:160] if isinstance(ring_id, str) and ring_id.strip() else None
        if await self._broker.attach(task_id, ring_id, self):
            log.info("App 报到：这通铃在响", task=task_id, ring_id=ring_id, device=device_short(self.device_id))
            return
        log.info("ringing 来的时候这一轮已经结束了，让 App 收铃", task=task_id, ring_id=ring_id)
        await self.send_report_taken(task_id, "stale", ended=self._broker.ended_reason(ring_id))

    async def _push_test(self, msg: dict) -> None:
        """设置页「发一条试试」。只支持 ``notice``；每台设备 10 秒最多一次。"""
        what = msg.get("what")
        what = what if what in ("notice", "call") else None
        push = self.push_service
        code: str | None = None
        ok = False
        if what is None:
            code = "bad_request"
        elif push is None:
            code = "disabled"
        elif not self.device_id or push.store.get(self.device_id) is None:
            code = "not_registered"
        elif what == "call":
            code = "unsupported"
        elif time.monotonic() - self._last_push_test < PUSH_TEST_INTERVAL:
            code = "too_soon"
        else:
            self._last_push_test = time.monotonic()
            ok = await push.notice(self.device_id, "test", None)
            code = None if ok else "relay_failed"
        fields: dict[str, object] = {"what": what or "", "ok": ok}
        if code:
            fields["code"] = code
        await self._conn.send_text("push_test", **fields)

    def _viewing(self, msg: dict) -> None:
        """``viewing {session_id | null}``：这条连接此刻在前台看着哪个会话（2026-10-05）。

        App 在前台、会话页开着、不在持续通话里时报会话 id，否则报 null。有人在看的
        会话，汇报来了不响铃（分发器的 ``deferred``）——App 显示出来就会发
        ``reports_seen`` 把它记成已读。不看了就戳一下分发器：先前按住没响的汇报
        要是还没被记成已读（比如文字压根没进 transcript），现在照常响。
        """
        raw = msg.get("session_id")
        session_id = str(raw) if raw else None
        if session_id == self.viewing_session_id:
            return
        log.info("App 正在看的会话变了", 从=self.viewing_session_id, 到=session_id)
        self.viewing_session_id = session_id
        poke_dispatcher()

    async def _reports_seen(self, msg: dict) -> None:
        """``reports_seen {session_id, upto_seq}``：这个会话的 transcript 已经在前台
        显示到了第 ``upto_seq`` 条（2026-10-05）。

        转给 task-server 记成已读（文字全在屏幕上的汇报；「要你批准」不动）；记上了
        的如果还在别的设备上响铃，一并收铃。

        **有连接正在持续通话时不转**：通话里的汇报照常当场念（念了本身就算读过）。
        这时候记成已读，分发器就再也看不到它、通话里也就不念了。App 下一次触发
        （红点还亮着）会再发。
        """
        session_id = str(msg.get("session_id") or "")
        try:
            upto_seq = int(msg.get("upto_seq") or 0)
        except (TypeError, ValueError):
            upto_seq = 0
        if not session_id or upto_seq <= 0:
            await self._conn.send_text(
                "error",
                message=t("frame_incomplete", self.lang, frame="reports_seen", fields="session_id 或 upto_seq"),
            )
            return
        clients = self._hub.clients if self._hub is not None else {self}
        if in_call_now(clients):
            log.info("有连接正在持续通话，汇报留给通话里念，这次已读先不记", agent_session=session_id)
            return
        marked = await self._tasks.mark_reports_seen(session_id, upto_seq)
        if not marked:
            return
        log.info("汇报在 App 上看过了，记成已读", agent_session=session_id, 显示到=upto_seq, tasks=marked)
        for task_id in marked:
            self._broker.withdraw(task_id, "seen")

    async def _diff_fetch(self, msg: dict) -> None:
        """``diff_fetch {diff_id, session_id?}`` → ``diff {...}``。

        transcript 帧里只带摘要（文件、+/−、十几行预览），完整 diff 可能几千行，
        随每次重连补齐整段重传不划算，所以单独一对帧、点了才取。

        取不到（task-server 404、连不上）也回一帧 ``diff``，带 ``error``——App
        那边全屏页在转圈等它，回一句 ``error`` 横幅它不知道是哪一份没取到。
        """
        diff_id = str(msg.get("diff_id") or "")
        agent_session_id = str(msg.get("session_id") or self.agent_session_id or "")
        if not diff_id or not agent_session_id:
            await self._conn.send_text("diff", diff_id=diff_id, error="没有指明要看哪一份改动")
            return
        try:
            data = await self._tasks.agent_session_diff(agent_session_id, diff_id)
        except TaskServerError as exc:
            log.warning("取 diff 失败", diff=diff_id, error=str(exc))
            message = (
                "这份改动的详情已经不在了"
                if getattr(exc, "status_code", None) == 404
                else "取改动详情失败，稍后再试"
            )
            await self._conn.send_text("diff", diff_id=diff_id, error=message)
            return
        data.pop("type", None)  # 帧类型是我们定的，别让正文盖掉
        data["diff_id"] = diff_id
        data["session_id"] = agent_session_id
        await self._conn.send_text("diff", **data)

    # ── 图片（2026-11-01，docs/2026-11-01-发图片.md）──────────
    #
    # 图片存在 task-server（挂在会话上「待发」，派活时整批领走），网关只转发——和
    # diff 一样。**日志里永远没有图片字节 / base64**，只有 id、尺寸。

    def _image_session(self, msg: dict) -> str | None:
        raw = str(msg.get("session_id") or self.agent_session_id or "")
        return raw if _SAFE_ID.match(raw) else None

    async def _image_upload(self, msg: dict) -> None:
        upload_id = _utterance_id(msg.get("upload_id")) or ""
        agent_session_id = self._image_session(msg)

        async def fail(message: str) -> None:
            await self._conn.send_text(
                "image_ack", upload_id=upload_id, session_id=agent_session_id or "",
                ok=False, message=message,
            )

        data, thumb = msg.get("data"), msg.get("thumb")
        width, height = msg.get("width"), msg.get("height")
        if agent_session_id is None:
            await fail("没有指明发到哪个会话")
            return
        if not isinstance(data, str) or not isinstance(thumb, str) or not data or not thumb:
            await fail("图片是空的")
            return
        if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
            await fail("图片尺寸不对")
            return
        try:
            reply = await self._tasks.upload_image(
                agent_session_id, data=data, thumb=thumb, width=width, height=height
            )
        except TaskServerError as exc:
            log.warning("传图片失败", agent_session=agent_session_id, status=exc.status_code)
            await fail(_image_failure(exc, "图片没传上去"))
            return
        image = reply.get("image") if isinstance(reply, dict) else None
        if not isinstance(image, dict):
            await fail("任务服务的回复不对")
            return
        log.info("图片已挂到会话上待发", agent_session=agent_session_id, image=image.get("id"),
                 width=width, height=height, b64_chars=len(data))
        await self._conn.send_text(
            "image_ack", upload_id=upload_id, session_id=agent_session_id, ok=True, image=image
        )
        # 托盘的整份真相由 task-server 推的 images 事件带过来（所有设备一起变）；
        # 这里不再单发一帧 image_pending，免得同一份列表到两次。

    async def _image_discard(self, msg: dict) -> None:
        agent_session_id = self._image_session(msg)
        image_id = str(msg.get("image_id") or "")
        if agent_session_id is None or not _SAFE_ID.match(image_id):
            return
        try:
            pending = await self._tasks.discard_image(agent_session_id, image_id)
        except TaskServerError as exc:
            log.warning("删待发图片失败", agent_session=agent_session_id, image=image_id, status=exc.status_code)
            # 删不掉（已经发出去了 / 服务不在）：把服务端此刻的托盘回给它，App 照这份显示。
            await self.send_pending_images(agent_session_id)
            return
        log.info("删掉一张待发图片", agent_session=agent_session_id, image=image_id)
        await self._conn.send_text("image_pending", session_id=agent_session_id, images=pending)

    async def _image_fetch(self, msg: dict) -> None:
        agent_session_id = self._image_session(msg) or ""
        image_id = str(msg.get("image_id") or "")
        variant = "full" if msg.get("variant") == "full" else "thumb"
        if not agent_session_id or not _SAFE_ID.match(image_id):
            await self._conn.send_text(
                "image", session_id=agent_session_id, image_id=image_id, variant=variant,
                error="没有指明要看哪张图",
            )
            return
        try:
            data = await self._tasks.fetch_image(agent_session_id, image_id, variant)
        except TaskServerError as exc:
            log.warning("取图片失败", agent_session=agent_session_id, image=image_id, status=exc.status_code)
            await self._conn.send_text(
                "image", session_id=agent_session_id, image_id=image_id, variant=variant,
                error=_image_failure(exc, "取图片失败，稍后再试"),
            )
            return
        await self._conn.send_text(
            "image",
            session_id=agent_session_id,
            image_id=image_id,
            variant=variant,
            width=data.get("width"),
            height=data.get("height"),
            data=data.get("data") or "",
        )

    async def send_pending_images(self, agent_session_id: str | None = None) -> None:
        """把这个会话此刻「待发」的图回给 App（绑定 / 重连 / 删失败时对一次托盘）。

        老 task-server 没有这个接口（404）、测试里的假客户端没有这个方法：都当没有，
        不发帧——App 的托盘只在收到过 ``image_pending`` 之后才显示服务端的那份。
        """
        target = agent_session_id or self.agent_session_id
        fetch = getattr(self._tasks, "pending_images", None)
        if not target or fetch is None:
            return
        try:
            pending = await fetch(target)
        except TaskServerError as exc:
            log.info("拉待发图片失败（老任务服务？）", agent_session=target, status=exc.status_code)
            return
        await self._conn.send_text("image_pending", session_id=target, images=pending)

    async def _open(self, msg: dict) -> None:
        """``session_open{session_id | "new" | "latest", workdir?, after_seq?}``"""
        target = str(msg.get("session_id") or "latest")
        after_seq = int(msg.get("after_seq") or 0)
        if target == "new":
            # 选的项目（2026-11-28）：id 优先，task-server 自己反查路径；老 App 只发 workdir。
            project_id = _project_id(msg.get("project_id"))
            # 钉哪家 AI 接口（2026-11-05）。只在 App 带了时才传：老 App 不带 = 默认那家。
            provider = _provider_id(msg.get("provider"))
            extra: dict[str, str] = {"provider": provider} if provider else {}
            if project_id:
                extra["project_id"] = project_id
            # 选的模型和强度（2026-11-14）。同样只在带了时才传。
            model = _model_name(msg.get("model"))
            effort = _effort_name(msg.get("effort"))
            if model:
                extra["model"] = model
            if effort:
                extra["effort"] = effort
            try:
                agent_session = await self._tasks.create_agent_session(
                    workdir=msg.get("workdir") or None, **extra
                )
            except TaskServerError as exc:
                body = exc.body if isinstance(getattr(exc, "body", None), dict) else {}
                if exc.status_code in (400, 403, 404) and body.get("code"):
                    # 目录没过校验（选项目，2026-11-28）：带 code 的可读错误。
                    # ``workdir_not_allowed`` + ``can_request`` = App 可以给「申请」按钮。
                    log.warning("新建会话失败：目录不行", code=body.get("code"))
                    extra_fields = {
                        k: body[k] for k in ("project_id", "can_request") if k in body
                    }
                    await self._conn.send_text(
                        "error",
                        message=_task_server_detail(exc) or t("project_open_failed", self.lang),
                        code=str(body["code"]),
                        **extra_fields,
                    )
                    return
                if exc.status_code != 422:
                    raise
                # 那家没填好 Key / 已经不在了：task-server 的 detail 就是中文，原样给 App。
                message = _task_server_detail(exc) or "这个 AI 接口现在用不了"
                log.warning("新建会话失败：AI 接口用不了", provider=provider)
                await self._conn.send_text("error", message=message)
                return
        elif target == "latest":
            sessions = await self._tasks.list_agent_sessions()
            agent_session = (
                sessions[0]
                if sessions
                else await self._tasks.create_agent_session(
                    workdir=msg.get("workdir") or None
                )
            )
        else:
            agent_session = await self._tasks.get_agent_session(target)
        log.info(
            "App 绑定会话",
            agent_session=agent_session.id,
            title=said(agent_session.title),
            after_seq=after_seq,
        )
        await self.bind(agent_session, after_seq)

    def _close(self) -> None:
        """``session_close``：App 退出了会话页，别再往这条连接上推它的 transcript。

        **只解绑，不断连接**：连接是 App 级的，断了就收不到别的会话的状态
        变化，列表页会停在过期的快照上（见 ``AppModel.leaveSession``）。
        在 M5 之前退出会话页只清 App 侧状态，服务端照推不误、App 收到再丢掉 ——
        一个跑得正欢的会话每秒能推十几条，全是白花的带宽和解码。

        ``last_seq`` 一并归零：下次进哪个会话还不知道，留着上一个会话的号会让
        新会话的 ``_send_transcript`` 把前面的行当成"已经发过"直接吞掉。App
        自己在 ``session_open`` 里带 ``after_seq``，那才是权威的补齐游标。

        DialogRouter 的绑定**不动**。它管的是"说出口的话派到哪个会话"，
        而这一刻用户已经不在会话页上了，没有话可说；真要再说话必然先经过
        一次 ``session_open``，那时会重新对准。

        ``on_unbind`` 把"已经问候过"这件事也清掉：退出会话页再进下一个，
        还是该听到「你好，我在」——那是"进了会话"的反馈，不是这条 WS 连接
        活着的证明。
        """
        if self.agent_session_id is None:
            return
        log.info("App 退出会话页，停推 transcript", agent_session=self.agent_session_id)
        self.stop_replay()
        self.agent_session_id = None
        self.agent_status = None
        self.last_seq = 0
        if self.on_unbind is not None:
            self.on_unbind()

    async def _permission(self, msg: dict) -> None:
        request_id = str(msg.get("request_id") or "")
        decision = str(msg.get("decision") or "")
        if not request_id or decision not in ("allow", "deny", "allow_always"):
            await self._conn.send_text(
                "error",
                message=t("frame_incomplete", self.lang, frame="permission", fields="request_id 或 decision"),
            )
            return
        log.info("App 权限按钮", request=request_id, decision=decision)
        reply = await self._tasks.decide_permission(request_id, decision)
        # 决定下来了：正在念的那条「要你批准」立刻停、紧跟一句确认（2026-09-29）。
        # 不等事件流绕一圈——本连接自己按的，当场就知道。
        await self._safe_decision(getattr(reply, "task_id", None), None, decision, True)

    async def _answer(self, msg: dict) -> None:
        request_id = str(msg.get("request_id") or "")
        choice = msg.get("choice")
        if not request_id or choice in (None, ""):
            await self._conn.send_text(
                "error",
                message=t("frame_incomplete", self.lang, frame="answer", fields="request_id 或 choice"),
            )
            return
        log.info("App 回答提问", request=request_id, choice=choice)
        reply = await self._tasks.answer_permission(request_id, choice)
        await self._safe_decision(getattr(reply, "task_id", None), None, "choice", True)


class EventHub:
    """一条 SSE 订阅，扇给所有 App 连接。

    **只订一条**：每来一个连接就开一条 SSE 是纯浪费——事件内容完全一样，
    "谁该收哪条"的过滤规则在扇出这一侧（见 :meth:`AppClient.deliver`）。

    断线自己重连，带 ``after=<最后拿到的 seq>``，服务端补齐这中间的。
    """

    def __init__(self, tasks: TaskClient) -> None:
        self._tasks = tasks
        self._clients: set[AppClient] = set()
        self._after = 0
        self._task: asyncio.Task | None = None
        # 进程级的旁听者（2026-09-29）：播报分发器靠它在「有汇报要念了」的
        # 那一刻被叫醒，而不是干等下一轮 3 秒轮询。
        self._listeners: list[Callable[[ServerEvent], None]] = []

    def add_listener(self, listener: Callable[[ServerEvent], None]) -> None:
        self._listeners.append(listener)

    @property
    def clients(self) -> set[AppClient]:
        return self._clients

    def add(self, client: AppClient) -> None:
        self._clients.add(client)

    def discard(self, client: AppClient) -> None:
        self._clients.discard(client)

    def snapshot(self, now: float | None = None) -> dict:
        """此刻谁连着。Mac 控制台那条 ``status`` 帧的全部内容。

        **排序不是为了好看**：``self._clients`` 是个 set，迭代顺序由对象
        地址决定，每查一次都可能换个次序——控制台每 3 秒刷一次，列表就会
        自己跳来跳去，看着像连接在反复断开重连。按"连了多久"倒序（老的在
        上面），同时长时再按 peer，两次查询之间就是稳的。

        **不按设备去重**：一台设备完全可以同时开好几条连接（用户的 iPhone
        真的这么干过：同一台手机两个 CallSession），去重会把"两条连着"显示
        成"一条"，而那正是这个面板要如实回答的问题。
        """
        now = time.monotonic() if now is None else now
        clients = sorted(
            (client.snapshot(now) for client in self._clients),
            key=lambda row: (-row["connected_seconds"], row["peer"]),
        )
        return {"count": len(clients), "clients": clients}

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever(), name="event-hub")
        return self._task

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._tasks.aclose()

    async def run_forever(self) -> None:
        while True:
            try:
                async for event in self._tasks.events(self._after):
                    await self._fanout(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("事件流断开，稍后重连", error=str(exc), after=self._after)
            await asyncio.sleep(EVENT_RECONNECT_SECONDS)

    async def _fanout(self, event: ServerEvent) -> None:
        if event.seq <= self._after and event.type != "reset":
            # 号往回走了：只可能是 task-server 重启过（它的全局 seq 是进程内
            # 计数）。这时我们手上的游标毫无意义，让所有连接重拉一次全量。
            log.info("task-server 像是重启过，重拉全量", 旧游标=self._after, 新号=event.seq)
            self._after = event.seq
            for client in list(self._clients):
                await client.resync()
            return
        self._after = event.seq
        for client in list(self._clients):
            try:
                await client.deliver(event)
            except Exception:
                # 一个连接炸了不该连累其它连接收不到事件
                log.exception("推送事件失败", type=event.type)
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                log.exception("事件旁听者失败", type=event.type)


# 这个网关进程是什么时候起来的。模块在进程启动时导入，拿导入时刻当「启动
# 时刻」足够准（差的是毫秒级）。用 monotonic：墙钟被 NTP 拨一下，控制台上
# 「已运行 3 小时」不该跟着跳。
PROCESS_STARTED_AT = time.monotonic()


def gateway_health(now: float | None = None) -> dict:
    """``status`` 帧里除「谁连着」以外的那部分（Mac 控制台首页，2026-09-24）。

    - ``uptime_seconds``：网关进程跑了多久。**给秒数不给启动时刻**——Mac 那边
      拿自己的时钟去减一个服务端时刻，两边时钟一差就是负数。
    - ``asr``：识别服务最近是好是坏，见 :class:`voice_gateway.asr.AsrHealth`。
    - ``tts``：合成服务同一套，见 :class:`voice_gateway.tts.TtsHealth`。
    - ``usage``：今日用量与估算金额，见 :meth:`voice_gateway.usage.UsageLedger.snapshot`。
    - ``cloud_speech``（2026-11-29）：``{configured, missing}``，火山凭据配没配、缺哪几个（只有名字）。
    - ``version`` / ``build``（2026-12-06）：这个进程是哪一版、哪次构建（见 :mod:`voice_gateway.buildinfo`）。
      Mac App 拿 ``build`` 和自己包里的比，不一样就重启网关。

    老客户端不认这两个键，照旧只读 ``count`` / ``clients``。
    """
    now = time.monotonic() if now is None else now
    return {
        "uptime_seconds": max(0, int(now - PROCESS_STARTED_AT)),
        "asr": ASR_HEALTH.snapshot(),
        # 语音合成同一套（2026-10-03）：控制台「语音合成」那一行。
        "tts": TTS_HEALTH.snapshot(),
        # 云端语音配没配（2026-11-29）。没配时 asr / tts 两行照旧是 unknown（从来不会去打火山，
        # 也就不会记成「异常」；老控制台显示「未知」）；``missing`` 是缺的那几个环境变量**名**，从不带值。
        "cloud_speech": {"configured": settings.volc_configured, "missing": settings.volc_missing},
        # 今日花费（2026-09-28）。控制台「服务状态」那一行显示它。
        "usage": process_ledger().snapshot(),
        # 这个进程认哪些通话能力（2026-10-13）：控制台据此看出网关是不是老进程。
        "capabilities": gateway_capabilities(),
        **service_info(),
    }


# 进程内唯一的事件扇出。
#
# 全局的理由：它对应"这个网关进程和 task-server 之间的那一条 SSE"，天然是
# 单例；挂在每条连接上就会变成 N 条订阅。惰性创建是因为它要 asyncio 任务，
# 而模块导入时还没有事件循环。
_hub: EventHub | None = None


def event_hub() -> EventHub:
    global _hub
    if _hub is None:
        _hub = EventHub(TaskClient(settings.task_server_url))
        _hub.start()
    return _hub


# 进程内唯一的响铃会合点。和 _hub 同理：它对应"这个进程里正在响的那些铃"，
# 天然单例；挂在每条连接上的话，A 连接推的铃 B 连接就接不了。
_broker: ReportBroker | None = None


def report_broker() -> ReportBroker:
    global _broker
    if _broker is None:
        _broker = ReportBroker()
    return _broker


# 进程内唯一的真推送服务（2026-12-05）。推送关着（PUSH_ENABLED=false）时是 None。
# 惰性创建：设备表文件不存在时什么都不建，中继的 HTTP 客户端要到第一次推送才开。
_push: PushRinger | None = None

# push_test 每台设备最少隔多少秒。
PUSH_TEST_INTERVAL = 10.0


def push_service() -> PushRinger | None:
    global _push
    if not settings.push_enabled:
        return None
    if _push is None:
        _push = PushRinger(
            PushStore(
                settings.push_store_path,
                auth=auth_fingerprint(settings.ws_auth_token),
                ttl_days=settings.push_device_ttl_days,
            ),
            RelayClient(timeout=settings.push_timeout),
        )
    return _push


# 这个进程里的播报分发器（serve_forever 起的那一个）。进入持续通话时戳它一下：
# 挂断时没念完的汇报，重拨进来当场接着念（2026-09-30 问题 2）。
_dispatcher: AnnouncementDispatcher | None = None


def poke_dispatcher() -> None:
    if _dispatcher is not None:
        _dispatcher.poke()


async def hold_pending_reports() -> None:
    if _dispatcher is not None:
        await _dispatcher.hold_pending()


async def decline_late(task_id: str) -> None:
    push = push_service()
    if push is not None:
        push.cancel_missed(task_id)
    if _dispatcher is not None:
        await _dispatcher.declined_late(task_id)


def call_started() -> None:
    """有连接进入持续通话：没念完的、之前没接到的，现在念。"""
    if _dispatcher is not None:
        _dispatcher.new_call()
        job = asyncio.create_task(_stop_ringing_in_call(), name="call-started")
        _call_jobs.add(job)
        job.add_done_callback(_call_jobs.discard)


_call_jobs: set[asyncio.Task] = set()
# 接听回拨也会进通话，``call_start`` 和 ``report_accept`` 谁先到不一定：等这么久再收铃。
CALL_STARTED_GRACE = 2.0


async def _stop_ringing_in_call() -> None:
    await asyncio.sleep(CALL_STARTED_GRACE)
    if in_call_now():
        report_broker().withdraw_all("taken")


async def end_report_calls(clients) -> None:
    """分发器没有要念的了：在等下一条的那通汇报电话收线。"""
    for client in list(clients):
        end = getattr(client, "end_report_call", None)
        if end is None or getattr(client, "fetching_report", False):
            continue
        try:
            await end()
        except Exception:
            log.exception("请手机收线失败")


def app_dispatcher(hub: EventHub, tasks: TaskClient) -> AnnouncementDispatcher:
    """这个进程里的播报分发器：响铃（WS 直推 + 真推送）→ Bark 兜底（没有推送设备时）。

    **没有 SipNotifier**：拨电话要 ARI，那是 launchd 那个网关进程的事
    （:mod:`voice_gateway.__main__`）。两个进程各挂各的通道、各跑一个分发器，
    靠 task-server 的认领接口保证同一条播报只有一个进程去通知 ——
    ``owner="app"`` 就是认领时报的名。

    这样分而不是"一个进程挂三条通道"，是因为两个进程本来就得同时活着：
    电话入口在 Zoiper 退役前不能停，而 App 的 WS 服务端联调时要能随手重启。
    """
    push = push_service()
    if push is not None:
        relays = push.store.relays()
        log.info(
            "真推送已开",
            登记设备数=len(push.devices()),
            中继=[relay_host(r) for r in relays],
        )
    else:
        log.info("真推送关着（PUSH_ENABLED=false）")
    dispatcher = AnnouncementDispatcher(
        tasks,
        [
            # 响铃：WS 和真推送目标在同一轮里（2026-12-05）。
            WsNotifier(tasks, lambda: hub.clients, report_broker(), push=push),
            BarkNotifier(
                settings.bark_url,
                settings.bark_key,
                sound=settings.bark_sound,
                level=settings.bark_level,
                push=push,
            ),
        ],
        owner="app",
        # 有连接正在持续通话：这条播报就该在通话里当场念，别人的租约直接拿过来
        # （见 announcer 模块文档「持续通话里抢占」）。
        preempt=lambda _item: in_call_now(hub.clients),
        on_speech_give_up=lambda item: speech_give_up_banner(hub.clients, item),
        # 有人正在前台看这条汇报所属的会话：先不响，等 App 显示后记成已读（2026-10-05）。
        deferred=lambda item: viewed_now(hub.clients, item.agent_session_id),
        busy=lambda: any(c.fetching_report for c in hub.clients),
        on_drained=lambda: end_report_calls(hub.clients),
    )
    # 任务到了该念的状态（做完 / 出错 / 要你批准）：立刻叫醒分发器（2026-09-29）。
    # 以前最多干等一个轮询周期（3 秒），通话里这段空当门是开着的、状态栏写
    # 「在听你说」，汇报随后才冒出来。
    hub.add_listener(lambda event: dispatcher.poke() if wakes_dispatcher(event) else None)
    global _dispatcher
    _dispatcher = dispatcher
    return dispatcher


# 汇报重念几次都没念出来、放弃时给 App 的横幅（2026-09-29 第七轮）。
REPORT_UNSPOKEN_CODE = "report_unspoken"


def report_unspoken_message(item: PendingAnnouncement, lang: str = LANG_ZH) -> str:
    title = _report_title(item, lang)
    return t("report_unspoken", lang, what=title)


def _report_title(item: PendingAnnouncement, lang: str = LANG_ZH) -> str:
    """横幅里怎么称呼这条汇报：优先用任务的指令原文，没有就用稿子开头。"""
    for raw in (item.instruction, item.announcement):
        text = " ".join(str(raw or "").split()).rstrip("。.！!？?，,；;：: ")
        if text:
            return text if len(text) <= 24 else text[:24] + "…"
    return t("a_task", lang)


async def speech_give_up_banner(clients, item: PendingAnnouncement) -> None:
    """放弃重念：给每条在线的连接发一条横幅（``error`` 帧，App 照常显示、不念）。"""
    for client in list(clients):
        message = report_unspoken_message(item, getattr(client, "lang", LANG_ZH))
        try:
            await client.send_notice(message, code=REPORT_UNSPOKEN_CODE)
        except Exception:
            log.exception("横幅没发出去", task=item.task_id)


def wakes_dispatcher(event: ServerEvent) -> bool:
    """这条事件意味着待播报队列里多了一条。

    已经销账的不算（2026-10-05）：在 App 上看过、记成已读时 task-server 也会推一条
    task 事件（``announced: true``），那是一条从队列里**消失**的汇报。
    """
    if event.type != "task":
        return False
    if event.data.get("announced"):
        return False
    return report_category(str(event.data.get("status") or "")) is not None


def in_call_now(clients) -> bool:
    """有没有哪条能出声的连接此刻正在持续通话里。"""
    return any(c.can_report and c.in_call for c in clients)


def viewed_now(clients, agent_session_id: str | None) -> bool:
    """有没有哪条连接此刻正在前台看这个会话（2026-10-05）。"""
    if not agent_session_id:
        return False
    return any(getattr(c, "viewing_session_id", None) == agent_session_id for c in clients)


def _notifiers(conn: WsConnection):
    """session 的三个字幕钩子 → S→C 文本帧。抽出来单独可测，不必拖上 VAD。"""

    async def on_asr(t: Transcript) -> None:
        await conn.send_text("asr_final" if t.definite else "asr_partial", text=t.text)

    async def on_say_start(text: str) -> None:
        await conn.send_text("say_start", text=text)

    async def on_say_end() -> None:
        await conn.send_text("say_end")

    return on_asr, on_say_start, on_say_end


def _say_abort_notifier(conn: WsConnection):
    """``say_abort``：这句作废了，App 把已经缓冲的音频立刻清掉（2026-09-29）。

    网关这头停止合成、停止下发只管得住「还没发出去的」；已经到了手机、排在
    播放队列里的那几百毫秒要 App 自己清，不然就是「网关停了、手机还在念」。
    通话里 App 只清通话播放那一侧（``CallPlaybackEngine``），不碰主 rig。
    """

    async def on_say_abort(reason: str, *, speech_id: str | None = None) -> None:
        if speech_id is not None:
            # 手机本机播报（2026-10-21）：带上编号，手机只停这一句。
            await conn.send_text("say_abort", reason=reason, speech_id=speech_id)
        else:
            await conn.send_text("say_abort", reason=reason)

    return on_say_abort


def _call_state_notifier(conn: WsConnection, tasks: TaskClient | None = None):
    """``call_state`` 帧。通话中顺带报自动批准开着没（``auto_approve``）：

    App 状态栏在等批准时要显示「自动批准已开」的小标记，而 App 自己没有地方
    读这个开关。每次状态变化问一次 task-server（本机 GET，状态栏一次通话里
    也就变几十次）；问不到就不带这个键，App 那边就不显示标记——不编一个值。
    """

    async def on_call_state(active: bool, phase: str) -> None:
        fields: dict[str, object] = {"active": active, "phase": phase}
        if active:
            fields["capabilities"] = gateway_capabilities()
        if active and tasks is not None:
            try:
                fields["auto_approve"] = await tasks.auto_enabled()
            except TaskServerError as exc:
                log.debug("查不到自动批准开关，call_state 不带它", error=str(exc))
        await conn.send_text("call_state", **fields)

    return on_call_state


def _client_asr_notifiers(conn: WsConnection, ledger=None):
    """手机本机识别的三个钩子（2026-10-20）：``asr_mode`` 确认、``utterance_drop``、记一句账。"""

    async def on_asr_mode(client: bool) -> None:
        await conn.send_text("asr_mode", mode="client" if client else "server")

    async def on_utterance_drop(utterance_id: str, reason: str) -> None:
        await conn.send_text("utterance_drop", utterance_id=utterance_id, reason=reason)

    def on_client_utterance() -> None:
        if ledger is not None:
            ledger.note_client_asr()

    return on_asr_mode, on_utterance_drop, on_client_utterance


def _client_tts_notifiers(conn: WsConnection, ledger=None):
    """手机本机播报的三个钩子（2026-10-21）：``tts_mode`` 确认、``say`` 帧、记手机直连云端的字数。"""

    async def on_tts_mode(client: bool) -> None:
        await conn.send_text("tts_mode", mode="client" if client else "server")

    async def on_say(frame: dict) -> None:
        await conn.send_text("say", **frame)

    def on_client_tts_usage(chars: int, provider: str | None) -> None:
        if ledger is not None:
            ledger.note_client_tts(chars, provider)

    return on_tts_mode, on_say, on_client_tts_usage


def _uplink_notifier(conn: WsConnection):
    """上行出了问题（这一句一帧音频都没收到之类）时给 App 的一句人话。

    走 ``error`` 帧，``code=no_audio``：App 的横幅照常显示 message，不念。
    """

    async def on_notice(message: str) -> None:
        await conn.send_text("error", message=message, code="no_audio")

    return on_notice


def _call_vad() -> VoiceActivityDetector:
    """持续通话用的 VAD。

    ``min_silence_ms`` 故意给得很短：「停顿多久算说完」由门自己数
    （``CALL_HANGOVER_MS``，默认 1500ms），VAD 只回答「这一帧像不像人声」。
    两层都拖尾的话，实际收尾时间是两者相加，调参时会对不上。
    """
    return VoiceActivityDetector(
        start_threshold=settings.vad_start_threshold,
        end_threshold=settings.vad_end_threshold,
        start_windows=settings.vad_start_windows,
        min_silence_ms=64,
        # 真机上人声只有 -30 dBFS 上下，silero 8k 在这个音量上认得又晚又断续（2026-10-03）。
        input_max_gain=10 ** (settings.vad_input_max_gain_db / 20),
    )


class DecisionFeedback:
    """用户做了个决定之后，这条连接上该念什么（2026-09-29）。

    - **事件流看到的决定**（别的设备、别的通道，或者本连接的决定绕回来）：只撤回
      过时的「要你批准」，确认句由接下它的那条播报紧跟着念。
    - **本连接自己做的决定**（屏幕按钮、拨号键 1 / 2 / 5）：同样先撤回；没有播报
      接下（那句早念完了）的话——拨号键把固定确认句当回话念；屏幕按钮只在通话里
      念（不在通话里屏幕本身就是反馈，和以前一样不出声）。
    - 事件流先到一步、已经有人念了确认的，本连接这边不再念第二遍。
    """

    def __init__(
        self,
        session: Callable[[], CallSession],
        client: AppClient,
        book: RecallBook | None = None,
    ) -> None:
        self._session = session
        self._client = client
        self._tasks: set[asyncio.Task] = set()
        # 重听那本账（2026-10-01）：决定记在说那条请求的「上一条」上，按 0 时念
        # 「那条请求已经批准了」而不是原样重念。
        self._book = book

    def local_confirmation(self, task_id: str | None, kind: str | None) -> str | None:
        """本连接自己做了个决定：撤回过时的播报，返回还得自己念的确认句（没有就 None）。"""
        session = self._session()
        confirmation = decision_confirmation(kind)
        absorbed = session.retract(
            task_id=task_id,
            session_id=None if task_id else self._client.agent_session_id,
            all_decisions=task_id is None and kind == "auto",
            confirmation=confirmation,
            reason=f"已经决定（{kind}）",
        )
        if absorbed or confirmation is None or session.recently_retracted(task_id):
            return None
        return confirmation

    async def on_decision(
        self, task_id: str | None, session_id: str | None, kind: str | None, local: bool
    ) -> None:
        session = self._session()
        if self._book is not None:
            self._book.note_decision(
                task_id, session_id or (None if task_id else self._client.agent_session_id), kind
            )
        if not local:
            session.retract(
                task_id=task_id,
                session_id=session_id,
                confirmation=decision_confirmation(kind),
                generic=kind is None,
                reason=f"事件流：{kind or '不在等了'}",
            )
            return
        confirmation = self.local_confirmation(task_id, kind)
        if confirmation is None or not session.call_active:
            return
        # 决策确认是最高一档（2026-10-06 B3）：插到最前面，正在念的汇报 / 进度 / 重听让位。
        task = asyncio.create_task(
            session.say(confirmation, priority=SpeechPriority.CONFIRM), name="decision-confirm"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def dtmf_reply(self, reply: str | None, decided) -> str | None:
        """拨号键的回话：做成了决定就换成固定确认句（正在念的请求接下了就不重复）。"""
        if decided is None:
            return reply
        if self._book is not None:
            self._book.note_decision(
                decided.task_id,
                None if decided.task_id else self._client.agent_session_id,
                decided.kind,
            )
        confirmation = self.local_confirmation(decided.task_id, decided.kind)
        if decided.remaining:
            lang = getattr(self._session(), "lang", LANG_ZH)
            sep = " " if is_en(lang) else ""
            tail = t("remaining_short", lang, count=decided.remaining) + sep + localize(APP_DECISION_HELP, lang)
            return f"{localize(confirmation, lang)} {tail}" if confirmation else tail
        return confirmation

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


PROGRESS_REPEAT_DIGITS = frozenset({"3", "0"})


def app_dtmf_handler(
    router: DialogRouter,
    session: Callable[[], CallSession],
    client: AppClient,
    feedback: DecisionFeedback,
    desk: KeyDesk | None = None,
):
    """App 这条连接上一个热键（屏幕按钮、通话里的拨号键——同一帧 ``hotkey``）怎么处理。

    - 3 / 0（2026-10-01 第九轮）：交给 :class:`~voice_gateway.recall.KeyDesk`，回一个
      ``LazySpeech``——轮到它念时才现查现拼，规则见 recall 模块；
    - 其余走 DialogRouter；做成了决定就换成固定确认句（:class:`DecisionFeedback`）。
    """

    async def handle(digit: str):
        if desk is not None and digit in PROGRESS_REPEAT_DIGITS:
            lazy = desk.lazy(digit)
            if lazy is not None:
                return lazy
        router.take_decision()
        try:
            reply = await router.handle_dtmf(digit)
        finally:
            # 按了 5（或者 1 / 2 让状态变了）：状态栏的「自动批准已开」跟上。
            # 状态本身会随 session 事件变，这里只补「状态没变、开关变了」那一种。
            # 放 finally：开关在服务端已经切了、网关这头却抛了异常时，
            # 标记也得按真实状态刷（2026-09-30，之前抛了就不刷，关掉了
            # 标记还挂着「已开」）。
            await session().refresh_call_state()
            if digit == "5":
                # 通话外也要让「自动」按钮跟上真实状态——不管这次切成功
                # 没有、网关这头有没有抛（2026-09-30）。
                await client.send_auto_state()
        decided = router.take_decision()
        spoken = feedback.dtmf_reply(reply, decided)
        if spoken and (decided is not None or digit == "5"):
            # 做成了决定、或者切了自动批准开关：这句是决策确认（2026-10-06 B3），
            # 最高一档，正在念的汇报 / 进度 / 重听让位。
            return Urgent(spoken)
        return spoken

    return handle


# 语音合成永久不可用（额度用完、鉴权失败）时给 App 的横幅（2026-10-03）。
TTS_UNAVAILABLE_CODE = "tts_unavailable"


class BudgetNotice:
    """超限人话的节流：同一句话一分钟内只给这条连接送一次。

    按住说话每按一次都会撞一次上限，每次都弹一条一样的横幅只是噪音。
    """

    def __init__(
        self, conn: WsConnection, *, interval: float = 60.0, code: str = "budget"
    ) -> None:
        self._conn = conn
        self._interval = interval
        self._code = code
        self._sent: dict[str, float] = {}

    async def __call__(self, message: str) -> None:
        now = time.monotonic()
        last = self._sent.get(message)
        if last is not None and now - last < self._interval:
            return
        self._sent[message] = now
        log.warning("给 App 发横幅", code=self._code, 人话=message[:30])
        await self._conn.send_text("error", message=message, code=self._code)


class CloudSpeechNotice:
    """「这台 Mac 没配云端语音」的横幅（2026-11-29）：**一条连接只发一次**。

    要用到网关识别 / 合成的地方（按下说话送了音频、开了持续通话、要念一句、手机本机识别
    退回火山）都会来敲它；第一次发一帧 ``error {code: cloud_speech_unavailable}``，之后一律
    不响。话按这条连接此刻的语言说，Mac 版和手机各一句（Mac 版没有本机语音可开）。
    """

    def __init__(self, conn: WsConnection) -> None:
        self._conn = conn
        self.sent = False

    async def __call__(self, *_ignored: object) -> None:
        # ``*_ignored``：CachedTts 的 on_fatal 会递一句人话过来，这里用自己的。
        if self.sent:
            return
        self.sent = True
        key = "cloud_speech_off_mac" if getattr(self._conn, "platform", None) == "macos" else "cloud_speech_off_phone"
        lang = getattr(self._conn, "lang", LANG_ZH)
        log.info("告诉 App：云端语音没配", platform=getattr(self._conn, "platform", None), lang=lang)
        await self._conn.send_text("error", message=t(key, lang), code=ERROR_CODE_CLOUD_SPEECH)


def _make_session(
    conn: WsConnection,
    asr: AsrSession,
    tts,
    router: DialogRouter,
    context: CallContext,
    on_control=None,
    *,
    agent_state=None,
    on_interrupt=None,
    tasks: TaskClient | None = None,
    dtmf_handler=None,
    lazy_digits: frozenset[str] = frozenset(),
    ledger=None,
    server_asr: bool = True,
    on_speech_unavailable=None,
) -> CallSession:
    on_asr, on_say_start, on_say_end = _notifiers(conn)
    on_asr_mode, on_utterance_drop, on_client_utterance = _client_asr_notifiers(conn, ledger)
    on_tts_mode, on_say, on_client_tts_usage = _client_tts_notifiers(conn, ledger)
    return CallSession(
        WsTransport(conn, on_control=on_control),
        context,
        asr=asr,
        tts=tts,
        # 不跑 VAD：这条路上「开口了没」和「说完了没」都由按钮直接给出，
        # 没有需要靠声学去猜的东西。电话链路照旧。
        vad=None,
        responder=router,
        dtmf_handler=dtmf_handler or router.handle_dtmf,
        # **不在这里问候**。CallSession 一起来就念的话，那一刻 App 还停在
        # 会话列表页 —— 二进制帧到了没人放，用户从头到尾没听见「你好，我在」。
        # 语义上这句话属于「进了会话」，所以挪到第一次 session_open 绑定成功
        # 之后再说（见 run_session 里的 bound()）。
        greeting="",
        on_asr=on_asr,
        on_say_start=on_say_start,
        on_say_end=on_say_end,
        # 松手补静音的时长要盖过 ASR 的 end_window，多给 300ms 余量。
        ptt_endpoint_seconds=settings.volc_asr_end_window_ms / 1000 + 0.3,
        # 持续通话（2026-09-28）：VAD 只在 call_start 之后才建。
        call_vad_factory=_call_vad,
        call_greeting=CALL_GREETING,
        call_preroll_ms=settings.call_preroll_ms,
        call_hangover_ms=settings.call_hangover_ms,
        call_unmute_guard_ms=settings.call_unmute_guard_ms,
        on_call_state=_call_state_notifier(conn, tasks),
        on_notice=_uplink_notifier(conn),
        # 按住打断（2026-09-28）：门看绑着的会话在不在干活；打断时停掉它。
        agent_state=agent_state,
        on_interrupt=on_interrupt,
        on_say_abort=_say_abort_notifier(conn),
        on_call_started=call_started,
        lazy_digits=lazy_digits,
        # 手机本机识别（2026-10-20）：hello 里说了要用就从一开始就是文字模式——
        # 一条火山连接都不开（进会话页的预握手也不做）。
        client_asr=conn.client_asr,
        on_asr_mode=on_asr_mode,
        on_utterance_drop=on_utterance_drop,
        on_client_utterance=on_client_utterance,
        # 手机本机播报（2026-10-21）：hello 里说了要用就从一开始就是——一句火山 TTS
        # 都不合成，每句话发 say，等手机念完。
        client_tts=conn.client_tts,
        on_say=on_say,
        on_tts_mode=on_tts_mode,
        on_client_tts_usage=on_client_tts_usage,
        # 云端识别没配（2026-11-29）：通话里不跑 VAD，要用时说一声。
        server_asr=server_asr,
        on_speech_unavailable=on_speech_unavailable,
    )


async def run_session(conn: WsConnection) -> None:
    """握手通过之后，为这条连接跑一次完整会话。"""
    call_uuid = str(uuid.uuid4())
    context = CallContext(
        call_uuid=call_uuid,
        channel_id=f"ws-{call_uuid[:8]}",
        # 主叫号码这条链路没有，先用设备令牌占位（M4 之后可换成账号标识）。
        caller_number=conn.device_token or "app",
        direction="inbound",
    )
    clog = log.bind(uuid=call_uuid, peer=conn.peer)
    clog.info("App 会话开始")

    tasks = TaskClient(settings.task_server_url)
    # 这条连接的语言（2026-11-28）：hello.lang 报了英文就从第一个请求起带请求头。
    tasks.lang = conn.lang
    hub = event_hub()
    client = AppClient(conn, tasks, hub=hub)
    hub.add(client)
    # **重复连接不踢旧的**（2026-09-17 定的，把理由写在这儿，免得下次又从头推）。
    #
    # 起因是一部 iPhone 上同时挂着两条 ESTABLISHED 的 WS（相隔 28 秒建立）：
    # 退到后台的那条没断——iOS 这个 target 开着 `audio` 后台模式，进程不死、
    # 连接也不断——用户重开 App 又连了一条。想踢掉旧的，先得回答"哪两条算
    # 同一个客户端"，而这个问题现在没有答案：
    #
    # 1. **没有身份可依据**。`hello` 里那个 `device_token` 两个平台都传的是
    #    nil（`GatewayClient.openSocket()` 写死 `deviceToken: nil`），它是留给
    #    APNs 的坑，从来没填过。
    # 2. **退而求其次按来源 IP 踢是错的**。本机联调的日常形态就是 Mac App 和
    #    `scripts/ws-client.py` 同时连 127.0.0.1，按 IP 去重会把其中一个踢掉；
    #    NAT 后面的局域网同理。
    # 3. **"同一个 agent 会话"更不能当依据**：Mac 和 iPhone 同时看同一个会话
    #    是明确支持的正常场景（菜单栏控制台那段注释还特意写了"逐条列，不按
    #    设备去重"）。
    #
    # 而且一条挂着的旧连接本身并不会抢什么：播报是广播给所有能出声的连接、
    # 谁先 `report_accept` 谁播，没人接的那条不影响别人。
    #
    # **那笔"真正的代价"现在已经不存在了**（2026-09-18 补记）。写下上面这段
    # 时，每条 App 连接都吊着一条常驻 ASR 会话、靠保活静音按 1:1 喂着，两条
    # 连接就是两份音频时长在烧——而那正是同一天烧光用户终身配额的成因。当时
    # 把它记成"另一件事（ASR 会话该不该随空闲收起来）"，那件事现在做完了：
    # ASR 请求跟着一次「按住说话」走，空闲的连接不开任何会话。所以一条僵尸
    # 连接如今真的不花钱了，就更没有理由去"猜哪条是僵尸然后踢掉"。
    #
    # 现在只做一件事：把"此刻有几条连着"打进日志。之前这个数只能在 Mac 上
    # 开菜单栏面板、或者去 lsof 里数，网关日志里一个字都没有。
    clog.info("这条连接已入列", 在线连接数=len(hub.clients))
    try:
        # 握手之后的第一帧就是会话列表：App 首页要立刻有东西可显示，
        # 而不是先白一屏再等它自己去问。
        await client.send_session_list()
        # 连上来的时候可能已经有东西在等人按了。不补这一发，模型会一直
        # 阻塞在那次调用上，而屏幕上什么都没有。
        await client.send_pending_permissions()
        # 自动批准开没开：会话页的「自动」切换按钮从连上那一刻起就得是真实状态
        # （2026-09-30，以前通话外根本没有这个值）。
        await client.send_auto_state()
        # 这个网关认哪些能力（2026-10-20）：App 据此决定能不能用手机本机识别。
        # cloud_speech（2026-11-29）：这台 Mac 配没配火山凭据，没配 = 只有手机本机语音有声音。
        cloud_speech = settings.volc_configured
        await conn.send_text("capabilities", **capabilities_fields(cloud_speech))
        # 真推送（2026-12-05）：这台设备又来了，记一下；它的登记要是不能用了（中继说 handle
        # 失效），告诉它去重新登记。
        await client.push_hello()

        async def on_asr_fatal(error: AsrFatalError) -> None:
            """ASR 撞上永久性错误（配额没了、鉴权不过）：立刻告诉用户。

            **送的是中文人话，不是 `error.detail`**。仓库里已经有一笔技术债是
            「英文 API 错误被 TTS 原样念出来」，这条新错误不许掉进同一个坑：
            它只走 `error` 文本帧到 App 的横幅上，谁都不许把原文交给 say()。
            """
            clog.error(
                "ASR 永久性错误，这条连接不再识别",
                code=error.code,
                detail=error.detail,
            )
            with contextlib.suppress(Exception):
                await conn.send_text("error", message=error.user_message)

        ledger = process_ledger()
        budget_notice = BudgetNotice(conn)
        # 语音合成额度用完的横幅（2026-10-03）：冷静期里每条汇报都会撞一次，
        # 同一条连接五分钟内只弹一次。
        tts_notice = BudgetNotice(conn, code=TTS_UNAVAILABLE_CODE, interval=300.0)
        # 云端语音没配（2026-11-29）：识别、合成、通话哪个先用到都敲它，一条连接只响一次。
        # AsrSession / TtsClient 自己看凭据，一条火山连接都不开。
        speech_notice = CloudSpeechNotice(conn)
        if not cloud_speech:
            clog.info(
                "云端语音没配：这条连接只有手机本机识别 / 播报有声音",
                client_asr=conn.client_asr,
                client_tts=conn.client_tts,
            )

        async with (
            AsrSession(
                asr_credentials(settings),
                end_window_size_ms=settings.volc_asr_end_window_ms,
                force_to_speech_time_ms=settings.volc_asr_force_to_speech_ms,
                # App 这条路：空闲时**根本不开** ASR 请求，按下说话才开。
                # 这两个 False 是这次配额事故的止血点，各堵一个静音来源：
                # 一个是「连着就开会话然后靠保活静音吊着」，一个是
                # `_catch_up` 按墙钟补静音（那是给会丢帧的 SIP 链路用的，
                # App 自己按 20ms 送帧，不缺那一段）。
                connect_on_enter=False,
                pad_uplink=False,
                on_fatal=on_asr_fatal,
                usage=ledger,
                on_budget=budget_notice,
                on_unconfigured=speech_notice,
            ) as asr,
            TtsClient(
                tts_credentials(settings),
                voice=settings.volc_tts_voice_type,
                speed_ratio=settings.volc_tts_speed_ratio,
                response_timeout=settings.volc_tts_response_timeout,
                usage=ledger,
                # 额度用完 / 鉴权失败记进进程级健康状态，冷静期内不再去合成（2026-10-03）。
                health=TTS_HEALTH,
                # 手机本机播报（2026-10-21）：一句都不在这里合成，连接也别先开。
                # 云端语音没配（2026-11-29）：更不开。
                connect_on_enter=cloud_speech and not conn.client_tts,
            ) as volc_tts,
        ):
            # 固定句走磁盘缓存，命中不花钱（2026-09-28）。
            tts = CachedTts(
                volc_tts,
                settings.tts_cache_path,
                voice=settings.volc_tts_voice_type,
                speed_ratio=settings.volc_tts_speed_ratio,
                usage=ledger,
                on_budget=budget_notice,
                # 没配火山时合成只会撞 TtsNotConfigured：换成那条「云端语音没配」的一次性横幅。
                on_fatal=tts_notice if cloud_speech else speech_notice,
            )
            # voice_decisions=False：App 这条路上批准 / 否决只认按键和屏幕按钮，
            # 说出口的话不再被当成批准（2026-09-28 晚，见 dialog.DialogRouter）。
            router = DialogRouter(tasks, context.caller_number, voice_decisions=False)
            router.awaiting_decision = lambda: client.agent_status == AGENT_WAITING

            # 按 3 进度 / 按 0 重听（2026-10-01 第九轮）：只看这条连接绑着的会话。
            desk = KeyDesk(
                tasks,
                lambda: client.agent_session_id or router.agent_session_id,
                recall_book(),
            )
            client.recall = desk
            # 说出口的「进度怎么样了」和按 3 同一份话术（只看绑着的会话）。
            router.progress_text = desk.progress_text

            # 决定下来之后：撤回过时的播报、念确认（2026-09-29）。
            feedback = DecisionFeedback(lambda: session, client, desk.book)

            handle_dtmf = app_dtmf_handler(router, lambda: session, client, feedback, desk)

            async def interrupt_agent() -> None:
                # 派活对准的是 router 那个会话（没 session_open 就派活时服务端
                # 替它选的也在那儿），绑定的优先。
                await client.interrupt_agent(client.agent_session_id or router.agent_session_id)
                # 停成功了（失败会抛，到不了这里）：松手后那句是新指令，别被
                # 「还在等批准」挡掉。
                router.note_interrupted()

            session = _make_session(
                conn,
                asr,
                tts,
                router,
                context,
                on_control=client.handle_control,
                agent_state=lambda: client.agent_status,
                on_interrupt=interrupt_agent,
                tasks=tasks,
                dtmf_handler=handle_dtmf,
                lazy_digits=PROGRESS_REPEAT_DIGITS,
                ledger=ledger,
                server_asr=cloud_speech,
                on_speech_unavailable=speech_notice,
            )
            if getattr(session, "client_asr", False):
                # hello 里要了手机本机识别：确认一声，App 收到才停送音频（2026-10-20）。
                clog.info("这条连接用手机本机识别，不开火山")
                await conn.send_text("asr_mode", mode="client")
            if getattr(session, "client_tts", False):
                # hello 里要了手机本机播报：确认一声，App 收到才自己合成（2026-10-21）。
                clog.info("这条连接用手机本机播报，不调火山 TTS")
                await conn.send_text("tts_mode", mode="client")
            client.on_agent_status = session.agent_state_changed
            # 过时的播报要撤回、汇报马上要念时别闪「在听」（2026-09-29）。
            client.report_tracker = session
            client.on_decision = feedback.on_decision
            client.on_report_expected = session.expect_report
            client.on_task_status = session.retract_progress
            # agent 发来图（2026-11-01）：通话里念一句「发来一张图」。排最低一档（和按 3 进度、
            # 按 0 重听同档）：不打断正在念的任何一句，排在后面；汇报 / 请求来了它让位、丢掉
            # （只是个提示，晚了就没意义了）。一条事件只念一次。
            cue_tasks: set[asyncio.Task] = set()

            def agent_image_arrived(count: int) -> None:
                if not session.call_active:
                    return
                cue = asyncio.create_task(
                    session.say(agent_image_cue(count, session.lang), priority=SpeechPriority.RECALL),
                    name="agent-image-cue",
                )
                cue_tasks.add(cue)
                cue.add_done_callback(cue_tasks.discard)

            client.on_agent_image = agent_image_arrived

            async def apply_language(lang: str) -> None:
                """hello.lang / set_language（2026-11-28）：这条连接上说话的、听话的、
                问 task-server 的，一起换成这门语言，再回一帧 ``language``。"""
                conn.lang = lang
                tasks.lang = lang
                router.lang = lang
                desk.lang = lang
                session.lang = lang
                both_on_phone = bool(
                    getattr(session, "client_asr", False) and getattr(session, "client_tts", False)
                )
                if lang in CLIENT_SPEECH_LANGS and not both_on_phone:
                    clog.warning("这门语言要手机本机语音，这条连接还在用火山", lang=lang,
                                 client_asr=getattr(session, "client_asr", False),
                                 client_tts=getattr(session, "client_tts", False))
                await client.send_language(client_speech=both_on_phone)

            client.on_language = apply_language
            if conn.lang_declared:
                await apply_language(conn.lang)
            # 问候语的任务。留着引用有两个用处：不留的话 asyncio 只持弱引用，
            # 任务可能在念完前被回收；连接断了也要把它取消掉，否则 run_session
            # 已经返回了还有人在往一条死连接上推音频。
            greeting_task: asyncio.Task | None = None
            # 「这次进会话已经问候过了」——不是"这条 WS 连接活过没有"。
            # session_close 会把它重置（见 unbound）：用户退出会话页再进
            # 下一个，还是该听到「你好，我在」，这是 M6 验收报的坑——之前
            # 一条连接只在第一次绑定时问候，退出重进就哑了。同一次进入里
            # A→B 直接切会话不重置：换一次会话说一遍会成复读机。
            greeted = False

            # 被掐掉、还在收尾的问候（2026-12-22）。取消一句话不是一瞬间的事：它要给手机
            # 发 ``say_abort``（清掉已经缓冲 / 正在念的那句）和 ``say_end``，手机收得慢时
            # 这两帧会在发送上等一会儿。**一个任务只取消一次**：收尾途中再 cancel 一下，
            # 那两帧就没了——手机本机播报时上一句没人叫停，和下一句问候接着念成两遍。
            # 所以掐掉的任务挪到这里、不再碰它；下一句问候排在话筒后面，等它收完尾才开口。
            retired_greetings: set[asyncio.Task] = set()

            def stop_greeting() -> None:
                nonlocal greeting_task
                task, greeting_task = greeting_task, None
                if task is None or task.done():
                    return
                task.cancel()
                retired_greetings.add(task)
                task.add_done_callback(retired_greetings.discard)

            def start_greeting() -> None:
                nonlocal greeting_task
                # 上一句问候还没念完就被打断（close 又立刻 open）：那半句
                # 已经没有意义了，掐掉它，别让新旧两句「你好，我在」叠着念。
                stop_greeting()
                greeting_task = asyncio.create_task(
                    session.say(DEFAULT_GREETING), name="ws-greeting"
                )

            def bound(agent_session_id: str) -> None:
                nonlocal greeted
                # 之后这条连接派的活都归这个会话
                router.agent_session_id = agent_session_id
                # 进了会话页，多半马上要说话：先把 ASR 的手握好（只握手、不开请求、
                # 不送音频——不花钱；2026-10-03 第二轮，见 asr.SPARE_MAX_AGE）。
                prewarm = getattr(session, "prewarm_asr", None)
                if callable(prewarm):
                    prewarm("进入会话")
                # 只问候「这次进来」的第一次。换会话（列表页点进另一个）也走
                # 这条路，每换一次说一遍「你好，我在」就成了复读机。
                if greeted:
                    return
                greeted = True
                start_greeting()

            def report_bound(agent_session_id: str) -> None:
                """接听一条播报顺带把连接绑到它的会话——只对准会话，不问候。

                问候语和播报稿抢的是同一条音频通道：接了一条播报，用户第一句
                该听到的是播报内容，不该被一句「你好，我在」抢了先。
                """
                router.agent_session_id = agent_session_id

            def unbound() -> None:
                """``session_close``：退出会话页。

                「已经问候过」说的是"这次进的这个会话"，不是"这条 WS 连接
                活着"——退出去再进下一个会话，还是该听到「你好，我在」。
                问候还没念完就被这一下打断的话，没念完的那半句没有意义，
                直接掐掉，省得它跟下一次的问候撞在一起变成两句叠着念。
                """
                nonlocal greeted
                greeted = False
                stop_greeting()

            client.on_bind = bound
            client.on_report_bind = report_bound
            client.on_unbind = unbound
            # 进会话页补历史放后台，读循环不等它（见 AppClient.replay_in_background）。
            client.replay_in_background = True
            # 念播报稿走 CallSession.report —— 和电话回拨「把播报稿当开场白
            # 念完再销账」是同一套语义、同一份实现，不另写一份。
            client.on_report = session.report
            client.on_request_read = lambda task_id: router.focus_on(task_id)
            client.call_probe = lambda: session.call_active

            async def on_agent_session(agent_session_id: str) -> None:
                """App 没发 session_open 就派活时，服务端替它选了一个会话。

                回一帧告诉它绑到了哪个——不然它的终端页不知道该订哪条
                transcript，会一直空着。
                """
                if client.agent_session_id == agent_session_id:
                    return
                with contextlib.suppress(TaskServerError):
                    await client.bind(await tasks.get_agent_session(agent_session_id))

            router.on_agent_session = on_agent_session
            # 和电话侧一致：每次会话开始先拉一遍待决策，上通电话没批完的
            # 这通还能接着按。
            await router.arm()
            # 冷启动直达：Bark 通知点开、URL scheme 唤起，hello 里带着
            # 「我是来听这条的」。等同一次 report_accept，但要等语音链路起来
            # 之后再念——所以在这儿，不在握手那一步。
            #
            # 不 await：念一条播报要好几秒，堵在这里 session.run() 还没开始，
            # 用户按住说话的帧全丢了；而 say() 内部有播放锁，和问候语不会打架。
            report_task: asyncio.Task | None = None
            if conn.open_report:
                clog.info("冷启动直达播报", task=conn.open_report)
                report_task = asyncio.create_task(
                    client.accept_report(conn.open_report, hold=conn.open_report_hold),
                    name="ws-open-report",
                )
            try:
                await session.run()
            finally:
                if report_task is not None and not report_task.done():
                    report_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await report_task
                client.stop_replay()
                # 连接收线：念着的、收尾中的问候都不等了。
                stop_greeting()
                for task in list(retired_greetings):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                for cue in list(cue_tasks):
                    cue.cancel()
                await feedback.aclose()
    finally:
        hub.discard(client)
        if client.viewing_session_id is not None:
            # 正在看的那台断了：先前因为「有人在看」按住没响的汇报，该照常响了。
            poke_dispatcher()
        await tasks.aclose()
        process_ledger().flush()
        clog.info("App 会话结束")


_CUE_NUMBERS = {1: "一", 2: "两", 3: "三", 4: "四", 5: "五", 6: "六"}


def agent_image_cue(count: int, lang: str = LANG_ZH) -> str:
    """agent 发来图时通话里念的那一句（2026-11-01）。"""
    if is_en(lang):
        # 英文不用把数念成字（2026-11-28）：TTS 自己会念数字。
        if count == 1:
            return t("agent_image_one", lang)
        return t("agent_image_many", lang, count=count) if count > 1 else t("agent_image_some", lang)
    return f"发来{_CUE_NUMBERS.get(count, '几')}张图"


def _close_fields(ws: ServerConnection) -> dict[str, object]:
    """连接关闭的原因，拆成日志字段。

    ``close_code`` / ``close_reason`` 是 websockets 认定的那一个：收到过对端的
    关闭帧就是对端的，没收到（对端消失、keepalive 超时）就是 1006。所以另记
    「收到的」和「发出的」各一份——keepalive 超时时我们发的是 ``1011
    keepalive ping timeout``，对端什么也没回，只看 close_code 只会看到 1006。
    """
    protocol = ws.protocol
    rcvd, sent = protocol.close_rcvd, protocol.close_sent
    return {
        "close_code": ws.close_code,
        "close_reason": ws.close_reason or None,
        "rcvd": f"{rcvd.code} {rcvd.reason}".strip() if rcvd else None,
        "sent": f"{sent.code} {sent.reason}".strip() if sent else None,
        # 谁先关的：True = 对端先发的关闭帧（App 主动断 / 退出），False = 我们先关
        # （会话结束、keepalive 超时），None = 至少一边没有关闭帧（链路直接没了）。
        "对端先关": protocol.close_rcvd_then_sent,
    }


async def _handle(ws: ServerConnection) -> None:
    conn = WsConnection(ws)
    log.info("WS 连接建立", peer=conn.peer)
    # 记连接时长和断开原因用（2026-10-19，远程连接不稳）。peer 先存一份：
    # 连接一关 remote_address 可能就拿不到了。
    started = time.monotonic()
    peer = conn.peer
    try:
        await conn.handshake(settings.ws_auth_token)
    except WsClientTooOld:
        log.warning(
            "WS 拒绝太旧的 App",
            peer=conn.peer,
            platform=conn.platform,
            app=conn.app.as_dict() if conn.app else None,
        )
        with contextlib.suppress(Exception):
            await conn.send_text(
                "error", message=t("client_too_old", conn.lang), code=ERROR_CODE_CLIENT_TOO_OLD
            )
            await ws.close(code=CLOSE_CLIENT_TOO_OLD, reason="client too old")
        return
    except WsUnauthorized as exc:
        # 不打对端发来的 token：日志里只说「不对」，不说「是什么」。
        log.warning("WS 鉴权失败", peer=conn.peer, error=str(exc))
        with contextlib.suppress(Exception):
            await conn.send_text(
                "error", message=conn.handshake_error_text(exc), code=ERROR_CODE_UNAUTHORIZED
            )
            await ws.close(code=CLOSE_UNAUTHORIZED, reason="unauthorized")
        return
    except WsProtocolError as exc:
        log.warning("WS 握手失败", peer=conn.peer, error=str(exc))
        with contextlib.suppress(Exception):
            await conn.send_text(
                "error", message=conn.handshake_error_text(exc), code=ERROR_CODE_HANDSHAKE
            )
            await ws.close(code=CLOSE_HANDSHAKE_FAILED, reason="handshake failed")
        return

    log.info(
        "WS 握手通过",
        peer=conn.peer,
        platform=conn.platform,
        带设备令牌=bool(conn.device_token),
        device=device_short(conn.device_id),
        app=conn.app.as_dict() if conn.app else None,
    )
    if client_newer(conn.app):
        # App 比这个网关新（2026-12-06）：照常服务，靠 capabilities 降级；App 那边会提示更新 Mac。
        log.warning("WS 这个 App 的协议比网关新，照常服务", peer=conn.peer, app=conn.app.as_dict())
    try:
        await run_session(conn)
    except Exception as exc:
        # 光关连接的话，客户端只看到一次无缘由的断线 —— 实测最常见的原因是
        # 火山凭据不对（ASR 握手 401），不说出来只能去翻网关日志。
        log.exception("WS 会话异常终止", peer=conn.peer)
        with contextlib.suppress(Exception):
            await conn.send_text("error", message=t("session_crashed", conn.lang, error=exc))
    finally:
        with contextlib.suppress(Exception):
            await ws.close()
        # 以前断开这一侧一个字都不记：iOS 走 DERP 中继时持续通话每 ~42 秒断一次，
        # 日志里只有一串「连接建立」，看不出是谁关的、为什么关、连了多久
        # （2026-10-19，远程连接不稳）。
        with contextlib.suppress(Exception):
            log.info(
                "WS 连接关闭",
                peer=peer,
                platform=conn.platform,
                时长秒=round(time.monotonic() - started, 1),
                **_close_fields(ws),
            )


def _is_loopback(host: str) -> bool:
    """这个监听地址是不是只有本机能连上。"""
    if host in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # 空串（= 所有网卡）、或者解析不了的主机名。拿不准的时候按「对外」算：
        # 这道闸宁可误伤一次让人去改配置，也不能漏放一个对全网敞开的口子。
        return False


def _insecure_bind_reason(host: str, token: str) -> str | None:
    """对外监听却没设 token 时，返回该拒绝启动的理由；配置没问题返回 ``None``。

    为什么要拦：这个端口后面接的是 Claude Code —— 连上来就能派活、能改文件。
    从前它是手动起的临时进程，谁起谁看着，风险有限；现在它是开机自启的常驻
    服务，暴露面的性质变了。``0.0.0.0`` + 无 token 意味着同网段任何人都能对着
    它下命令，而这种口子一旦静悄悄地开着，没人会发现。所以宁可响亮地失败。
    """
    if _is_loopback(host) or token:
        return None
    # 英文在前（2026-12-12）：这段会出现在 Windows 窗口的「启动失败」卡片里。
    return (
        f"The gateway will not start: it would listen on {host or 'every network adapter'} "
        "without a connection token (WS_AUTH_TOKEN is empty).\n"
        "Anyone on the same network could then send tasks to the coding agent on this computer.\n"
        "Set WS_AUTH_TOKEN in .env (the Ahoy app on the computer creates one for you), "
        "or set WS_HOST=127.0.0.1 to use it from this computer only.\n"
        "\n"
        f"WS 网关拒绝启动：绑定地址 {host or '(所有网卡)'} 不是回环地址，"
        "而 WS_AUTH_TOKEN 是空的。\n"
        "这个端口后面接的是 Claude Code —— 连上来就能派活、能改文件。\n"
        "同网段任何人都能连上来下命令，所以这里不放行。改 .env，两条路选一条：\n"
        "  1) 要让手机连（Tailscale）：设一个 token，App 设置页里填同一个。\n"
        "       python3 -c 'import secrets; print(\"WS_AUTH_TOKEN=\" + secrets.token_urlsafe(32))' >> .env\n"
        "     再把 WS_HOST 收窄到 Tailscale 地址（`tailscale ip -4` 的结果），别留 0.0.0.0。\n"
        "  2) 只在本机联调：WS_HOST=127.0.0.1，回环地址不要求 token。"
    )


def log_cloud_speech_status() -> bool:
    """启动时说一句云端语音（火山）开没开（2026-11-29）。返回开没开。

    以前凭据空着网关直接拒绝启动，README 只好教人填个 ``unused`` 占位——那样网关会真去打
    火山、换回一串看不懂的鉴权错误。现在没配就是一种正常状态：网关照常起，只有开了手机本机
    识别和本机播报的 iPhone 有声音。只填了一个当没配，并说出缺的是哪个（只报名字，不碰值）。
    """
    missing = settings.volc_missing
    if not missing:
        log.info("云端语音（火山）已配置")
        return True
    if len(missing) == 1:
        log.warning(
            f"Cloud speech is off: only half of the Volcano credentials are set ({missing[0]} is missing). "
            "Speech works on an iPhone that uses on-device recognition and speech. "
            f"/ 火山凭据只填了一半，缺 {missing[0]}：按没配处理，云端语音关着——"
            "只有开了手机本机识别和本机播报的 iPhone 有声音，其余连接只有文字",
            缺=missing,
        )
    else:
        log.warning(
            "Cloud speech is off (no Volcano credentials). This is normal: "
            "speech works on an iPhone that uses on-device recognition and speech. "
            "/ 未配置火山凭据（VOLC_APP_ID / VOLC_ACCESS_TOKEN）：云端语音关着——"
            "只有开了手机本机识别和本机播报的 iPhone 有声音，其余连接只有文字",
            缺=missing,
        )
    return False


async def check_push_relays() -> None:
    """启动时看一眼登记过的手机用的那几个中继（``GET /v1/info``）。没有登记就什么都不做。"""
    push = push_service()
    if push is None:
        return
    for relay in push.store.relays():
        status = await push.client.info(relay)
        if status == 200:
            log.info("推送中继在线", relay=relay_host(relay))
        else:
            log.warning("推送中继连不上或不对劲", relay=relay_host(relay), status=status)


async def serve_forever(host: str, port: int) -> None:
    cloud_speech = log_cloud_speech_status()

    hub = event_hub()
    dispatcher = app_dispatcher(hub, TaskClient(settings.task_server_url))
    announcer = asyncio.create_task(dispatcher.run_forever(), name="app-announcer")
    # 登记过的手机用的中继在不在（2026-12-05）：启动时 GET /v1/info 看一眼，只记状态码。
    relay_check = asyncio.create_task(check_push_relays(), name="push-relay-check")
    try:
        async with serve(
            _handle,
            host,
            port,
            ping_interval=WS_PING_INTERVAL,
            ping_timeout=WS_PING_TIMEOUT,
            max_size=WS_MAX_FRAME_BYTES,
        ):
            log.info(
                "WS 已监听",
                host=host,
                port=port,
                鉴权="on" if settings.ws_auth_token else "off",
                Bark="on" if settings.bark_key else "off",
                云端语音="on" if cloud_speech else "off",
            )
            await asyncio.Future()  # 一直跑到进程被取消
    finally:
        relay_check.cancel()
        announcer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await announcer
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await relay_check
        process_ledger().flush()


async def _run(host: str, port: int) -> None:
    stop = asyncio.Event()
    install_stop_signals(asyncio.get_running_loop(), stop)

    serve_task = asyncio.create_task(serve_forever(host, port), name="ws-gateway")
    stop_task = asyncio.create_task(stop.wait(), name="stop-signal")
    done, pending = await asyncio.wait(
        {serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    for task in done:
        if task is serve_task:
            task.result()  # 让异常浮出来
    log.info("WS 网关已停止")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m voice_gateway.ws_server",
        description=(
            "原生 App 的 WebSocket 接入。默认值来自 .env（WS_HOST / WS_PORT / "
            "WS_AUTH_TOKEN），命令行只用来临时改监听地址。"
        ),
    )
    parser.add_argument("--host", default=settings.ws_host, help="监听地址（默认 %(default)s）")
    parser.add_argument(
        "--port", type=int, default=settings.ws_port, help="监听端口（默认 %(default)s）"
    )
    return parser.parse_args(argv)


def main() -> None:
    args = _parse_args()
    # AHOY_LOG_FILE 设了（Ahoy.app 包里的 LaunchAgent）就自己写日志文件；没设照旧 stdout（2026-12-06）。
    servicelog.prepare_stdio()
    servicelog.redirect_from_env()
    configure_logging(settings.log_level)
    log.info("WS 网关启动", **service_info())
    # 火山 / Bark 的密钥：.env 里空着才看登录钥匙串（Ahoy.app 存的，2026-12-06；日志只记键名）。
    keychain_secrets.apply(settings)

    # 绑定地址与鉴权的自检。两个位置讲究：
    # - 查的是 args.host 而不是 settings.ws_host —— 命令行 --host 能盖掉 .env，
    #   只有真正要监听的那个地址说了算。
    # - 放在 asyncio.run 之前。在协程里 raise SystemExit 的话，asyncio 会把它
    #   当成任务异常，往日志里糊一整段 traceback；而这是个被 launchd 每 5 秒
    #   重拉一次的常驻服务，那段噪音会把日志刷爆，还盖住真正要看的那句话。
    if reason := _insecure_bind_reason(args.host, settings.ws_auth_token):
        # 多行指引走 stderr，托管时原样进 launchd 日志；再补一条结构化日志，
        # 免得只盯着 log 的人不知道发生了什么。
        print(reason, file=sys.stderr, flush=True)
        log.error(
            "The gateway will not start: no connection token (WS_AUTH_TOKEN) is set "
            "/ WS 网关拒绝启动：对外监听但未设 WS_AUTH_TOKEN",
            host=args.host,
        )
        raise SystemExit(1)

    try:
        asyncio.run(_run(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
