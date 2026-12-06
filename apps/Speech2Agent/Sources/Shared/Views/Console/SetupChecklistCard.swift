// SPDX-License-Identifier: AGPL-3.0-only
#if os(macOS)
import SwiftUI

/// 控制台首页最上面那张「开始使用」（2026-12-06，WP9；主人定的位置：网关那一节上面，只在打包模式）。
///
///     开始使用                  3 / 5 完成
///      ✓ 已放进「应用程序」
///      ✓ 后台服务已允许并启动
///      ✓ 已连接 Claude
///      ○ 加一个允许的文件夹      [ 添加… ]
///      ○ 配对 iPhone           [ 显示配对码 ]
///
/// 每一行打勾全从事实算（`SetupChecklist.card`），关掉 App 再开接着停在原处；全做完收成一行，点 × 收起（只存这一个）。
/// 要先解决的事（位置不对、登录项里被关、发现之前装的）占掉整张卡片。按钮只打开现成的那一页 / 那一步。
/// 确认一律写在卡片里，不弹 alert（2026-12-06 真机上 sheet 上的 alert 弹不出来）。
struct SetupChecklistCard: View {
    let input: SetupChecklist.Input
    var onOpenAIProviders: () -> Void
    var onOpenAllowedFolders: () -> Void
    var onShowPairing: () -> Void
    @EnvironmentObject private var model: AppModel
    @AppStorage(SetupChecklist.dismissedKey) private var dismissed = false
    /// 「切回之前的安装」等确认。
    @State private var confirmSwitchBack = false

    var body: some View {
        let card = SetupChecklist.card(input)
        VStack(alignment: .leading, spacing: Theme.Space.m) {
            if let run = model.migrationRun {
                migrationRunView(run)
            }
            switch card {
            case .hidden:
                EmptyView()
            case .special(let special):
                specialView(special)
            case .list(let rows, let done):
                header(done: done, total: rows.count)
                ForEach(rows) { row in rowView(row) }
            case .allDone:
                HStack(spacing: Theme.Space.m) {
                    Image(systemName: "checkmark.circle.fill").foregroundStyle(StatusTone.ok.color)
                        .accessibilityHidden(true)
                    Text(SetupChecklist.allDoneText).font(.callout)
                    Spacer(minLength: Theme.Space.s)
                    Button { dismissed = true } label: { Image(systemName: "xmark") }
                        .buttonStyle(.borderless)
                        .foregroundStyle(.secondary)
                        .accessibilityLabel(Text("关闭"))
                }
            }
            if let record = model.migrationRecord, record.awaitingConfirmation, showsMigrationFooter(card) {
                migrationFooter(record)
            }
        }
        .padding(Theme.Space.xl)
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardBackground()
    }

    /// 卡片要不要整张出现（全空时外面不画它）。
    static func isVisible(_ input: SetupChecklist.Input, model: AppModel) -> Bool {
        if model.migrationRun != nil { return true }
        if model.migrationRecord?.awaitingConfirmation == true { return true }
        return SetupChecklist.card(input) != .hidden
    }

    private func showsMigrationFooter(_ card: SetupChecklist.Card) -> Bool {
        if case .special(.existingInstall) = card { return false }
        if case .running? = model.migrationRun { return false }
        return true
    }

    // ── 清单 ────────────────────────────────────────────

