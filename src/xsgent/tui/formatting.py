"""TUI 专用格式化兼容导出：实现已下沉至 :mod:`xsgent.app.view.formatting`."""

from xsgent.app.view.formatting import (
    CHANGE_VIEW_LINES,
    THINKING_PREFIX,
    ChangeView,
    FileChange,
    call_brief,
    change_view,
    diff_line_style,
    looks_like_diff,
    opens_by_default,
    prettify_arguments,
    split_numbered_lines,
    write_file_change,
)

__all__ = [
    "CHANGE_VIEW_LINES",
    "THINKING_PREFIX",
    "ChangeView",
    "FileChange",
    "call_brief",
    "change_view",
    "diff_line_style",
    "looks_like_diff",
    "opens_by_default",
    "prettify_arguments",
    "split_numbered_lines",
    "write_file_change",
]
