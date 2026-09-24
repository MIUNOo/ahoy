# Speech2Agent App（重构 M4）

`scripts/ws-client.py` 的 SwiftUI 版：会话列表、终端式 transcript、内联权限
按钮、按住说话。行为的事实来源是那个脚本和
`voice_gateway/src/voice_gateway/ws_server.py`，不是设计文档。

macOS 与 iOS 两个 target 共用 `Sources/Shared` 下的同一份源码，平台差异用
`#if os(macOS)` 就地分叉。

## 开发

工程文件是生成物，真相在 `project.yml`：

```sh
brew install xcodegen
cd apps/Speech2Agent && xcodegen generate       # 随便跑：改了 project.yml、新建/删了文件之后都跑

export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer   # xcode-select 指向 CommandLineTools
xcodebuild -scheme Speech2Agent      -destination 'platform=macOS' build
xcodebuild -scheme Speech2Agent      -destination 'platform=macOS' test
xcodebuild -scheme Speech2Agent-iOS  -destination 'generic/platform=iOS Simulator' build
```

## 跑起来

```sh
./scripts/gatewayctl.sh start ws                     # 网关（launchd 托管），默认 :8092
./scripts/gatewayctl.sh status ws                    # 看它在不在
# 没装 LaunchAgent 时手工起一份：python -m voice_gateway.ws_server
# 注意 .env：WS_HOST 绑非回环地址（比如 Tailscale，手机要连就得这么绑）时
# 必须设 WS_AUTH_TOKEN，否则网关拒绝启动。App 设置页里填同一个 token。
open <构建产物>/Speech2Agent.app                       # 首启弹设置页填地址
open <构建产物>/Speech2Agent.app --args -autoOpenSession <会话id>   # 不点屏幕直接进会话（联调用）
tail -f ~/Library/Logs/speech2agent/app.log          # App 自己的日志
```

## 待人工确认的两件事

- **麦克风**：首次启动会弹授权。启动时只起**播放**那一半（服务端可能在用户
  还停在列表页时就推音频下来），日志里是「音频引擎就绪（播放 8000Hz…）」；
  采集那一半要进会话页才装，那时才会出现「音频输入就绪，输入 48000→8000」。
  拆开的理由：装麦克风 tap 要把引擎停一次再起，那一停会把排着的播放音频丢掉。
- **iOS 真机**：Team 不写在 `project.yml` 里（免费 Apple ID 的 Team ID
  因人而异，写死换台机器就编不过），而是放在不进仓库的
  `Configs/Local.xcconfig`。新机器第一次：
  `cd apps/Speech2Agent/Configs && cp Local.xcconfig.example Local.xcconfig`，
  把里面的 `DEVELOPMENT_TEAM =` 填上自己的 Team ID（Xcode → Settings →
  Accounts 里看）。**不要**在 Xcode 的 Signing 面板里选 Team——那样会写进
  pbxproj，下次 `xcodegen generate` 又冲掉，还会盖住 xcconfig。
  `Configs/Local.xcconfig` 永远不提交（已在 `.gitignore` 里）。模拟器编译不需要这一步。
