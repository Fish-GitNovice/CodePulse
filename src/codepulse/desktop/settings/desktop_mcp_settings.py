"""设置页「工具」里的 MCP 工具服务区：按来源分组、状态徽标、行内详情与添加表单。

数据全部来自 desktop_mcp.mcp_server_rows（纯函数视图模型），写入沿用
/mcp add 的既有语义：写项目级 .codepulse.yaml、写入即记住信任（用户
亲手填的启动命令等于确认过来源）。本模块只做展示层编排，不发明存储。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import inspect
from pathlib import Path
import threading

from PySide6.QtCore import QObject, QPointF, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import (mcp_server_names, remove_mcp_server,
                              set_mcp_server_enabled, upsert_mcp_server)
from codepulse.desktop.settings.desktop_mcp import (
    MCP_ORIGIN_LABELS, mcp_config_layer,
    mcp_definition_from_form as _definition_from_form,
    mcp_server_rows, mcp_transport_summary as _transport_summary,
    parse_kv_lines as _parse_kv,  # noqa: F401 - 测试通过该历史别名复用解析逻辑
    probe_mcp_server, refresh_window_mcp)
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, SettingsSwitch, StatusBadge
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, draw_chevron, ui_font
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.mcp.trust import remember_trust

# 分组展示顺序：自带 → 项目级 → 用户级；每组只在实际有成员时渲染。
_ORIGIN_ORDER = ("bundled", "project", "user")
_COLLAPSE_THRESHOLD = 4
REMOVE_CONFIRM_MS = 5000


def _compact_transport_summary(config) -> tuple[str, str]:
    """生成用于列表行单行展示的 (协议徽标, 精简命令/地址)，完整命令留在详情卡与悬浮提示。"""
    if config.type == "http":
        url = (config.url or "").strip()
        display = url.split("://", 1)[1] if "://" in url else url
        return "HTTP", display or "未配置远程地址"
    cmd = (config.command or "").strip()
    args = [str(item) for item in (config.args or ())]
    exe = Path(cmd).name if cmd else ""
    if exe.lower() in {"cmd", "cmd.exe"} and args:
        idx = 0
        while idx < len(args) and args[idx].lower() in {"/d", "/c", "/k", "/q", "/s"}:
            idx += 1
        if idx < len(args):
            exe = Path(args[idx]).name or args[idx]
            args = args[idx + 1:]
    parts = [part for part in (exe, *args) if part]
    return "STDIO", " ".join(parts) or "未配置启动命令"


def _short_status(status: str) -> str:
    """精简状态徽标文案，避免每行重复冗余后缀。"""
    mapping = {
        "已停用 · 不参与连接": "已停用",
        "全局可用 · 无需确认": "全局可用",
        "随应用自带 · 无需确认": "应用自带",
        "待信任 · 连接时会请求确认": "待信任",
    }
    return mapping.get(status, status)


class _SingleLineSummary(QLabel):
    """单行自动省略摘要：避免长文件路径折成多行破坏列表节奏。"""

    def __init__(self, text: str, tooltip: str = "", parent=None):
        super().__init__(parent)
        self._full = text
        self._tip = tooltip or text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setFont(ui_font(12, 400))
        self.setProperty("preserveTypography", True)
        theme.style_widget(self, "font-size:12px; font-weight:400; color:@muted;")
        self.setToolTip(self._tip)
        self._apply()

    def _apply(self):
        elided = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, max(24, self.width()))
        super().setText(elided)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply()


def _text_label(text, *, size=12, muted=True, wrap=True, selectable=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    label.setFont(ui_font(size, 400))
    label.setProperty("preserveTypography", True)
    if selectable:
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    theme.style_widget(label, f"font-size:{size}px; font-weight:400; color:" + ("@muted;" if muted else "@ink_soft;"))
    return label


def _field_label(text):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setFont(ui_font(13, 400))
    label.setProperty("preserveTypography", True)
    label.setProperty("mcpFieldLabel", True)
    theme.style_widget(label, "font-size:13px; font-weight:400; color:@ink_soft;")
    return label


def _action_button(text, callback, object_name, *, danger=False):
    from codepulse.desktop.settings.desktop_provider_editor import action
    button = action(text, callback)
    button.setObjectName(object_name)
    if danger:
        # 「移除」是这个详情区里唯一的破坏性动作：红字 + 悬停淡红底，
        # 和旁边的「信任此服务」一眼分得开。
        button.setProperty("dangerAction", True)
        theme.style_widget(button, 'QPushButton[dangerAction="true"] { color:@danger_ink; }')
    return button


class _McpChevron(QWidget):
    """矢量展开指示箭头（替代微小文本符号，遵循当前主题墨色）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._expanded = False
        sz = ui_px(16)
        self.setFixedSize(sz, sz)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded != bool(expanded):
            self._expanded = bool(expanded)
            self.update()

    def paintEvent(self, _event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = QColor(theme.token("muted"))
            cx, cy = self.width() / 2.0, self.height() / 2.0
            if self._expanded:
                draw_chevron(painter, QPointF(cx, cy), size=4.0, color=color)
            else:
                from PySide6.QtGui import QPen
                pen = QPen(color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.drawPolyline([
                    QPointF(cx - 1.8, cy - 3.6),
                    QPointF(cx + 2.2, cy),
                    QPointF(cx - 1.8, cy + 3.6),
                ])


class McpServerRow(SettingRow):
    """一个工具服务的可点击行：单行协议+精简摘要、状态徽标与快速开关，点击在下方展开详情。

    继承 SettingRow 是刻意的：设置页搜索按 findChildren(SettingRow)
    找行、按 search_text 过滤，子类自动接入这套机制。
    """

    def __init__(self, row: dict, section: "McpToolsSection", parent=None):
        self.data = row
        self.section = section
        header_control = QWidget()
        header_box = QHBoxLayout(header_control)
        header_box.setContentsMargins(0, 0, 0, 0)
        header_box.setSpacing(10)
        badge = StatusBadge(_short_status(row["status"]), row["tone"])
        badge.setObjectName(f"mcpBadge_{row['name']}")
        self.badge = badge
        header_box.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        switch = SettingsSwitch()
        switch.setObjectName(f"mcpSwitch_{row['name']}")
        switch.setAccessibleName(f"启用或停用 {row['name']}")
        with QSignalBlocker(switch):
            switch.setChecked(bool(row["enabled"]))
        switch.toggled.connect(lambda checked: self.section.set_enabled(self.data, checked))
        self.switch = switch
        header_box.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
        self._chevron = _McpChevron()
        self._chevron.setObjectName(f"mcpChevron_{row['name']}")
        header_box.addWidget(self._chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        full_summary = _transport_summary(row["config"])
        proto_text, compact_line = _compact_transport_summary(row["config"])
        super().__init__(row["name"], header_control, description="")
        self._root.setContentsMargins(0, 10, 0, 10)
        self._root.setAlignment(Qt.AlignmentFlag.AlignTop)
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(6)
        proto = QLabel(proto_text)
        proto.setObjectName("mcpProtoBadge")
        proto.setFont(ui_font(11, 400))
        proto.setProperty("preserveTypography", True)
        summary_row.addWidget(proto, 0, Qt.AlignmentFlag.AlignVCenter)
        summary_label = _SingleLineSummary(compact_line, tooltip=full_summary)
        summary_row.addWidget(summary_label, 1)
        self.copy.layout().addLayout(summary_row)
        self.search_text += f" {full_summary.lower()} {row['origin_label']} mcp 工具服务 {row['status']}"
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._detail = QFrame()
        self._detail.setObjectName(f"mcpDetail_{row['name']}")
        self._detail.setProperty("mcpDetailCard", True)
        self._detail.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        detail_layout = QVBoxLayout(self._detail)
        detail_layout.setContentsMargins(14, 12, 14, 12)
        detail_layout.setSpacing(10)

        meta = QGridLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setHorizontalSpacing(14)
        meta.setVerticalSpacing(6)
        meta.setColumnStretch(1, 1)

        fingerprint = row["fingerprint"]
        endpoint_key, endpoint_value = self._endpoint_pair(row["config"])
        trust_state = (
            "已确认" if row["trusted"]
            else "无需确认" if row["origin"] in ("user", "bundled")
            else "未确认"
        )
        entries = [
            ("来源", self._origin_summary(row), False),
            (endpoint_key, endpoint_value, True),
            ("信任指纹", f"{fingerprint[:8]}… · {trust_state}", True),
        ]
        for row_index, (key, value, selectable) in enumerate(entries):
            key_label = _text_label(key, size=12, muted=True, wrap=False)
            key_label.setProperty("mcpMetaKey", True)
            val_label = _text_label(value, size=12, muted=False, wrap=True, selectable=selectable)
            val_label.setProperty("mcpMetaValue", True)
            if key == "信任指纹":
                val_label.setToolTip(fingerprint)
            meta.addWidget(key_label, row_index, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            meta.addWidget(val_label, row_index, 1)
        detail_layout.addLayout(meta)

        divider = QFrame()
        divider.setProperty("mcpDetailDivider", True)
        divider.setFixedHeight(1)
        divider.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        detail_layout.addWidget(divider)

        # 启用/停用与连接器面板里行尾那枚开关是同一个写入口
        # （set_mcp_server_enabled），两处不会各写一份 YAML。
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        self._test_button: QPushButton | None = None
        if row["enabled"]:
            self._test_button = _action_button(
                "测试连接",
                lambda: self.section.test_connection(self.data),
                f"mcpTest_{row['name']}",
            )
            if row["origin"] == "project" and not row["trusted"]:
                self._test_button.setEnabled(False)
                self._test_button.setToolTip("需先信任此服务")
            actions.addWidget(self._test_button)
        toggle = _action_button("停用" if row["enabled"] else "启用",
                                lambda: self.section.set_enabled(self.data, not self.data["enabled"]),
                                f"mcpToggle_{row['name']}")
        actions.addWidget(toggle)
        if row["origin"] == "project" and not row["trusted"] and row["enabled"]:
            actions.addWidget(_action_button(
                "信任此服务", lambda: self.section.trust(self.data), f"mcpTrust_{row['name']}"))
        remove_button = _action_button("移除", lambda: self._arm_remove(remove_button),
                                       f"mcpRemove_{row['name']}", danger=True)
        actions.addWidget(remove_button)
        detail_layout.addLayout(actions)
        self._probe_note = _text_label("", size=12, muted=True, wrap=True, selectable=True)
        self._probe_note.setObjectName(f"mcpProbe_{row['name']}")
        _probe_sp = self._probe_note.sizePolicy()
        _probe_sp.setRetainSizeWhenHidden(True)
        self._probe_note.setSizePolicy(_probe_sp)
        self._probe_note.hide()
        detail_layout.addWidget(self._probe_note)
        self._detail.setVisible(False)
        self._root.addWidget(self._detail)

    def set_probe_pending(self, pending: bool) -> None:
        if self._test_button is not None:
            self._test_button.setEnabled(not pending)
            self._test_button.setText("测试中…" if pending else "测试连接")
        if pending:
            theme.style_widget(self._probe_note, "font-size:12px; font-weight:400; color:@muted;")
            self._probe_note.setText("正在测试连接…")
            self._probe_note.show()

    def set_probe_result(self, ok: bool, badge_summary: str, detail: str) -> None:
        self.set_probe_pending(False)
        self.badge.set_state(badge_summary, "positive" if ok else "danger")
        tone_color = "@ink_soft" if ok else "@danger_ink"
        theme.style_widget(self._probe_note, f"font-size:12px; font-weight:400; color:{tone_color};")
        self._probe_note.setText(detail)
        self._probe_note.show()

    def set_expanded(self, expanded: bool):
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            self._detail.setVisible(expanded)
            self._chevron.set_expanded(expanded)
            if hasattr(self.section, "_expanded_names"):
                if expanded:
                    self.section._expanded_names.add(self.data["name"])
                else:
                    self.section._expanded_names.discard(self.data["name"])

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if not (self._detail.isVisible() and self._detail.geometry().contains(pos)):
                self.set_expanded(not self._detail.isVisible())
        super().mousePressEvent(event)

    @staticmethod
    def _origin_summary(row: dict) -> str:
        origin = row["origin"]
        if origin == "user":
            return f"{row['origin_label']} · 对所有项目生效"
        if origin == "bundled":
            return f"{row['origin_label']} · 随应用更新自动维护"
        return f"{row['origin_label']} · 仅当前项目生效"

    @staticmethod
    def _endpoint_pair(config) -> tuple[str, str]:
        if config.type == "http":
            return "远程地址", config.url or "（未配置）"
        command = " ".join([config.command, *config.args]).strip()
        return "启动命令", command or "（未配置）"

    def _arm_remove(self, button):
        """两步确认：第一击只改文案，5 秒内再击才真正移除。"""
        if getattr(button, "_armed", False):
            button._armed = False
            self.section.remove(self.data)
            return
        button._armed = True
        button.setText("确认移除")
        QTimer.singleShot(REMOVE_CONFIRM_MS, button, lambda: self._disarm(button))

    @staticmethod
    def _disarm(button):
        try:
            if getattr(button, "_armed", False):
                button._armed = False
                button.setText("移除")
        except RuntimeError:
            pass  # 行已随刷新销毁，无需复原


class McpAddForm(QFrame):
    """「添加工具服务」的行内表单；默认写入用户级全局配置，所有项目空间生效。"""

    def __init__(self, section: "McpToolsSection", parent=None):
        super().__init__(parent)
        self.section = section
        self.setObjectName("mcpAddForm")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        def add_group(title: str, field: QWidget) -> QLabel:
            group = QVBoxLayout()
            group.setContentsMargins(0, 0, 0, 0)
            group.setSpacing(4)
            caption = _field_label(title)
            group.addWidget(caption)
            group.addWidget(field)
            layout.addLayout(group)
            return caption

        self.name = QLineEdit()
        self.name.setObjectName("mcpAddName")
        self.name.setPlaceholderText("名称（字母、数字、下划线或短横线）")
        add_group("服务名称", self.name)

        self.kind = AnimatedComboBox()
        self.kind.setObjectName("mcpAddType")
        self.kind.addItem("stdio（本地命令）", "stdio")
        self.kind.addItem("http（远程地址）", "http")
        add_group("连接方式", self.kind)

        self.endpoint = QLineEdit()
        self.endpoint.setObjectName("mcpAddEndpoint")
        self.endpoint.setPlaceholderText("启动命令，如：npx -y some-mcp-server")
        endpoint_caption = add_group("启动命令", self.endpoint)

        self.kv = QPlainTextEdit()
        self.kv.setObjectName("mcpAddKv")
        self.kv.setPlaceholderText("环境变量（每行 KEY=VALUE，可留空）")
        set_ui_height(self.kv, 64)
        kv_caption = add_group("环境变量（可选）", self.kv)

        self.error = QLabel()
        self.error.setObjectName("mcpAddError")
        self.error.setWordWrap(True)
        self.error.setFont(ui_font(12, 400))
        self.error.setProperty("preserveTypography", True)
        _err_sp = self.error.sizePolicy()
        _err_sp.setRetainSizeWhenHidden(True)
        self.error.setSizePolicy(_err_sp)
        self.error.hide()
        layout.addWidget(self.error)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 2, 0, 0)
        actions.addStretch(1)
        self.save = QPushButton("保存并启用")
        self.save.setObjectName("mcpAddSave")
        self.save.setFont(ui_font(13, 400))
        self.save.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save.clicked.connect(self.submit)
        self.name.returnPressed.connect(lambda: self.submit() if self.endpoint.text().strip() else self.endpoint.setFocus())
        self.endpoint.returnPressed.connect(self.submit)
        actions.addWidget(self.save)
        layout.addLayout(actions)

        def kind_changed(index):
            http = self.kind.itemData(index) == "http"
            endpoint_caption.setText("远程地址" if http else "启动命令")
            self.endpoint.setPlaceholderText("远程地址，如：https://example.com/mcp" if http
                                             else "启动命令，如：npx -y some-mcp-server")
            kv_caption.setText("请求头（可选）" if http else "环境变量（可选）")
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
            upsert_mcp_server(self.section.app_window.project, name, definition,
                              user_config=self.section.user_config, layer="user")
        except (ValueError, OSError) as exc:
            return self._fail(str(exc))
        self.clear()
        self.section._clear_probe_state(name)
        refresh_window_mcp(self.section.app_window, (name,))
        self.section.refresh()
        self.section.notify("保存成功 · 已添加到全局配置，所有项目下一条消息生效")

    def clear(self):
        self.name.clear()
        self.endpoint.clear()
        self.kv.clear()
        self.error.hide()

    def _fail(self, message: str):
        self.error.setText(message)
        self.error.show()
        return False


class _ProbeBridge(QObject):
    """Marshal background MCP probe results back onto the GUI thread."""

    finished = Signal(str, bool, str, str)
    finished_gen = Signal(str, int, bool, str, str)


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
        self._expanded_names: set[str] = set()
        self._expanded_groups: set[str] = set()
        self._filter_mode: str | None = None
        self._search_active: bool = False
        self._probing: set[str] = set()
        self._probe_generations: dict[str, int] = {}
        self._probe_results: dict[str, tuple[bool, str, str]] = {}
        self._probe_cancel = threading.Event()
        self._probe_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-probe")
        self._probe_bridge = _ProbeBridge(page_layout)
        self._probe_bridge.finished.connect(self._on_probe_finished)
        self._probe_bridge.finished_gen.connect(self._on_probe_finished_gen)
        page_layout.destroyed.connect(self._shutdown_probes)
        self.add_form: McpAddForm | None = None

    def _shutdown_probes(self, *_args) -> None:
        self._probe_cancel.set()
        executor = getattr(self, "_probe_executor", None)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def set_search_active(self, active: bool) -> None:
        active = bool(active)
        if active == self._search_active:
            return
        self._search_active = active
        self._sync_group_visibility()

    def _set_filter(self, mode: str) -> None:
        if self._filter_mode == mode:
            return
        self._filter_mode = mode
        self._sync_group_visibility()

    def _toggle_group_expand(self, origin: str) -> None:
        if origin in self._expanded_groups:
            self._expanded_groups.discard(origin)
        else:
            self._expanded_groups.add(origin)
        self._sync_group_visibility()

    def _sync_group_visibility(self) -> None:
        """按筛选标签与组内折叠状态刷新可见行，搜索激活时暂时展示全部匹配行。"""
        groups = getattr(self, "_group_widgets", {})
        for origin, info in groups.items():
            frame = info["frame"]
            all_items = info["items"]
            more_btn = info["more_btn"]
            matched = []
            for item in all_items:
                enabled = bool(item.data.get("enabled"))
                visible = (
                    self._search_active
                    or self._filter_mode == "all"
                    or (self._filter_mode == "enabled" and enabled)
                    or (self._filter_mode == "disabled" and not enabled)
                )
                if visible:
                    matched.append(item)
                else:
                    item.setVisible(False)
            if not self._search_active:
                expanded = origin in self._expanded_groups
                limit = len(matched) if expanded else _COLLAPSE_THRESHOLD
                for idx, item in enumerate(matched):
                    item.setVisible(idx < limit)
                overflow = max(0, len(matched) - _COLLAPSE_THRESHOLD)
                if more_btn is not None:
                    more_btn.setVisible(overflow > 0)
                    more_btn.setText("收起部分服务" if expanded else f"展开其余 {overflow} 项服务")
                frame.setVisible(bool(matched))
            else:
                if more_btn is not None:
                    more_btn.setVisible(False)
                # 搜索关键字的显隐交给外部 search_settings 统一裁决。
                for item in matched:
                    item.setVisible(True)

    def _clear_probe_state(self, name: str) -> None:
        self._probing.discard(name)
        self._probe_results.pop(name, None)
        self._probe_generations[name] = self._probe_generations.get(name, 0) + 1

    @property
    def user_config(self):
        return getattr(self.app_window, "user_config_path", None)

    def build(self):
        self._insert_at = self.page_layout.count()
        self.refresh()

    def refresh(self):
        from PySide6.QtWidgets import QScrollArea
        scroll_area = self.page_layout.parentWidget()
        while scroll_area is not None and not isinstance(scroll_area, QScrollArea):
            scroll_area = scroll_area.parentWidget()
        saved_scroll = scroll_area.verticalScrollBar().value() if scroll_area is not None else None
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
        if scroll_area is not None and saved_scroll is not None:
            vbar = scroll_area.verticalScrollBar()
            def restore_scroll(v=saved_scroll, bar=vbar):
                from shiboken6 import isValid
                if isValid(bar):
                    bar.setValue(min(v, bar.maximum()))
            QTimer.singleShot(0, restore_scroll)
        callback = getattr(self, 'on_refreshed', None)
        if callable(callback):
            callback()

    def render(self):
        live = dict(getattr(self.app_window, "mcp_summary", []) or [])
        rows = mcp_server_rows(self.app_window.project, user_config=self.user_config,
                               trust_path=getattr(self.app_window, "mcp_trust_path", None), live=live)
        self._group_widgets = {}
        if not rows:
            self._filter_mode = "all"
            self._render_add_section(empty=True)
            return

        enabled_count = sum(1 for r in rows if r.get("enabled"))
        disabled_count = len(rows) - enabled_count
        if self._filter_mode is None:
            # 条目较多且混有已停用服务时，默认聚焦「已启用」避免满屏堆砌；条目少时默认「全部」。
            self._filter_mode = (
                "enabled" if (len(rows) > _COLLAPSE_THRESHOLD and enabled_count > 0 and disabled_count > 0)
                else "all"
            )
        elif self._filter_mode == "enabled" and enabled_count == 0:
            self._filter_mode = "all"
        elif self._filter_mode == "disabled" and disabled_count == 0:
            self._filter_mode = "all"

        self._render_overview_and_add_card(len(rows), enabled_count, disabled_count)

        groups: dict[str, list[dict]] = {origin: [] for origin in _ORIGIN_ORDER}
        for row in rows:
            groups[row["origin"]].append(row)
        for origin in _ORIGIN_ORDER:
            members = sorted(groups[origin], key=lambda row: row["name"])
            if not members:
                continue
            title = f"MCP 服务 · {MCP_ORIGIN_LABELS[origin]}（{len(members)}）"
            layout = self.make_section(self.page_layout, title)
            items = []
            for row in members:
                item = McpServerRow(row, self)
                if row["name"] in self._expanded_names:
                    item.set_expanded(True)
                if row["name"] in self._probing:
                    item.set_probe_pending(True)
                elif row["name"] in self._probe_results and row["enabled"]:
                    item.set_probe_result(*self._probe_results[row["name"]])
                self.register_row(item)
                self._registered_rows.append(item)
                layout.addWidget(item)
                items.append(item)
            more_btn = None
            if len(members) > _COLLAPSE_THRESHOLD:
                more_btn = QPushButton()
                more_btn.setObjectName("mcpExpandMore")
                more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                more_btn.setAutoDefault(False)
                more_btn.clicked.connect(lambda _checked=False, orig=origin: self._toggle_group_expand(orig))
                layout.addWidget(more_btn)
            container = self._section_container(layout)
            self._group_widgets[origin] = {"frame": container, "items": items, "more_btn": more_btn}
            self._mount(container)
        self._sync_group_visibility()

    def _render_overview_and_add_card(self, total: int, enabled_count: int, disabled_count: int):
        layout = self.make_section(self.page_layout, "服务管理")
        toolbar = QWidget()
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(0, 4, 0, 8)
        bar.setSpacing(8)

        tabs_host = QFrame()
        tabs_host.setObjectName("mcpFilterTabs")
        tabs_layout = QHBoxLayout(tabs_host)
        tabs_layout.setContentsMargins(3, 3, 3, 3)
        tabs_layout.setSpacing(2)
        group = QButtonGroup(tabs_host)
        group.setExclusive(True)
        for mode, label in (
            ("all", f"全部 {total}"),
            ("enabled", f"已启用 {enabled_count}"),
            ("disabled", f"已停用 {disabled_count}"),
        ):
            tab = QPushButton(label)
            tab.setObjectName("mcpFilterTab")
            tab.setCheckable(True)
            tab.setCursor(Qt.CursorShape.PointingHandCursor)
            tab.setAutoDefault(False)
            tab.setFont(ui_font(12, 400))
            tab.setProperty("preserveTypography", True)
            with QSignalBlocker(tab):
                tab.setChecked(self._filter_mode == mode)
            tab.clicked.connect(lambda _checked=False, m=mode: self._set_filter(m))
            group.addButton(tab)
            tabs_layout.addWidget(tab)
        bar.addWidget(tabs_host, 0, Qt.AlignmentFlag.AlignVCenter)
        bar.addStretch(1)

        test_all_btn = _action_button("全部测试", self.test_all, "mcpTestAll")
        test_all_btn.setEnabled(enabled_count > 0)
        bar.addWidget(test_all_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        toggle = _action_button("添加服务", self._toggle_form, "mcpAddToggle")
        toggle.setCheckable(True)
        toggle.setAccessibleName("添加 MCP 服务")
        self.add_toggle = toggle
        bar.addWidget(toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(toolbar)

        self.add_form = McpAddForm(self)
        self.add_form.setVisible(False)
        layout.addWidget(self.add_form)
        self._mount(self._section_container(layout))

    def _render_add_section(self, *, empty=False):
        layout = self.make_section(self.page_layout, "MCP 服务" if empty else "自定义服务")
        toggle = _action_button("添加服务", self._toggle_form, "mcpAddToggle")
        toggle.setCheckable(True)
        toggle.setAccessibleName("添加 MCP 服务")
        self.add_toggle = toggle
        row = SettingRow("尚未添加服务" if empty else "添加工具服务", toggle,
                         "连接外部工具，扩展 Agent 能力。" if empty else
                         "配置本地命令或远程 HTTP MCP 服务，保存后下一条消息生效。")
        row.search_text += " mcp 工具服务 添加工具服务 新增 stdio http"
        self.register_row(row)
        self._registered_rows.append(row)
        layout.addWidget(row)
        self.add_form = McpAddForm(self)
        self.add_form.setVisible(False)
        layout.addWidget(self.add_form)
        self._mount(self._section_container(layout))

    def _section_container(self, layout):
        """返回直属于 page_layout 的分区容器（兼顾外置标题包装层与无标题裸框）。"""
        widget = layout.parentWidget()
        while widget is not None and widget.parentWidget() is not None:
            if self.page_layout.indexOf(widget) >= 0:
                return widget
            parent = widget.parentWidget()
            if parent is self.page_layout.parentWidget():
                return widget
            widget = parent
        return layout.parentWidget()

    def _toggle_form(self):
        if self.add_form is not None:
            from codepulse.desktop.theme import desktop_ui as ui
            expanded = self.add_form.isHidden()
            with ui.disclosure_batch(self.add_form.parentWidget() or self.add_form):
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
                                    user_config=self.user_config,
                                    layer=mcp_config_layer(row["origin"]))
        if not removed:
            self.notify(f"保存失败 · 无法移除 {row['name']}（配置文件可能已被外部改动）")
            return
        self._clear_probe_state(row["name"])
        refresh_window_mcp(self.app_window, (row["name"],))
        self.refresh()
        self.notify(f"保存成功 · 已移除 {row['name']}，下一条消息生效")

    def set_enabled(self, row: dict, enabled: bool):
        changed = set_mcp_server_enabled(self.app_window.project, row["name"], enabled,
                                         user_config=self.user_config,
                                         layer=mcp_config_layer(row["origin"]))
        if not changed:
            self.notify(f"保存失败 · 无法{'启用' if enabled else '停用'} {row['name']}"
                        "（配置文件可能已被外部改动）")
            return
        self._clear_probe_state(row["name"])
        refresh_window_mcp(self.app_window, (row["name"],))
        self.refresh()
        self.notify(f"保存成功 · 已{'启用' if enabled else '停用'} {row['name']}，下一条消息生效")

    def _find_server_row(self, name: str) -> McpServerRow | None:
        from shiboken6 import isValid

        for widget in self._registered_rows:
            if isinstance(widget, McpServerRow) and isValid(widget) and widget.data["name"] == name:
                return widget
        return None

    def test_all(self) -> int:
        """并行触发所有已启用且已受信任服务的连接测试，返回发起数量。"""
        count = 0
        for row in list(self._registered_rows):
            if isinstance(row, McpServerRow):
                data = row.data
                if data.get("enabled") and not (data.get("origin") == "project" and not data.get("trusted")):
                    self.test_connection(data)
                    count += 1
        if count == 0:
            self.notify("暂无可测试的已启用 MCP 服务")
        return count

    def test_connection(self, row: dict) -> None:
        if row.get("origin") == "project" and not row.get("trusted"):
            return
        name = row["name"]
        if name in self._probing:
            return
        self._probing.add(name)
        gen = self._probe_generations.get(name, 0) + 1
        self._probe_generations[name] = gen
        item = self._find_server_row(name)
        if item is not None:
            item.set_expanded(True)
            item.set_probe_pending(True)
        config = row["config"]
        project = self.app_window.project
        trust_path = getattr(self.app_window, "mcp_trust_path", None)
        bridge = self._probe_bridge
        cancel_event = self._probe_cancel

        async def _run_cancellable(coro):
            task = asyncio.create_task(coro)
            while not task.done():
                if cancel_event.is_set():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        return False, "已取消", f"{name} 连接测试已取消"
                await asyncio.sleep(0.05)
            return await task

        def worker():
            from shiboken6 import isValid

            if cancel_event.is_set():
                return
            try:
                try:
                    params = inspect.signature(probe_mcp_server).parameters.values()
                    supports_trust_path = any(
                        p.name == "trust_path" or p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in params
                    )
                except (TypeError, ValueError):
                    supports_trust_path = False
                coro = (
                    probe_mcp_server(config, project, trust_path=trust_path)
                    if supports_trust_path
                    else probe_mcp_server(config, project)
                )
                ok, badge_summary, detail = asyncio.run(_run_cancellable(coro))
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                ok, badge_summary, detail = False, f"连接失败 · {reason}", f"{name} 验证失败：{reason}"
            if cancel_event.is_set():
                return
            try:
                if isValid(bridge):
                    bridge.finished_gen.emit(name, gen, ok, badge_summary, detail)
            except RuntimeError:
                pass  # 设置窗口在后台探测期间被关闭销毁

        if not cancel_event.is_set():
            try:
                self._probe_executor.submit(worker)
            except RuntimeError:
                self._probing.discard(name)

    def _on_probe_finished_gen(self, name: str, gen: int, ok: bool, badge_summary: str, detail: str) -> None:
        if gen != self._probe_generations.get(name):
            return
        self._on_probe_finished(name, ok, badge_summary, detail)

    def _on_probe_finished(self, name: str, ok: bool, badge_summary: str, detail: str) -> None:
        self._probing.discard(name)
        item = self._find_server_row(name)
        if item is None or not item.data["enabled"]:
            return
        self._probe_results[name] = (ok, badge_summary, detail)
        summary_map = dict(getattr(self.app_window, "mcp_summary", []) or [])
        summary_map[name] = badge_summary
        self.app_window.mcp_summary = list(summary_map.items())
        item.set_probe_result(ok, badge_summary, detail)
        self.notify(f"保存成功 · {detail}" if ok else f"连接校验 · {detail}")
