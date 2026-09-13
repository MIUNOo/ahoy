# Speech2agent

用打电话的方式调度 AI agent 干活，干完之后它主动回拨给你语音播报成果。

拿起手机拨个内部分机 → 一句话把活派出去 → 挂断 → agent 在后台跑 Claude Code →
干完之后手机响铃，接起来听到成果汇报。

> 当前状态：整条链路已实拨跑通并反复验证——拨号派活、语音识别、Claude Code
> 执行、主动回拨、语音播报、口头放行危险操作。已知的取舍与限制见
> [已知问题](#已知问题)。

## 它是怎么搭起来的

```
        手机 (Zoiper / Linphone, 分机 1000)
              │  SIP + RTP
              ▼
   ┌─────────────────────────────────────────┐
   │ Asterisk 20  (macOS，源码编译)           │
   │  · 分机 1000 = 你                        │
   │  · 拨 1001 → Stasis → AudioSocket        │
   │  · ARI :8088（控制面，仅回环监听）        │
   └─────────────────────────────────────────┘
      │ AudioSocket TCP :8090          ▲ ARI
      │ 8kHz/16bit/mono, 320B per 20ms │
      ▼                                │
   ┌─────────────────────────────────────────┐
   │ voice-gateway   (Python, 同机)           │
   │  · AudioSocket 服务端 + 会话编排          │
   │  · Silero VAD → barge-in 打断            │
   │  · 火山引擎流式 ASR / TTS                 │
   │  · ARI 客户端：接管来话、发起回电          │
   └─────────────────────────────────────────┘
      │ HTTP :8091
      ▼
   ┌─────────────────────────────────────────┐
   │ task-server  (Python, 同机)              │
   │  · SQLite 任务队列 + 状态机               │
   │  · claude -p 子进程执行任务               │
   │  · 完成 → 生成播报稿 → 请网关回拨          │
   └─────────────────────────────────────────┘
```

**为什么不走真实手机号**：国内 PSTN 外呼需要企业资质和号码报备，个人拿不到。
走 SIP 软电话则零资质、零话费、双向可拨，手机上装个 Zoiper 就行。

**为什么用 AudioSocket**：Asterisk 16.6+ 内置的 `AudioSocket()` 把通话音频以极简
TCP 协议双向流给外部程序，SIP 信令、RTP、NAT、编解码全由 Asterisk 承担，
Python 侧只面对裸 PCM。省掉了自己写 SIP 客户端和处理 RTP 的全部复杂度。

**三个进程同机**：早先 Asterisk 和网关在 WSL、task-server 在 Windows，隔着
9p 挂载和 mirrored 网络。搬到 macOS 之后塌成一层——同一个文件系统、同一个
venv、全走 `127.0.0.1`。

### iOS 的限制，以及回电为什么走 SIP 而不是推送

iOS 自 iOS 10 起废除了后台 VoIP socket，**自建的 Asterisk 无法唤醒一个已退到后台
的 iOS SIP 应用**。也就是说「呼入」（你打给 agent）完全正常，但「agent 主动回拨」
只有在 SIP 软电话处于前台时才能接到。查下来可选路径只有三条：

| 路径 | 结论 |
|---|---|
| 阿里云 / 腾讯云语音通知 | **排除**。语音服务需企业实名 + 企业资质 + 运营商话术报备，个人开发者走不通 |
| Zoiper Premium 推送代理 | 可行，$9.99/年，但 SIP 注册需经第三方中转 |
| Linphone 免费账号中转 | 免费且是真回电，但能否用 Asterisk 当 trunk、外部呼入能否触发 push **均未验证** |

**最终选的是 ARI 直接回拨**，不引入第三方：任务完成后由网关 originate 一路打到分机
1000，Stasis 参数带 `announce` 和任务号，接起来就是播报，听完还能接着追问。代价就是
上面那条 iOS 限制——软电话退到后台时这一路打不进去。

一度设计过拿 [Bark](https://github.com/Finb/Bark)（开源 iOS 推送，可穿透静音与勿扰）
做兜底的通知信道，**最后没有实现**，代码里目前没有任何推送相关的东西。真要解决后台
唤醒，Bark 和 Linphone 中转仍是待验证的两条路。

## 环境要求

| 组件 | 位置 | 说明 |
|---|---|---|
| macOS（Apple Silicon 已验证） | 本机 | 三个进程都在这台机器上 |
| Homebrew | 本机 | 装编译依赖用 |
| Asterisk 20 | 本机 | 源码编译，见部署第 3 步 |
| Python 3.11+ | 本机 | 一个 venv 装两个包 |
| Claude Code CLI | 本机 | task-server 调用它执行任务 |
| 火山引擎豆包语音 | 云端 | 流式 ASR + TTS，按量付费 |
| Zoiper / Linphone | 手机 | 免费 SIP 软电话 |

## 部署

### 1. 生成配置

```bash
./scripts/bootstrap-env.sh
```

它会从 `.env.example` 生成 `.env` 并随机化 SIP 与 ARI 密码。
火山引擎的 `VOLC_APP_ID` / `VOLC_ACCESS_TOKEN` 需要自己去
[控制台](https://console.volcengine.com/speech/app)申请后填进去。

还要按本机改两个值：`ALLOWED_DIRS` 指向你的项目目录，`CLAUDE_BIN` 填
`which claude` 的完整结果——launchd 给的 PATH 极简，不写绝对路径托管起来
就找不到它。

### 2. 建 venv

一个 venv，两个包都 editable 装进去：

```bash
python3 -m venv .venv
.venv/bin/pip install -e voice_gateway -e task_server
# VAD 只要 ONNX 模型，不装 torch（arm64 有现成轮子）
.venv/bin/pip install --no-deps silero-vad
.venv/bin/python -m pytest        # 地基验掉，这一步完全不碰电话
```

### 3. 装 Asterisk（源码编译）

```bash
./scripts/install-asterisk.sh
```

**为什么是源码编译**：Homebrew 没有 asterisk formula，社区 tap
（leedm777/homebrew-asterisk）停在 2018 年的 Asterisk 15——那还在 AudioSocket
引入（16.6）之前，装了也没用；MacPorts 同样没有这个 port。容器方案否掉的理由
是 host networking 仍是 beta、UDP RTP 端口段映射慢，等于把 WSL 时代那个坑
原样搬过来。

脚本装到 `~/.local/asterisk`，全程不需要 sudo，并且替你绕过两个 macOS 上必踩的坑：

- `main/Makefile` 把 pjproject 的目标三元组写死成 `aarch64-apple-darwin25.2.0`，
  和本机 Darwin 版本对不上就链接失败，脚本改成跟随 pjproject 自己的 `build.mak`
- `res_http_websocket.c` 用了 Linux 才有的 `TCP_KEEPIDLE`，脚本补一个指向
  `TCP_KEEPALIVE` 的兼容宏。这个模块不能关，ARI 的事件流就走它
- `res_geolocation` 传了 GNU ld 专有的 `-znoexecstack`，Apple 的 ld 不认；
  本项目用不到，直接禁用

装完会自动验 `app_audiosocket` / `chan_audiosocket` / `res_audiosocket` 三个
模块都在——整条媒体链路都建立在它们上面，缺一个就别往下走。

### 4. 部署 Asterisk 配置

```bash
./scripts/deploy-asterisk-config.sh
~/.local/asterisk/sbin/asterisk          # 后台起来
./scripts/verify-asterisk.sh             # 自检
```

**SIP 只绑 Tailscale 地址，不绑 `0.0.0.0`。** 脚本自己去问 Tailscale 要 IP
（GUI 版的 CLI 在 App 包里，脚本会找）。macOS 的应用防火墙是按 App 放行的，
做不到「只对 Tailscale 网卡开 UDP 5060」，所以这里用「不监听」代替「放行端口」——
5060 根本不出现在 WiFi 网卡上，比防火墙规则更严格。

代价是 tailscaled 没起来时 Asterisk 绑不上，靠 launchd 的重试兜。

### 5. 手机注册 SIP 分机

先装 [Tailscale](https://tailscale.com/download) 并登录同一账号，再装
[Zoiper](https://www.zoiper.com/) 或 [Linphone](https://www.linphone.org/)，新建 SIP 账号：

| 字段 | 值 |
|---|---|
| 用户名 | `.env` 里的 `SIP_USER_EXT`（默认 `1000`） |
| 密码 | `.env` 里的 `SIP_USER_PASSWORD` |
| 域名 / 服务器 | 这台 Mac 的 **Tailscale IP**（`tailscale ip -4` 查看） |
| 传输 | UDP，端口 5060 |

注册成功后：

- 拨 **600** —— 回声测试，能听到自己的声音说明 SIP 信令与 RTP 媒体都通了
- 拨 **601** —— 放音测试，确认 Asterisk 能正常向手机推流
- 拨 **1001** —— AI 分机，接通后就能说话派活（需要两个服务都起着，见下一节）

### 6. 起两个服务

先手起，出问题日志直接在眼前：

```bash
.venv/bin/python -m task_server      # 一个终端
.venv/bin/python -m voice_gateway    # 另一个终端
```

两个进程都会在启动时自检并拒绝带病运行：网关没有火山凭据直接退出，task-server
没配 `ALLOWED_DIRS` 也直接退出——不设边界等于把 shell 挂在电话线上。

打通之前可以先单验语音链路，它用正式的 `asr.py` / `tts.py` 打真实服务：

```bash
./scripts/smoke.sh
```

### 7. 交给 launchd + 防睡眠

```bash
./scripts/install-launchagents.sh
```

托管四个：`com.speech2agent.asterisk` / `.gateway` / `.wsgateway` /
`.taskserver`。`.gateway` 是 SIP 那条链路（:8090），`.wsgateway` 是原生 App
直连的那条（:8092）。Asterisk 也在里面——验收标准是「重启后不碰任何东西直接
拨号」，少了它必挂。它用 `-f`（不 fork）跑，否则 launchd 盯不住进程，会以为
服务一起来就退了。

只想装/卸其中几个，把服务名跟在后面（全量重装会把正在跑的那几个也中断一次）：

```bash
./scripts/install-launchagents.sh ws              # 只装 WS 网关
./scripts/install-launchagents.sh --uninstall ws  # 只卸它
```

四个都是**用户级 LaunchAgent**，不是 root 的 LaunchDaemon：task-server 要跑
`claude`，而它的登录态在 `~/.claude`，做成 root daemon 就得处理跨用户凭据和
TCC 授权，不值当。绑的端口（5060/8088/8090/8091/8092）全都 >1024，本来也不需要 root。

`KeepAlive` 比 Windows 时代的计划任务强：那边是登录时触发 + 重试 3 次就放弃，
`KeepAlive` 是真正的常驻监督。但「重启后没人登录就不恢复」这个缺口
**LaunchAgent 并没有完全填上**，见下面的 FileVault 一节。启动顺序也全靠它——launchd 没有 systemd 的
`After=`，Asterisk 要等 tailscaled 起来才绑得上 Tailscale 地址，网关起来要连
ARI，起早了就退出，`ThrottleInterval` 5 秒后重拉，直到依赖就绪。**装完立刻看
到 gateway「没在跑」是正常的**，等几秒再 `launchctl print` 就是 running 了。

还要做两件系统设置，否则等于白装：

- **自动登录**：系统设置 → 用户与群组 → 自动以此用户身份登录。LaunchAgent 是
  登录时加载的，不开这个，重启后没人登录就什么都不起来。
  **开着 FileVault 的话这一项是灰的**，见下一节
- **关掉插电时的自动睡眠**：MacBook 睡下去就是服务器失联，这是 macOS 版的
  「WSL 空闲回收」，性质一样、会一样地咬人。系统设置 → 电池 → 选件，或者：

  ```bash
  sudo pmset -c sleep 0 disksleep 0   # -c = 接通电源时
  pmset -g custom                     # 确认 AC Power 段的 sleep 变成 0
  ```

  出厂默认可能是 `sleep 1`（空闲一分钟就睡），务必确认改掉了。

验收方式只有一个，别省：**重启 Mac，不手动做任何事，直接拨电话。**

验收时确认服务确实是开机起来的，而不是你登录后手工拉的——pid 是三位数、且
`uptime` 和日志里第一条 `通话开始` 只差一两分钟，才算数：

```bash
uptime
for l in asterisk gateway wsgateway taskserver; do
    launchctl print "gui/$(id -u)/com.speech2agent.$l" | grep -E 'state = running|pid = '
done
```

### FileVault：无人值守到不了 100%

**FileVault 开着时自动登录不可用**，这是 macOS 的硬限制：开机必须先拿到解锁
密码，而 LaunchAgent 是登录之后才加载的。所以开着 FileVault 的机器，真实
情况是：

- 计划内的重启 → 用 `sudo fdesetup authrestart`。它把解锁密钥在内存里留一次，
  重启后自动解锁并登录，服务照常起来，全程无人值守
- 意外掉电后来电 → **服务不会自己回来**，必须有人去机器前输密码

三选一，按机器的实际处境定：

| 做法 | 无人值守 | 代价 |
|---|---|---|
| 保留 FileVault，计划内重启走 `authrestart` | 掉电时断 | 无 |
| 关 FileVault + 开自动登录 | 完全 | 整盘明文，笔记本不建议 |
| 改 LaunchDaemon（root，登录前加载） | 完全 | 要处理 `~/.claude` 的跨用户凭据和 TCC 授权 |

固定放在家里插电常开的机器，第一行就够——意外断电是低频事件，为它把整盘
加密关掉不划算。

## 电话里能说什么

意图识别**刻意没有用 LLM**。要认的特殊意图只有四个，其余一律当作派活——派活的内容
就是你说的原话，不需要理解，原样转交给 Claude Code 就行。规则匹配零延迟、可测试，
多一次 LLM 调用只会在本就偏慢的链路上再加一秒。

| 你说 | 结果 |
|---|---|
| 「把 README 的部署那节补一下」等任意一句话 | 派活，回「收到，我这就去办」 |
| 「进度怎么样」「好了没」「在忙什么」 | 念出当前在跑 / 排队 / 待确认的任务 |
| 「可以」「继续」「行」 | 放行一个待确认的危险操作 |
| 「不行」「算了」「取消」 | 否决 |
| 「就这样」「挂了」「再见」 | 结束通话 |

一个刻意的约束：**「好的」「行」只在确实有待确认任务时才算放行**，否则你随口一句
「好的」就可能误触发某个危险操作。否决的判定还排在确认前面——「不用了」里含「用」、
「不行」里含「行」，先判否决才不会把拒绝读成同意。

### 按键快捷指令

| 按键 | 作用 |
|---|---|
| **1** | 批准待确认的操作 |
| **2** | 否决 |
| **3** | 听当前任务状态 |
| **5** | 开关自动批准（见下） |
| **0** | 重听待批准的是什么 |
| **\*** | 挂断 |

放行危险操作恰恰是最不能听错的一步，而 8kHz 窄带 + 回声 + 端点检测让「可以」
这两个字有太多种听错的方式。按键走 DTMF 信令，不经过 ASR，要么收到要么没收到，
没有中间地带。

实现上有个坑：**Asterisk 的 `AudioSocket()` 不转发 DTMF**（文档原文
"Only audio frames will be transmitted"，模块里也确实没有 DTMF 符号）。按键只能
走 ARI 事件。通道 `continue` 回拨号计划后仍收得到，是因为事件流用
`subscribeAll=true` 连接，应用订阅的是 `__AST_CHANNEL_ALL_TOPIC`。

**待确认状态存在服务端**，不绑在某一次通话上。挂断后重新打进来照样能批准，
一通电话里也能连续批准多个。早先它只活在发起回拨的那次通话里，用户挂断重拨
就再也批准不了——四个任务因此卡死。

### 自动批准（按 5）

打开后不再回拨询问授权，直接放行续跑；打开的同时会把**已经堆积**的待确认
一并放行。适合「我现在就要它一口气干完」。

这是整套设计里唯一能摘掉口头确认的开关，所以边界钉死了三条：

- **目录白名单不放宽。** auto 只影响问不问，不影响能在哪干活。
- **死循环保护照样生效。** 否则一个解决不了的任务会无限重跑，每轮都是一次
  完整的 claude 调用。
- **每通电话的开场白都会提醒它开着。** 因为它是开关式、没有到期时间——
  没有这个提醒，你迟早会忘了它开着。

状态跨重启保留：「手动关闭前一直生效」意味着服务重启也得记着，否则它会
悄悄变回询问模式而你以为还开着。

## 开关：把电话接到当前项目

```bash
# 在你要干活的项目目录下执行
~/Projects/speech2agent/scripts/phone.sh on
```

```
Speech2agent：把电话接上
  asterisk: 运行中
  task-server: 已启动
  gateway: 网关已启动（launchd）
  project: /Users/you/Projects/PortfolioBlog
  phone: 已注册

就绪。拨 1001，说你要干什么。
```

之后拨 1001 说的话，就落在那个目录里执行。`off` 断开，`status` 看状态。

**「当前项目」是必需的概念**：电话那头说「补一下 README」不会说是哪个仓库的，
那由你 `cd` 到哪里决定。切项目直接再跑一次 `on` —— 脚本幂等，已在跑的服务不会
被重启，只改指向。选择会持久化，服务重启后自动恢复（否则会静悄悄回落到
`ALLOWED_DIRS` 的第一个目录，而那通常是所有项目的**父目录**）。

**换项目不等于放宽边界**：切换走的是和执行时同一套目录校验，白名单外的目录
会被 403 拒绝，且不会污染已有的指向。要让 agent 去别处干活，得自己改
`.env` 的 `ALLOWED_DIRS`。

## 在 Claude Code 里用

```bash
./scripts/install-skill.sh
```

装到**用户级** skill 目录（`~/.claude/skills/`），这样在任何项目里都能用——
毕竟整件事的用法就是 `cd` 到某个仓库、起 Claude Code、说「接上电话」。

用的是**目录联接**而不是复制，仓库仍是唯一的源，改了 `SKILL.md` 立刻生效。
联接在 Windows 上不需要管理员权限（符号链接才需要，除非开了开发者模式）。
加 `-Copy` 可以强制复制，加 `-ProjectOnly` 只装到本仓库。

装完之后：

| 你说 | 发生什么 |
|---|---|
| 「接上电话」 | 在当前目录执行 `phone.sh on`，手机接到这个项目上 |
| 「干完打电话告诉我」 | 派个活，跑完主动回拨播报 |
| 「电话那边什么情况」 | 念出当前在跑 / 排队 / 待确认的任务 |

命令行也可以直接用：

```bash
python scripts/call-me.py "总结当前分支的改动"        # 只播报，不动文件
python scripts/call-me.py "跑一下测试并报告" --do     # 允许改动
python scripts/call-me.py "补全 README" --wait       # 等到有结果再退出
python scripts/call-me.py --status                   # 只看当前任务状况
```

默认是**只读**的——脚本会给指令追加「只需回答，不要修改任何文件」，
要动手得显式加 `--do`。

两点要知道：

- **任务由另一个 Claude Code 进程执行**，不是当前会话。它看不到当前对话的
  上下文，指令得能独立成立。
- **回拨不是立刻发生的**：网关每 3 秒轮询一次，且线路上有通话时不拨。

## 安全边界

一个能被电话唤起的 agent 等于把 shell 暴露在电话线上，所以这几道约束是硬性的，
不做成可选项：

| 边界 | 做法 |
|---|---|
| 谁能派活 | `ALLOWED_CALLER_IDS` 主叫白名单，名单外的来电直接挂掉；可另配 `VOICE_PIN` |
| 能在哪干活 | `ALLOWED_DIRS` 目录白名单，路径先 `resolve()` 再比对，`..` 和符号链接都跑不出去 |
| 能用什么工具 | 三档：`SAFE_TOOLS` 白名单自动放行；其余一切（任意 Bash、WebFetch、git push…）落到 Agent SDK 的 `can_use_tool` 回调，变成电话上的一次按键；红线走 `disallowed_tools` 硬拒 |
| 危险操作 | **不靠模型自觉。** SDK 把工具名和完整入参结构化地交到回调手上，进程阻塞在那次调用上等按钮，批准后从阻塞点继续——不猜工具、不重起进程（见 M2） |

红线（`disallowed_tools` + `PreToolUse` hook，auto 模式也批不掉）：磁盘级操作、
关机重启、发布软件包、直接写块设备，以及白名单目录之外的任何路径。
删除、`git push`、改权限、对外发网络请求这些不是红线而是灰区，命中后任务转入
`needs_confirm` 等你口头放行，得到许可才用 `--resume` 带着放宽的权限续跑。

## 已知问题

**ASR 定稿延迟波动 5-14 秒。** 主因已修：火山流式 ASR 的 `force_to_speech_time`
服务端默认 **10000ms**，不显式覆盖的话音频前 10 秒根本不判停，第一句回复必然等
十秒以上（见 `.env` 里的 `VOLC_ASR_FORCE_TO_SPEECH_MS`）。修复后离线实测第一句
从 17.4s 降到 2.1s。

**已定位并修复。** 排查过程记在这里，因为结论有点反直觉。

先加了 `ASR 进度` 日志对比「服务端已消化的音频时长」与墙钟，发现落后量单调增长——
每 5 秒墙钟落后增加 0.4-0.5 秒，持续以 8-10% 掉队，通话越长积压越多。

再对比「实际收到的音频时长」和「通话时长」，找到了音频的去向：

| 通话 | 收到音频 | 通话时长 | 缺失 |
|---|---|---|---|
| 1 | 49.6s | 53.5s | 3.9s |
| 2 | 39.4s | 42.3s | 2.9s |
| 3 | 29.6s | 34.1s | 4.5s |

**缺失量与服务端落后量几乎完全吻合**。最可能是手机侧的静音抑制：不说话时干脆不发
RTP，Asterisk 也就没有帧给我们。反直觉的地方在第二层后果——**被省掉的恰恰是端点
检测赖以判停的那段静音**，服务端要连续 800ms 静音才认为一句话说完，而静音被上游
优化掉了，它就一直等不到。

两处修复：上行从逐 20ms 帧转发改为攒到 100ms 再发（发送次数降到 1/5）；
按真实时钟核对已送音频量，发现落后就补齐等量静音。修复后 `落后秒` 在 101 秒的
通话里稳定在 0.3-0.7 不再增长，`说完后等待` 降到 0.2-1.6 秒。

**打断（barge-in）默认关闭。** 手机听筒的声音会被自己的麦克风拾回来，VAD 分不清
那是回声还是用户插话。实测所有「播放中检测到说话」全是回声，每次都把 AI 自己的回复
掐断，表现为「回复被截断」。要真正开启需要回声消除（AEC）或拿出向信号做相关性判别，
那是另一个量级的工程。在那之前宁可不能打断，也不要每句话都被自己掐掉
（`.env` 里的 `BARGE_IN_ENABLED`）。

**iOS 后台收不到回拨。** 软电话退到后台时呼入打不进去，见上面 iOS 那一节。
因此回拨最多试 3 次（次数持久化在数据库里，网关重启也不会重新开始），
试满就放弃，改在你主动打进来时补报：开场白变成「有 N 条结果之前没打通，现在告诉你」。

## 故障排查

### SIP 注册返回 408

408 表示软电话发出了 REGISTER 但没收到任何回应。按这个顺序查：

1. **Mac 是不是睡过去了**（最常见）
   合盖或空闲睡眠一来，服务器就失联，症状和当年 WSL 空闲回收一模一样。
   见部署第 7 步的电池设置。

2. **Asterisk 绑上地址没有**
   ```bash
   lsof -nP -iUDP:5060
   ```
   应该只显示 Tailscale 地址（`100.x.x.x`）。什么都不显示，多半是
   tailscaled 比 Asterisk 起得晚，绑失败了——`launchctl kickstart` 重来一次。

3. **手机在不在 tailnet 里**
   ```bash
   tailscale status
   ```
   手机那一行必须是 `active`，且服务器地址要填这台 Mac 的 Tailscale IP。

4. **看包到底有没有到**
   ```bash
   sudo tcpdump -i any -n 'udp port 5060'
   ```
   有 REGISTER 进来但回 401 之后没下文 = 密码错；完全没有包 = 前三步的问题。

### 能接通但听不到声音

信令通了、RTP 没通。先确认软电话里 **STUN 已关闭**——Tailscale 是点对点专线，
STUN 会让软电话上报公网 IP，SDP 里的媒体地址就是错的。再看 RTP：

```bash
~/.local/asterisk/sbin/asterisk -rx "rtp set debug on"
tail -f ~/.local/asterisk/var/log/asterisk/messages
```

只看到一个方向的 RTP 就是单向音频。Tailscale 是点对点专线，两端都在 tailnet
里的话不该出现这种情况——先确认手机连的确实是 Tailscale IP。

### 服务端自检

```bash
./scripts/verify-asterisk.sh
```

服务日志在 `~/Library/Logs/speech2agent/`（launchd 托管时），
或者跑 `./scripts/phone.sh status` 看全局。

## 进度

- [x] **M0** 项目骨架与运行底座
- [x] **M1** Asterisk 通话跑通 —— SIP 注册、信令、RTP 双向媒体均已实测通过
- [x] **M2** AudioSocket 打通 —— ARI 交接、UUID 握手、提示音播放、录音落盘全链路实测通过
- [x] **M3** 语音闭环 —— 火山流式 ASR / TTS、Silero VAD 均已实拨验证；
      barge-in 因回声问题默认关闭，见「已知问题」
- [x] **M4** 派活链路 —— 语音派活 → `claude -p` 执行 → 落终态并生成播报稿，已实拨验证
- [x] **M5** 回电播报 —— 完整闭环已实拨跑通：电话派活 → 挂断 → 后台执行 →
      主动回拨 → 语音播报 → 念完销账
- [x] **M6** 安全边界 —— 主叫白名单、目录白名单、工具白名单、危险操作拦截均
      已生效，且在真实通话中被触发验证过（模型要求重命名文件时主动停下请求授权）。
      当时的授权通道是文本标记协议，已在原生 App 重构的 M2 里被 Agent SDK 的
      权限回调取代
- [x] **M7** Claude Code skill 与完整文档 —— `skill/speech2agent/SKILL.md`
      与 `scripts/call-me.py`，可在 Claude Code 里或命令行直接触发回拨

## 致谢

设计过程中参考了这些项目：

- [theNetworkChuck/claude-phone](https://github.com/theNetworkChuck/claude-phone) —— 媒体层与 Agent 层分离的双组件切分
- [hkjarral/AVA-AI-Voice-Agent-for-Asterisk](https://github.com/hkjarral/AVA-AI-Voice-Agent-for-Asterisk) —— Asterisk AudioSocket 接 AI 的实践
- [huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech) —— 语音流水线的队列/线程模型
- [livekit-examples/outbound-caller-python](https://github.com/livekit-examples/outbound-caller-python) —— 外呼会话编排
- [pipecat-ai/pipecat](https://github.com/pipecat-ai/pipecat) —— barge-in 的优先级帧设计思路
