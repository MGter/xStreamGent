"""界面设置与恢复状态兼容导出：实现已下沉至 :mod:`xsgent.app.preferences`。"""

from xsgent.app.preferences import (
    WorkspaceState,
    edited_settings,
    last_session,
    load_collapsed_workspaces,
    load_theme,
    load_tui_settings,
    load_workspace_order,
    merge_workspace_order,
    move_workspace_order,
    order_workspaces,
    save_collapsed_workspaces,
    save_settings,
    save_theme,
    save_workspace_order,
    write_json,
)

__all__ = [
    "WorkspaceState",
    "edited_settings",
    "last_session",
    "load_collapsed_workspaces",
    "load_theme",
    "load_tui_settings",
    "load_workspace_order",
    "merge_workspace_order",
    "move_workspace_order",
    "order_workspaces",
    "save_collapsed_workspaces",
    "save_settings",
    "save_theme",
    "save_workspace_order",
    "write_json",
]
