"""CodePulse's application settings, kept separate from terminal settings."""

from __future__ import annotations

from dataclasses import dataclass
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, OptionList, Select, Static
from textual.widgets.option_list import Option

from ..permission.detail import plain_text
from ..permission.models import APPROVAL_DECISIONS
from ..permission.settings import MODE_DESCRIPTIONS, MODE_LABELS, PERMISSION_MODES
from ..terminal_text import strip_terminal_escapes
from ..tool_catalog import BUILTIN_TOOLS, tool_label
from ..runtime_policy import MAX_AGENT_ITERATIONS
from .view import ACCENT, DIM


@dataclass
class SettingsResult:
    provider_index: int
    show_usage: bool
    theme: str
    max_iterations: int
    show_elapsed: bool
    enabled_tools: tuple[str, ...]
    permission_mode: str = "default"
    show_thinking: bool = True
    stream_animation: bool = True


class SettingsScreen(ModalScreen[tuple[str, SettingsResult | None]]):
    """Settings center for CodePulse itself."""

    BINDINGS = [
        ("escape", "cancel", "关闭"),
        ("ctrl+s", "save", "保存"),
        ("f1", "help", "帮助"),
        ("ctrl+l", "clear", "清空会话"),
    ]
    CSS = """
    SettingsScreen {
        align: left top;
        background: #090e16;
    }
    #settings-shell {
        width: 100%;
        height: 100%;
        background: #090e16;
    }
    #settings-topbar {
        width: 1fr;
        height: 2;
        padding: 0 2;
        align: left middle;
        color: #e4eaf4;
    }
    #settings-title { width: auto; color: #e4eaf4; text-style: bold; }
    #settings-group { width: 1fr; color: #6e7681; padding-left: 2; }
    #settings-top-hint { width: auto; color: #8290a6; }
    #settings-tabs {
        width: 1fr;
        height: 2;
        padding: 0 2;
        align: left middle;
        border-bottom: solid #293443;
        color: #8290a6;
    }
    .settings-tab { width: auto; margin-right: 3; }
    .settings-tab.-active { color: #e4eaf4; text-style: bold; }
    #settings-body { width: 1fr; height: 1fr; }
    #settings-sidebar {
        width: 28;
        height: 1fr;
        padding: 1 2;
        background: #090e16;
        border-right: solid #293443;
    }
    #settings-sidebar-title { color: #8290a6; padding: 0 1 1 1; }
    #settings-nav {
        width: 1fr;
        height: 1fr;
        padding: 0;
        border: none;
        background: transparent;
        color: #8290a6;
    }
    #settings-nav:focus { border: none; background: transparent; }
    #settings-nav > .option-list--option,
    #settings-nav > .option-list--option-highlighted,
    #settings-nav > .option-list--option-hover {
        height: 2;
        padding: 0 1;
    }
    #settings-nav > .option-list--option-highlighted {
        background: #212b36;
        color: #e4eaf4;
        text-style: bold;
        border-left: thick #319cff;
    }
    #settings-nav > .option-list--option-hover { background: #1c2430; color: #e4eaf4; }
    #settings-main { width: 1fr; height: 1fr; padding: 1 2; }
    #settings-heading { height: auto; padding: 0 1; text-style: bold; color: #e4eaf4; }
    #settings-description { height: auto; padding: 0 1 1 1; color: #8290a6; }
    #settings-pages { width: 1fr; height: 1fr; }
    .settings-page { width: 1fr; height: auto; min-height: 1fr; padding: 0 1 2 1; display: none; }
    .settings-page.-visible { display: block; }
    .setting-row {
        width: 1fr;
        height: auto;
        min-height: 4;
        padding: 1 0;
        align: left middle;
        border-bottom: solid #293443;
    }
    .setting-copy { width: 1fr; height: auto; padding-right: 2; }
    .setting-label { margin: 0; color: #e4eaf4; text-style: bold; }
    .setting-note { color: #8290a6; margin: 0; }
    .setting-row Select { width: 28; margin: 0; background: #21262d; border: solid #293443; }
    .setting-row Checkbox { width: 28; margin: 0; color: #e4eaf4; }
    Checkbox { margin: 1 0; color: #e4eaf4; }
    #tool-grid { height: auto; layout: grid; grid-size: 2; grid-gutter: 1 2; grid-rows: 3; }
    #tool-grid Checkbox { margin: 0; }
    #settings-footer { height: 2; padding: 0 2; align: left middle; border-top: solid #293443; }
    #settings-hints { color: #8290a6; }
    ConfirmScreen, HelpScreen { align: center middle; }
    #dialog-panel { width: 68; height: auto; border: solid #293443; padding: 2; background: #0d1420; }
    #dialog-actions { height: 3; align: right middle; }
    #dialog-actions Button { margin-left: 1; }
    """

    def __init__(
        self,
        providers: list[tuple[str, str]],
        provider_index: int,
        show_usage: bool,
        theme: str = "system",
        max_iterations: int = MAX_AGENT_ITERATIONS,
        show_elapsed: bool = True,
        enabled_tools: tuple[str, ...] = (),
        permission_mode: str = "default",
        show_thinking: bool = True,
        stream_animation: bool = True,
    ) -> None:
        super().__init__()
        self._providers = providers
        self._provider_index = provider_index
        self._show_usage = show_usage
        self._theme = theme
        self._max_iterations = max_iterations
        self._show_elapsed = show_elapsed
        self._enabled_tools = set(enabled_tools)
        self._permission_mode = permission_mode
        self._show_thinking = show_thinking
        self._stream_animation = stream_animation

    def compose(self) -> ComposeResult:
        with Vertical(id="settings-shell"):
            with Horizontal(id="settings-topbar"):
                yield Static("CodePulse 设置", id="settings-title")
                yield Static("Group: Application", id="settings-group")
                yield Static("Esc 返回", id="settings-top-hint")
            with Horizontal(id="settings-tabs"):
                yield Static("All 4", classes="settings-tab -active")
                yield Static("Model 1", classes="settings-tab")
                yield Static("Chat 3", classes="settings-tab")
                yield Static("Tools 6", classes="settings-tab")
                yield Static("↑/↓ 选择   Enter 打开", classes="settings-tab")
            with Horizontal(id="settings-body"):
                with Vertical(id="settings-sidebar"):
                    yield Static("Settings", id="settings-sidebar-title")
                    yield OptionList(
                        Option("模型与连接", id="model"),
                        Option("对话行为", id="chat"),
                        Option("界面外观", id="appearance"),
                        Option("工具权限", id="tools"),
                        id="settings-nav",
                        compact=True,
                    )
                with Vertical(id="settings-main"):
                    yield Static("模型与连接", id="settings-heading")
                    yield Static("选择默认对话模型。", id="settings-description")
                    with VerticalScroll(id="settings-pages"):
                        with Vertical(classes="settings-page -visible", id="page-model"):
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("默认模型", classes="setting-label")
                                    yield Static("切换模型后清空当前会话。", classes="setting-note")
                                yield Select(
                                    [(model, index) for index, (_name, model) in enumerate(self._providers)],
                                    value=self._provider_index,
                                    allow_blank=False,
                                    id="provider",
                                )
                        with Vertical(classes="settings-page", id="page-chat"):
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("Token 用量", classes="setting-label")
                                    yield Static("状态栏显示本轮 Token 统计。", classes="setting-note")
                                yield Checkbox("显示", value=self._show_usage, id="usage")
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("回复耗时", classes="setting-label")
                                    yield Static("显示单轮响应耗时。", classes="setting-note")
                                yield Checkbox("显示", value=self._show_elapsed, id="elapsed")
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("任务状态", classes="setting-label")
                                    yield Static("展示模型处理任务时的状态提示。", classes="setting-note")
                                yield Checkbox("显示", value=self._show_thinking, id="thinking")
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("流式动画", classes="setting-label")
                                    yield Static("关闭后直接显示内容。", classes="setting-note")
                                yield Checkbox("启用", value=self._stream_animation, id="stream-animation")
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("工具权限模式", classes="setting-label")
                                    yield Static("文件修改与命令授权方式。", classes="setting-note")
                                yield Select(
                                    [(f"{MODE_LABELS[mode]}（{MODE_DESCRIPTIONS[mode]}）", mode) for mode in PERMISSION_MODES],
                                    value=getattr(self, "_permission_mode", "default"), allow_blank=False, id="permission-mode",
                                )
                        with Vertical(classes="settings-page", id="page-appearance"):
                            with Horizontal(classes="setting-row"):
                                with Vertical(classes="setting-copy"):
                                    yield Static("CodePulse 主题", classes="setting-label")
                                    yield Static("仅作用于 CodePulse 界面。", classes="setting-note")
                                yield Select(
                                    [("跟随宿主终端", "system"), ("CodePulse 深色", "dark"), ("CodePulse 浅色", "light")],
                                    value=self._theme,
                                    allow_blank=False,
                                    id="theme",
                                )
                        with Vertical(classes="settings-page", id="page-tools"):
                            yield Static("允许 CodePulse 使用的工具", classes="setting-label")
                            with Vertical(id="tool-grid"):
                                for name in BUILTIN_TOOLS:
                                    yield Checkbox(tool_label(name), value=name in self._enabled_tools, id=f"tool-{name}")
                            yield Static("关闭后模型将不再调用对应工具。", classes="setting-note")
                    with Horizontal(id="settings-footer"):
                        yield Static("? 帮助   Esc 返回   ↑/↓ 移动   Enter 打开   Ctrl+S 保存", id="settings-hints")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id:
            self._show_page(event.option_id)

    def on_mount(self) -> None:
        nav = self.query_one("#settings-nav", OptionList)
        nav.highlighted = 0
        nav.focus()

    def _show_page(self, page: str) -> None:
        titles = {
            "model": ("模型与连接", "选择默认对话模型。"),
            "chat": ("对话行为", "调整用量、耗时、思考展示与权限。"),
            "appearance": ("界面外观", "调整 CodePulse 界面主题。"),
            "tools": ("工具权限", "管理对话中可调用的内置工具。"),
        }
        title, description = titles[page]
        self.query_one("#settings-heading", Static).update(title)
        self.query_one("#settings-description", Static).update(description)
        for item in self.query(".settings-page"):
            item.set_class(item.id == f"page-{page}", "-visible")
        nav = self.query_one("#settings-nav", OptionList)
        nav.highlighted = {"model": 0, "chat": 1, "appearance": 2, "tools": 3}[page]

    def _read_result(self) -> SettingsResult:
        enabled = tuple(
            name for name in BUILTIN_TOOLS
            if self.query_one(f"#tool-{name}", Checkbox).value
        )
        return SettingsResult(
            provider_index=int(self.query_one("#provider", Select).value),
            show_usage=self.query_one("#usage", Checkbox).value,
            theme=str(self.query_one("#theme", Select).value),
            max_iterations=self._max_iterations,
            show_elapsed=self.query_one("#elapsed", Checkbox).value,
            enabled_tools=enabled,
            permission_mode=str(self.query_one("#permission-mode", Select).value),
            show_thinking=self.query_one("#thinking", Checkbox).value,
            stream_animation=self.query_one("#stream-animation", Checkbox).value,
        )

    def action_cancel(self) -> None:
        self.dismiss(("cancel", None))

    def action_save(self) -> None:
        self.dismiss(("save", self._read_result()))

    def action_help(self) -> None:
        self.dismiss(("help", None))

    def action_clear(self) -> None:
        self.dismiss(("clear", None))


