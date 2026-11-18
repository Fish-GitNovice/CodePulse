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

from PySide6.QtWidgets import QComboBox, QLabel, QPlainTextEdit

from codepulse.desktop.settings.desktop_mcp import (
    mcp_definition_from_config, mcp_definition_from_form, mcp_transport_summary)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font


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


class ConnectorEditorDialog:
    """连接器配置窗的工厂：字段、校验与「移除」两步确认。

    做成工厂而不是自己 exec 的类：真正的写盘在调用方，表单只负责收集字段，
    失败原因由 `on_submit` 用返回值带回来——存进一个读不懂的 YAML 比报错更糟。
    """

    @staticmethod
    def open(parent, *, name: str = "", config=None, origin: str = "project",
             storage=None, on_submit=None, on_remove=None):
        from codepulse.glass.form import FormDialog, FormField

        editing = config is not None
        title = f"连接器 · {name}" if editing else "添加连接器"
        if editing:
            hint = mcp_transport_summary(config)
        else:
            hint = "外部 MCP 工具服务，连接后它的工具会出现在对话里。"
        if storage:
            hint = f"{hint}\n保存到{'用户级' if origin == 'user' else '项目级'}配置：{storage}"
        dialog = FormDialog(parent, title, hint=hint, width=440)
        dialog.setObjectName("connectorEditor")
        dialog.setProperty("connectorName", name)

        name_field = FormField(placeholder="名称（字母、数字、下划线或短横线）",
                               initial=name, dpr=parent.devicePixelRatioF() if parent else 0.0,
                               parent=dialog)
        name_field.setObjectName("connectorNameField")
        if editing:
            # 改名字等于换一个连接器（旧条目会留在配置里变成孤儿），编辑时只读。
            name_field.editor.setReadOnly(True)
            name_field.setToolTip("名称创建后不可修改；需要改名请移除后重新添加。")
        dialog.add_body(name_field)

        kind = QComboBox(dialog)
        kind.setObjectName("connectorKind")
        kind.addItem("stdio（本地命令）", "stdio")
        kind.addItem("http（远程地址）", "http")
        dialog.add_body(kind)

        prefill = mcp_definition_from_config(config) if editing else {}
        endpoint = FormField(placeholder="启动命令，如：npx -y some-mcp-server",
                             initial=prefill.get("endpoint", prefill.get("url", "")),
                             dpr=parent.devicePixelRatioF() if parent else 0.0,
                             parent=dialog)
        endpoint.setObjectName("connectorEndpoint")
        dialog.add_body(endpoint)

        kv = QPlainTextEdit(dialog)
        kv.setObjectName("connectorKv")
        kv.setPlaceholderText("环境变量（每行 KEY=VALUE，可留空）")
        kv.setFixedHeight(ui_px(64))
        theme.style_widget(kv,
            "QPlainTextEdit { background:@sheet; border:1px solid @border_strong; border-radius:10px;"
            " padding:8px 10px; color:@ink; font-size:13px; }")
        dialog.add_body(kv)

        if editing:
            kind.setCurrentIndex(0 if config.type == "stdio" else 1)
            pairs = prefill.get("env") or prefill.get("headers") or {}
            kv.setPlainText("\n".join(f"{key}={value}" for key, value in pairs.items()))

        def kind_changed(index):
            http = kind.itemData(index) == "http"
            endpoint.editor.setPlaceholderText(
                "远程地址，如：https://example.com/mcp" if http
                else "启动命令，如：npx -y some-mcp-server")
            kv.setPlaceholderText("请求头（每行 KEY=VALUE，可留空）" if http
                                  else "环境变量（每行 KEY=VALUE，可留空）")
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
            # 说明从隐藏变可见会多出一行：不收一次尺寸，字会被底边裁掉。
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
        dialog.exec()
        return dialog
