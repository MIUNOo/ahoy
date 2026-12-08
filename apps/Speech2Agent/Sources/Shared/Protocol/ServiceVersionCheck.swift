// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// App 更新之后，自带的服务可能还在跑旧代码（2026-12-06，`docs/2026-12-06-Mac下载即用设计.md` §6.3，WP7）。
///
/// 规则：**更新之后，一次 App 启动之内每个服务都跑上包里的那一版，不问就不打断正在干的活。**
/// - 网关：报的版本 ≠ 包里的、而且没在通话 → 重启；在通话就等通话完（后台巡查每 30 秒补查一次，直到换上）。
/// - 任务服务：版本不对、没有没做完的任务 → 重启；有任务 → 不重启，交出现成的那句确认（`TaskServerRestart.confirmation`）。
/// - 远程服务：状态文件里的 `service_version` / `service_build` ≠ 包里的 → 重启。
/// - 没报版本（这个改动之前的服务）算不一致。
/// - 没在跑的不管（下次起来自然是新代码）；还看不出版本的（网关在跑、Mac 那条连接还没收到能力帧）先不管。
/// - 这次 App 进程里已经因为版本重启过的不再重启（服务起来仍报旧版时不至于反复重启）。
///
/// 只在打包模式跑（`AppModel.checkServiceVersions`：启动、App 回到前台、网关报了版本时；有该换没换成的，
/// 后台巡查补查）。自动更新（Sparkle，`AppUpdater`）装完重启 App 走的就是「启动」这一次。
enum ServiceVersionCheck {
    /// 一个服务报的版本。
    struct Build: Equatable, Sendable {
        var version: String?
        var build: String?

        init(version: String?, build: String?) {
            self.version = version
            self.build = build
        }
    }

    enum Reported: Equatable, Sendable {
        case notRunning
        /// 在跑，但还看不出是哪一版（网关：Mac 自己那条连接还没收到 `capabilities`）。
        case unknown
        case reports(Build)
    }

    enum Step: Equatable, Sendable {
        case restart(ServiceID)
        /// 网关版本不对，但正在通话：等通话完。
        case waitForCall(ServiceID)
        /// 任务服务版本不对，但有任务没做完：要先问（这句就是 `TaskServerRestart.confirmation`）。
        case askFirst(ServiceID, String)
    }

    /// 报的版本和包里的对得上：version、build 都在且都相等。
    static func matches(_ reported: Build, bundle: Build) -> Bool {
        guard let version = reported.version, let build = reported.build else { return false }
        return version == bundle.version && build == bundle.build
    }

    static func plan(bundle: Build, reported: [ServiceID: Reported], taskProbe: TaskServerProbe?,
                     callActive: Bool, alreadyRestarted: Set<ServiceID> = []) -> [Step] {
        var steps: [Step] = []
        for service in ServiceID.allCases where !alreadyRestarted.contains(service) {
            guard case .reports(let build) = reported[service] ?? .notRunning, !matches(build, bundle: bundle) else { continue }
            switch service {
            case .gateway:
                steps.append(callActive ? .waitForCall(.gateway) : .restart(.gateway))
            case .taskServer:
                if let question = TaskServerRestart.confirmation(for: taskProbe) {
                    steps.append(.askFirst(.taskServer, question))
                } else {
                    steps.append(.restart(.taskServer))
                }
            case .remote:
                steps.append(.restart(.remote))
            }
        }
        return steps
    }
}
