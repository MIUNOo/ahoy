<p align="center">
  <img src="assets/icon/ahoy-icon-macos-1024.png" alt="Ahoy! 图标" width="128" height="128">
</p>

<h1 align="center">Ahoy!</h1>

<p align="center"><em>Ahoy! Your agent is calling you.</em></p>

<p align="center">
  <a href="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml"><img src="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/MIUNOo/ahoy/releases/latest"><img src="https://img.shields.io/github/v/release/MIUNOo/ahoy" alt="最新版本"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--only-blue" alt="License: AGPL-3.0-only"></a>
</p>

<p align="center"><a href="README.md">English</a> · 简体中文</p>

**像打电话一样指挥你的编程 agent。** 你在楼下遛弯，用 iPhone 给家里的电脑打了一通电话：
「登录那个测试时好时坏，查查原因，修掉。」电脑上的 Claude Code 就在那个仓库里干起来了，你挂了电话。
十分钟后手机响了，是你的 agent 打来的：两句话讲完查到了什么、改了什么，然后问能不能把分支推上去。
你按 1 批准，接着遛弯。

Ahoy 就是让这件事成立的一套东西：一个 iPhone App、一个装在电脑上的 App（Mac；Windows 版还在实验阶段），
加两个跑在本机的小服务。
它是给已经在用 Claude Code 或 Codex 命令行、想像给同事打电话交代事情那样指挥 agent 的开发者准备的，
不需要键盘，也不用看屏幕。

- **你给 agent 打电话。** 给电脑打一通电话，一句接一句直接说，锁屏、贴耳都行。只说一句的话，按住按钮说就可以。
- **agent 给你打电话。** 任务干完、或者有操作要你批准时，iPhone 像来了一通普通电话那样响，
  接起来就听汇报。按 1 批准，按 2 拒绝；嘴上说「同意」不算数。
- **全在你自己的电脑上跑。** 代码和对话都不离开你的 Mac 或 PC，不用注册账号。agent 只在你允许的项目文件夹里干活。
- **用你手上已有的 agent。** Ahoy 驱动的是本机的 `claude` 或 `codex` 命令行，用的是你现有的登录。
  iOS 26 上语音识别和播报都在手机本机完成，语音这一块也不花钱。

<p align="center">
  <img src="assets/demo/ahoy-demo.zh.gif" alt="动画演示：在 iPhone 上按住按钮，让 Mac 上的 agent 去修一个时好时坏的测试；手机锁屏期间 agent 自己干活，干完后给你打电话口头汇报，你按 1 批准推送" width="800">
</p>

<p align="center">
  <img src="assets/screenshots/iphone-approval.zh.png" alt="iPhone 会话页：通话中 agent 请求授权执行一条命令，下面是允许、拒绝、本会话总是三个按钮" width="260">
  &nbsp;&nbsp;
  <img src="assets/screenshots/iphone-call.zh.png" alt="iPhone 通话中：agent 正在说话，底部是挂断、静音和快捷按键" width="260">
</p>

<!-- 待补：Mac 控制台首页、选项目页。 -->

