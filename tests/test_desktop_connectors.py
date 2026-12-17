"""连接器：项目级 MCP 服务的就地管理（面板、开关、配置窗、持久化）。

三组口径：
* 配置层——`enabled` 的读写、分层写入、停用项不进入连接路径；
* 视图模型——停用项仍然列出来，状态与色调对得上；
* 界面层——面板行尾开关与点行编辑是两个命中区，配置窗校验失败停在原地。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from codepulse.config import (MCPServerConfig, load_mcp_servers, mcp_server_names,
                              remove_mcp_server, set_mcp_server_enabled, upsert_mcp_server)
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat.desktop_connectors import (ConnectorEditorDialog,
                                                       connector_entries)
from codepulse.desktop.settings.desktop_mcp import (mcp_definition_from_config,
                                                    mcp_definition_from_form,
                                                    mcp_server_rows, mcp_transport_summary)
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.glass.controls import CONNECTOR_SWITCH_HEIGHT, ConnectorPanel, ConnectorRow
from codepulse.mcp.trust import server_fingerprint


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def read_servers(path):
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("mcp_servers", {})


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


# ── 配置层 ────────────────────────────────────────────────────────

def test_disabled_server_is_skipped_by_default(project, tmp_path):
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {
        "live": {"type": "stdio", "command": "run-me"},
        "resting": {"type": "stdio", "command": "not-now", "enabled": False},
    }})
    user = tmp_path / "user.yaml"

    live = load_mcp_servers(project, user_config=user)
    assert [config.name for config in live] == ["live"]

    every = load_mcp_servers(project, user_config=user, include_disabled=True)
    assert {config.name: config.enabled for config in every} == {"live": True, "resting": False}


@pytest.mark.parametrize("raw,enabled", [(False, False), ("no", False), ("off", False),
                                         (0, False), (True, True), ("yes", True), (None, True)])
def test_enabled_flag_tolerates_handwritten_values(project, tmp_path, raw, enabled):
    """手写 YAML 里 enabled 可能写成 no/off/0：读不懂的一律按启用处理。"""
    definition = {"type": "stdio", "command": "x"}
    if raw is not None:
        definition["enabled"] = raw
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {"x": definition}})
    configs = load_mcp_servers(project, user_config=tmp_path / "user.yaml",
                               include_disabled=True)
    assert configs[0].enabled is enabled


def test_set_enabled_round_trip_keeps_the_rest_of_the_entry(project):
    path = project / ".codepulse.yaml"
    write_yaml(path, {"mcp_servers": {"svc": {
        "type": "stdio", "command": "node", "args": ["server.js"],
        "env": {"TOKEN": "abc"}}}})

    assert set_mcp_server_enabled(project, "svc", False) is True
    stored = read_servers(path)["svc"]
    assert stored["enabled"] is False
    assert stored["command"] == "node" and stored["args"] == ["server.js"]
    assert stored["env"] == {"TOKEN": "abc"}
    assert load_mcp_servers(project, user_config=project / "absent.yaml") == []

    assert set_mcp_server_enabled(project, "svc", True) is True
    # 启用把键摘掉：配置里不留一地的 enabled: true。
    assert "enabled" not in read_servers(path)["svc"]
    assert [config.name for config in load_mcp_servers(
        project, user_config=project / "absent.yaml")] == ["svc"]


def test_set_enabled_reports_when_the_entry_is_gone(project):
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {}})
    assert set_mcp_server_enabled(project, "ghost", False) is False
    broken = project / "broken"
    broken.mkdir()
    (broken / ".codepulse.yaml").write_text("mcp_servers: [oops\n", encoding="utf-8")
    assert set_mcp_server_enabled(broken, "any", False) is False


def test_toggle_does_not_change_the_trust_fingerprint(project):
    """关掉再打开不该让用户重新确认一次来源。"""
    enabled = MCPServerConfig("svc", "stdio", command="node", args=("server.js",))
    disabled = MCPServerConfig("svc", "stdio", command="node", args=("server.js",),
                               enabled=False)
    assert server_fingerprint(enabled) == server_fingerprint(disabled)


def test_upsert_writes_the_layer_it_is_told_to(project, tmp_path):
    user = tmp_path / "user.yaml"
    upsert_mcp_server(project, "global", {"type": "http", "url": "https://example.invalid/mcp"},
                      user_config=user, layer="user")
    assert read_servers(user)["global"]["url"] == "https://example.invalid/mcp"
    assert not (project / ".codepulse.yaml").exists()


def test_upsert_drops_redundant_enabled_true(project):
    upsert_mcp_server(project, "svc", {"type": "stdio", "command": "node", "enabled": True})
    assert "enabled" not in read_servers(project / ".codepulse.yaml")["svc"]


def test_upsert_rejects_a_non_boolean_enabled(project):
    with pytest.raises(ValueError, match="enabled"):
        upsert_mcp_server(project, "svc", {"type": "stdio", "command": "node",
                                           "enabled": "maybe"})


def test_disabled_names_still_occupy_the_name(project, tmp_path):
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {
        "resting": {"type": "stdio", "command": "x", "enabled": False}}})
    assert "resting" in mcp_server_names(project, user_config=tmp_path / "user.yaml")
    # 停用条目也能按层移除，不然它就永久占着这个名字。
    assert remove_mcp_server(project, "resting") is True


# ── 视图模型 ──────────────────────────────────────────────────────

def test_rows_list_disabled_servers_with_a_muted_status(project, tmp_path):
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {
        "web": {"type": "http", "url": "https://example.invalid/mcp", "enabled": False}}})
    rows = mcp_server_rows(project, user_config=tmp_path / "user.yaml")
    assert len(rows) == 1
    assert rows[0]["enabled"] is False
    assert rows[0]["tone"] == "muted"
    assert "已停用" in rows[0]["status"]
    assert mcp_transport_summary(rows[0]["config"]) == "http · https://example.invalid/mcp"


def test_connector_entries_expose_command_and_state(project, tmp_path):
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {
        "echo": {"type": "stdio", "command": "echo-server", "args": ["--x"]}}})
    rows = mcp_server_rows(project, user_config=tmp_path / "user.yaml")
    entries = connector_entries(rows)
    assert entries[0]["name"] == "echo"
    assert entries[0]["detail"] == "stdio · echo-server --x"
    assert entries[0]["enabled"] is True
    assert entries[0]["origin"] == "project"


def test_editing_round_trips_a_command_with_a_spaced_argument():
    """带空格的参数在「回填 → 再解析」之间不能被拆成两个。"""
    config = MCPServerConfig("svc", "stdio", command="python",
                             args=("-m", "some dir/server.py"))
    prefill = mcp_definition_from_config(config)
    definition = mcp_definition_from_form("stdio", prefill["endpoint"], "")
    assert definition["command"] == "python"
    assert definition["args"] == ["-m", "some dir/server.py"]


# ── 面板 ──────────────────────────────────────────────────────────

def make_panel(qapp, entries):
    panel = ConnectorPanel(None, entries, 420, heading="连接器")
    panel.show()
    QApplication.processEvents()
    return panel


def entry(name, *, enabled=True, status="已信任"):
    return {"name": name, "detail": f"stdio · {name}", "status": status,
            "enabled": enabled, "tone": "muted", "origin": "project",
            "on_toggle": None, "on_edit": None}


def test_panel_fit_keeps_a_whole_row_and_a_usable_floor(qapp):
    """按 `min_card_height` 压到底：卡片不超过下界，列表还剩整行可看。

    宿主按"那一行到屏幕底边"给预算，下界就是它跟下方剩余取大的那个数——
    下界本身给错，卡片要么被压成一条标题，要么又长回设计上限冲出屏幕。
    """
    panel = make_panel(qapp, [entry(f"svc-{index}") for index in range(14)])

    floor = panel.min_card_height()
    assert floor > panel.rows[0].height()
    panel.fit_to_height(floor)
    assert panel.height() <= floor
    assert panel.scroll.height() >= panel.rows[0].height()
    assert panel.scroll.height() < panel._design_list_cap
    panel.close()
    QApplication.processEvents()


def test_panel_row_splits_toggle_and_edit(qapp):
    """行尾开关只管启用/停用，点行其它位置进配置——两个命中区不能串。"""
    toggles, edits = [], []
    entries = [dict(entry("alpha"), on_toggle=toggles.append, on_edit=edits.append)]
    panel = make_panel(qapp, entries)
    row = panel.rows[0]
    assert isinstance(row, ConnectorRow)

    switch = row._switch_rect()
    QTest.mouseClick(row, Qt.MouseButton.LeftButton,
                     pos=QPoint(int(switch.center().x()), int(switch.center().y())))
    assert toggles == [row] and edits == []

    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(30, row.height() // 2))
    assert edits == [row] and toggles == [row]
    panel.close()


def _pixel_at(row, point):
    """取行上一枚像素（考虑 dpr）：外观断言不该假设 1.0 缩放。"""
    image = row.grab().toImage()
    scale = image.width() / max(1, row.width())
    return image.pixelColor(round(point.x() * scale), round(point.y() * scale))


def _same_color(actual, expected) -> bool:
    return (abs(actual.red() - expected.red()) <= 8
            and abs(actual.green() - expected.green()) <= 8
            and abs(actual.blue() - expected.blue()) <= 8)


def test_switch_face_is_green_when_on_and_grey_when_off(qapp):
    """开关外观：开=绿轨白钮（钮在右），关=灰轨白钮（钮在左），尺寸一致。"""
    from codepulse.desktop.theme import desktop_theme as theme

    panel = make_panel(qapp, [entry("alpha"), entry("beta", enabled=False, status="")])
    on_row, off_row = panel.connector_rows()
    on_rect, off_rect = on_row._switch_rect(), off_row._switch_rect()
    assert on_rect.size() == off_rect.size()
    assert on_rect.height() == pytest.approx(ui_px(CONNECTOR_SWITCH_HEIGHT), abs=0.6)
    assert on_row.state_text() == "已启用" and off_row.state_text() == "已停用"

    middle = lambda rect: rect.center().y()
    # 开启：左半边是绿轨，右半边是白钮（钮贴右）。
    assert _same_color(_pixel_at(on_row, QPointF(on_rect.left() + 3, middle(on_rect))),
                       theme.token_color("switch_on"))
    assert _same_color(_pixel_at(on_row, QPointF(on_rect.right() - 6, middle(on_rect))),
                       theme.token_color("switch_knob"))
    # 关闭：钮贴左，右边露出灰轨。
    assert _same_color(_pixel_at(off_row, QPointF(off_rect.left() + 6, middle(off_rect))),
                       theme.token_color("switch_knob"))
    assert _same_color(_pixel_at(off_row, QPointF(off_rect.right() - 3, middle(off_rect))),
                       theme.token_color("switch_off"))
    panel.close()


def test_switch_face_tracks_the_state_after_a_toggle(qapp):
    """翻状态只换脸：轨道变绿、钮挪到右边，行尺寸与命中区都不动。"""
    from codepulse.desktop.theme import desktop_theme as theme

    panel = make_panel(qapp, [entry("alpha", enabled=False, status="")])
    row = panel.connector_rows()[0]
    before = row._switch_rect()
    panel.set_enabled("alpha", True, status="已启用 · 下一条消息生效")
    after = row._switch_rect()
    assert after == before

    middle = after.center().y()
    assert _same_color(_pixel_at(row, QPointF(after.left() + 3, middle)),
                       theme.token_color("switch_on"))
    assert _same_color(_pixel_at(row, QPointF(after.right() - 6, middle)),
                       theme.token_color("switch_knob"))
    panel.close()


def test_panel_heading_and_search_follow_state(qapp):
    entries = [entry("alpha"), entry("beta", enabled=False, status="已停用 · 不参与连接")]
    panel = make_panel(qapp, entries)
    assert "1/2 个已启用" in panel.heading.text()

    panel.search.setText("bet")
    QApplication.processEvents()
    visible = [row for row in panel.rows if not row.isHidden()]
    assert [row.name for row in visible] == ["beta"]

    panel.set_enabled("beta", True, status="已启用 · 下一条消息生效")
    assert "2/2 个已启用" in panel.heading.text()
    assert panel.rows[1].state_text() == "已启用"
    assert "\n" not in panel.rows[1].toolTip()
    assert "点右侧开关" not in panel.rows[1].toolTip()
    assert panel.rows[1].toolTip() == "已启用 · 下一条消息生效"
    panel.close()


def test_panel_empty_state_still_offers_the_add_action(qapp):
    added = []
    panel = ConnectorPanel(None, [], 420, heading="连接器", add=lambda: added.append(True),
                           empty_hint="外部 MCP 工具服务能给 Agent 补上网页抓取。")
    assert not panel.connector_rows()
    assert not panel.rows
    assert panel.scroll.isHidden()
    assert panel.heading.text() == "连接器"
    panel.actions[0].click()
    assert added == [True]
    panel.close()
    QApplication.processEvents()


# ── 配置窗 ────────────────────────────────────────────────────────

def test_editor_rejects_a_missing_name_and_then_submits(qapp, tmp_path):
    from codepulse.glass.form import FormDialog, FormField

    # 模态 exec 在离屏栈上会挂死；这里只验字段与校验，让 exec 直接返回。
    original_exec = FormDialog.exec
    FormDialog.exec = lambda self: 0
    try:
        submitted = []
        dialog = ConnectorEditorDialog.open(
            None, name="", config=None, origin="project",
            storage=tmp_path / ".codepulse.yaml",
            on_submit=lambda name, definition: submitted.append((name, definition)) or None)
        from codepulse.desktop.theme.desktop_ui import AnimatedComboBox

        name_field = dialog.findChild(FormField, "connectorNameField")
        kind = dialog.findChild(AnimatedComboBox, "connectorKind")
        endpoint = dialog.findChild(FormField, "connectorEndpoint")
        error = dialog.findChild(QLabel, "connectorError")
        save = dialog.findChild(QPushButton, "formPrimary")

        assert dialog.hint_label is None
        assert not any(".codepulse" in lbl.text() for lbl in dialog.findChildren(QLabel))
        assert kind is not None and kind.height() == name_field.height()
        assert "::drop-down" in kind.styleSheet()

        save.click()
        assert submitted == []
        assert not error.isHidden() and "名称" in error.text()

        name_field.editor.setText("echo")
        endpoint.editor.setText("npx -y some-mcp-server")
        save.click()
        assert submitted == [("echo", {"type": "stdio", "command": "npx",
                                       "args": ["-y", "some-mcp-server"], "enabled": True})]
    finally:
        FormDialog.exec = original_exec


def test_editor_preserves_the_disabled_state_of_an_edited_server(qapp, tmp_path):
    from codepulse.glass.form import FormDialog, FormField

    original_exec = FormDialog.exec
    FormDialog.exec = lambda self: 0
    try:
        config = MCPServerConfig("web", "http", url="https://old.invalid/mcp", enabled=False)
        submitted = []
        dialog = ConnectorEditorDialog.open(
            None, name="web", config=config, origin="project",
            on_submit=lambda name, definition: submitted.append(definition) or None)
        dialog.findChild(FormField, "connectorEndpoint").editor.setText("https://new.invalid/mcp")
        dialog.findChild(QPushButton, "formPrimary").click()
        assert submitted[0]["url"] == "https://new.invalid/mcp"
        # 改地址不该顺手把停用的服务重新连上。
        assert submitted[0]["enabled"] is False
    finally:
        FormDialog.exec = original_exec


def test_editor_removal_needs_a_second_click(qapp):
    """移除是不可逆动作：第一击只改文案，再击一次才调回调。"""
    from codepulse.glass.form import FormDialog

    original_exec = FormDialog.exec
    FormDialog.exec = lambda self: 0
    try:
        removed = []
        config = MCPServerConfig("svc", "stdio", command="node")
        dialog = ConnectorEditorDialog.open(
            None, name="svc", config=config, origin="project",
            on_remove=lambda name: removed.append(name) or None)
        button = dialog.findChild(QPushButton, "connectorRemove")
        button.click()
        assert removed == [] and button.text() == "确认移除"
        button.click()
        assert removed == ["svc"]
    finally:
        FormDialog.exec = original_exec


# ── 窗口集成 ──────────────────────────────────────────────────────

@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="m")]))
    project = tmp_path / "proj"
    project.mkdir()
    write_yaml(project / ".codepulse.yaml", {"mcp_servers": {
        "echo": {"type": "stdio", "command": "echo-server"},
    }})
    w = desktop_glass.SilverDesktopApp(project)
    w.user_config_path = tmp_path / "global.yaml"
    w.mcp_trust_path = tmp_path / "trust.yaml"
    w.show()
    QTest.qWait(50)
    yield w
    w.close()
    QApplication.processEvents()


def test_connector_entry_opens_the_panel_instead_of_settings(window, monkeypatch):
    opened = []
    monkeypatch.setattr(window, "open_settings", lambda page=None: opened.append(page))

    window._open_connector_settings()
    QApplication.processEvents()

    panel = window._add_panel
    assert isinstance(panel, ConnectorPanel)
    assert opened == []
    assert [row.name for row in panel.connector_rows()] == ["echo"]
    panel.close()
    QApplication.processEvents()


def test_toggle_writes_the_project_config_and_updates_the_panel(window):
    window._open_connector_settings()
    QApplication.processEvents()
    panel = window._add_panel
    row = panel.connector_rows()[0]

    window._toggle_connector(row)
    QApplication.processEvents()

    stored = read_servers(window.project / ".codepulse.yaml")["echo"]
    assert stored["enabled"] is False
    assert panel.connector_rows()[0].enabled is False
    assert "下一条消息生效" in window.status.text()

    window._toggle_connector(panel.connector_rows()[0])
    assert "enabled" not in read_servers(window.project / ".codepulse.yaml")["echo"]
    assert panel.connector_rows()[0].enabled is True
    panel.close()
    QApplication.processEvents()


def test_toggle_failure_keeps_the_switch_and_says_why(window):
    window._open_connector_settings()
    QApplication.processEvents()
    panel = window._add_panel
    row = panel.connector_rows()[0]
    # 配置文件在面板打开后被外部改坏：写不进去，开关不能假装成功。
    (window.project / ".codepulse.yaml").write_text("mcp_servers: [oops\n", encoding="utf-8")

    window._toggle_connector(row)
    QApplication.processEvents()

    assert row.enabled is True
    assert "失败" in window.status.text()
    panel.close()
    QApplication.processEvents()


def test_added_connector_is_trusted_immediately(window):
    """用户亲手填的启动命令等于确认过来源，别再弹一次确认框。"""
    from codepulse.config import load_mcp_servers as load
    from codepulse.mcp.trust import is_trusted, load_trust

    window._remember_connector_trust("echo")

    trust = load_trust(window.mcp_trust_path)
    config = next(item for item in load(window.project,
                                        user_config=window.user_config_path,
                                        include_disabled=True) if item.name == "echo")
    assert is_trusted(trust, str(window.project.resolve()), "echo", server_fingerprint(config))


def test_add_connector_writes_to_global_user_config(window):
    """连接器面板新增的 MCP 默认写入用户级全局配置，切换任何项目空间都能生效。"""
    from codepulse.glass.form import FormDialog, FormField

    original_exec = FormDialog.exec
    opened = {}

    def capture_exec(self):
        opened["dialog"] = self
        self.findChild(FormField, "connectorNameField").editor.setText("figma")
        self.findChild(FormField, "connectorEndpoint").editor.setText("npx -y figma-developer-mcp")
        self.findChild(QPushButton, "formPrimary").click()
        return 0

    FormDialog.exec = capture_exec
    try:
        window._add_connector()
    finally:
        FormDialog.exec = original_exec

    assert "figma" in read_servers(window.user_config_path)
    assert "figma" not in read_servers(window.project / ".codepulse.yaml")
