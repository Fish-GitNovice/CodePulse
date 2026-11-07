"""设置页「工具」里的 MCP 工具服务区：按来源分组、状态徽标、行内详情与添加表单。

数据全部来自 desktop_mcp.mcp_server_rows（纯函数视图模型），写入沿用
/mcp add 的既有语义：写项目级 .codepulse.yaml、写入即记住信任（用户
亲手填的启动命令等于确认过来源）。本模块只做展示层编排，不发明存储。
"""
from __future__ import annotations

import shlex
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QVBoxLayout, QWidget)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import load_mcp_servers, mcp_server_names, remove_mcp_server, upsert_mcp_server
from codepulse.desktop.settings.desktop_mcp import MCP_ORIGIN_LABELS, mcp_server_rows
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, StatusBadge
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.mcp.trust import describe_config, remember_trust, server_fingerprint

# 分组展示顺序：自带 → 项目级 → 用户级；每组只在实际有成员时渲染。
_ORIGIN_ORDER = ("bundled", "project", "user")

REMOVE_CONFIRM_MS = 5000


def _text_label(text, *, size=12, muted=True, wrap=True):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    label.setFont(ui_font(size, 400))
    label.setProperty("preserveTypography", True)
    theme.style_widget(label, f"font-size:{size}px; font-weight:400; color:" + ("@muted;" if muted else "@ink;"))
    return label


def _action_button(text, callback, object_name, *, danger=False):
    from codepulse.desktop.settings.desktop_provider_editor import action
    button = action(text, callback)
    button.setObjectName(object_name)
    if danger:
        # 「移除」是这个详情区里唯一的破坏性动作：红字 + 悬停淡红底，
        # 和旁边的「信任此服务」一眼分得开。
        button.setProperty("dangerAction", True)
        theme.style_widget(button,
            'QPushButton[dangerAction="true"] { color:@danger_ink; }'
            'QPushButton[dangerAction="true"]:hover { background:@danger_soft; border-color:@danger; }')
    return button


def _transport_summary(config) -> str:
    if config.type == "stdio":
        return "stdio · " + " ".join([config.command, *config.args])
    return f"http · {config.url}"


def _parse_kv(text: str) -> dict[str, str]:
    """把「每行 KEY=VALUE」的文本解析成映射；空行跳过，坏行报错。"""
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" not in line:
            raise ValueError(f"「{line}」不是 KEY=VALUE 格式")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key:
            raise ValueError("KEY 不能为空")
        values[key] = value
    return values


def _definition_from_form(kind: str, endpoint: str, kv_text: str) -> dict:
    """把表单输入折算成 upsert_mcp_server 接受的定义。

    stdio 的启动命令按 /mcp add 同一套规则切词（posix=False + 去引号），
    第一个词是 command，其余进 args；http 只接受一个 URL。
    """
    kv = _parse_kv(kv_text)
    if kind == "http":
        definition: dict = {"type": "http", "url": endpoint.strip()}
        if kv:
            definition["headers"] = kv
        return definition
    tokens = [item.strip('"') for item in shlex.split(endpoint, posix=False)]
    if not tokens or not tokens[0].strip():
        raise ValueError("stdio 类型必须提供启动命令")
    definition = {"type": "stdio", "command": tokens[0]}
    if len(tokens) > 1:
        definition["args"] = tokens[1:]
    if kv:
        definition["env"] = kv
    return definition


