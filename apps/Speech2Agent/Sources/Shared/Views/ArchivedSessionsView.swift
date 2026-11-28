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
                ContentUnavailableView("没有已归档的会话", systemImage: "archivebox",
                                       description: Text("在会话列表里左滑一行（Mac 上右键）就能归档。"))
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
            }
            ForEach(model.archivedSessions) { session in
                HStack(alignment: .center, spacing: Theme.Space.m) {
                    VStack(alignment: .leading, spacing: Theme.Space.xxs) {
                        Text(session.displayTitle).font(.body).lineLimit(2)
                        if !session.workdir.isEmpty {
                            Text(session.workdir).font(.caption).foregroundStyle(.secondary)
                                .lineLimit(1).truncationMode(.head)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    Spacer()
                    Button("恢复") { model.unarchive(session) }
                        .buttonStyle(.bordered)
                        .accessibilityLabel("恢复「\(session.displayTitle)」")
                }
                .padding(.vertical, Theme.Space.xs)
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
