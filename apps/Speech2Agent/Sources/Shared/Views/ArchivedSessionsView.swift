// SPDX-License-Identifier: AGPL-3.0-only
import SwiftUI

/// 「已归档的会话」（2026-10-05）。左滑、右键菜单或行尾按钮「恢复」。
///
/// 只读：点行不进会话页。想接着聊先恢复——归档的会话不响铃、不进角标，
/// 在这里偷偷聊起来，汇报就没人看得见了。
struct ArchivedSessionsView: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        List {
            if model.archivedSessions.isEmpty {
                Text("没有已归档的会话").foregroundStyle(.secondary)
            }
            ForEach(model.archivedSessions) { session in
                HStack(alignment: .center, spacing: 10) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(session.displayTitle).font(.body)
                        Text(session.workdir).font(.caption).foregroundStyle(.secondary)
                            .lineLimit(1).truncationMode(.head)
                    }
                    Spacer()
                    Button("恢复") { model.unarchive(session) }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                }
                .padding(.vertical, 2)
                .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                    Button { model.unarchive(session) } label: {
                        Label("恢复", systemImage: "arrow.uturn.backward")
                    }
                    .tint(.green)
                }
                .contextMenu {
                    Button { model.unarchive(session) } label: {
                        Label("恢复", systemImage: "arrow.uturn.backward")
                    }
                }
            }
        }
        .navigationTitle("已归档的会话")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .safeAreaInset(edge: .bottom) { SessionOpBars() }
    }
}