class McpServerRow(SettingRow):
    """一个工具服务的可点击行：右侧状态徽标，点击展开配置详情。

    继承 SettingRow 是刻意的：设置页搜索按 findChildren(SettingRow)
    找行、按 search_text 过滤，子类自动接入这套机制。
    """

    def __init__(self, row: dict, section: "McpToolsSection", parent=None):
        self.data = row
        self.section = section
        badge = StatusBadge(row["status"], row["tone"])
        badge.setObjectName(f"mcpBadge_{row['name']}")
        super().__init__(row["name"], badge, description=_transport_summary(row["config"]))
        self.search_text += f" {row['origin_label']} mcp 工具服务 {row['status']}"
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._detail = QFrame()
        self._detail.setObjectName(f"mcpDetail_{row['name']}")
        detail_layout = QVBoxLayout(self._detail)
        detail_layout.setContentsMargins(0, 4, 0, 2)
        detail_layout.setSpacing(4)
        detail_layout.addWidget(_text_label(self._target_text(row)))
        fingerprint = row["fingerprint"]
        trust_label = _text_label(f"信任指纹 {fingerprint[:8]}… · " + ("已确认" if row["trusted"] else "未确认"))
        trust_label.setToolTip(fingerprint)
        detail_layout.addWidget(trust_label)
        storage_label = _text_label(f"存储 mcp_servers[{row['name']}] → {row['storage']}")
        storage_label.setToolTip(str(row["storage"]))
        detail_layout.addWidget(storage_label)
        if row["origin"] == "bundled":
            detail_layout.addWidget(_text_label("随应用自带的固定入口，随 CodePulse 更新，无需信任确认。"))
        else:
            if row["origin"] == "user":
                detail_layout.addWidget(_text_label("来自用户级 config.yaml，移除会影响所有项目。"))
            actions = QHBoxLayout()
            actions.setSpacing(8)
            actions.addStretch(1)
            if row["origin"] == "project" and not row["trusted"]:
                actions.addWidget(_action_button(
                    "信任此服务", lambda: self.section.trust(self.data), f"mcpTrust_{row['name']}"))
            remove_button = _action_button("移除", lambda: self._arm_remove(remove_button),
                                           f"mcpRemove_{row['name']}", danger=True)
            actions.addWidget(remove_button)
            detail_layout.addLayout(actions)
        self._detail.setVisible(False)
        self.row.addWidget(self._detail)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._detail.setVisible(not self._detail.isVisible())
        super().mousePressEvent(event)

    @staticmethod
    def _target_text(row: dict) -> str:
        return f"来源：{row['origin_label']}\n" + describe_config(row["config"])

    def _arm_remove(self, button):
        """两步确认：第一击只改文案，5 秒内再击才真正移除。"""
        if getattr(button, "_armed", False):
            button._armed = False
            self.section.remove(self.data)
            return
        button._armed = True
        button.setText("确认移除")
        QTimer.singleShot(REMOVE_CONFIRM_MS, lambda: self._disarm(button))

    @staticmethod
    def _disarm(button):
        try:
            if getattr(button, "_armed", False):
                button._armed = False
                button.setText("移除")
        except RuntimeError:
            pass  # 行已随刷新销毁，无需复原


