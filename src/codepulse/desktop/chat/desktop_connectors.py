"""连接器面板与配置窗：外部 MCP 服务的就地管理。

「连接器」这个入口以前直接跳「设置 · 工具」——用户点的是一个开关，却被打断
到另一页去填表单。这里把它落成输入框旁的一张卡：搜、开关、改、删都在原地。

数据只有两个来源，不新增第三种存储：
* 读：``desktop_mcp.mcp_server_rows``（纯函数视图模型，与设置页同一份）；
* 写：``config.upsert_mcp_server`` / ``set_mcp_server_enabled`` / ``remove_mcp_server``。

本模块只做「视图模型 → 行条目」的折算和那张表单窗；写盘失败的原因由调用方
（`desktop_glass`）转成状态条提示，面板拿写盘结果回填开关。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from codepulse.desktop.settings.desktop_mcp import (
    mcp_definition_from_config, mcp_definition_from_form, mcp_transport_summary)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, draw_chevron, elide, ui_font


def _field_group(parent, title: str, control: QWidget, *, note: str = "") -> tuple[QWidget, QLabel]:
    """标签 + 输入控件的一组竖排：把不同形态的控件收进同一套视觉节奏。"""
    group = QWidget(parent)
    box = QVBoxLayout(group)
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(ui_px(5))
    header = QHBoxLayout()
    header.setContentsMargins(0, 0, 0, 0)
    header.setSpacing(ui_px(6))
    title_label = QLabel(title, group)
    title_label.setFont(ui_font(13, 500))
    theme.style_widget(title_label, "color:@ink_soft; font-size:13px; font-weight:500; background:transparent;")
    header.addWidget(title_label)
    header.addStretch(1)
    if note:
        note_label = QLabel(note, group)
        note_label.setFont(ui_font(12, 400))
        theme.style_widget(note_label, "color:@muted; font-size:12px; font-weight:400; background:transparent;")
        header.addWidget(note_label)
    box.addLayout(header)
    box.addWidget(control)
    return group, title_label


def connector_entry(row: dict, *, on_toggle=None, on_edit=None) -> dict:
    """把一行视图模型折算成面板条目。

    `detail` 是完整启动命令或地址：面板行里只画名字，这段进 tooltip；配置窗
    打开时直接回填成 endpoint，用户不用照着 tooltip 手抄。
    """
    return {
        "name": row["name"],
        "detail": mcp_transport_summary(row["config"]),
        "status": row.get("status", ""),
        "enabled": bool(row.get("enabled", True)),
        "origin": row.get("origin", "project"),
        "origin_label": row.get("origin_label", ""),
        "storage": str(row.get("storage", "")),
        "config": row["config"],
        "on_toggle": on_toggle,
        "on_edit": on_edit,
    }


def connector_entries(rows, *, on_toggle=None, on_edit=None) -> list[dict]:
    return [connector_entry(row, on_toggle=on_toggle, on_edit=on_edit) for row in rows]


class _ConnectorKindCombo(AnimatedComboBox):
    """与 FormField 同走 `theme.paint_surface` 的下拉框，消除 QSS border-radius 的灰块毛边。"""

    def __init__(self, parent=None, *, radius: int = 10):
        super().__init__(parent)
        self._radius = radius
        self._hovered = False

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        from PySide6.QtCore import QPointF, QRectF
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            active = self._hovered or self.hasFocus() or self._choice_popup is not None
            theme.paint_surface(
                painter,
                self.rect(),
                self._radius,
                fill=theme.token_color("sheet"),
                border=theme.token_color("focus" if active else "border_strong"),
            )
            painter.setFont(self.font())
            painter.setPen(theme.token_color("ink" if self.isEnabled() else "faint"))
            text_rect = QRectF(ui_px(12), 0, max(1, self.width() - ui_px(44)), self.height())
            draw_text_centred(painter, text_rect, elide(self.currentText(), self.font(), text_rect.width()))
            draw_chevron(
                painter,
                QPointF(self.width() - 13, self.height() / 2),
                size=3.2,
                color=theme.token_color("muted" if self.isEnabled() else "faint"),
                direction="down",
                angle=self.chevron.angle,
            )


class _ConnectorKvBox(QWidget):
    """把多行编辑框包进与 FormField 同款的 `theme.paint_surface` 外框里。"""

    def __init__(self, parent=None, *, radius: int = 10):
        super().__init__(parent)
        self._radius = radius
        self._focused = False
        box = QVBoxLayout(self)
        box.setContentsMargins(ui_px(10), ui_px(6), ui_px(6), ui_px(6))
        box.setSpacing(0)
        self.editor = QPlainTextEdit(self)
        self.editor.setObjectName("connectorKv")
        self.editor.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.editor.viewport().setAutoFillBackground(False)
        theme.style_widget(
            self.editor,
            "QPlainTextEdit#connectorKv { background:transparent; border:0; padding:0;"
            " color:@ink; font-size:14px; font-weight:400; }",
        )
        self.editor.installEventFilter(self)
        box.addWidget(self.editor)

    def eventFilter(self, watched, event):
        if watched is self.editor:
            if event.type() == QEvent.Type.FocusIn and not self._focused:
                self._focused = True
                self.update()
            elif event.type() == QEvent.Type.FocusOut and self._focused:
                self._focused = False
                self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(
                painter,
                self.rect(),
                self._radius,
                fill=theme.token_color("sheet"),
                border=theme.token_color("focus" if self._focused else "border_strong"),
            )


class ConnectorEditorDialog:
    """连接器配置窗的工厂：字段、校验与「移除」两步确认。

    做成工厂而不是自己 exec 的类：真正的写盘在调用方，表单只负责收集字段，
    失败原因由 `on_submit` 用返回值带回来——存进一个读不懂的 YAML 比报错更糟。
    """

    @staticmethod
    def open(parent, *, name: str = "", config=None, origin: str = "project",
             storage=None, on_submit=None, on_remove=None):
        from codepulse.glass.form import ROW_HEIGHT, FormDialog, FormField

        editing = config is not None
        title = f"连接器 · {name}" if editing else "添加连接器"
        dialog = FormDialog(parent, title, width=440)
        dialog.setObjectName("connectorEditor")
        dialog.setProperty("connectorName", name)
        dpr = parent.devicePixelRatioF() if parent else 0.0

        name_field = FormField(
            placeholder="字母、数字、下划线或短横线",
            initial=name,
            dpr=dpr,
            parent=dialog,
            surface="sheet_alt" if editing else "sheet",
        )
        name_field.setObjectName("connectorNameField")
        if editing:
            # 改名字等于换一个连接器（旧条目会留在配置里变成孤儿），编辑时只读。
            name_field.editor.setReadOnly(True)
            name_field.setToolTip("名称不可修改")
        name_group, _ = _field_group(
            dialog, "名称", name_field, note="不可修改" if editing else "")
        dialog.add_body(name_group)

        kind = _ConnectorKindCombo(dialog)
        kind.setObjectName("connectorKind")
        kind.setFixedHeight(ui_px(ROW_HEIGHT))
        kind.setFont(ui_font(15, 500))
        kind.addItem("stdio（本地命令）", "stdio")
        kind.addItem("http（远程地址）", "http")
        theme.style_widget(kind,
            "QComboBox#connectorKind { background:transparent; border:none;"
            " padding:0 32px 0 12px; color:@ink; font-size:15px; font-weight:500; }"
            "QComboBox#connectorKind::drop-down { border:none; background:transparent; width:28px; }")
        kind_group, _ = _field_group(dialog, "连接方式", kind)
        dialog.add_body(kind_group)

        prefill = mcp_definition_from_config(config) if editing else {}
        endpoint = FormField(placeholder="如：npx -y some-mcp-server",
                             initial=prefill.get("endpoint", prefill.get("url", "")),
                             dpr=dpr, parent=dialog)
        endpoint.setObjectName("connectorEndpoint")
        endpoint_group, endpoint_label = _field_group(dialog, "启动命令", endpoint)
        dialog.add_body(endpoint_group)

        kv_box = _ConnectorKvBox(dialog)
        kv = kv_box.editor
        kv.setPlaceholderText("每行一条 KEY=VALUE")
        kv_box.setFixedHeight(ui_px(76))
        dialog._scale_callbacks.append(lambda _sx, sy: kv_box.setFixedHeight(max(ui_px(56), ui_px(round(76 * sy)))))
        kv.setFont(ui_font(14, 400))
        kv_group, kv_label = _field_group(dialog, "环境变量", kv_box, note="可选")
        dialog.add_body(kv_group)

        if editing:
            kind.setCurrentIndex(0 if config.type == "stdio" else 1)
            pairs = prefill.get("env") or prefill.get("headers") or {}
            kv.setPlainText("\n".join(f"{key}={value}" for key, value in pairs.items()))

        def kind_changed(index):
            http = kind.itemData(index) == "http"
            endpoint_label.setText("远程地址" if http else "启动命令")
            endpoint.editor.setPlaceholderText(
                "如：https://example.com/mcp" if http
                else "如：npx -y some-mcp-server")
            kv_label.setText("请求头" if http else "环境变量")
        kind.currentIndexChanged.connect(kind_changed)
        if editing:
            kind_changed(kind.currentIndex())

        error = QLabel(dialog)
        error.setObjectName("connectorError")
        error.setWordWrap(True)
        error.setFont(ui_font(12, 400))
        theme.style_widget(error, "font-size:12px; font-weight:400; color:@danger;")
        error.hide()
        dialog.add_body(error)

        def fail(message: str):
            error.setText(message)
            error.show()
            layout = dialog.layout()
            if layout is not None:
                layout.invalidate()
                layout.activate()
                width = dialog.width() or layout.sizeHint().width()
                if layout.hasHeightForWidth() and width > 0:
                    dialog.resize(width, max(layout.minimumSize().height(), layout.totalHeightForWidth(width)))
                    return
            dialog.adjustSize()

        def submit():
            target = name_field.text().strip()
            if not target:
                return fail("请先填写连接器名称")
            try:
                definition = mcp_definition_from_form(
                    kind.currentData(), endpoint.text(), kv.toPlainText())
            except ValueError as exc:
                return fail(str(exc))
            # 编辑已有条目时带上它当前的启用状态：不带的话 upsert 会把整条定义
            # 换成"缺省启用"，停用的服务会被人改一次地址就悄悄连上。
            definition["enabled"] = bool(config.enabled) if editing else True
            message = on_submit(target, definition) if on_submit is not None else None
            if message:
                return fail(message)
            dialog.accept()

        name_field.editor.returnPressed.connect(submit)
        endpoint.editor.returnPressed.connect(submit)

        dialog.footer.addStretch(1)
        if editing and on_remove is not None:
            def arm_remove():
                """两步确认：第一击只改文案，再击一次才真删（与设置页同口径）。"""
                if remove_button._armed:
                    message = on_remove(name)
                    if message:
                        return fail(message)
                    dialog.accept()
                    return
                remove_button._armed = True
                remove_button.setText("确认移除")

            remove_button = dialog.add_footer("移除", arm_remove, "danger")
            remove_button.setObjectName("connectorRemove")
            remove_button._armed = False
        dialog.add_footer("取消", dialog.reject, "ghost")
        dialog.add_footer("保存", submit, "primary")
        QTimer.singleShot(0, dialog, endpoint.set_focus if editing else name_field.set_focus)
        dialog.exec()
        return dialog