> **现状：还很早期。** Ahoy 是一个人写的，在作者自己的 Mac 和 iPhone 上每天在用。目前还没有的：
>
> - **iPhone App 目前是 TestFlight 测试版**，还没上 App Store：[加入测试](https://testflight.apple.com/join/JJNJaRwb)。
>   中国大陆区的 Apple 账号装不了。
> - **Mac 版只支持 Apple 芯片**，macOS 14.5 及以上。
> - **Windows 版是实验性的。** 目前只在一台电脑上测过；安装包没有代码签名，运行前 SmartScreen 会拦一下。
>   和 Mac 版比，还没有远程服务（iPhone 得和电脑在同一个网络里，或者走 Tailscale）、自动更新、电脑上的语音，
>   也没有配第三方 AI 接口的地方。窗口里能看会话，能允许、拒绝和停止；开会话、下指令都在 iPhone 上。
>   详见 [WINDOWS.md](WINDOWS.md)。
> - **免费语音要 iOS 26。** 更老的 iPhone，以及 Mac App 里的语音，要靠可选的云端语音（火山引擎，只支持中文），
>   不配就只有文字。
> - App Store 账号在中国大陆区时不能用系统通话界面（CallKit），通话和回拨改在 App 里进行，或以通知送到。
> - 协议、设置项和文件布局随时会改，不另行通知。界面和语音支持中文和英文；代码注释和日志是中文。

## 目录

- [安装](#安装)
- [能用它做什么](#能用它做什么)
- [日常使用](#日常使用)
- [它是怎么搭起来的](#它是怎么搭起来的)
- [远程连接](#远程连接)
- [AI 接口](#ai-接口)
- [语言](#语言)
- [安全模型](#安全模型)
- [从源代码编译](#从源代码编译)
- [运维](#运维)
- [常见故障](#常见故障)
- [跑测试](#跑测试)
- [仓库结构](#仓库结构)
- [参与贡献](#参与贡献)
- [许可证](#许可证)
- [致谢](#致谢)

## 安装

下载、配对、开口。电脑这边不用装 Xcode、Python，也不用 clone 这个仓库。

**需要**

- 一台插着电、不睡眠的电脑：Apple 芯片的 Mac（macOS 14.5 及以上），或者 Windows 10 / 11 的电脑（x64，实验性）。
- 这台电脑上装好并登录 Claude Code（`claude`）或者 Codex 命令行（`codex`）。Ahoy 不带这两个工具。
- iPhone，iOS 17.5 及以上；要用本机语音识别得是 iOS 26 及以上。

**步骤**

1. **Mac。** 从[最新发布](https://github.com/MIUNOo/ahoy/releases/latest)下载 `Ahoy-<版本>.dmg`，打开，
   把 **Ahoy** 拖进「应用程序」。App 已签名并经过 Apple 公证。打开它，macOS 会提示 Ahoy 添加了后台项目：
   那是它的三个服务（网关、任务服务、远程服务），关掉窗口后照常运行，回拨才到得了。保持允许；
   问麦克风和本地网络权限时也选允许。

   **或者 Windows（实验性）。** 先装好并登录 Claude Code 或 Codex，安装包里不带它们。
   然后同样从[最新发布](https://github.com/MIUNOo/ahoy/releases/latest)下载名字是
   `Ahoy-Setup-…exe` 的那个文件，运行它。安装包没有代码签名，Windows SmartScreen 会提示「Windows 已保护你的电脑」：
   点**更多信息**，再点**仍要运行**。安装不需要管理员权限。装好后从开始菜单打开 **Ahoy**，会出现一个窗口，
   时钟旁边多一个图标。Windows 防火墙问是否允许 Python 接受连接时，对专用网络选允许。
   每一步的细节见 [WINDOWS.md](WINDOWS.md#install)。
2. **iPhone。** 用 TestFlight 装测试版：[testflight.apple.com/join/JJNJaRwb](https://testflight.apple.com/join/JJNJaRwb)。
   在 iPhone 上打开这个链接；没装过 Apple 的 TestFlight App 的话它会先让你装。
   也可以用 Xcode 26 自己编：[编译 iPhone App](#6-编译-iphone-app)。
3. **配对。** 照着 Mac 控制台上的**开始使用**卡片做：连接 Claude 或 Codex，加上允许 agent 干活的文件夹，
   再点**显示配对码**，用 iPhone 的相机扫。Windows 上，Ahoy 窗口里的**开始使用**清单要的是同样三件事：
   选一个项目文件夹，确认 Claude Code 或 Codex 已经登录，再点**显示配对码**扫一下。
4. **开口。** iPhone 上点**新会话**，选一个项目，按住**按住说话**，说一句比如「跟我讲讲这个项目是干什么的」，
   松手发出。agent 每一步在干什么都看得到，干完会听到一段简短的汇报。第一次用时，手机可能要花一两分钟下载识别模型。

在同一个 Wi-Fi 下这样就能用了。要在外面用，在控制台「…」菜单里点**启动远程服务**，再扫一次配对码，
不需要 VPN。Windows 版还没有远程服务，在外面要靠 Tailscale。详见[远程连接](#远程连接)。

<details>
<summary>更新、数据存在哪、怎么卸载</summary>

**更新。** App 每天自己查一次，也可以在 Ahoy 菜单里点**检查更新…**。不会不问你就装。

**东西存在哪**

| 位置 | 内容 |
|---|---|
| `~/Library/Application Support/Ahoy/` | 设置（`.env`，里面有网关的 token）、会话数据库和对话记录、远程服务的密钥。没有加密 |
| `~/Library/Logs/speech2agent/` | App 和三个服务的日志 |
| 登录钥匙串，服务名 `speech2agent.provider` | 第三方接口的 API Key（填过才有） |

**卸载。** 在「系统设置」›「通用」›「登录项」里把 Ahoy 关掉，退出 App，把它拖进废纸篓。
连数据一起清掉的话，再删上面两个文件夹和钥匙串里的条目。

**Windows 上。** 没有自动更新：下载新的安装包再装一次，程序会被替换，设置保留，iPhone 不用重新配对。
设置、会话数据库和日志在 `%LOCALAPPDATA%\Ahoy`（没有加密）；存过的接口 Key 在 Windows 凭据管理器里。
开始菜单里的 **Uninstall Ahoy** 会卸掉程序，并问你要不要连这个文件夹一起删。更多见 [WINDOWS.md](WINDOWS.md#install)。

包里带的第三方软件的许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

</details>

## 能用它做什么

**跟 agent 说话**

- **按住说话**：按下、说、松手。iPhone 和 Mac App 上都有。
- **持续通话**：给电脑打一通系统电话（CallKit），之后一句接一句直接说。锁屏、贴耳、戴耳机都不断。
- **打断**：agent 干活时，说话按钮会变成**按住打断**，按下就停掉任务和正在念的话，同一个会话里接着说新指令。
- **发图片**：iPhone 上从相册选或者拍照，Mac 上拖进来或粘贴，跟下一句话一起发出去。agent 也能把图片发回给你（Windows 电脑上还不行）。

**自己说了算**

- **批准**：凡是不在安全名单里的操作，agent 都会停下来问。屏幕上点按钮，或者通话里按 1（批准）、2（拒绝）。
  说出口的话永远不算批准。
- **自动批准**：信得过它这一回在干的事，可以对这个会话打开。少数几类红线操作照样拒绝。
- **允许的文件夹**：agent 只能在你在电脑上加过的文件夹里干活。手机可以申请新的文件夹，但只有在电脑上点了才算数。

**结果自己找上门**

- **回拨**：正在通话就当场念；不在通话里，iPhone 响铃，接起来听汇报。
- **实时记录**：agent 读了什么、跑了什么命令、改了哪些文件，都在会话页上。支持 Markdown、网址可点，
  每个文件的 diff 都能全屏看。
- **会话列表**：自动起标题。蓝点 = 有没看的汇报，橙点 = agent 在等你。左滑可以置顶、归档；归档正在跑的会话会先确认并停掉任务。

**选哪家 AI**

- 默认用本机登录的 Claude Code；也可以用本机登录的 Codex，或者兼容 Anthropic 接口的[第三方模型](#ai-接口)。
- 每个会话可以选模型和推理强度，会话中途也能换，下一句起生效。
- 新建会话时选项目：列表来自你最近用过的 Claude Code / Codex 项目、允许的文件夹里的 git 仓库，以及你收藏的项目。
  还没允许的文件夹，点**申请在 Mac 上允许**，Mac 上会弹出提示，可以选**拒绝**、**允许一次**或**加入名单**。
  Windows 上还没有这个提示，请在 Ahoy 窗口里把文件夹加上。

## 日常使用

- **两种说法。** 会话页上点**通话派活**会给电脑打一通电话，之后直接说就行。agent 说话和干活的时候麦克风关着，
  不会把它自己的声音当成指令；一段时间没动静会自动挂断（分钟数在设置里调）。
  嘈杂的地方用**按住说话**更稳，Mac 上也只有这一种。
- **通话里的拨号键。** 系统拨号盘和屏幕上那排按钮是一回事：

  | 键 | 作用 |
  |---|---|
  | 1 | 批准等着的那条请求 |
  | 2 | 拒绝。任务当场停下，等你说新指令 |
  | 3 | 听这个会话的进度 |
  | 5 | 开关自动批准 |
  | 0 | 重听上一条汇报 |
  | 1 到 4 | agent 出了选择题时，选第几个 |

  有请求等你批准时，说出口的话不算回答。
- **回拨。** Ahoy 在后台时电脑怎么叫到你，看 iPhone App 是哪种版本：
  - **带 Apple 推送的版本**（TestFlight 版，或者用付费开发者账号配上
    [自己的中继](relay/README.md#self-hosting-if-you-build-the-app-yourself)编出来的）。
    任务干完或需要你时，电脑请一个无状态的推送中继叫醒 iPhone，在系统来电界面响铃；中继看不到你的任何内容。
    iPhone 设置里的**回拨**一节显示现在能不能叫到你，可以选响铃、通知或关，还能发一个测试通知。
    推送要电脑上的服务够新，太老的话设置里会提示需要更新。
  - **用免费 Apple 账号自己编的版本**没有推送。App 退到后台会被系统暂停，汇报在你打开 App 时送到。
    iPhone 设置里的**值班**能让 App 在后台也保持连接、回拨能响铃（会多耗一些电）；
    还可以配 [Bark](https://github.com/Finb/Bark)，收一条点开就能听汇报的通知。

  在不能用系统通话界面（CallKit）的地方（App Store 账号在中国大陆区），回拨在 App 里响铃或以通知送到，通话在 App 里进行。

## 它是怎么搭起来的

```mermaid
flowchart LR
  subgraph phone["iPhone"]
    ios["Ahoy App<br/>本机语音"]
  end
  subgraph mac["你的 Mac"]
    macapp["Ahoy App<br/>控制台 + 会话"]
    gw["voice_gateway<br/>WebSocket :8092"]
    ts["task_server<br/>HTTP 127.0.0.1:8091"]
    agent["claude 或 codex 命令行<br/>在允许的文件夹里"]
    bridge["IrohBridge<br/>（可选）"]
  end
  volc["火山引擎语音<br/>（可选）"]
  bark["Bark 推送<br/>（可选）"]
  relay["推送中继<br/>（带推送的版本）"]
  apns["Apple 推送"]

  ios -- "局域网或 Tailscale" --> gw
  ios -. "iroh 隧道" .-> bridge
  bridge --> gw
  macapp -- "ws://127.0.0.1:8092" --> gw
  macapp -- "控制台接口" --> ts
  gw -- "REST + SSE" --> ts
  ts --> agent
  gw -.-> volc
  gw -.-> bark
  gw -.-> relay
  relay -.-> apns
  apns -.-> ios
```

一个会话就是一条 agent 对话，固定在一个项目目录里。每句新的话都接着这条对话往下说，所以「刚才改的那个文件」它是知道的。
服务都是用户级 LaunchAgent，关掉 Mac App 也照常跑，回拨照样能来。

Windows 上是同一张图，只是没有 IrohBridge。Ahoy 窗口和托盘图标顶替了 Mac App 的位置：两个服务由它们启动，
关掉窗口也照常跑，直到你点**退出 Ahoy**。

<details>
<summary>各个组件</summary>

- **App**（`apps/Speech2Agent`）是 iOS 和 macOS 共用的一份 SwiftUI 代码。iPhone 版是遥控器：会话、实时记录、
  批准、通话。Mac 版能看同样的会话，同时也是控制台：启停网关、出配对码、管理 AI 接口、允许的文件夹和远程连接。
- **Windows 启动器**（`windows/launcher`）是一个带窗口和托盘图标的小 Python 程序：启停两个服务、管理允许的文件夹、
  出配对码，还把会话列出来，让你在电脑上就能允许、拒绝或停止。它没有语音。
- **语音网关**（`voice_gateway`）是手机唯一会连的东西。它校验 token、把每条连接绑到一个会话上、
  把说的话变成指令、把按键变成决定、管谁什么时候能说话，还负责回拨。
- **任务服务**（`task_server`）只监听本机。它把会话、记录和 diff 存进 SQLite，经 Claude Agent SDK 或
  `codex app-server` 起 agent，执行目录和工具的规则，把每一次权限请求变成你手机上的一个按钮。
- **推送中继**（`relay`）让网关能在带推送的版本里经 Apple 推送叫醒 iPhone。它不存东西、保管 APNs 密钥，
  只经手不透明的 handle 和推送的种类，看不到你的任何内容。见 [`relay/README.md`](relay/README.md)。

</details>

语音在哪儿跑：

| | 识别 | 合成 |
|---|---|---|
| iPhone，iOS 26 及以上 | 手机本机（Apple SpeechAnalyzer），只把字送到电脑 | 手机本机（系统语音，免费、离线）；也可以填自己的 key，由手机直连火山 |
| iPhone，iOS 17.5 到 25 | 火山，经电脑上的网关，手机送音频 | 手机本机，同上 |
| Mac App | 火山，经网关 | 火山，经网关 |

火山引擎（豆包）是可选的付费云端语音。不填它的凭据，上表里写着「经网关」的那几格就只有文字：
转写、批准、汇报照常显示在屏幕上，App 会提示一次「云端语音没配置」。本机识别用不了或者出错时，
App 自动退回火山，并在设置页写明原因。下载版在「…」›「云端语音…」里配。

## 远程连接

手机要能连到电脑上的网关（8092 端口）。Mac 上有三条路，配对码里带着每条路需要的信息。

| 路 | 需要什么 | 说明 |
|---|---|---|
| 同一个 Wi-Fi | 下载版什么都不用配。从源代码跑：`.env` 里 `WS_HOST=0.0.0.0` | 配对码里是 Mac 的 `.local` 名字或局域网地址。走明文 `ws://` |
| iroh | 控制台「…」菜单里点**启动远程服务**。从源代码跑：`./scripts/install-launchagents.sh iroh`，并且设了 `WS_AUTH_TOKEN` | 加密，不用账号也不用 VPN。之后重新显示配对码、重扫一次。手机先试直连，连不上再走 iroh。从源代码跑时，脚本用 Xcode 的工具链编 `apps/IrohBridge`（第一次会下载 iroh 的库），装成 `com.speech2agent.irohbridge` |
| Tailscale | Mac 上 `/Applications` 里的 Tailscale App，开着 MagicDNS；iPhone 在同一个 tailnet | 配对码里是 Mac 的 MagicDNS 名字（`your-mac.tailnet-name.ts.net`）。裸 Tailscale IP 不行，会被 iOS 的 ATS 拦掉 |

关于 iroh 中继：默认用 n0（iroh 背后的公司）的公共中继，服务器在海外，国内连大约多 400 到 600 毫秒。
也可以自建中继，在控制台「…」›「远程连接」›「中转地址…」里填，或者写进 `IROH_RELAY_URL`。改完要重扫配对码。

**Windows 上**有两条路。同一个 Wi-Fi：Windows 防火墙对专用网络放行 8092 端口之后就能用。iroh 远程服务还没有，
在外面得靠 Tailscale；而 Ahoy 窗口里的配对码带的总是电脑的局域网地址，所以要用命令行出一个带 MagicDNS 名字的码，
做法见 [WINDOWS.md](WINDOWS.md#away-from-home-tailscale)。这条路还没在真机上试过。

## AI 接口

一个会话只跑在一家 AI 上，建会话时选。

| 接口 | 怎么跑 | 怎么登录 |
|---|---|---|
| Claude（默认） | Claude Code，经 Claude Agent SDK | 本机的 `claude` 登录。控制台的**连接**跑的就是 `claude auth login` |
| DeepSeek、Kimi、智谱 GLM、通义千问（阿里云百炼，北京地域）、MiniMax、OpenRouter | Claude Code，地址换成那家兼容 Anthropic 的接口 | 那家的 API Key |
| 自定义 | Claude Code，指向你填的任意 Anthropic 兼容地址 | 那个接口的 Key |
| Codex | `codex app-server` | 本机的 `codex login`（**连接**跑的就是它），或者另填一把 OpenAI API Key（可选） |

Key 在 Mac 控制台（「…」›「AI 接口…」）里填，存在登录钥匙串里，永远不发到手机上。Windows 的窗口里还没有这一页，
Key 要用命令行存进 Windows 凭据管理器（[WINDOWS.md](WINDOWS.md#run-from-source) 第 3 步）。不管哪家，批准、diff、发图都一样；
只是默认模型看不了图的那几家，会话里不收图片。

每家的模型列表：那家有列模型的接口就在线拿，拿不到用内置的，也随时可以自己敲模型名。推理强度只在那家文档写明支持的时候才给选。

<details>
<summary>加一家接口</summary>

有 Anthropic 兼容接口的服务，直接用「自定义」就行，不用改代码。想把它做成一个有名字的预设：
在 `task_server/src/task_server/providers.py` 的 `PRESETS` 里加一个 `Preset`（地址、默认模型、小模型、看不看得了图、去哪申请 Key）；
那家有列模型的接口或强度档位的话，再在 `task_server/src/task_server/models.py` 里补上。测试照着
`task_server/tests/test_providers.py` 和 `test_models.py` 里现有的写。Mac 控制台的接口列表是从任务服务拿的，App 不用改。

</details>

## 语言

默认跟着系统语言走：中文系统是中文，其他系统一律英文。设置里的**语言**可以另选；语音马上换，界面文字下次启动换。
切到英文后，网关说英文、听得懂英文指令，agent 也会被要求用英文汇报。
Windows 上的 Ahoy 窗口跟着 Windows 的显示语言走。

英文语音要用 iPhone 本机识别和本机播报，因为火山那条路只按中文配好了。英文连接没开本机语音时，网关照常干活，但会弹提示。
Mac App 的语音一律走火山，所以说英文请用 iPhone。

有几样一直是中文：日志、代码注释、Mac 控制台「AI 接口」页里的出错提示、已停用的 SIP 入口，以及 agent 内部看到的几段附注。

## 安全模型

Ahoy 让一台手机能指挥 agent 在你的电脑上跑命令、改文件。它是为「你自己的设备、你信得过的网络」设计的。
要让它接触别的东西之前，先把这一节看完。

下面提到的路径（`.env`、`data/`）在从源代码跑时是相对仓库的；下载版里，同样的文件在 Mac 的
`~/Library/Application Support/Ahoy/`、Windows 的 `%LOCALAPPDATA%\Ahoy`。

**谁能连。** 每条连到网关的连接都要带上 `WS_AUTH_TOKEN`；绑非回环地址却没设 token 时网关拒绝启动。
token 就在配对码里，拿到配对码的人就能指挥你的 agent。要让某台已配对的设备失效：改 `.env` 里的 token，重启网关，重新配对。

**传输。** App 和网关之间是明文 `ws://`。在局域网里，同一网络上的其他人能看到 token 和你说的每一句话。
iroh（QUIC + TLS）和 Tailscale（WireGuard）会给连接加密。不完全在你掌控之下的网络，优先用这两条。

**手机能做的：** 在允许的文件夹里建会话、下指令、批准或拒绝请求、开关自动批准、看记录 / diff / 图片、换模型、申请访问某个文件夹。

**手机做不到的：** 增删允许的文件夹、批准它自己发起的申请、查看或修改 AI 接口的 Key、改接口配置。
任务服务上这些接口只认来自本机、并且带着控制台口令（存在 `data/console_token`）的请求，网关也没有任何一种消息会转发到这些接口。

**允许的文件夹。** 会话的目录必须在某个允许的文件夹里，先解析成真实路径再比较，`..` 和符号链接跑不出去。
任务服务每一轮开跑前都会重新检查，所以删掉一个文件夹，已有的会话下一轮就跑不了了。**允许一次**只放行一个新会话进一个文件夹；
申请没人处理的话几分钟后作废。会话里，每次调用工具之前都有一个 hook 先检查：读写文件（Read、Write、Edit、MultiEdit、NotebookEdit）
和 shell 命令的工作目录，在允许的文件夹之外一律拒绝。已知的边界：

- shell 命令的参数不检查。有几条只读命令会自动放行（`cat`、`ls`、`git status`、`git diff`、`git log` 这类），
  搜索工具（Glob、Grep）也不问，所以 agent 用绝对路径的话，能读到允许的文件夹之外的文件。
  请当作 agent 能读到你这个系统用户能读的任何东西。
- Ahoy 仓库本身要是在某个允许的文件夹里，agent 不用问就能读到你的 `.env` 和 `data/`。把仓库放在别处。

**批准。** 工具分三档。读文件、搜索、改允许的文件夹里的文件、只读的 git、跑测试，自动放行。其余的
（别的 shell 命令、抓网页、git push、删文件……）每次都问你。红线操作（磁盘级命令、关机重启、发布软件包）
就算开着自动批准也拒绝。用 Codex 时，每条命令、每个补丁都要你批准，批准过的命令不在 Codex 的沙箱里跑。
批准是按次的：你批的是屏幕上那一条具体的命令，不是一类操作。拒绝之后任务直接停。

**Key 和密钥。**

- 第三方接口的 Key 只在你的登录钥匙串里，由 `/usr/bin/security` 读取（Windows 上是凭据管理器）。任务服务经环境变量把它交给 agent 进程；
  不写进 `.env`、数据库、日志和命令行参数，也永远不到手机上。用第三方接口时会把 `ANTHROPIC_API_KEY` 置空，
  免得你环境里一把真的 Anthropic Key 被发到别人家去。
- `.env` 里明文放着网关 token 和火山的凭据，保持 600 权限。
- `data/` 里有存着全部会话记录的 SQLite 数据库、控制台口令、用量账本和缓存的图片，没有加密。
- 敏感文件（`.env`、私钥、名字里带 `secret` 的、`Local.xcconfig` 等）的改动只显示改了几行，内容不存。
  但挡不住 agent 在回复里复述这类文件，也挡不住某条 shell 命令把它打印出来。

**哪些东西会离开你的电脑。** 你的指令和 agent 读到的文件，会发给这个会话用的那家模型服务。用火山时，你的音频或文字会发给火山。
用 Bark 时，每条汇报的开头一段会经过你配的那个 Bark 服务器。用推送时，网关发给推送中继的只有不透明的 handle、
推送的种类（来电、任务完成、等你、未接、测试）和一个不透明的引用，从不带任务文字、汇报或会话名；中继再把一条固定的通知交给 Apple。
iPhone 会把它的 Apple 推送令牌发给中继，中继什么都不存。详见中继的[隐私声明](relay/README.md#privacy-statement)，你也可以自己架一个。

**对本机软件的信任。** 任何以你的用户身份运行的程序，都能读到 `.env` 和 `data/console_token`，
也就能指挥 agent、批准文件夹申请。Ahoy 不防已经在以你的身份运行的软件。

**Windows 上。** 两条边界是一样的，只是换成了 Windows 的那套表。文件夹名单拒绝盘符根目录、你的用户文件夹、`AppData`、
Windows、Program Files 等系统位置，以及 Ahoy 自己的安装文件夹；「文档」这类范围很大的文件夹要在电脑上再确认一次。
命令审查也认得 PowerShell 和 cmd：磁盘工具、关机重启、删注册表、递归删除大范围位置，一律拒绝；看不明白的命令先问你，
不会直接跑。等你批准的请求也可以在 Ahoy 窗口里允许、拒绝或停止；窗口走的是控制台口令那条路，网页和别的设备碰不到它。
这套审查是兜底，不是沙箱：Windows 上请先别开自动批准。完整规则见 [WINDOWS.md](WINDOWS.md#safety-rules-on-windows)。

报告漏洞请看 [SECURITY.md](SECURITY.md)。

## 从源代码编译

要编 iPhone App（在有公开版本之前），或者想不用下载版、直接从仓库跑和改 Mac 这一侧，看这一节。
Windows 上从源代码跑，见 WINDOWS.md 的 [Run from source](WINDOWS.md#run-from-source)。

### 需要什么

| 东西 | 说明 |
|---|---|
| 一台一直开着的 Mac | 跑网关、任务服务和 agent。Mac App 要 macOS 14.5 及以上。开发和测试都在 Apple Silicon 上。要插电、不睡眠，否则手机就找不到它了 |
| Xcode 26 及以上 | 编两个 App。代码用到了 iOS 26 / macOS 26 的 SDK |
| Python 3.11 及以上 | 仓库里一个虚拟环境，两个服务共用。只编 iPhone App 的话用不到 |
| 一个 agent | 登录好的 Claude Code（`claude`），或者登录好的 Codex 命令行（`codex`）。用第三方模型也要装 Claude Code，再加上那家的 API Key |
| iPhone，iOS 17.5 及以上 | 本机识别要 iOS 26。更老的系统上，语音输入得靠火山 |
| Apple ID | iPhone App 要你用自己的 Apple 开发团队编译、签名。免费 Apple ID 也行，但免费账号签的 App 7 天后过期，要再从 Xcode 装一次 |
| [XcodeGen](https://github.com/yonaskolb/XcodeGen) | 只有改 `project.yml` 时才要。生成好的 Xcode 工程已经在仓库里。`brew install xcodegen` |

### 快速开始

从 clone 到第一次用 iPhone 跟 agent 说上话（iPhone 和 Mac 在同一个 Wi-Fi 下）。
Mac 上装的是下载版、只差 iPhone App 的话，做第 1 步和第 6 步，然后回到[安装](#安装)。

#### 1. clone

把仓库放在你**不打算**让 agent 干活的文件夹之外。仓库里有你的 `.env` 和 `data/` 目录，
agent 要是在它的上级目录里干活，就能读到它们（见[安全模型](#安全模型)）。

```bash
git clone https://github.com/MIUNOo/ahoy.git ~/ahoy
cd ~/ahoy
```

从源代码编出来的 Mac App 默认在 `~/Projects/speech2agent` 找仓库。放在别处的话，第 5 步在 App 里改一下路径。

#### 2. Python 环境

```bash
python3 -m venv .venv          # 要 Python 3.11 及以上，比如 python3.12 -m venv .venv
.venv/bin/pip install -e 'voice_gateway[dev]' -e 'task_server[dev]' onnxruntime
```

LaunchAgent 跑的是仓库里的 `.venv/bin/python`，所以虚拟环境就放在 `.venv`。

这样装会顺带装上 PyTorch（几个 GB），它是 `silero-vad` 的依赖，但网关只用到这个包里的 ONNX 模型文件。
不想装 PyTorch 的话，照 [CI 的做法](.github/workflows/tests.yml)：`silero-vad` 用 `--no-deps` 装，其余依赖单独装。

#### 3. 配 `.env`

```bash
cp .env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'   # 打印一个给 WS_AUTH_TOKEN 用的 token
```

打开 `.env`，至少改下面这几项。`.env.example` 里每一项都有注释。

| 键 | 填什么 |
|---|---|
| `WS_HOST` | `0.0.0.0`，手机才连得进来。示例文件里绑的是 `127.0.0.1`，只有 Mac App 自己能连 |
| `WS_AUTH_TOKEN` | 刚生成的 token。绑非回环地址却没设 token 时，网关拒绝启动。配对码里带着它，当密码对待 |
| `ALLOWED_DIRS` | agent 能干活的文件夹，多个用 `;` 分隔，比如 `/Users/yourname/Projects`。也可以留空，之后在 Mac App 里加；一个都没有的时候，什么会话都建不了 |

<details>
<summary>可选的键</summary>

| 键 | 含义 |
|---|---|
| `VOLC_APP_ID`、`VOLC_ACCESS_TOKEN` | 火山控制台里应用的 App ID 和 Access Token，用于 Mac 这边的云端语音（中文）。账号要开通豆包流式语音识别 2.0 和豆包语音合成 2.0，按火山的价格计费。不用火山就两项都留空：网关照常启动，开了本机识别和本机播报的 iPhone 用不到它们。不填的话，Mac App 和 iOS 26 以下的 iPhone 只有文字。只填一项等于没填，网关日志会写明缺的是哪一项。别填占位值，填了网关就会拿它去连火山 |
| `VOLC_TTS_VOICE_TYPE` | 火山音色，必须是 2.0 音色，默认 `zh_female_xiaohe_uranus_bigtts` |
| `ASR_DAILY_SECONDS_CAP`、`TTS_DAILY_CHARS_CAP` | 网关这边火山的每日上限，默认识别 3600 秒、合成 20000 字，`0` = 不设 |
| `BARK_URL`、`BARK_KEY` | [Bark](https://github.com/Finb/Bark) 服务器（官方的是 `https://api.day.app`）和你的设备 key，给不带推送的版本发回拨通知用。手机登记了推送之后，网关就不再发 Bark 通知 |
| `IROH_RELAY_URL` | 自建的 iroh 中继。留空 = 用 n0 的公共中继 |
| `TASK_MODEL` | 钉死本机 Claude 登录用的模型（默认 `opus`），免得跟着终端里的默认值漂移 |
| `CLAUDE_BIN`、`CODEX_BIN` | 不用填。任务服务会在常见的安装位置自己找 `claude` 和 `codex`，只有想钉死某一个时才写绝对路径 |
| `LOG_CONVERSATION` | `true` = 排查时把对话原文写进日志，见[日志](#日志) |

`ARI_`、`SIP_`、`AUDIOSOCKET_` 开头的键，以及 `ALLOWED_CALLER_IDS`、`VOICE_PIN`，只给已停用的 SIP 入口用。
`VOLC_ASR_WS_URL`、`VOLC_TTS_WS_URL`、`VOLC_ASR_CLUSTER`、`VOLC_TTS_CLUSTER` 现在的代码里没有读。

</details>

#### 4. 启动服务

```bash
./scripts/install-launchagents.sh ws taskserver
```

它会装两个用户级 LaunchAgent：`com.speech2agent.wsgateway`（8092 端口）和 `com.speech2agent.taskserver`
（8091 端口），启动它们，等两个都有响应。登录即起，崩了自动重来。不带参数装的也是这两个。

想让 Mac 重启之后也能无人值守，还有两项系统设置（下载版同样适用）：

- 插电时不睡眠：`sudo pmset -c sleep 0 disksleep 0`，用 `pmset -g custom` 确认。
- 自动登录（LaunchAgent 登录后才加载）。开着 FileVault 时用不了自动登录，计划内重启用 `sudo fdesetup authrestart`。

#### 5. 编译并运行 Mac App

```bash
open apps/Speech2Agent/Speech2Agent.xcodeproj
```

在 Xcode 里选 `Speech2Agent` scheme 和「My Mac」，Run。App 叫 Ahoy，用 ad-hoc 签名，不需要开发团队。
可以把 `Ahoy.app` 从 Xcode 的 Products 目录拷到 `/Applications`，以后不开 Xcode 也能启动。自己编的版本从不检查更新。

第一次打开：

1. 如果仓库不在 `~/Projects/speech2agent`，在 App 的设置里把**仓库路径**改成你 clone 的位置。
   控制台靠它找 `scripts/gatewayctl.sh` 和 `.env`。
2. 主窗口首页就是控制台。把**网关**开关拨到开，等它显示运行中。
3. 打开「…」›「AI 接口…」。Claude 那一行要是显示没登录，点**连接**，在弹出的浏览器里登录。
   想用 Codex 就在 Codex 那一行同样操作。
4. 打开「允许的文件夹…」，加上放项目的文件夹（`.env` 里已经写了 `ALLOWED_DIRS` 的可以跳过）。
   根目录、主目录本身、系统目录和放密钥的目录加不进去。

#### 6. 编译 iPhone App

1. 在 Xcode › Settings › Accounts 里找到你的 Team ID（10 位字母数字，比如 `ABCDE12345`），写进一个不进仓库的本地配置文件：

   ```bash
   cd apps/Speech2Agent/Configs
   cp Local.xcconfig.example Local.xcconfig
   # 编辑 Local.xcconfig：DEVELOPMENT_TEAM = ABCDE12345
   ```

   不要在 Xcode 的 Signing 面板里选 Team，那会写进工程文件。`Local.xcconfig` 永远别提交。

2. 换成你自己的 iPhone bundle id。bundle id 在所有 Apple 开发团队之间是唯一的，默认那个已经注册在维护者名下。
   在同一个 `Local.xcconfig` 里再加一行：

   ```
   AHOY_IOS_BUNDLE_ID = com.yourname.ahoy.ios
   ```

3. iPhone 上打开开发者模式（设置 › 隐私与安全性），连上 Mac。
4. 打开 `apps/Speech2Agent/Speech2Agent.xcodeproj`，选 `Speech2Agent-iOS` scheme 和你的 iPhone，Run。
   用免费账号的话，第一次要在手机上信任你的开发者证书（设置 › 通用 › VPN 与设备管理）。

免费账号用不了 Apple 推送，这样编出来的版本不带推送，回拨怎么到见[日常使用](#日常使用)里的「回拨」。
有付费开发者账号的话，可以配上自己的中继编出带推送的版本，见
[`relay/README.md`](relay/README.md#self-hosting-if-you-build-the-app-yourself)。

#### 7. 配对

在 Mac 上点控制台里的**显示配对码**（菜单栏的 Ahoy 图标里也有）。用 iPhone 的**相机** App 扫，在 Ahoy 中打开，确认。
iOS 问本地网络权限时选允许。之后手机记住这台 Mac，每次自己连上。

码里带着网关的 token，别截图发给别人。2 分钟后、或者窗口失去焦点时，它会自动收起。

#### 8. 说第一句话

和[安装](#安装)的第 4 步一样：点**新会话**，选一个项目，按住**按住说话**开口。没听到声音的话，看[常见故障](#常见故障)。

## 运维

主要是给在 Mac 上从源代码跑的人看的。下载版在控制台里启停、重启服务；端口被占时，「…」菜单的**高级设置…**里可以换端口。
Windows 上这些都在 Ahoy 窗口里，见 [WINDOWS.md](WINDOWS.md)。

<details>
<summary><code>scripts/gatewayctl.sh</code>：启停和重启服务</summary>

```bash
scripts/gatewayctl.sh [--dry-run] [start|stop|restart|status] [sip|ws|task|iroh|all]

scripts/gatewayctl.sh status ws        # 网关在不在跑
scripts/gatewayctl.sh restart ws       # 改了网关代码或 .env 之后
scripts/gatewayctl.sh restart task     # 改了任务服务代码之后（会打断正在跑的任务）
scripts/gatewayctl.sh --dry-run stop ws  # 只打印会执行什么，不真动
```

- `ws` 是 `com.speech2agent.wsgateway`（8092），`task` 是 `com.speech2agent.taskserver`（8091），`iroh` 是远程服务，
  `sip` 是已停用的 SIP 网关。**不写服务名时默认是 `sip`**（为了兼容老用法）。`all` = `sip` + `ws`，不含 `task`。
- `stop` 之后跨重启保持关闭（`launchctl disable` + `bootout`），只有 `start` 才会重新打开；被关着的服务 `restart` 会拒绝。
  控制台的网关开关走的就是 `start` / `stop ws`，「…」菜单里有「重启网关」和「重启任务服务」。
- 常驻进程不会随着拉代码自己换新。拉完代码，哪个组件改了就重启哪个。
- 卸掉 LaunchAgent：`./scripts/install-launchagents.sh --uninstall`（不写服务名就卸掉可能装过的全部，包括 `iroh` 和 SIP 那几个；
  也可以只点名几个）。`--dry-run` 只打印会装 / 卸哪几个。

</details>

### 日志

都在 `~/Library/Logs/speech2agent/`（Windows 上是 `%LOCALAPPDATA%\Ahoy\logs`）。默认不记对话内容：听到的话、念的稿子、派给 agent 的指令、会话标题只记长度
（`<hidden, 42 chars>`），项目文件夹和网关地址在 App 日志里也只记个大概。排查时要看原文：
在 `.env` 里设 `LOG_CONVERSATION=true`，重启网关和任务服务；App 那份用 Debug 构建跑才带原文。查完改回来。

<details>
<summary>有哪几份日志</summary>

| 文件 | 内容 |
|---|---|
| `com.speech2agent.wsgateway.log` | 网关。时间是 UTC、只有时分秒，带 ANSI 颜色码，文件不轮转（一直变大，嫌大就停掉网关后删掉） |
| `com.speech2agent.taskserver.log` | 任务服务，格式同上 |
| `app.log` | Mac App 的日志，本地时间。超过 5 MB 就换新的，上一份留作 `app.log.1`。iPhone App 在自己的容器里另写一份，用 Xcode 取（Devices and Simulators › Download Container） |

上面是从源代码装时的服务名。下载版的服务写的是同一个目录下的 `com.speech2agent.app.wsgateway.log` 和
`com.speech2agent.app.taskserver.log`。

</details>

### 花费

只有火山引擎要花钱，而且得你自己配了才会用。控制台「服务状态」里显示网关这边今天在火山上大约花了多少。
到上限的 80% 变红，到上限后当天不再发起付费请求，第二天自动恢复。

<details>
<summary>上限、账本和静音不计费</summary>

上限在 `.env` 里改（`ASR_DAILY_SECONDS_CAP`、`TTS_DAILY_CHARS_CAP`），改完重启网关。账本在 `data/usage/`；
金额是按单价估的，真实账单看火山控制台。iPhone 直连火山合成另有自己的每日字数上限，在 App 设置里。

用火山识别的通话里，手机一直把音频送到 Mac（这一段不花钱），网关只在语音活动检测听到人声时才发起一次付费的识别请求。
没人说话的通话不花钱。

</details>

## 常见故障

| 症状 | 先查 |
|---|---|
| 手机连不上 | 手机上的卡片会写原因。「网关关着」→ 控制台拨开关；「配对已失效」→ token 变了，重扫。用 Tailscale 时地址必须是 MagicDNS 名字（`*.ts.net`），裸 Tailscale IP 会被 iOS 拦掉，网关日志里一点痕迹都没有 |
| 建不了会话 | 还没有允许的文件夹。在控制台「允许的文件夹…」里加一个（Windows：Ahoy 窗口的**设置** › **允许的文件夹** › **添加**） |
| agent 说没登录 | 打开「…」›「AI 接口…」，在 Claude 或 Codex 那一行点**连接**。Windows 上，Ahoy 窗口的 **Agent** 一栏会给出登录命令，运行之后点**重新检查** |
| macOS 弹窗说无法验证「codex-code-mode-host」（或「codex」） | 这个文件是 OpenAI 的 Codex CLI 的一部分，不是 Ahoy 的；macOS 有时会在它第一次启动时拦住它。不要点「移到废纸篓」。用 Homebrew 装的，在终端运行 `xattr -d com.apple.quarantine "$(brew --prefix)"/Caskroom/codex/*/bin/*`（提示 No such xattr 不用管），或者重装 Codex，然后再试 |
| 手机连不上 Windows 电脑 | Windows 防火墙要对专用网络放行 8092 端口，而且 Windows 得把你的 Wi-Fi 当成专用网络。配对码旁边的**手机连不上？**里有命令，另见 [WINDOWS.md](WINDOWS.md#install) 第 4 步 |
| Windows 提示「Windows 已保护你的电脑」 | 安装包没有代码签名。点**更多信息**，再点**仍要运行** |
| 没声音，只出文字 | 看 App 上的横幅。多半是云端语音没配置、这条连接又没用本机语音：在 iPhone 上把「识别」和「播报」都选「手机本机」（识别要 iOS 26），或者把火山配上 |
| iPhone App 一周后打不开了 | 免费账号的签名过期了，从 Xcode 再 Run 一次 |
| Xcode 注册不了 bundle id | 在 `Local.xcconfig` 里把 `AHOY_IOS_BUNDLE_ID` 设成你自己的（[第 6 步](#6-编译-iphone-app)） |

<details>
<summary>更多：网关起不来、火山报错、录不进声音、卡死</summary>

| 症状 | 先查 |
|---|---|
| 网关起不来 | 看 `com.speech2agent.wsgateway.log` 末尾，跑一下 `scripts/gatewayctl.sh status ws`。常见原因：`WS_HOST=0.0.0.0` 但 `WS_AUTH_TOKEN` 为空；8092 端口被别的进程占了。火山凭据为空不会让它起不来，日志里只会记一句云端语音没开 |
| 配了火山还是没声音 | `VOLC_APP_ID` 和 `VOLC_ACCESS_TOKEN` 两项都要填；改完 `.env` 跑 `scripts/gatewayctl.sh restart ws`。火山额度用完 → 去火山控制台看 2.0 的额度（日志里是 `45000292 quota exceeded`）；`55000000 resource ID is mismatched` → 音色和资源不是同一代，换回 2.0 音色；到了每日上限 → 见[花费](#花费) |
| 录不进声音 | 在设置里打开「诊断信息」，会话页上会多一行小字，写着送出了多少秒音频、此刻音量多大。秒数不涨是采集没起来；音量一直在 -90 dB 左右或写着「无声」，是送的全是静音。网关日志里搜「上行开始全 0」「持续通话上行体检」。一直不好就挂断，改用按住说话 |
| 进会话后第一句被吞 | 在网关日志里看那一句开请求用了多久、有没有整段重送。到火山的网络慢（TLS 握手好几秒）是已知原因 |
| App 卡住 | `app.log` 里搜「主线程卡住了」，那一行写着卡住前最后在干什么。iPhone 上被系统杀掉的话，设备里会有 `0x8BADF00D` 崩溃报告 |
| 任务服务还是老样子 | 跑的还是旧进程。控制台会提示，`scripts/gatewayctl.sh restart task` |

</details>

## 跑测试

Python（两个组件分开跑，各自在自己的目录里）：

```bash
(cd voice_gateway && ../.venv/bin/python -m pytest -q)
(cd task_server && ../.venv/bin/python -m pytest -q)
```

Swift 单元测试（macOS；所有单测都挂在 `Speech2Agent` scheme 上）：

```bash
DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
  xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj \
  -scheme Speech2Agent -destination 'platform=macOS'
```

给模拟器编 iPhone App，不用签名：

```bash
xcodebuild build -project apps/Speech2Agent/Speech2Agent.xcodeproj \
  -scheme Speech2Agent-iOS -destination 'generic/platform=iOS Simulator'
```

模拟器没有能用的麦克风，也没有 CallKit 来电界面，所以通话、回拨、音频路由只能在 iPhone 真机上验。
[`apps/Speech2Agent/README.md`](apps/Speech2Agent/README.md) 里列了不用麦克风也能把 App 跑通的 DEBUG 启动参数。

每次 push 和 PR，CI 都会跑 Python 测试、推送中继的测试和 Swift 测试（[`.github/workflows/tests.yml`](.github/workflows/tests.yml)）。
Python 测试和 Windows 启动器的测试还会在 Windows 机器上再跑一遍（[`.github/workflows/windows.yml`](.github/workflows/windows.yml)）；
想自己在 Windows 上跑，见 [WINDOWS.md](WINDOWS.md#run-the-tests)。

## 仓库结构

| 路径 | 是什么 |
|---|---|
| `apps/Speech2Agent/` | iPhone 和 Mac 两个 App（Xcode 工程和 scheme 叫 `Speech2Agent`，产物是 `Ahoy.app`）。Xcode 工程以 `project.yml` 为准 |
| `apps/IrohBridge/` | 可选的 iroh 远程服务（Swift 包） |
| `apps/AhoyServices/` | 下载版 `Ahoy.app` 里负责把内置服务跑起来的启动器 |
| `voice_gateway/` | WebSocket 网关（Python 包 `voice_gateway`） |
| `task_server/` | 任务服务（Python 包 `task_server`） |
| `relay/` | 无状态的推送中继 |
| `windows/` | Windows 版（实验性）：带窗口和托盘图标的启动器（`windows/launcher`）、Inno Setup 脚本，以及构建和冒烟测试安装包的脚本。见 [WINDOWS.md](WINDOWS.md) |
| `scripts/` | 安装、发布和运维脚本 |
| `assets/icon/` | App 图标源文件和渲染脚本 |
| `asterisk/`、`skill/` 和 SIP 相关的脚本 | 已停用的 SIP 电话入口 |

`speech2agent://`、`com.speech2agent.*`、钥匙串服务名 `speech2agent.provider`、日志目录这些内部名字沿用项目原来的名字。
它们是标识符，不是品牌，改了会让已经装好的环境出问题。

<details>
<summary>已停用的 SIP 电话入口</summary>

Ahoy 最早的样子是一套软电话：手机上装 SIP App，Mac 上跑 Asterisk，接到网关的 AudioSocket 服务。
后来换成了原生 App，原因是音频通道塞不进结构化数据、iOS 后台收不到 SIP 来电、AudioSocket 不转发按键音。
相关代码、`asterisk/etc/` 配置模板和脚本（`install-asterisk.sh`、`deploy-asterisk-config.sh`、`verify-asterisk.sh`、
`check-dtmf-path.sh`、`phone.sh`、`bootstrap-env.sh`）还在仓库里，但不再维护。
`scripts/install-launchagents.sh asterisk gateway` 和 `scripts/phone.sh on` 会把 SIP 网关重新拉起来。

</details>

## 参与贡献

欢迎 Issue 和 PR。外部贡献者要先签一次[贡献者许可协议（CLA）](CLA.md)，第一次开 PR 时机器人会告诉你怎么签。
版权仍归你，维护者也可以把你的贡献放进以其他条款（包括商业许可）发布的版本里。细则见 [CONTRIBUTING.md](CONTRIBUTING.md)，
另请遵守[行为准则](CODE_OF_CONDUCT.md)。

## 许可证

Copyright © 2026 MIUNOo

Ahoy 以 [GNU Affero General Public License v3.0 only](LICENSE)（AGPL-3.0-only）发布。你可以自由使用、修改、分发；
但分发修改版，或者把修改版作为网络服务提供给别人用时，必须以同样的许可证公开对应的完整源码。维护者另外提供商业许可。
App 里带的第三方软件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
Mac App 和 Windows 安装包里都不带 Claude Code 和 Codex：它们由你自己安装，适用各自厂商的条款。

Claude 是 Anthropic PBC 的商标，Codex 是 OpenAI 的商标。Ahoy 是独立项目，与它们没有隶属或背书关系。详见 [NOTICE](NOTICE)。

## 致谢

设计时参考了这些项目：

- [theNetworkChuck/claude-phone](https://github.com/theNetworkChuck/claude-phone)：媒体层和 agent 层分开的切法。
- [hkjarral/AVA-AI-Voice-Agent-for-Asterisk](https://github.com/hkjarral/AVA-AI-Voice-Agent-for-Asterisk)：用 AudioSocket 把 AI 接到 Asterisk 上的做法。
- [huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech)：语音流水线的队列和线程模型。
- [livekit-examples/outbound-caller-python](https://github.com/livekit-examples/outbound-caller-python)：外呼的编排。
- [pipecat-ai/pipecat](https://github.com/pipecat-ai/pipecat)：打断（barge-in）用的优先级帧。

远程连接用的是 [iroh](https://github.com/n0-computer/iroh)，语音活动检测用的是 [Silero VAD](https://github.com/snakers4/silero-vad)，
自动更新用的是 [Sparkle](https://sparkle-project.org)，另外还用到了 [Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk-python)、
[XcodeGen](https://github.com/yonaskolb/XcodeGen)、打包 Python 用的 [python-build-standalone](https://github.com/astral-sh/python-build-standalone)，
以及做 Windows 安装包用的 [Inno Setup](https://jrsoftware.org/isinfo.php)。