class McpAddForm(QFrame):
    """「添加工具服务」的行内表单；写入项目级配置并立即记住信任。"""

    def __init__(self, section: "McpToolsSection", parent=None):
        super().__init__(parent)
        self.section = section
        self.setObjectName("mcpAddForm")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(6)

        self.name = QLineEdit()
        self.name.setObjectName("mcpAddName")
        self.name.setPlaceholderText("名称（字母、数字、下划线或短横线）")
        layout.addWidget(self.name)

        self.kind = QComboBox()
        self.kind.setObjectName("mcpAddType")
        self.kind.addItem("stdio（本地命令）", "stdio")
        self.kind.addItem("http（远程地址）", "http")
        layout.addWidget(self.kind)

        self.endpoint = QLineEdit()
        self.endpoint.setObjectName("mcpAddEndpoint")
        self.endpoint.setPlaceholderText("启动命令，如：npx -y some-mcp-server")
        layout.addWidget(self.endpoint)

        self.kv = QPlainTextEdit()
        self.kv.setObjectName("mcpAddKv")
        self.kv.setPlaceholderText("环境变量（每行 KEY=VALUE，可留空）")
        self.kv.setFixedHeight(56)
        layout.addWidget(self.kv)

        self.error = QLabel()
        self.error.setObjectName("mcpAddError")
        self.error.setWordWrap(True)
        self.error.setFont(ui_font(12, 400))
        theme.style_widget(self.error, "font-size:12px; font-weight:400; color:@danger;")
        self.error.hide()
        layout.addWidget(self.error)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.save = _action_button("保存并启用", self.submit, "mcpAddSave")
        actions.addWidget(self.save)
        layout.addLayout(actions)

        def kind_changed(index):
            http = self.kind.itemData(index) == "http"
            self.endpoint.setPlaceholderText("远程地址，如：https://example.com/mcp" if http
                                             else "启动命令，如：npx -y some-mcp-server")
            self.kv.setPlaceholderText("请求头（每行 KEY=VALUE，可留空）" if http
                                       else "环境变量（每行 KEY=VALUE，可留空）")
        self.kind.currentIndexChanged.connect(kind_changed)

    def submit(self):
        name = self.name.text().strip()
        if not name:
            return self._fail("请先填写服务名称")
        existing = mcp_server_names(self.section.app_window.project,
                                    user_config=self.section.user_config)
        if name in existing:
            return self._fail(f"{name} 已在配置中；如需更换请先在对应条目里移除。")
        try:
            definition = _definition_from_form(self.kind.currentData(),
                                               self.endpoint.text(), self.kv.toPlainText())
            upsert_mcp_server(self.section.app_window.project, name, definition)
        except ValueError as exc:
            return self._fail(str(exc))
        config = next((item for item in load_mcp_servers(self.section.app_window.project,
                                                         user_config=self.section.user_config)
                       if item.name == name), None)
        if config is not None:
            # 与 /mcp add 同一语义：命令是用户亲手填的，直接记住信任，
            # 免得下一条消息再为同一个服务弹一次确认框。
            remember_trust(self.section.app_window.mcp_trust_path,
                           str(Path(self.section.app_window.project).resolve()),
                           name, server_fingerprint(config))
        self.clear()
        self.section.refresh()
        self.section.notify(f"保存成功 · 已写入 {Path(self.section.app_window.project) / '.codepulse.yaml'}，"
                            "下一条消息生效")

    def clear(self):
        self.name.clear()
        self.endpoint.clear()
        self.kv.clear()
        self.error.hide()

    def _fail(self, message: str):
        self.error.setText(message)
        self.error.show()
        return False


