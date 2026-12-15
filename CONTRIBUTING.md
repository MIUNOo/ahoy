# 参与贡献 / Contributing

[中文](#中文) · [English](#english)

## 中文

欢迎提 Issue 和 Pull Request。Ahoy 目前由一个人维护，回复可能要等几天；动手做大改动之前，
先开一个 Issue 说说想法，免得白做。

### 先签 CLA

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

### 准备环境

```bash
python3 -m venv .venv                    # Python 3.11 或更新
.venv/bin/pip install -e 'voice_gateway[dev]' -e 'task_server[dev]' onnxruntime
```

App 部分要 Xcode 26 或更新。改了 `apps/Speech2Agent/project.yml`、或者加 / 删了源文件，
在 `apps/Speech2Agent` 里跑一次 `xcodegen generate`（`brew install xcodegen`），
生成的 `.xcodeproj` 和代码一起提交。

### Windows（实验性）

电脑端的两个 Python 服务也能在 Windows 上跑，另有一个带窗口和托盘图标的启动器（`windows/launcher`）和一个安装包
（`windows/build-installer.ps1`）。服务和启动器的测试都在 Windows 上跑（`.github/workflows/windows.yml`）。
现状、怎么从源码跑、还缺什么、两条安全边界在 Windows 上的规则，见 [WINDOWS.md](WINDOWS.md)。
改动涉及路径、子进程、文件权限、命令审查时，请保持 macOS 的行为不变，并让 Windows 那一套测试也是绿的。

### 提交前

- 代码改动带上测试，三组测试都要全绿（CI 也会跑）：

  ```bash
  (cd voice_gateway && ../.venv/bin/python -m pytest -q)
  (cd task_server && ../.venv/bin/python -m pytest -q)
  DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
    xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj \
    -scheme Speech2Agent -destination 'platform=macOS'
  ```

- 新建的源码文件第一行（有 shebang 时放在 shebang 下一行）加许可证标识：
  `// SPDX-License-Identifier: AGPL-3.0-only`（Swift）或
  `# SPDX-License-Identifier: AGPL-3.0-only`（Python / Shell）。
- 不要提交任何密钥、`.env`、`data/`、`Configs/Local.xcconfig`、个人主机名、IP 或带用户名的路径。
  示例里用 `your-mac.tailnet-name.ts.net`、`ABCDE12345` 这类占位。
- 别顺手提交 `xcshareddata/xcschemes/*.xcscheme` 的本机改动，也别在 Xcode 的 Signing 面板里选 Team
  （Team 只写在不进仓库的 `Configs/Local.xcconfig` 里）。
- 引入第三方代码要在 PR 里写明出处和许可证，并确认它与 AGPL-3.0 兼容。
- 提交信息沿用仓库风格：`类型(范围): 一句说明`，比如 `fix(网关): …`。中文、英文都行。
- 对外显示的产品名是 Ahoy；目录名、Python 包名、`speech2agent://`、`com.speech2agent.*`、
  钥匙串条目名、环境变量名这些内部标识符保持原样，不要改。

### 发布 Mac 版（维护者）

下载版的 Ahoy.app 用 [Sparkle](https://sparkle-project.org) 自动更新。自己编的包不带更新地址和公钥，从不检查更新。

1. **只做一次：生成更新签名用的 EdDSA 密钥。** 私钥存进登录钥匙串，命令只打印公钥：

   ```bash
   xcodebuild -resolvePackageDependencies -project apps/Speech2Agent/Speech2Agent.xcodeproj \
     -scheme Speech2Agent -derivedDataPath build/sparkle-tools
   build/sparkle-tools/SourcePackages/artifacts/sparkle/Sparkle/bin/generate_keys
   ```

   私钥另存一份离线备份（`generate_keys -x <文件>`），不要放进仓库或 CI。
2. 改版本号（`scripts/bump-version.sh`）并提交。构建号默认是提交数，Sparkle 只比构建号，所以每次发布都要比上一次大。
3. 出包（签名、公证、DMG、appcast）：

   ```bash
   bash ./scripts/release-mac.sh --sign "Developer ID Application: …" --notarize <钥匙串档案名> --dmg --appcast \
     --update-feed https://github.com/<owner>/<repo>/releases/latest/download/appcast.xml \
     --update-key <第 1 步打印的公钥>
   ```

   更新地址和公钥也可以写在不进仓库的 `Configs/Local.xcconfig` 里（`AHOY_UPDATE_FEED_URL`、`AHOY_UPDATE_PUBLIC_KEY`）。
4. 建 GitHub Release `v<版本>`（不是草稿、不是预发布），先传 `Ahoy-<版本>.dmg`，再传 `appcast.xml`。
   两个文件都在 `build/mac-release/<版本>-<构建号>/` 里。

### 安全问题

发现安全漏洞（比如能绕过 `WS_AUTH_TOKEN` 派活）请不要公开提 Issue，通过 GitHub 私下报告：
仓库的 Security → Report a vulnerability。详见 [SECURITY.md](SECURITY.md)。

### 行为准则

参与本项目即表示同意遵守[行为准则](CODE_OF_CONDUCT.md)。

## English

Issues and pull requests are welcome. Ahoy is maintained by one person, so
replies can take a few days. Before you start on a large change, please open an
issue to discuss it first.

### Sign the CLA

The project is licensed under [AGPL-3.0-only](LICENSE), and every external
contributor must sign the [Contributor License Agreement](CLA.md) before a pull
request can be merged. You keep the copyright to your work. The CLA grants the
maintainer a perpetual, irrevocable license, including the right to relicense
your contribution under other terms (also commercial ones), and a patent
license, and it asks you to confirm the work is yours to contribute.

On your first pull request the CLA Assistant bot leaves a comment. Reply with

```
I have read the CLA Document and I hereby sign the CLA
```

One signature covers all your future contributions.

### Set up

```bash
python3 -m venv .venv                    # Python 3.11 or newer
.venv/bin/pip install -e 'voice_gateway[dev]' -e 'task_server[dev]' onnxruntime
```

The apps need Xcode 26 or newer. If you change `apps/Speech2Agent/project.yml`,
or add or remove source files, run `xcodegen generate` in `apps/Speech2Agent`
(`brew install xcodegen`) and commit the regenerated `.xcodeproj` with your
change.

### Windows (experimental)

The two Python services also run on Windows, together with a launcher that has
a window and a tray icon (`windows/launcher`) and an installer
(`windows/build-installer.ps1`). The tests of the services and the launcher run
on a Windows runner (`.github/workflows/windows.yml`). [WINDOWS.md](WINDOWS.md) describes the
status, how to run them from source, what is missing, and the Windows rules for
the two safety boundaries. If a change touches paths, child processes, file
permissions or command review, keep the macOS behaviour as it is and keep the
Windows suite green.

### Before you open a pull request

- Include tests with code changes. All three suites must pass (CI runs them
  too):

  ```bash
  (cd voice_gateway && ../.venv/bin/python -m pytest -q)
  (cd task_server && ../.venv/bin/python -m pytest -q)
  DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
    xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj \
    -scheme Speech2Agent -destination 'platform=macOS'
  ```

- Start every new source file with a license line (after the shebang, if there
  is one): `// SPDX-License-Identifier: AGPL-3.0-only` for Swift,
  `# SPDX-License-Identifier: AGPL-3.0-only` for Python and shell.
- Never commit secrets, `.env`, `data/`, `Configs/Local.xcconfig`, personal host
  names, IP addresses or paths that contain your user name. Use placeholders
  such as `your-mac.tailnet-name.ts.net` and `ABCDE12345` in examples.
- Do not commit local changes to `xcshareddata/xcschemes/*.xcscheme`, and do not
  pick a team in Xcode's Signing panel. The team belongs only in the untracked
  `Configs/Local.xcconfig`.
- If you bring in third-party code, name its source and license in the pull
  request and make sure it is compatible with AGPL-3.0.
- Commit messages follow `type(scope): summary`, for example `fix(gateway): …`.
  English or Chinese is fine.
- The user-facing product name is Ahoy. Internal identifiers keep their
  original names and should not be renamed: directory and Python package names,
  `speech2agent://`, `com.speech2agent.*`, Keychain item names and environment
  variable names.

### Releasing the Mac app (maintainers)

The downloadable Ahoy.app updates itself with [Sparkle](https://sparkle-project.org).
Builds you make yourself carry no feed URL or public key, so they never check
for updates.

1. **Once: create the EdDSA key that signs updates.** The private key goes into
   your login keychain. The command prints only the public key:

   ```bash
   xcodebuild -resolvePackageDependencies -project apps/Speech2Agent/Speech2Agent.xcodeproj \
     -scheme Speech2Agent -derivedDataPath build/sparkle-tools
   build/sparkle-tools/SourcePackages/artifacts/sparkle/Sparkle/bin/generate_keys
   ```

   Keep an offline backup of the private key (`generate_keys -x <file>`). Never
   put it in the repository or in CI.
2. Bump the version (`scripts/bump-version.sh`) and commit. The build number
   defaults to the commit count. Sparkle compares build numbers only, so each
   release must have a higher one than the last.
3. Build, sign, notarize, and create the DMG and the appcast:

   ```bash
   bash ./scripts/release-mac.sh --sign "Developer ID Application: …" --notarize <keychain profile> --dmg --appcast \
     --update-feed https://github.com/<owner>/<repo>/releases/latest/download/appcast.xml \
     --update-key <public key from step 1>
   ```

   You can also set the feed URL and public key in the untracked
   `Configs/Local.xcconfig` (`AHOY_UPDATE_FEED_URL`, `AHOY_UPDATE_PUBLIC_KEY`).
4. Create the GitHub release `v<version>` (not a draft, not a pre-release).
   Upload `Ahoy-<version>.dmg` first, then `appcast.xml`. Both files are in
   `build/mac-release/<version>-<build>/`.

### Security issues

Please do not report vulnerabilities in public issues. Use GitHub's private
reporting instead: the repository's Security tab, "Report a vulnerability". See
[SECURITY.md](SECURITY.md).

### Code of conduct

By taking part in this project you agree to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).
