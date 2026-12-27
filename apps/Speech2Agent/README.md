# Ahoy! 的 App 工程（Xcode 工程 / scheme 名 `Speech2Agent`）

iPhone 和 Mac 两个 App：会话列表、终端式 transcript（含文件 diff）、内联权限按钮、
按住说话；iPhone 上另有 CallKit「通话派活」和回拨来电；Mac 上主窗口首页是网关控制台。
行为的事实来源是 `voice_gateway/src/voice_gateway/ws_server.py` 文件头那张帧表和代码，
不是设计文档。整体架构和使用说明见根目录 `README.md`。

macOS 与 iOS 两个 target 共用 `Sources/Shared` 下的同一份源码，平台差异用
`#if os(macOS)` / `#if os(iOS)` 就地分叉。纯逻辑（协议解码、状态机、音频策略的判断）
集中在 `Sources/Shared/Protocol/` 和 `Audio/AudioPolicy.swift`，这些文件编进单测 target。

## 工程

工程文件是生成物，真相在 `project.yml`（`.xcodeproj` 仍进仓库，方便直接双击打开）：

```sh
brew install xcodegen
cd apps/Speech2Agent && xcodegen generate       # 随便跑：改了 project.yml、新建/删了文件之后都跑，重新生成的 pbxproj 照常提交
```

**签名**：Mac target 是 ad-hoc 签名（`CODE_SIGN_IDENTITY: "-"`），不要 Team。iOS target 的
Team 只写在不进仓库的 `Configs/Local.xcconfig` 里，由进仓库的 `Configs/Signing.xcconfig`
用 `#include?` 可选引入。新机器第一次：

```sh
cd apps/Speech2Agent/Configs && cp Local.xcconfig.example Local.xcconfig   # 填 DEVELOPMENT_TEAM = 你的 Team ID
```

Team ID 在 Xcode → Settings → Accounts 里看。**不要**在 Xcode 的 Signing 面板里选 Team——
那会写进 pbxproj，下次 `xcodegen generate` 又冲掉。`Configs/Local.xcconfig` **永远不提交**
（已在 `.gitignore`）；`xcshareddata/xcschemes/*.xcscheme` 也别顺手提交本机改动。
模拟器和 Mac 编译不需要这一步。免费 Apple ID 的真机签名 **7 天过期**，到期在 Xcode 里再 Run 一次。

**真推送（开发中，默认关）**：两个构建设置，默认值在 `Configs/Signing.xcconfig`，本机在 `Local.xcconfig` 里改
（写法见 `Local.xcconfig.example`）。`AHOY_PUSH = YES` 时 iOS target 用 `Configs/AhoyPush.entitlements`
（`aps-environment` + 时效性通知）签名、Swift 多一个编译条件 `PUSH_ENABLED`（只经 `BuildFlavor.hasPush` 读）；
`AHOY_PUSH_RELAY_URL` 进 Info.plist 的 `AhoyPushRelayURL`（xcconfig 里写成 `https:/$()/host`，`//` 是注释）。
要付费账号、App ID 开了推送；免费账号保持默认 `NO`，签名和以前一样。出上架包时 `scripts/release-ios.sh`
自动带 `AHOY_PUSH=YES`，中继地址为空就拒绝。设计见 `docs/2026-12-05-真推送设计.md`。

**Mac target 不开沙盒、不开 Hardened Runtime**：控制台要用 `Process()` 跑
`scripts/gatewayctl.sh`、Tailscale CLI 和读 `.env`。将来为上架改这两项之前，先把这三件事
换成沙盒里能做的办法。

## 两个 scheme

| scheme | target | 用途 |
|---|---|---|
| `Speech2Agent` | macOS App + `Speech2AgentTests`（macOS 单测） | Mac App；**所有单测都挂在这里** |
| `Speech2Agent-iOS` | iOS App | iPhone App（没有单独的测试 target） |

```sh
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer   # xcode-select 可能指着 CommandLineTools
xcodebuild -scheme Speech2Agent     -destination 'platform=macOS' clean test
xcodebuild -scheme Speech2Agent-iOS -destination 'generic/platform=iOS Simulator' build
xcodebuild -scheme Speech2Agent-iOS -destination 'generic/platform=iOS' build      # 真机签名构建，要先有 Local.xcconfig
```

## 模拟器和 Mac 验不到的东西

- **模拟器没有能用的麦克风**（输入 0Hz，`AVCaptureSession` 也起不来）、**没有 CallKit 来电 UI**
  （报来电一秒多就被 SpringBoard 掐掉）、**没有蓝牙**。所以通话派活、回拨接听后通话里出声、
  耳机路由、采集自愈这些**只能在 iPhone 真机上验**。
- Mac 上没有「通话派活」（只有按住说话），侧栏有「控制台」「会话」两项。
- Mac 每次重新编一次 ad-hoc 签名，麦克风授权可能要重新弹。
- 下面那些 DEBUG 启动参数就是为了在没有手指、没有麦克风的场景（模拟器、CLI 验收）里把路走通。

## DEBUG 启动参数

都是 UserDefaults 的参数域（`-key value`），只在 DEBUG 构建里生效，Release 包里没有。
Mac：`open <产物>/Ahoy.app --args -autoOpenSession <会话id>`；模拟器：
`xcrun simctl launch <设备> io.github.miunoo.ahoy -autoOpenSession <会话id>`。