class McpToolsSection:
    """工具页里的 MCP 区块编排器：负责分组渲染、增删信任后的整块刷新。

    行与分组通过外部回调注册进设置页的搜索索引（rows/sections 列表），
    刷新时先把自己上一轮的控件从列表里摘干净再重渲染，避免残留。
    """

    def __init__(self, *, app_window, page_layout, make_section, register_row,
                 rows_list, sections_list, notify):
        self.app_window = app_window
        self.page_layout = page_layout
        self.make_section = make_section
        self.register_row = register_row
        self.rows_list = rows_list
        self.sections_list = sections_list
        self.notify = notify
        self._frames: list[QWidget] = []
        self._registered_rows: list[SettingRow] = []
        self._insert_at: int | None = None
        self.add_form: McpAddForm | None = None

    @property
    def user_config(self):
        return getattr(self.app_window, "user_config_path", None)

    def build(self):
        self._insert_at = self.page_layout.count()
        self.refresh()

    def refresh(self):
        stale_rows = {id(row) for row in self._registered_rows}
        stale_frames = list(self._frames)
        positions = [self.page_layout.indexOf(frame) for frame in stale_frames]
        if any(index >= 0 for index in positions):
            self._insert_at = min(index for index in positions if index >= 0)
        for frame in stale_frames:
            index = self.page_layout.indexOf(frame)
            if index >= 0:
                self.page_layout.removeWidget(frame)
            frame.setParent(None)
            frame.deleteLater()
        self._frames.clear()
        self._registered_rows.clear()
        if stale_rows:
            self.rows_list[:] = [entry for entry in self.rows_list if id(entry[1]) not in stale_rows]
        if stale_frames:
            self.sections_list[:] = [entry for entry in self.sections_list if entry[2] not in stale_frames]
        self.render()
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        for frame in self._frames:
            finish_surface(frame)
        callback = getattr(self, 'on_refreshed', None)
        if callable(callback):
            callback()

    def render(self):
        live = dict(getattr(self.app_window, "mcp_summary", []) or [])
        rows = mcp_server_rows(self.app_window.project, user_config=self.user_config,
                               trust_path=getattr(self.app_window, "mcp_trust_path", None), live=live)
        groups: dict[str, list[dict]] = {origin: [] for origin in _ORIGIN_ORDER}
        for row in rows:
            groups[row["origin"]].append(row)
        for origin in _ORIGIN_ORDER:
            members = sorted(groups[origin], key=lambda row: row["name"])
            if not members:
                continue
            title = f"MCP 服务 · {MCP_ORIGIN_LABELS[origin]}（{len(members)}）"
            layout = self.make_section(self.page_layout, title)
            for row in members:
                item = McpServerRow(row, self)
                self.register_row(item)
                self._registered_rows.append(item)
                layout.addWidget(item)
            self._mount(layout.parentWidget())
        self._render_add_section(empty=not rows)

    def _render_add_section(self, *, empty=False):
        layout = self.make_section(self.page_layout, "MCP 服务" if empty else "添加工具服务")
        toggle = _action_button("添加服务", self._toggle_form, "mcpAddToggle")
        toggle.setCheckable(True)
        toggle.setAccessibleName("添加 MCP 服务")
        self.add_toggle = toggle
        row = SettingRow("尚未添加服务" if empty else "添加工具服务", toggle,
                         "连接外部工具，扩展 Agent 能力。" if empty else
                         "添加到当前项目，下条消息生效。")
        row.search_text += " mcp 工具服务 添加工具服务 新增 stdio http"
        self.register_row(row)
        self._registered_rows.append(row)
        layout.addWidget(row)
        self.add_form = McpAddForm(self)
        self.add_form.setVisible(False)
        layout.addWidget(self.add_form)
        self._mount(layout.parentWidget())

    def _toggle_form(self):
        if self.add_form is not None:
            expanded = self.add_form.isHidden()
            self.add_form.setVisible(expanded)
            self.add_toggle.setChecked(expanded)
            self.add_toggle.setText("收起" if expanded else "添加服务")
            self.add_toggle.setAccessibleName("收起添加表单" if expanded else "添加 MCP 服务")
            if expanded:
                self.add_form.name.setFocus()

    def _mount(self, frame):
        """刷新后仍放回原位置，保持 MCP 位于常用能力与高级设置之间。

        make_section 会把框先 append 到布局末尾（rebuild 时在 stretch 之后），
        这里摘下来重插到本轮区块的起始位置。
        """
        self._frames.append(frame)
        current = self.page_layout.indexOf(frame)
        item = self.page_layout.takeAt(current) if current >= 0 else None
        index = self._insert_at if self._insert_at is not None else self.page_layout.count()
        if item is not None:
            # 移动原布局项，不能丢弃后再 insertWidget 创建第二份尺寸缓存。
            # 否则展开表单时 updateGeometry 更新旧项，新项仍按收起高度排列。
            self.page_layout.insertItem(index, item)
        else:
            self.page_layout.insertWidget(index, frame)
        if self._insert_at is not None:
            self._insert_at = index + 1

    def trust(self, row: dict):
        remember_trust(self.app_window.mcp_trust_path,
                       str(Path(self.app_window.project).resolve()),
                       row["name"], row["fingerprint"])
        self.refresh()

    def remove(self, row: dict):
        removed = remove_mcp_server(self.app_window.project, row["name"],
                                    user_config=self.user_config, layer=row["origin"])
        if not removed:
            self.notify(f"保存失败 · 无法移除 {row['name']}（配置文件可能已被外部改动）")
            return
        self.refresh()
        self.notify(f"保存成功 · 已移除 {row['name']}，下一条消息生效")
