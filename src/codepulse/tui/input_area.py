"""Multiline TextArea widget for the CodePulse TUI."""
from __future__ import annotations

import os
import sys
from typing import Any

from textual import events, on
from textual.binding import Binding
from textual.message import Message
from textual.widgets import TextArea

from .clipboard_image import clean_pasted_text, clipboard_text_available


def tui_app_symbol(name: str, default: Any) -> Any:
    """Resolve a module global on ``codepulse.tui.app`` so test monkeypatches apply."""
    mod = sys.modules.get("codepulse.tui.app")
    return getattr(mod, name, default) if mod is not None else default


class InputArea(TextArea):
    """Enter 提交、Alt+Enter 换行的输入框（拦截 TextArea 默认的 Enter 换行）。

    TextArea 默认把 Enter 当作"插入换行"，所以必须拦截：
    stop + prevent_default 之后自己 post_message 给 app 处理。

    另有两处覆盖 TextArea 的默认绑定：

    - **Ctrl+A**：TextArea 把它绑成 home 的别名（光标到行首），文本框的通用语义
      是"全选"——粘贴完长文本要整体替换 / 重来，第一反应就是它。Home 键仍然到行首。
    - **Ctrl+P / Ctrl+V**：图片粘贴。终端把 Ctrl+V 留给自己且只送文本，剪贴板里
      只有位图时什么都不会到应用里（详见 clipboard_image 模块），所以图片粘贴
      由 Ctrl+P 承担；Ctrl+V 只在终端不接管它时生效，先看图片再看文本。
    """

    # 关闭光标闪烁：Textual 默认让光标一亮一灭（0.5s 周期），截屏/录屏时
    # 光标时有时无，观感也躁。改为常显——打字位置仍然可见，只是不再闪。
    cursor_blink = False

    BINDINGS = [
        Binding("ctrl+a", "select_all", "全选", show=False),
        Binding("ctrl+p", "paste_image", "粘贴图片", show=False),
        Binding("ctrl+v", "paste", "粘贴", show=False),
    ]

    class Submitted(Message):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._input_history: list[str] = []
        self._history_index: int | None = None
        self._history_draft = ""
        self._history_change_pending = False

    def load_history(self, entries: list[str]) -> None:
        """装载启动时读到的历史（App 在挂载后注入），随后由本组件自己维护。"""
        self._input_history = list(entries)
        self._history_index = None
        self._history_draft = ""

    def remember_submission(self, text: str) -> None:
        """Remember a submitted prompt for arrow-key history navigation."""
        text = text.strip()
        if not text:
            return
        # Avoid making repeated submissions of the same prompt consume several
        # consecutive history slots, as terminal readline implementations do.
        if not self._input_history or self._input_history[-1] != text:
            self._input_history.append(text)
        self._history_index = None
        self._history_draft = ""

    def _load_history_entry(self, text: str) -> None:
        self._history_change_pending = True
        TextArea.load_text(self, text)
        self.move_cursor(self.document.end)

    def _navigate_history(self, direction: int) -> None:
        if not self._input_history:
            return
        if self._history_index is None:
            if direction > 0:
                return
            self._history_draft = self.text
            self._history_index = len(self._input_history) - 1
        elif direction < 0:
            if self._history_index == 0:
                return
            self._history_index -= 1
        elif self._history_index < len(self._input_history) - 1:
            self._history_index += 1
        else:
            self._history_index = None
            self._load_history_entry(self._history_draft)
            return
        self._load_history_entry(self._input_history[self._history_index])

    def insert_path(self, text: str) -> None:
        """把路径插到光标处（有选区就整体替换），供 Ctrl+P / `/paste` 复用。"""
        if result := self._replace_via_keyboard(text, *self.selection):
            self.move_cursor(result.end_location)
        self.focus()

    def action_paste_image(self) -> None:
        """Ctrl+P：剪贴板里的图片存成文件，输入框里只插路径。"""
        paste = getattr(self.app, "paste_clipboard_image", None)
        if paste is not None:
            paste()

    def action_paste(self) -> None:
        """Ctrl+V：剪贴板里有图片就插路径，否则走 TextArea 原本的文本粘贴。

        重写而不是另加动作：终端不接管 Ctrl+V 时（Linux / macOS 上多数终端）
        这本就是粘贴的唯一入口，文本粘贴的行为必须原样保留。剪贴板里同时有文本
        和图片时以文本为准（复制网页图文时不能把整段文字换成一个路径）。
        """
        paste = getattr(self.app, "paste_clipboard_image", None)
        has_text = tui_app_symbol("clipboard_text_available", clipboard_text_available)
        if has_text() is not True and paste is not None and paste(quiet=True):
            return
        super().action_paste()

    async def _on_paste(self, event: events.Paste) -> None:
        """粘贴事件：普通文本照旧；粘进来的正好是图片文件路径时留下干净地址。

        Windows Terminal 会把"复制的文件"当路径文本送进来（带引号的绝对路径），
        拖拽文件进窗口同路；位图剪贴板它什么都不送，那条路走 Ctrl+P / `/paste`。
        """
        cleaned = clean_pasted_text(event.text, getattr(self.app, "cwd", os.getcwd()))
        if cleaned is None:
            return  # 交给 TextArea 的默认粘贴
        event.prevent_default()
        event.stop()
        self.insert_path(cleaned)

    @on(TextArea.Changed)
    def _input_changed(self, event: TextArea.Changed) -> None:
        if self._history_change_pending:
            # Programmatic history replacement can emit more than one Changed
            # message (text and cursor). Keep suppression active until a real
            # editing key arrives; otherwise the second arrow would reset the
            # history index back to the newest entry.
            return
        self._history_index = None
        self._history_draft = ""

    async def _on_key(self, event: events.Key) -> None:
        # 模型选择器 / 性能挡位选择器 / 斜杠补全共用"输入框内的键盘弹层"：
        # 谁开着谁先吃按键。
        handle_model = getattr(self.app, "_handle_model_key", None)
        if handle_model is not None and handle_model(event):
            event.stop()
            event.prevent_default()
            return
        handle_capability = getattr(self.app, "_handle_capability_key", None)
        if handle_capability is not None and handle_capability(event):
            event.stop()
            event.prevent_default()
            return
        handle_completion = getattr(self.app, "_handle_completion_key", None)
        if handle_completion is not None and handle_completion(event):
            event.stop()
            event.prevent_default()
            return
        if event.key in {"up", "down"}:
            row, _ = self.cursor_location
            at_boundary = row == 0 if event.key == "up" else row == self.document.line_count - 1
            if at_boundary and self._input_history:
                event.stop()
                event.prevent_default()
                self._navigate_history(-1 if event.key == "up" else 1)
                return
        # Any key that is not history navigation represents user editing and
        # resumes normal TextArea.Changed handling.
        self._history_change_pending = False
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            # 权限回显条：选好档位后按 Enter 立刻收起，不必等 2.5 秒的定时器。
            # 组件不依赖 app 内部：先 getattr 探测，独立复用时跳过。
            dismiss_strip = getattr(self.app, "dismiss_permission_strip", None)
            if dismiss_strip is not None:
                dismiss_strip()
            text = self.text.strip()
            if text:
                # post_message 而非直接调用：让事件走 Textual 的消息循环，
                # 输入框组件不直接依赖 app 的内部方法（组件可独立复用）
                self.post_message(InputArea.Submitted(text))
        elif event.key == "alt+enter":
            event.stop()
            event.prevent_default()
            self.insert("\n")
        elif event.key == "left" and not self.text and self.cursor_location == (0, 0):
            # An empty prompt uses the left arrow as the settings entry point.
            # Once text exists, keep the normal cursor movement behavior.
            event.stop()
            event.prevent_default()
            open_settings = getattr(self.app, "action_open_settings", None)
            if open_settings is not None:
                open_settings()
        # 其他按键（含 ctrl+c，由 App 的 priority binding 接管）走默认处理