    private func header(done: Int, total: Int) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(SetupChecklist.title).font(.headline).accessibilityAddTraits(.isHeader)
            Spacer(minLength: Theme.Space.s)
            Text(SetupChecklist.countText(done: done, total: total))
                .font(.callout).foregroundStyle(.secondary).monospacedDigit()
        }
        .padding(.bottom, Theme.Space.xxs)
    }

    private func rowView(_ row: SetupChecklist.Row) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
            Image(systemName: row.done ? "checkmark.circle.fill" : "circle")
                .foregroundStyle(row.done ? StatusTone.ok.color : Color.secondary)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                Text(row.title)
                    .foregroundStyle(row.done ? Color.secondary : Color.primary)
                    .fixedSize(horizontal: false, vertical: true)
                if let detail = row.detail {
                    Text(detail).font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: Theme.Space.s)
            if let action = row.action, let title = row.actionTitle {
                if row.current {
                    Button(title) { perform(action) }.buttonStyle(.borderedProminent).fixedSize()
                } else {
                    Button(title) { perform(action) }.fixedSize()
                }
            }
        }
        .font(.callout)
        .accessibilityElement(children: .combine)
    }

    private func perform(_ action: SetupChecklist.Action) {
        switch action {
        case .revealApp: model.revealThisApp()
        case .retryStart: model.retryBundledStart()
        case .openAIProviders: onOpenAIProviders()
        case .openAllowedFolders: onOpenAllowedFolders()
        case .showPairing: onShowPairing()
        }
    }

    // ── 要先解决的事 ─────────────────────────────────────

    @ViewBuilder
    private func specialView(_ special: SetupChecklist.Special) -> some View {
        Label(SetupChecklist.specialTitle(special), systemImage: "exclamationmark.triangle.fill")
            .font(.headline)
            .foregroundStyle(StatusTone.waiting.color)
            .fixedSize(horizontal: false, vertical: true)
        Text(SetupChecklist.specialBody(special))
            .font(.callout)
            .fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
        switch special {
        case .location(.otherCopy(let path)):
            HStack {
                Spacer()
                Button("打开那一份") { model.openOtherCopy(path) }.buttonStyle(.borderedProminent)
            }
        case .location:
            HStack {
                Spacer()
                Button("在访达中显示") { model.revealThisApp() }.buttonStyle(.borderedProminent)
            }
        case .needsApproval:
            HStack {
                Spacer()
                Button("打开登录项设置") { model.openLoginItems() }.buttonStyle(.borderedProminent)
            }
        case .existingInstall(let root):
            if case .running? = model.migrationRun {
                EmptyView()
            } else {
                choices(canImport: root != nil)
            }
        case .portsExhausted, .noRandomness, .brokenInstall:
            EmptyView()
        }
    }

    /// 三个选择，各带一句解释。
    private func choices(canImport: Bool) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.l) {
            ForEach([ExistingInstallChoice.importIt, .startFresh, .useRepositoryMode], id: \.self) { choice in
                if choice != .importIt || canImport {
                    HStack(alignment: .firstTextBaseline, spacing: Theme.Space.l) {
                        Text(SetupChecklist.choiceDetail(choice))
                            .font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        if choice == .importIt {
                            Button(SetupChecklist.choiceTitle(choice)) { model.chooseExistingInstall(choice) }
                                .buttonStyle(.borderedProminent).fixedSize()
                        } else {
                            Button(SetupChecklist.choiceTitle(choice)) { model.chooseExistingInstall(choice) }
                                .fixedSize()
                        }
                    }
                }
            }
        }
        .padding(.top, Theme.Space.xs)
    }

    // ── 搬家 ────────────────────────────────────────────

    @ViewBuilder
    private func migrationRunView(_ run: MigrationRunState) -> some View {
        switch run {
        case .running(let step):
            HStack(spacing: Theme.Space.m) {
                ProgressView().controlSize(.small)
                Text(step.text).font(.callout)
            }
        case .failed(let reason, let rolledBack):
            VStack(alignment: .leading, spacing: Theme.Space.xs) {
                Label(rolledBack ? String(localized: "没成功，已经恢复原样。") : String(localized: "没成功。"),
                      systemImage: "xmark.octagon.fill")
                    .font(.callout.weight(.semibold)).foregroundStyle(.red)
                Text(reason).font(.callout).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                HStack {
                    Spacer()
                    Button("知道了") { model.migrationRun = nil }
                }
            }
        case .switchedBack:
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.m) {
                Text("已经切回之前的安装。切换之后的会话留在 Ahoy 自己的数据里，之前那套看不到。")
                    .font(.callout).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Theme.Space.s)
                Button("知道了") { model.migrationRun = nil }.fixedSize()
            }
        }
    }

    private func migrationFooter(_ record: MigrationRecord) -> some View {
        VStack(alignment: .leading, spacing: Theme.Space.s) {
            Divider().padding(.vertical, Theme.Space.xs)
            Text(record.confirmText).font(.callout).fixedSize(horizontal: false, vertical: true)
            if let rejected = record.rejectedText {
                Text(rejected).font(.caption).foregroundStyle(StatusTone.waiting.color)
                    .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            }
            if record.forcedLoopback {
                Text("任务服务原来对局域网开放，现在改成只在这台 Mac 上。")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if confirmSwitchBack {
                VStack(alignment: .leading, spacing: Theme.Space.s) {
                    Text("切回去之后，Ahoy 的后台服务停下，之前那套重新运行。切换之后新建的会话留在 Ahoy 这边，之前那套看不到。")
                        .font(.callout).fixedSize(horizontal: false, vertical: true)
                    HStack {
                        Spacer()
                        Button("取消", role: .cancel) { confirmSwitchBack = false }
                        Button("切回去", role: .destructive) {
                            confirmSwitchBack = false
                            model.switchBackToRepository()
                        }
                    }
                }
                .padding(Theme.Space.l)
                .cardBackground(StatusTone.waiting.color)
            } else {
                HStack {
                    Spacer()
                    Button("切回之前的安装…") { confirmSwitchBack = true }
                    Button("一切正常") { model.confirmMigration() }.buttonStyle(.borderedProminent)
                }
            }
        }
    }
}
#endif
