# 参与贡献

欢迎提 Issue 和 Pull Request。动手之前请先看完下面几条。

## 先签 CLA

本项目以 [AGPL-3.0-only](LICENSE) 开源，同时要求每位外部贡献者签署
[贡献者许可协议（CLA）](CLA.md)。要点：

- **版权仍归你**，你只是授予维护者一份永久、不可撤销的许可；
- 维护者可以把你的贡献放进以其他条款（包括商业许可）发布的版本里——这是项目将来
  提供商业授权、维持开发的前提；
- 协议里还有一份专利许可和「这是你自己写的」的保证。

签署方式：第一次开 PR 时，CLA Assistant 机器人会在 PR 下留言，按提示回复

```
I have read the CLA Document and I hereby sign the CLA
```

即可，签一次对以后所有贡献都有效。没签 CLA 的 PR 不能合并。

## 提交前

- 代码改动带上测试。Python 部分：`.venv/bin/python -m pytest -q`；
  App 部分：`xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj -scheme Speech2Agent -destination 'platform=macOS'`。
  两边都要全绿。
- 新建的源码文件第一行（有 shebang 时放在 shebang 下一行）加许可证标识：
  `// SPDX-License-Identifier: AGPL-3.0-only`（Swift）或
  `# SPDX-License-Identifier: AGPL-3.0-only`（Python / Shell）。
- 不要提交任何密钥、`.env`、`Configs/Local.xcconfig`、个人主机名或 IP。
  示例里用 `your-mac.your-tailnet.ts.net`、`YOURTEAMID` 这类占位。
- 引入第三方代码要在 PR 里写明出处和许可证，并确认它与 AGPL-3.0 兼容。
- 提交信息沿用仓库风格：`类型(范围): 一句中文说明`，比如 `fix(网关): …`。

## 安全问题

发现安全漏洞（比如能绕过 `WS_AUTH_TOKEN` 派活）请不要公开提 Issue，
通过 GitHub 的 Security Advisory（仓库 Security → Report a vulnerability）私下报告。

---

## Contributing (English summary)

Issues and pull requests are welcome. This project is licensed under
AGPL-3.0-only, and every external contributor must sign the
[Contributor License Agreement](CLA.md) before a pull request can be merged.
You keep the copyright to your work; the CLA grants the maintainer a
perpetual, irrevocable license (including the right to relicense your
contribution, also under commercial terms) and a patent license. The CLA
Assistant bot will prompt you on your first pull request — reply with the
sentence it asks for. Please include tests, add the SPDX header to new source
files, never commit secrets, and report security issues privately via GitHub
Security Advisories.
