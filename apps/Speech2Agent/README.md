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
cd apps/Speech2Agent && xcodegen generate       # 改了 project.yml 之后跑

export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer   # xcode-select 指向 CommandLineTools
xcodebuild -scheme Speech2Agent      -destination 'platform=macOS' build
xcodebuild -scheme Speech2Agent      -destination 'platform=macOS' test
xcodebuild -scheme Speech2Agent-iOS  -destination 'generic/platform=iOS Simulator' build
```

## 跑起来

```sh
python -m voice_gateway.ws_server                    # 网关，默认 :8092
open <构建产物>/Speech2Agent.app                       # 首启弹设置页填地址
open <构建产物>/Speech2Agent.app --args -autoOpenSession <会话id>   # 不点屏幕直接进会话（联调用）
tail -f ~/Library/Logs/speech2agent/app.log          # App 自己的日志
```

## 待人工确认的两件事

- **麦克风**：首次启动会弹授权。点掉之前只有播放这半边是活的，日志里是
  「麦克风未授权，弹窗询问中」；授权后能看到「音频输入就绪，输入 48000→8000」。
- **iOS 真机**：`project.yml` 里 `DEVELOPMENT_TEAM` 故意留空（免费 Apple ID 的
  Team ID 因人而异，写死换台机器就编不过）。在 Xcode 里打开工程 →
  选 `Speech2Agent-iOS` target → Signing & Capabilities → 勾 Automatically
  manage signing → Team 里选自己的 "(Personal Team)"。模拟器编译不需要这一步。
