# Speech2agent

在 iPhone 上用嘴给 Mac 上的 Claude Code 派活，干完了它用语音汇报，必要时打电话回来。

- 在 App 里点进一个会话，**打个电话**（CallKit 系统电话，锁屏、贴耳、戴耳机都不断）
  或者**按住说话**，一句话把活派出去；
- Mac 上的 Claude Code 在后台干，手机屏幕上是终端式的实时记录：它读了什么、跑了什么命令、
  改了哪些文件（带 diff）；
- 要动危险操作时它停下来等你批准——屏幕按钮或拨号键 1 / 2，**不靠听懂「可以」两个字**；
- 干完了：通话里当场念汇报；没在通话里就 CallKit 来电回拨你，接起来听。

> 当前状态（2026-10-12）：原生 App（iPhone + Mac）+ Mac 网关这条链路是主力，功能到达
> 一个完整节点。现状总账、能力清单和统一待办表在
> [治理文档的「2026-10-12 阶段性节点」](docs/2026-08-31-原生App重构方案.md#2026-10-12-阶段性节点)。
> 最早的 Zoiper + Asterisk 电话入口已停用，见文末「旧的 SIP 电话入口」。

## 它是怎么搭起来的

```
  iPhone App（iOS 17+）                          Mac App（macOS 14+）
  会话列表 / 会话页 / 通话派活 / 按住说话        主窗口首页 = 控制台；「会话」同 iPhone
        │ ws://<Mac 的 MagicDNS 名>:8092                 │ ws://127.0.0.1:8092
        │ 走 Tailscale ── 免费                           │ 控制台开关 → scripts/gatewayctl.sh
        └──────────────────┬─────────────────────────────┘
                           ▼
  WS 网关   python -m voice_gateway.ws_server   :8092   launchd: com.speech2agent.wsgateway
    · token 鉴权 · 会话绑定 · transcript / 权限请求 / diff 转推
    · 持续通话的 VAD 门控（Mac 上判断有人声才开 ASR）· 按住说话 · 拨号键 · 播报优先级
    · iPhone 26+ 默认在手机上识别（SpeechAnalyzer），只送字，网关不开火山 ASR
    · iPhone 默认在手机上合成播报（系统语音，可选手机直连火山），网关只送字，不调火山 TTS
    · 豆包 ASR 2.0 / TTS 2.0 ───────── wss ─────────►  火山引擎（这一段计费）
    · TTS 固定句缓存 · 每日花费上限 · 回拨分发（WS 直推 → Bark）
                           │ HTTP 127.0.0.1:8091（REST + SSE）
                           ▼
  task-server   python -m task_server   :8091   launchd: com.speech2agent.taskserver
    · SQLite：会话 / 任务 / transcript / 文件 diff
    · Claude Agent SDK 驱动本机登录过的 claude；can_use_tool 回调 = 权限按钮
```

几个值得知道的设计点：

- **一个会话 = 一条 Claude 对话。** 同一会话里的每句话都是这条对话的下一轮（SDK `resume`），
  「刚才那个文件」这种指代是成立的。会话固定一个项目目录。
- **钱只花在 Mac → 火山这一段。** 手机到 Mac 走 Tailscale 不要钱，所以通话里手机一直往 Mac
  送麦克风，Mac 用 silero VAD 判断有人声才开一条 ASR 请求。没人说话时 ASR 请求根本不存在——
  这条是被一次事故逼出来的：早先保活静音空转一夜烧光了 1.0 的终身试用额度。
  iPhone 上（iOS 26+）默认连这一段都省了：手机自己识别、只把字送给 Mac，门控和半双工照旧在网关上判；
  用不了时自动退回火山（`docs/2026-10-20-手机本机识别.md`）。播报同理：网关只把要念的字发给手机，手机用系统语音
  （免费、离线）或用户自己的火山 key 合成；话筒优先级、撤回、半双工这些照旧在网关上判（`docs/2026-10-21-手机本机播报.md`）。
- **权限是结构化的。** SDK 把工具名和完整入参交到回调手上，进程阻塞在那次调用上等你答；
  批的就是那一次调用，同一进程从阻塞点继续。**拒绝即终止**：任务当场停，等你说新指令。
- **网关常驻，App 只是遥控器。** 网关由 launchd 托管，关 App 窗口不影响回拨；要它停，
  在 Mac 控制台拨开关——关了就一直关到你再打开（跨重启）。

## 安装与首次配置

### 需要的东西

| 东西 | 用途 |
|---|---|
| Mac（Apple Silicon 已验证），插电、不睡眠 | 跑网关和 task-server，也是 agent 干活的地方 |
| Python 3.11+（本机用 3.12） | 两个 Python 包一个 venv |
| Xcode + [XcodeGen](https://github.com/yonaskolb/XcodeGen)（`brew install xcodegen`） | 编 iPhone / Mac App |
| 免费 Apple ID | iPhone 真机安装（7 天过期，见下） |
| [Tailscale](https://tailscale.com)，Mac 装 App 版（`/Applications/Tailscale.app`），手机也登进同一个 tailnet | 手机在外面也能连回 Mac；配对码靠它拿 Mac 的 MagicDNS 名。**可选**：不装的话，装上「远程服务」（`./scripts/install-launchagents.sh iroh`，见 `docs/2026-10-30-远程连接iroh.md`）也能在外面连 |
| 火山引擎账号，开通**豆包流式语音识别 2.0（小时版）**和**豆包语音合成 2.0** | ASR / TTS |
| Claude Code（订阅账号） | task-server 用本机的 `claude` 干活。装在哪都行（Homebrew、npm、官方安装脚本、Claude 桌面版自带的），task-server 自己找；没登录就在 Mac 控制台「…」›「AI 接口」里点「连接」 |

### 1. Python 环境

```bash
python3 -m venv .venv
.venv/bin/pip install -e 'voice_gateway[dev]' -e 'task_server[dev]' onnxruntime
.venv/bin/python -m pytest -q        # 地基验掉：2026-10-12 是 1581 passed / 1 skipped
```

VAD 实际只用 silero 的 ONNX 模型 + onnxruntime；`silero-vad` 包会顺带装上 torch
（两个多 GB）。嫌大可以照 `voice_gateway/src/voice_gateway/vad.py` 文件头的说法
`--no-deps` 装它。

### 2. `.env`

```bash
cp .env.example .env     # .env 不进仓库
```

`.env.example` 每一项都有注释。App 这条链路真正要填 / 要看的是这些：

| 键 | 含义 |
|---|---|
| `VOLC_APP_ID` / `VOLC_ACCESS_TOKEN` | 火山控制台里应用的 App ID 和 Access Token。**只写进 `.env`，别贴到任何地方** |
| `VOLC_TTS_VOICE_TYPE` | 音色，必须是 2.0 音色（`*_uranus_bigtts` 等），默认 `zh_female_xiaohe_uranus_bigtts`。资源 id 按音色自动选，1.0 音色会撞上已用完的老额度 |
| `WS_HOST` / `WS_PORT` | 网关监听地址，端口 8092。手机要连就不能只绑回环：要么填 `tailscale ip -4` 的地址，要么不写（代码默认 `0.0.0.0`）——**绑非回环地址时必须设 `WS_AUTH_TOKEN`**，否则网关拒绝启动 |
| `WS_AUTH_TOKEN` | App 握手用的令牌，配对码里会带上它。生成：`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` |
| `ALLOWED_DIRS` | agent 只能在这些目录下干活，`;` 分隔。指向你的项目目录 |
| `CLAUDE_BIN` / `CODEX_BIN` | **不用填**：task-server 会自己找 `claude` / `codex`（见 `.env.example` 的注释）。只有想钉死某一个时才写绝对路径 |
| `TASK_MODEL` | 钉死模型（默认 `opus`），免得跟着终端里的临时默认漂移 |
| `ASR_DAILY_SECONDS_CAP` / `TTS_DAILY_CHARS_CAP` | 每日花费上限，默认 3600 秒（≈ ¥4.5）/ 20000 字（≈ ¥10），0 = 不设 |
| `BARK_URL` / `BARK_KEY` | 可选。App 不在线（被系统杀了）时用 Bark 推通知兜底；不配的话 App 离线期间的汇报只能等 App 下次连上 |

注意 `VOLC_ASR_WS_URL` / `VOLC_TTS_WS_URL` / `VOLC_ASR_CLUSTER` / `VOLC_TTS_CLUSTER`
是**死配置**：代码里一处都没用（端点和资源 id 是 `asr.py` / `tts.py` 里的常量），
排查时别被它们带偏。`ARI_*` / `SIP_*` / `AUDIOSOCKET_*` / `ALLOWED_CALLER_IDS` /
`VOICE_PIN` 只给已停用的 SIP 链路用。

### 3. 交给 launchd

```bash
./scripts/install-launchagents.sh ws taskserver
```

**点名装 `ws taskserver` 两个就够了。** 不带参数会装并 `enable` 全部四个，包括已经停用的
SIP 网关和 Asterisk。都是用户级 LaunchAgent（task-server 要用 `~/.claude` 里的登录态，
做成 root daemon 不值当），登录即起、崩了自动重来。

两件系统设置别漏：

- **插电时不睡眠**：`sudo pmset -c sleep 0 disksleep 0`，`pmset -g custom` 确认。Mac 睡着
  = 服务器失联。
- **自动登录**（LaunchAgent 登录后才加载）。开着 FileVault 时自动登录不可用：计划内重启用
  `sudo fdesetup authrestart`，意外断电后得有人去输一次密码。

### 4. 编 App

```bash
cd apps/Speech2Agent
cp Configs/Local.xcconfig.example Configs/Local.xcconfig   # 填 DEVELOPMENT_TEAM（iOS 真机才要）
xcodegen generate
open Speech2Agent.xcodeproj
```

- **Mac App**：scheme `Speech2Agent`，Run（产物叫 `Ahoy.app`）。建议拷到 `/Applications/Ahoy.app`（系统通知要这样才有权限）。
  首次打开在设置里确认「仓库路径」（默认 `~/Projects/speech2agent`）——控制台靠它找 `scripts/gatewayctl.sh` 和 `.env`。
- **iPhone App**：scheme `Speech2Agent-iOS`，选你的 iPhone，Run。Team 只写在
  `Configs/Local.xcconfig`（不进仓库，**永远别提交它**），不要在 Xcode 的 Signing 面板里选。
- **免费账号签名 7 天过期**：到期 App 打不开，插线（或无线调试）在 Xcode 里再 Run 一次即可。
  Mac 版是 ad-hoc 签名，没有这个问题。

细节（两个 scheme、模拟器的局限、DEBUG 启动参数）见 [`apps/Speech2Agent/README.md`](apps/Speech2Agent/README.md)。

## 日常使用

1. **打开 Mac App**，首页就是控制台。网关开关拨到「开」，等「运行中」。「服务状态」里任务服务、
   语音识别、语音合成应该是正常或「未知」（还没用过）。
2. **手机配对（只做一次）**：控制台点「显示配对码」，用 iPhone **系统相机**扫，点「在
   Speech2Agent 中打开」→ 确认。之后每次打开 App 自动连；Mac 关着时显示「Mac 端没开」，Mac
   一开几秒内自己连上。码 2 分钟、切走或窗口失焦就自动收起——它能给 Claude Code 派活，别截图外传。
3. **派活**：会话列表右上「新会话」（可填项目目录，留空用服务端当前项目；在 Mac 上填过别家的 Key 的话，
   还能选这个会话用哪家 AI，见下面第 11 条），或点进已有会话。
   底部两个按钮：
   - **通话派活**：打一通系统电话给 Mac，之后一句接一句直接说。agent 说话时、干活时语音门
     关着（不把回声当指令，也不为回声花钱）；没人说话、agent 也闲着 10 分钟自动挂断（设置里可调）。
   - **按住说话**：按住才算，松手即发。嘈杂环境用它。Mac 上只有这个。
4. **拨号键**（通话里按系统拨号盘，和屏幕上那排按钮是同一条路）：

   | 键 | 作用 |
   |---|---|
   | 1 | 批准等着的那条请求 |
   | 2 | 拒绝——**任务当场终止**，等你说新指令 |
   | 3 | 听这个会话的进度（现查） |
   | 5 | 开关自动批准 |
   | 0 | 重听上一条（汇报原样回放，不花钱） |
   | 1–4 | 有选择题挂着时，选第几个选项（只占真有的那几个） |

   4 和 `*` 不接（挂断用红键）。**等批准时说出口的话不算批准**，只认按键。
5. **自动模式**：会话页「自动」按钮（或按 5）。开着时灰区工具一律放行，红线（磁盘级操作、
   关机、发包、白名单目录外的路径）照样拦。
6. **打断**：agent 干活时右边按钮变橙色「按住打断」——按下停任务、停念，说新指令，同一会话接着聊。
7. **回拨**：活干完了，在通话里就当场念；不在通话里，iPhone 弹 CallKit 来电，接起来念汇报，
   默认念完不挂、直接转成通话（设置里可关）。正开着那个会话页看的话不响铃，文字就在眼前。
   iOS 设置里「值班」开着，App 退后台也保持连接、能接回拨（更耗电）。
8. **红点**：蓝点 = 没看的汇报（在前台会话页上显示过就算读过）；橙点 = 等你批准（看过不算，
   答了才灭）。
9. **置顶 / 归档**：会话列表左滑。归档在跑的会话会先确认并停掉任务；列表最下面「已归档的会话」里恢复。
10. **通话中点返回回到列表 = 挂断。** 切后台、锁屏、看全屏 diff 不算。
11. **别家的模型（2026-11-05）**：Mac 控制台「…」→「AI 接口…」填 DeepSeek / Kimi / 智谱 GLM / 通义千问 / MiniMax /
    OpenRouter / 自定义（任何 Anthropic 兼容地址）的 Key，「保存并测试」。之后「新会话」里多一个「AI」选择器，会话建好就钉在
    那家（列表上写着 `DeepSeek · …`），要换就再开一个。还是同一个 Claude Code agent，批准、diff、发图照旧；看不了图的那几家
    不收图。Key 只存在这台 Mac 的登录钥匙串里，不上手机。见 [`docs/2026-11-05-多接口.md`](docs/2026-11-05-多接口.md)。

## 运维

### `scripts/gatewayctl.sh`

```bash
scripts/gatewayctl.sh [--dry-run] [start|stop|restart|status] [sip|ws|task|all]

scripts/gatewayctl.sh status ws        # WS 网关在不在
scripts/gatewayctl.sh restart ws       # 改了网关代码 / .env 之后
scripts/gatewayctl.sh restart task     # 改了 task-server 代码之后（会打断正在跑的任务）
scripts/gatewayctl.sh --dry-run stop ws   # 只打印会执行什么，不真动
```

- 服务：`ws` = `com.speech2agent.wsgateway`（:8092），`task` = `com.speech2agent.taskserver`（:8091），
  `sip` = 旧 SIP 网关（:8090）。**不写服务名是 `sip`**（向后兼容），`all` = sip + ws、不含 task。
- **`stop` 跨重启保持关闭**（`launchctl disable` + `bootout`），`start` 才会重新 enable。被关着的
  服务 `restart` 会拒绝，不替你偷偷打开。Mac 控制台的开关走的就是 `start|stop ws`；
  「…」菜单里有「重启网关」和「重启任务服务」。
- 常驻进程不会随拉代码换新：哪个组件改了就重启哪个，各决策记录末尾都写了「哪些常驻服务要重启」。

### 日志

都在 `~/Library/Logs/speech2agent/`：

| 文件 | 内容 |
|---|---|
| `com.speech2agent.wsgateway.log` | WS 网关。**时间是 UTC、只有时分秒、没有日期**，还带 ANSI 颜色码；文件不轮转（已经几十 MB），`tail` / `grep` 时注意对时区 |
| `com.speech2agent.taskserver.log` | task-server，同上的时间格式 |
| `app.log` | App 自己的日志，**本地时间**、也没有日期。Mac 和 iPhone 各写各机器上的一份（iPhone 那份在 App 容器里，用 Xcode 的「Download Container」取） |

### 花费

Mac 控制台「服务状态」→「今日花费」（「今日 ≈ ¥0.42 · 识别 3 分 12 秒 · 合成 1840 字」），
到 80% 变红，到上限写「已停用，明天自动恢复」。上限改 `.env` 的 `ASR_DAILY_SECONDS_CAP` /
`TTS_DAILY_CHARS_CAP` 后 `restart ws`。账本在 `data/usage/<日期>.<进程>.json`，固定句缓存在
`data/tts-cache/`。金额只是按单价估的，真实账单看火山控制台。

### 常见故障

| 症状 | 先查 |
|---|---|
| 手机连不上 | 卡片写的原因：「Mac 端没开」→ 控制台开关；「Tailscale 没开」→ 手机 / Mac 的 Tailscale；「配对已失效」→ token 变了，重新扫码。地址必须是 MagicDNS 名（`*.ts.net`），**裸 Tailscale IP 会被 iOS 的 ATS 拦掉**，网关日志里连握手记录都没有。`.env` 绑了非回环地址却没设 token 时网关根本起不来，看 `gatewayctl.sh status ws` 和网关日志 |
| 没声音 / 只出文字 | App 上的横幅：「额度用完了」→ 火山控制台看 2.0 的额度（日志 `45000292 quota exceeded`）；`55000000 resource ID is mismatched` → 音色和资源 id 不同代，换回 2.0 音色；「今天的语音合成用量到上限了」→ 花费上限（控制台看今日花费） |
| 录不进声音 | 会话页那行「已送出 N 帧 · 此刻 X dBFS」——帧数不涨是采集没起来，峰值一直 -90 左右是送的全是静音；网关日志搜「上行开始全 0」「持续通话上行体检」。通话刚接通那一两秒全 0 是常态，App 会自己重起采集；一直不好就挂断改用按住说话 |
| 进会话后第一句被吞 | 网关日志里看那一句的「开请求用时秒」、备用连接握手时长、有没有「服务端没收到，整段重送」。到火山的网络慢（TLS 握手几秒）是已知现象，见待办表 |
| App 卡住 | `app.log` 搜「主线程卡住了」，那一行带着卡住前最后在处理什么（`MainThreadWatchdog`）。iPhone 上被系统杀掉的话设备里会有 `0x8BADF00D` 崩溃报告 |
| 任务服务的行为没变 | task-server 是旧进程：控制台会提示，`gatewayctl.sh restart task` |

## 文档索引

| 文档 | 讲什么 |
|---|---|
| [`docs/2026-08-31-原生App重构方案.md`](docs/2026-08-31-原生App重构方案.md) | **治理文档**：为什么砍掉 SIP、WS 协议、Session 与权限模型、M0–M7 里程碑、风险表；末尾「2026-10-12 阶段性节点」是现状总账和统一待办表 |
| [`docs/2026-09-16-Mac控制台方案.md`](docs/2026-09-16-Mac控制台方案.md) | 网关常驻 + Mac App 当控制台：状态从哪来、启停怎么走 `gatewayctl.sh` |
| [`docs/2026-09-24-面板重设计与自动配对方案.md`](docs/2026-09-24-面板重设计与自动配对方案.md) | 大开关、二维码配对、连不上时分清原因；控制台挪进主窗口首页；开关回弹 |
| [`docs/2026-09-28-持续通话与花费门控.md`](docs/2026-09-28-持续通话与花费门控.md) | 通话派活、VAD 门控、TTS 缓存、花费上限，以及之后十几轮实施记录：打断、拒绝即终止、过时撤回、拨号键语义表、吞字、TTS 2.0、红点、蓝牙、卡死、播报优先级 |
| [`docs/2026-10-02-文件改动展示.md`](docs/2026-10-02-文件改动展示.md) | diff 怎么采集（前后读文件、Bash 目录快照）、敏感文件规则、手机上怎么读 |
| [`docs/2026-10-05-会话列表.md`](docs/2026-10-05-会话列表.md) | 置顶 / 归档 / 恢复，归档在跑的会话为什么要停掉 |
| [`docs/2026-10-20-手机本机识别.md`](docs/2026-10-20-手机本机识别.md) | iPhone 上用系统的 SpeechAnalyzer 识别、只送字：核实过的 API、协议帧、回退规则、网关状态机怎么换输入、两条路的延迟打点、真机测试清单 |
| [`docs/2026-10-21-手机本机播报.md`](docs/2026-10-21-手机本机播报.md) | iPhone 自己合成播报（系统语音 / 手机直连火山）、网关只送字：核实过的 `AVSpeechSynthesizer.write` 行为、协议帧、回退规则、网关上留着的那些播报逻辑、延迟打点、真机测试清单 |
| [`docs/2026-10-30-远程连接iroh.md`](docs/2026-10-30-远程连接iroh.md) | 不装 Tailscale 也能在外面连：Mac 上的远程服务（iroh 桥）、连接梯子（先直连再 iroh）、配对码的两个新键、实测数据、怎么自建中继（iroh-relay，推荐香港）、真机测试清单 |
| [`docs/2026-11-01-网址可点.md`](docs/2026-11-01-网址可点.md) | transcript 里的网址染蓝、点了用浏览器打开：怎么认网址（NSDataDetector + 三条收窄）、缓存、已知边界 |
| [`docs/2026-11-05-多接口.md`](docs/2026-11-05-多接口.md) | 会话跑在 DeepSeek / Kimi / 智谱 / 千问 / MiniMax / OpenRouter 上：建会话时选、钉在会话上；Key 存登录钥匙串；给 claude 子进程的环境变量、核过的预设表、看不了图怎么办、出错怎么说、真机测试清单 |
| [`docs/2026-11-01-发图片.md`](docs/2026-11-01-发图片.md) | 发图片给 agent：iPhone 相册 / Mac 拖拽和 ⌘V → 托盘 → 跟下一句话一起发；协议帧与接口、存哪存多久、交给模型用 stream-json 图片块、新老搭配、真机测试清单 |
| [`docs/2026-10-18-开源准备.md`](docs/2026-10-18-开源准备.md) | 开源前的决定（AGPL + CLA、改写历史保留时间线）、密钥扫描、隐私清扫、依赖许可证审计、发布前还要手动做的事 |
| [`docs/2026-08-30-迁移到-macOS-方案.md`](docs/2026-08-30-迁移到-macOS-方案.md) | 从 Windows + WSL2 搬到 Mac（SIP 时代） |
| [`docs/2026-08-17-播报中途没声音的五处修复.md`](docs/2026-08-17-播报中途没声音的五处修复.md)、[`docs/2026-08-15-语音链路延迟归因与自建服务器评估.md`](docs/2026-08-15-语音链路延迟归因与自建服务器评估.md)、[`docs/2026-08-13-小红书开源TTS替换评估.md`](docs/2026-08-13-小红书开源TTS替换评估.md) | SIP 时代的排查与调研，留作历史 |
| [`apps/Speech2Agent/README.md`](apps/Speech2Agent/README.md) | App 工程：XcodeGen、scheme、模拟器局限、DEBUG 启动参数 |

## 安全边界

| 边界 | 做法 |
|---|---|
| 谁能连 | App 握手要 `WS_AUTH_TOKEN`；网关绑非回环地址却没设 token 就拒绝启动。token 错时 App 停手不重试 |
| 能在哪干活 | `ALLOWED_DIRS` 目录白名单，路径先 `resolve()` 再比，`..` 和符号链接跑不出去 |
| 能用什么工具 | 三档：白名单（读、搜、改白名单目录内文件、只读 git、跑测试）自动放行；其余（任意 Bash、WebFetch、git push…）每次一条权限请求；红线（磁盘级操作、关机重启、发布软件包、白名单外路径）`disallowed_tools` + `PreToolUse` hook 硬拒，自动模式也批不掉 |
| 别家 AI 的 Key | 只存 Mac 登录钥匙串（ACL 只信任 `/usr/bin/security`），经环境变量交给 claude 子进程；不进 `.env`、SQLite、日志、argv、HTTP 响应，不上手机。给第三方时 `ANTHROPIC_API_KEY` 置空，本机的 Anthropic Key 不会被发过去 |
| 敏感文件 | `.env`、私钥、`*secret*`、`Local.xcconfig` 等只报改了几行，内容不进 transcript、不进权限请求、不存库。挡不住的：模型在回复里复述、Bash `cat` 的输出 |

## 旧的 SIP 电话入口（已停用）

项目最早的形态是「手机装 Zoiper 软电话 → Asterisk → voice-gateway 的 AudioSocket → task-server」：
拨分机 1001 派活，干完 Asterisk 回拨分机 1000 播报，按键走 ARI 的 DTMF 事件。2026-08-31 决定
自建 App 后，这条链路的三个死穴（音频通道塞不进结构化数据、iOS 后台收不到 SIP 呼入、AudioSocket
不转发 DTMF）让它从资产变成了负债，理由见治理文档「先说结论」。

**现状（2026-10-12）**：SIP 网关 `com.speech2agent.gateway`（:8090）已被用户停用且 disabled；
Asterisk（`com.speech2agent.asterisk`）还在跑但没有东西接它的通话。代码、`asterisk/etc/` 配置
模板、`install-asterisk.sh` / `deploy-asterisk-config.sh` / `verify-asterisk.sh` /
`check-dtmf-path.sh` / `phone.sh` / `bootstrap-env.sh` 这些脚本都还在，去留是待拍板项。

**要临时重新启用**：

```bash
scripts/gatewayctl.sh start sip      # enable + 起 SIP 网关（stop sip 再关回去，同样跨重启保持）
scripts/gatewayctl.sh status sip
```

注意 `phone.sh on`、`install-launchagents.sh`（不带参数）和 Claude Code skill 里的「接上电话」
都会把 SIP 网关拉起来。SIP 网关不认识 App 的「正在看」，重新启用后可能在 App 发已读之前抢先拨号；
它也没有花费上限拦截（只记账）。`scripts/call-me.py`（命令行派一个活、干完回拨）直接打 task-server，
不依赖 SIP，但没在新架构下专门验过。

完整的部署步骤（源码编译 Asterisk、分机注册、Zoiper 设置、408 / 单向音频排查、FileVault 取舍、
电话里的语音意图表）在这份 README 2026-10-12 之前的版本里：`git show eaa37ae:README.md`。

## 参与贡献

欢迎 Issue 和 PR。外部贡献需要先签署[贡献者许可协议（CLA）](CLA.md)：版权仍归你，但维护者
可以把贡献放进以其他条款（包括商业许可）发布的版本。第一次开 PR 时机器人会提示怎么签，细则见
[CONTRIBUTING.md](CONTRIBUTING.md)。

Contributions are welcome; external contributors must sign the [CLA](CLA.md) first — see [CONTRIBUTING.md](CONTRIBUTING.md).

## 许可证与版权

Copyright © 2026 MIUNOo

本项目以 [GNU Affero General Public License v3.0 only](LICENSE)（AGPL-3.0-only）发布。你可以
自由使用、修改、分发；但分发修改版、或者把修改版作为网络服务提供给别人用时，必须以同样的许可证
公开对应的完整源码。维护者另保留以商业许可单独授权的权利，有需要请联系。

Claude 是 Anthropic PBC 的商标，Codex 是 OpenAI 的商标；本项目是独立项目，与它们没有隶属或背书关系。
详见 [NOTICE](NOTICE)。

Licensed under the [GNU AGPL v3.0 only](LICENSE). Copyright © 2026 MIUNOo. Commercial licenses are available from the maintainer. Not affiliated with Anthropic or OpenAI; see [NOTICE](NOTICE).

## 致谢

设计过程中参考了这些项目：

- [theNetworkChuck/claude-phone](https://github.com/theNetworkChuck/claude-phone) —— 媒体层与 Agent 层分离的双组件切分
- [hkjarral/AVA-AI-Voice-Agent-for-Asterisk](https://github.com/hkjarral/AVA-AI-Voice-Agent-for-Asterisk) —— Asterisk AudioSocket 接 AI 的实践
- [huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech) —— 语音流水线的队列/线程模型
- [livekit-examples/outbound-caller-python](https://github.com/livekit-examples/outbound-caller-python) —— 外呼会话编排
- [pipecat-ai/pipecat](https://github.com/pipecat-ai/pipecat) —— barge-in 的优先级帧设计思路