| 参数 | 作用 |
|---|---|
| `-gatewayURL <ws://…>` `-authToken <…>` `-configured YES` | 直接覆盖设置里的网关地址、token、「已配置」（这三个是普通设置键，参数域优先，Release 里也认）——联调时指向临时网关，比如 `ws://127.0.0.1:18092` |
| `-autoOpenSession <会话id>` | 启动后直接进那个会话页 |
| `-autoTalk <秒>` | 进会话后自动按住说话若干秒（配 `-autoOpenSession`） |
| `-fakeMicFile <wav>` | 不碰麦克风，把这段录音按 20ms 一块实时循环喂进上行（和真麦克风同一条 `capture()`） |
| `-fakeCaptureFile <wav>` | 只替换兜底采集（`AVCaptureSession`）那一段，前面的 0Hz / 换实例 / 落兜底、后面的巡查 / 断流重起照常走 |
| `-fakeCaptureStallAfter <秒>` | 假采集源起来这么多秒后不再出块但仍「在跑」（真机挂断后的那种断流），0 = 不断流 |
| `-fakeCaptureRestartFails YES` | 第一次之后再起兜底采集一律失败 |
| `-autoAcceptReport <task_id>` | 收到这条 report 自动接听（模拟器上 URL scheme 会被确认框挡住、CallKit UI 起不来） |
| `-forceCallKitDegrade YES` | 强制走「通话内播放失败 → 结束通话 → 普通播放从头重放」那条降级路 |
| `-simulateStorefront CHN` | 假装 App Store 店面是 CHN（中国大陆）：不建 CallKit，回拨改用 LiveCommunicationKit 报来电（横幅 / 灵动岛），通话在 App 里打。传 `USA` 等则假装别的店面。不传 = 按 StoreKit 的真实店面 |
| `-fakeVoipPush ring:<task_id>` 或 `-fakeVoipPush '<json>'` | 启动时把它当成一条 PushKit 的 VoIP 推送，走和真推送同一个处理（`AppModel.handleVoipPush`）：报 CallKit 来电（来电名「Ahoy!」）、连 Mac、连上后发 `ringing`，网关补发 `report` 后来电名换成标题、这一轮已经结束就收铃。不经苹果、不经中继，模拟器上也能验。`ring:<task_id>` 现编一条新鲜的（ring id `<task_id>.debug`，不带配对指纹 `g`，所以不核对；网关上没有这一轮，连上后会回 `report_taken stale` 收铃——要验「补发 report、换标题」就用 JSON 填网关日志里那一轮真的 ring id）；JSON 是中继发的整段负载（`{"s2a":{"v":1,"k":"ring","ts":0,"d":{"t":…,"r":…,"g":…}}}`，`ts` 写 0 = 此刻），解不开 / 过期 / `g` 对不上的会报完立刻结束。和 `-simulateStorefront CHN` 一起用 = 经 LiveCommunicationKit 报（不经 PushKit，验不到后台被杀那条）。默认的包（没编推送）里也认 |
| `-autoExpandDiffs all\|<文件名>\|summary` | transcript 里的改动行 / 「本次改动」默认展开 |
| `-autoOpenDiff first\|<文件名>\|<diff_id>` | 进会话后自动打开那份 diff 的全屏页 |
| `-demoMode YES` | （iPhone，没配对时才认）一启动就进演示模式：对面是手机里的脚本（`Protocol/DemoBackend.swift`），不连任何 Mac。加 `-demoOpenSession demo-web\|demo-api\|demo-docs` 接着进那个会话；再加 `-demoCallNow YES` 让 agent 几秒后回拨 |
| `-consentPreview YES` | （iPhone）直接弹出连接前的同意页（假装要连 `studio.local`），看界面用 |
| `-skipNotificationPrompt YES` | 启动时不弹通知授权框（模拟器上没法点掉它，截图时挡着界面） |
| `-debugSheet settings\|newSession` | 一启动就把会话列表上的那张 sheet 弹出来：设置页 / 新会话页（模拟器上没有手指，截图用；配 `-demoMode YES` 不用连 Mac） |
| `-debugSettingsScroll language\|recognition\|calls\|privacy\|speech\|diagnostics` | 设置页打开后滚到那一节（配 `-debugSheet settings`） |

## 日志与诊断

- App 日志：`~/Library/Logs/speech2agent/app.log`（iPhone 上在 App 容器的 `Library/Logs/speech2agent/app.log`，用 Xcode 的「Download Container」取）。
  本地时间、没有日期。超过 5 MB 换新文件，上一份留作 `app.log.1`。设置里打开「诊断信息」才显示路径。
  Release 构建不记对话内容（说的话、念的稿子、transcript、会话标题只记长度），文件夹只记最后一段、
  网关地址只记「局域网 / Tailscale / 本机」；Debug 构建记原文。带用户内容的日志一律走
  `AppLog.info(_:content:)`（规矩在 `Protocol/LogPrivacy` 那段）。
- 主线程卡顿：`MainThreadWatchdog` 2 秒没心跳就记「主线程卡住了」，带上卡住前最后一个记号；
  所有构建都开着。
- 通话内发声自检：设置页最下面两个默认关的调试开关（`CallSelfTest*`），只播三段正弦波验通话里
  哪条播放路径出声，判读看日志里「[通话自检]」那一行。去留待定。
