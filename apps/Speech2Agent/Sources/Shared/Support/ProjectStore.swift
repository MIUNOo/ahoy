// SPDX-License-Identifier: AGPL-3.0-only
import Foundation

/// 新会话页的项目状态盒子（2026-11-28，选项目）。和 `ModelMenuStore` 同一个套路：
/// 选择器和新会话页只盯它，不盯 `AppModel`——通话时 `AppModel` 每 0.25 秒重画也碰不到这一页。
/// 逻辑全在 `ProjectPickerState`（纯值，单测钉着），这里只套一层 `@Published`。
@MainActor
final class ProjectStore: ObservableObject {
    @Published private(set) var state = ProjectPickerState()

    /// 改一下状态；没变就不写（写了 = 整页重画）。
    func mutate(_ change: (inout ProjectPickerState) -> Void) {
        var next = state
        change(&next)
        if next != state { state = next }
    }
}
