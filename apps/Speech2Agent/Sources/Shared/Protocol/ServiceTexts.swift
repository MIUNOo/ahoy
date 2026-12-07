// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

// ── 跟着模式变的那几句话（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §1.3 F，WP7）──────────────
//
// 叫人「改 .env」「跑脚本」「检查仓库路径」的话，在打包模式里对一个从没见过仓库的人毫无意义。这里每句给两份：
// - 仓库模式：**和以前一字不差**（同一个本地化键，`ServiceTextsTests` 钉着）；
// - 打包模式：白话，指向控制台里对应的那一项。
// 配对检查（`PairingReadiness`）的几句在它自己的文件里，同样带 `mode` 参数。

enum ServiceTexts {
    /// 拉「允许的文件夹」名单时读不到本机口令（长的那句）。
    static func consoleTokenMissingLong(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository:
            return String(localized: "读不到本机口令（data/console_token）。任务服务启动过一次才会生成；数据目录改过的话检查「仓库路径」。")
        case .bundled:
            return String(localized: "读不到本机口令。任务服务启动过一次才会生成；在「…」菜单里重启任务服务再试。")
        }
    }

    /// 加 / 删文件夹、处理访问申请时读不到本机口令（短的那句）。
    static func consoleTokenMissing(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository: return String(localized: "读不到本机口令（data/console_token）")
        case .bundled: return String(localized: "读不到本机口令：任务服务还没启动过")
        }
    }

    /// 「允许的文件夹」里配置文件给的那几行的小字。
    static func fromConfigFile(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository: return String(localized: "来自 .env")
        case .bundled: return String(localized: "来自设置文件")
        }
    }

    /// 远程服务从没跑过（没有状态文件）时的那句。
    static func remoteFirstUse(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository:
            return String(localized: "第一次用：在仓库根目录跑 ./scripts/install-launchagents.sh iroh（要装 Xcode），之后在「…」菜单里启停。")
        case .bundled:
            return String(localized: "远程服务还没启动过。在「…」菜单里点「启动远程服务」。")
        }
    }

    /// 控制命令压根没跑起来（退出码 -1）。
    static func controlNotRun(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository:
            return String(localized: "控制脚本没能运行。到设置里确认「仓库路径」填的是 Ahoy 的仓库文件夹。")
        case .bundled:
            return String(localized: "Ahoy 的后台服务没法控制。打开日志文件夹看看，或者退出 Ahoy 再打开。")
        }
    }

    /// 存中转地址时配置文件不在。
    static func relayNoConfig(_ mode: ServiceMode) -> String {
        switch mode {
        case .repository: return String(localized: "仓库根目录下没有 .env，先照 README 建好再来改。")
        case .bundled: return String(localized: "Ahoy 的设置文件还没生成。退出 Ahoy 再打开一次，再来改。")
        }
    }

    /// 存中转地址时写失败。
    static func relayWriteFailed(_ mode: ServiceMode, _ why: String) -> String {
        switch mode {
        case .repository: return String(localized: "写不进 .env：\(why)")
        case .bundled: return String(localized: "写不进 Ahoy 的设置文件：\(why)")
        }
    }
}

extension ServiceDetail {
    /// 控制台红字那一句（替掉动作本身那句「没能打开……」：原因比动作具体）。
    var userText: String {
        switch self {
        case .requiresApproval:
            return String(localized: "Ahoy 的后台服务在「系统设置 › 通用 › 登录项与扩展」里被关掉了。在那里打开 Ahoy，再试一次。")
        case .notRegistered:
            return String(localized: "这个服务现在是关着的，先把它打开。")
        case .wrongCopy(let path):
            return String(localized: "这台 Mac 上已经有一份 Ahoy 在管后台服务（\(path)）。请打开那一份。")
        case .translocated:
            return String(localized: "Ahoy 还在下载的位置运行，不能从这里启动后台服务。把 Ahoy 拖进「应用程序」文件夹，再从那里打开。")
        case .notInApplications:
            return String(localized: "Ahoy 不在「应用程序」文件夹里，不能从这里启动后台服务。把 Ahoy 拖进「应用程序」文件夹，再从那里打开。")
        case .foreignOwner(let label):
            if ForeignOwner.isBundledLabel(label) {
                // 仓库模式（开发者）撞上了 Ahoy.app 自带的服务。
                return String(localized: "Ahoy.app 自带的后台服务正在这台 Mac 上运行（\(label)）。先在 Ahoy.app 里把它停掉，再从这里启动。")
            }
            return String(localized: "这台 Mac 上已经有一套之前装的 Ahoy 服务在运行（\(label)）。Ahoy 不会和它抢；先停掉那一套再试。")
        case .notConfigured:
            return String(localized: "Ahoy 的后台服务还没设置好（发现了之前的安装，或者需要的端口被占用了），暂时不能启动。")
        case .portTaken(let port):
            // 网关的端口写在配对码里，Ahoy 不会自己换（任务服务的端口会自己换，`TaskPortRepair`）。
            return String(localized: "端口 \(String(port)) 被别的程序占着（另一份 Ahoy，或这台 Mac 上别的用户开着的 Ahoy），这个服务起不来。关掉占着端口的那一份再试；或者在「…」菜单的「高级设置…」里换一个端口——换了网关的端口，手机要重新扫一次配对码。")
        }
    }

    /// 「打开日志」打开哪份：位置 / 登录项 / 别的安装这些和日志无关，开文件夹。
    var log: ConsoleProblem.Log? {
        switch self {
        case .requiresApproval, .wrongCopy, .translocated, .notInApplications, .foreignOwner, .notConfigured, .portTaken: return .folder
        case .notRegistered: return nil
        }
    }
}
