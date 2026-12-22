"""字母标签跳转（同 Vimium）：Esc 离开输入框后按 f，给看得见的目标贴上字母。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.widgets import Static

# 先用好按的键；与 Web 端 js/hints.js 的 ALPHABET 保持一致
ALPHABET = "fdklrueiowncmvbxyqtghsajzp"


@dataclass(frozen=True)
class HintTarget:
    at: Offset  # 标签贴在屏幕上的位置
    activate: Callable[[], None]
    letter: str | None = None  # 固定字母（面板用它的 Alt 键位），其余自动分配


def hint_labels(letters: Sequence[str | None]) -> list[str]:
    """给每个目标分配标签：固定字母优先；其余够用时单字母，不够时一律两个字母。

    任何标签都不会是另一个标签的开头，所以按完就能立即触发。放不下的给空串。
    """
    used: set[str] = set()
    labels: list[str | None] = []
    for letter in letters:
        fixed = letter if letter and letter not in used else None
        if fixed:
            used.add(fixed)
        labels.append(fixed)
    rest = [char for char in ALPHABET if char not in used]
    count = labels.count(None)
    pool = iter(rest if count <= len(rest) else [a + b for a in rest for b in ALPHABET])
    return [label if label is not None else next(pool, "") for label in labels]


class HintScreen(ModalScreen[int | None]):
    """盖在界面上的字母标签；返回选中目标的序号，按其他键取消。"""

    DEFAULT_CSS = """
    HintScreen { background: transparent; }
    HintScreen > Static {
        position: absolute; width: auto; height: 1;
        background: $warning; color: $background; text-style: bold;
    }
    """
    BINDINGS: ClassVar[list[BindingType]] = []

    def __init__(self, targets: Sequence[HintTarget]) -> None:
        super().__init__(classes="floating")
        labels = hint_labels([target.letter for target in targets])
        self.labels = {label: index for index, label in enumerate(labels) if label}
        self._targets = targets
        self._typed = ""

    def compose(self) -> ComposeResult:
        for label, index in self.labels.items():
            tag = Static(Text(label.upper()), id=f"hint-{label}")
            tag.styles.offset = self._targets[index].at
            yield tag

    def on_key(self, event: events.Key) -> None:
        event.stop()
        event.prevent_default()
        typed = self._typed + event.key.lower().removeprefix("shift+")
        if typed in self.labels:
            self.dismiss(self.labels[typed])
        elif any(label.startswith(typed) for label in self.labels):
            self._typed = typed
            for label in self.labels:
                self.query_one(f"#hint-{label}").display = label.startswith(typed)
        else:
            self.dismiss(None)

    def on_click(self) -> None:
        self.dismiss(None)