class ConfirmScreen(ModalScreen[bool]):
    CSS = SettingsScreen.CSS
    BINDINGS = [("escape", "cancel", "取消")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog-panel"):
            yield Static(self.message, markup=False)
            with Horizontal(id="dialog-actions"):
                yield Button("取消", id="cancel")
                yield Button("确认", id="confirm", variant="warning")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm")

    def action_cancel(self) -> None:
        self.dismiss(False)


class HelpScreen(ModalScreen[None]):
    CSS = SettingsScreen.CSS
    BINDINGS = [("escape", "cancel", "关闭")]

    def __init__(self, registry=None) -> None:
        super().__init__()
        if registry is None:
            from .commands import new_command_registry
            registry = new_command_registry()
        self.registry = registry

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog-panel"):
            yield Static("CodePulse 快捷键与命令")
            yield Static(
                "Enter       发送 / 执行命令\n"
                "Alt+Enter   输入换行\n"
                "↑/↓、Tab    选择并执行补全命令\n"
                "Esc         关闭补全 / 取消生成\n"
                "←           打开设置\n"
                "Shift+Tab   切换权限模式\n"
                "Ctrl+G      选择性能挡位（快速 / 均匀 / 极致）\n"
                "Ctrl+A      全选输入框\n"
                "Ctrl+P      粘贴剪贴板图片（存为文件，只插路径）\n"
                "Ctrl+C      取消本轮 / 退出\n\n"
                + self.registry.help_text(), markup=False,
            )
            with Horizontal(id="dialog-actions"):
                yield Button("关闭", id="close", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class InlinePermission(Static):
    """对话流内的权限确认条：紧跟当前工具行显示，答完即被移除，不在会话中留痕。

    三行内容：一行摘要（做了哪些无关注参数的堆砌）、一行选项、一行按键提示。
    数字键直接选择，↑/↓ + Enter 选择高亮项，Esc 走应用级绑定统一按拒绝处理。
    """

    can_focus = True
    OPTIONS = (
        ("allow_once", "仅允许这一次"),
        ("allow_session", "本会话内允许"),
        ("allow_always", "始终允许"),
        ("deny", "拒绝"),
    )
    LABELS = dict(OPTIONS)
    MAX_EXPANDED_CHARS = 4000
    AMBER = "#f8ca34"

    CSS = """
    InlinePermission { padding: 0 0 0 2; background: transparent; }
    """

    def __init__(self, request, engine=None, future=None) -> None:
        super().__init__("", markup=False)
        self.request = request
        self._engine = engine
        self.future = future
        raw_options = tuple(getattr(request, "options", ()) or APPROVAL_DECISIONS)
        self._options = [(opt, self.LABELS.get(opt, opt)) for opt in raw_options]
        self._expanded = False
        self.highlighted = 0

    def on_mount(self) -> None:
        # 用 update 写入内容而不是 render() 覆写：auto 高度要跟随内容增长，
        # 否则组件按空内容占 1 行，后续块会叠上来。
        self._sync_content()
        self.focus()

    def _sync_content(self) -> None:
        self.update(self._build_view())

    def on_key(self, event: events.Key) -> None:
        if event.key in {"up", "down"}:
            step = 1 if event.key == "down" else -1
            self.highlighted = (self.highlighted + step) % len(self._options)
            self._sync_content()
            event.stop()
            event.prevent_default()
        elif event.key in {"tab", "f"}:
            self._expanded = not self._expanded
            self._sync_content()
            event.stop()
            event.prevent_default()
        elif event.key == "enter":
            self.resolve(self._options[self.highlighted][0])
            event.stop()
            event.prevent_default()
        elif event.key.isascii() and event.key.isdigit() and 1 <= int(event.key) <= len(self._options):
            self.resolve(self._options[int(event.key) - 1][0])
            event.stop()
            event.prevent_default()

    def resolve(self, answer: str) -> None:
        if self.future is not None and not self.future.done():
            self.future.set_result(answer)

    def answer_deny(self) -> None:
        self.resolve("deny")

    def _detail_text(self) -> str:
        raw = getattr(self.request, "detail", "") or self.request.content or self.request.tool_name
        return plain_text(strip_terminal_escapes(str(raw)))

    def _build_view(self) -> Text:
        view = Text()
        view.append("⚠ ", style=self.AMBER)
        if self._expanded:
            body = self._detail_text()
            omitted = max(0, len(body) - self.MAX_EXPANDED_CHARS)
            if omitted:
                body = body[:self.MAX_EXPANDED_CHARS] + f"\n✂ 已省略 {omitted} 字符"
            view.append(body)
        else:
            view.append(self._summary())
        if self._summary_outside():
            view.append(" · 工作目录之外", style=self.AMBER)
        scope_hint = str(getattr(self.request, "scope_hint", "") or "")
        if self._expanded and scope_hint:
            view.append(f"\n范围：{plain_text(scope_hint)}", style=DIM)
        for index, (_, label) in enumerate(self._options):
            view.append("\n")
            if index == self.highlighted:
                view.append(f"● {index + 1}. {label}", style=f"bold {ACCENT}")
            else:
                view.append(f"○ {index + 1}. {label}", style=DIM)
        view.append("\n", style=DIM)
        toggle_hint = "收起" if self._expanded else "展开"
        view.append(f"↑/↓ 选择 · Enter 确认 · 数字直接选 · Tab/f {toggle_hint} · Esc 拒绝", style=DIM)
        return view

    def _summary(self) -> str:
        lines = self._detail_text().splitlines()
        text = lines[0] if lines else str(self.request.tool_name)
        text = plain_text(strip_terminal_escapes(text))
        if len(text) > 110:
            text = text[:110] + "…"
        return text

    def _summary_outside(self) -> bool:
        if self._engine is None or self.request.tool_name == "run":
            return False
        target = self.request.arguments.get("path", ".")
        if not isinstance(target, str) or not target.strip():
            return False
        try:
            return not self._engine.sandbox.contains(target)
        except (OSError, ValueError, RuntimeError):
            return False
