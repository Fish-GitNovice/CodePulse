"""模型选择器状态：``/model`` 打开，位于输入框上方的键盘面板。

与 ``complete.CapabilityMenu`` 同属"输入框内的键盘弹层"：按键路由留在输入组件，
这里只保存状态（条目、查询串、高亮项、滚动窗口），渲染见 ``view.model_menu_view``。

条目来源是**已配置的 provider 列表**（``config.yaml`` 的 ``providers`` 段），不是
内置模型目录：终端里真正能对话的模型，就是这里已经接好的那几条。目录里的候选
只服务于"新增接入"的表单——列出来却选不了，比不列更糟。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import ProviderConfig

# 面板里同时显示的行数（每行占两条：模型名 + provider 副标题）。
# 取 4 与设计稿一致：再多就会把转录区挤没，滚动窗口负责其余条目。
MAX_ROWS = 4


@dataclass(frozen=True)
class ModelEntry:
    """一条可切换的模型：provider 的展示名 + 模型名 + 协议与端点。"""

    index: int
    model: str
    name: str
    protocol: str
    endpoint: str

    def matches(self, query: str) -> bool:
        """搜索框的匹配口径：模型名 / provider 名 / 协议，大小写不敏感。"""
        if not query:
            return True
        needle = query.casefold()
        return any(needle in value.casefold() for value in (self.model, self.name, self.protocol))


def build_entries(providers: list[ProviderConfig]) -> list[ModelEntry]:
    """把配置里的 provider 列表转成面板条目（顺序即配置文件顺序）。"""
    return [
        ModelEntry(
            index=index,
            model=provider.model,
            name=provider.name or provider.protocol,
            protocol=provider.protocol,
            endpoint=provider.base_url or "官方默认端点",
        )
        for index, provider in enumerate(providers)
    ]


@dataclass
class ModelMenu:
    """面板状态：开关 + 查询串 + 高亮项 + 滚动窗口。

    纯键盘：↑/↓ 移动、直接打字过滤、Backspace 删字、Ctrl+U 清空查询、
    Enter 切换、Esc 取消。不依赖鼠标，也不占用输入框。
    """

    entries: list[ModelEntry] = field(default_factory=list)
    current: int = 0
    query: str = ""
    cursor: int = 0
    offset: int = 0
    active: bool = False

    def open(self, entries: list[ModelEntry], current_index: int, rows: int = MAX_ROWS) -> None:
        """打开面板：清空查询，高亮落在**当前使用**的那一条上。"""
        self.entries = list(entries)
        self.current = current_index
        self.query = ""
        self.cursor = 0
        self.offset = 0
        self.active = True
        for position, entry in enumerate(self.filtered()):
            if entry.index == current_index:
                self.cursor = position
                break
        self._sync_offset(rows)

    def hide(self) -> None:
        self.active = False

    def filtered(self) -> list[ModelEntry]:
        return [entry for entry in self.entries if entry.matches(self.query)]

    def visible(self, rows: int = MAX_ROWS) -> list[ModelEntry]:
        return self.filtered()[self.offset : self.offset + rows]

    def selected(self) -> ModelEntry | None:
        items = self.filtered()
        return items[self.cursor] if 0 <= self.cursor < len(items) else None

    def move(self, step: int, rows: int = MAX_ROWS) -> None:
        items = self.filtered()
        if not items:
            return
        self.cursor = (self.cursor + step) % len(items)
        self._sync_offset(rows)

    def type_char(self, char: str, rows: int = MAX_ROWS) -> None:
        self.query += char
        self.cursor = 0
        self._sync_offset(rows)

    def backspace(self, rows: int = MAX_ROWS) -> None:
        if self.query:
            self.query = self.query[:-1]
        self.cursor = 0
        self._sync_offset(rows)

    def clear_query(self, rows: int = MAX_ROWS) -> None:
        self.query = ""
        self.cursor = 0
        self._sync_offset(rows)

    def _sync_offset(self, rows: int) -> None:
        """保持高亮项在窗口内：越过下沿就把窗口推着走。"""
        if self.cursor < self.offset:
            self.offset = self.cursor
        elif self.cursor >= self.offset + rows:
            self.offset = self.cursor - rows + 1
        self.offset = max(0, self.offset)
