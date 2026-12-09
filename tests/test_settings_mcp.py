"""工具页 MCP 区：按来源分组、状态徽标、行内详情、信任/移除/添加表单。

对应《WorkBuddy-工具设置-展示整理方案》在 CodePulse 的落地：
- 数据视图模型（mcp_server_rows）是纯函数，直接单测；
- 控件测试沿用项目约定：窗口 fixture + findChild 按 objectName 查找。
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QLabel, QLineEdit, QListWidget, QPushButton,
                               QScrollArea, QWidget)

from codepulse.desktop import desktop_glass
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.settings.desktop_mcp import mcp_server_rows
from codepulse.desktop.settings.desktop_mcp_settings import McpServerRow, _definition_from_form, _parse_kv
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, StatusBadge


def write_project_servers(project, servers):
    path = project / ".codepulse.yaml"
    path.write_text(yaml.safe_dump({"mcp_servers": servers}, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return path


def project_servers(project):
    data = yaml.safe_load((project / ".codepulse.yaml").read_text(encoding="utf-8")) or {}
    return data.get("mcp_servers", {})


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="m")]))
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    # 项目层：一个 stdio 一个 http，均未信任。
    write_project_servers(project, {
        "echo": {"type": "stdio", "command": "echo-server"},
        "web": {"type": "http", "url": "https://example.invalid/mcp"},
    })
    # 用户层：跨项目共享的一个 http 服务。
    user = tmp_path / "global.yaml"
    user.write_text(yaml.safe_dump({"mcp_servers": {
        "shared": {"type": "http", "url": "https://user.invalid/mcp"}}}), encoding="utf-8")
    w = desktop_glass.SilverDesktopApp(project)
    w.user_config_path = user
    w.mcp_trust_path = tmp_path / "trust.yaml"
    w.show()
    QTest.qWait(50)
    yield w
    w.close()
    QApplication.processEvents()


def settle():
    QApplication.processEvents()
    QTest.qWait(30)


def open_tools(window):
    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QListWidget, "settingsCategories").setCurrentRow(category_row("mcp"))
    settle()
    return page


def mcp_row(page, name):
    return next(row for row in page.findChildren(McpServerRow) if row.data["name"] == name)


def reveal(page, widget):
    """工具页很长，MCP 区在页面底部：点击前先把目标滚进视口。

    QTest 按目标的全局坐标经窗口投递，目标在视口外时事件会落到
    视口处的其它控件上——这正是行点击时灵时不灵的原因。
    """
    parent = widget.parentWidget()
    while parent is not None and not isinstance(parent, QScrollArea):
        parent = parent.parentWidget()
    if parent is not None:
        parent.ensureWidgetVisible(widget, 0, 0)
        QApplication.processEvents()
        QTest.qWait(50)  # 等画布重布局落定，否则点击点还是滚动前的旧坐标
        QApplication.processEvents()


# ---------------------------------------------------------------- 纯逻辑层

def test_rows_split_by_origin_and_track_trust(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    write_project_servers(project, {"echo": {"type": "stdio", "command": "echo-server"}})
    user = tmp_path / "global.yaml"
    user.write_text(yaml.safe_dump({"mcp_servers": {
        "shared": {"type": "http", "url": "https://user.invalid/mcp"}}}), encoding="utf-8")
    trust = tmp_path / "trust.yaml"

    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["echo"]["origin"] == "project" and rows["echo"]["tone"] == "warning"
    assert rows["shared"]["origin"] == "user" and rows["shared"]["tone"] == "muted"
    assert rows["shared"]["storage"] == user
    assert rows["echo"]["storage"] == (project / ".codepulse.yaml").resolve()

    # 项目层覆盖用户级同名条目：同名时按项目级处理。
    write_project_servers(project, {"shared": {"type": "stdio", "command": "local-echo"}})
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["shared"]["origin"] == "project"

    # 信任后翻绿；实时连接失败摘要优先级最高，直接红。
    from codepulse.mcp.trust import remember_trust, server_fingerprint
    remember_trust(trust, str(project.resolve()), "shared", server_fingerprint(rows["shared"]["config"]))
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust)}
    assert rows["shared"]["tone"] == "positive"
    rows = {row["name"]: row for row in mcp_server_rows(project, user_config=user, trust_path=trust,
                                                        live={"shared": "连接失败 · 超时"})}
    assert rows["shared"]["tone"] == "danger" and "连接失败" in rows["shared"]["status"]


def test_bundled_servers_get_their_own_origin(monkeypatch, tmp_path):
    from codepulse.desktop.settings import desktop_mcp
    write_project_servers(tmp_path, {"weather": {"type": "stdio", "command": "python", "args": ["weather.py"]}})
    monkeypatch.setattr(desktop_mcp, "is_bundled_server",
                        lambda project, config: config.name == "weather")
    row = next(row for row in mcp_server_rows(tmp_path) if row["name"] == "weather")
    assert row["origin"] == "bundled" and row["tone"] == "muted"
    assert "无需确认" in row["status"]


def test_form_definition_parsing_matches_mcp_add_semantics():
    assert _parse_kv("A=1\n\nB = 2") == {"A": "1", "B": "2"}
    with pytest.raises(ValueError):
        _parse_kv("没有等号")
    definition = _definition_from_form("stdio", 'npx -y "some server"', "KEY=1")
    assert definition == {"type": "stdio", "command": "npx", "args": ["-y", "some server"],
                          "env": {"KEY": "1"}}
    assert _definition_from_form("http", "https://x.invalid/mcp", "Authorization=Bearer t") == {
        "type": "http", "url": "https://x.invalid/mcp", "headers": {"Authorization": "Bearer t"}}
    with pytest.raises(ValueError):
        _definition_from_form("stdio", "   ", "")


# ---------------------------------------------------------------- 控件层

def test_tools_page_groups_servers_by_origin_with_badges(window):
    page = open_tools(window)
    headings = [label.text() for label in page.findChildren(QLabel)
                if label.text().startswith("MCP 服务 ·")]
    assert "MCP 服务 · 项目级服务（2）" in headings
    assert "MCP 服务 · 用户级服务（1）" in headings

    badge = page.findChild(StatusBadge, "mcpBadge_echo")
    assert badge is not None and "待信任" in badge.text()
    assert page.findChild(StatusBadge, "mcpBadge_shared") is not None
    row = mcp_row(page, "echo")
    detail = page.findChild(QWidget, "mcpDetail_echo")
    assert not detail.isVisible()
    reveal(page, row)
    QTest.mouseClick(row, Qt.MouseButton.LeftButton)
    settle()
    assert detail.isVisible()
    assert detail.geometry().top() >= row.copy.geometry().bottom()
    assert detail.geometry().top() >= row.control.geometry().bottom()
    assert any("信任指纹" in label.text() for label in detail.findChildren(QLabel))
    assert not any("存储 mcp_servers" in label.text() for label in detail.findChildren(QLabel))
    # 徽标是行右侧控件，行走 SettingRow 通道参与搜索过滤。
    assert isinstance(row, SettingRow)


def test_trust_button_flips_badge_and_persists_trust(window):
    page = open_tools(window)
    button = page.findChild(QPushButton, "mcpTrust_echo")
    assert button is not None
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    settle()
    assert "已信任" in page.findChild(StatusBadge, "mcpBadge_echo").text()
    # 信任按钮随刷新消失（已信任无需再信任）
    assert page.findChild(QPushButton, "mcpTrust_echo") is None
    from codepulse.mcp.trust import load_trust
    trust = load_trust(window.mcp_trust_path)
    assert any("echo" in entries for entries in trust.values())


def test_refresh_preserves_expanded_server_row_state(window):
    """启用/停用或信任触发整块刷新后，原本展开看详情的条目不能莫名塌缩。"""
    page = open_tools(window)
    row = mcp_row(page, "echo")
    row.set_expanded(True)
    assert page.findChild(QWidget, "mcpDetail_echo").isVisible()
    QTest.mouseClick(page.findChild(QPushButton, "mcpToggle_echo"), Qt.MouseButton.LeftButton)
    settle()
    assert page.findChild(QWidget, "mcpDetail_echo").isVisible()


def test_remove_needs_double_confirm_and_updates_project_yaml(window):
    page = open_tools(window)
    button = page.findChild(QPushButton, "mcpRemove_web")
    assert button is not None
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    settle()
    assert button.text() == "确认移除"  # 第一击只确认，不落盘
    assert "web" in project_servers(window.project)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    settle()
    assert "web" not in project_servers(window.project)
    QTest.qWait(20)
    QApplication.processEvents()
    assert page.findChild(QPushButton, "mcpRemove_web") is None
    # 移除只动项目层：echo 还在
    assert "echo" in project_servers(window.project)


def test_user_layer_removal_targets_user_config(window):
    page = open_tools(window)
    button = page.findChild(QPushButton, "mcpRemove_shared")
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    settle()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    settle()
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert "shared" not in user_servers
    assert "shared" not in project_servers(window.project)


def test_add_form_writes_user_global_layer(window):
    page = open_tools(window)
    form = page.findChild(QWidget, "mcpAddForm")
    assert form is not None and not form.isVisible()
    QTest.mouseClick(page.findChild(QPushButton, "mcpAddToggle"), Qt.MouseButton.LeftButton)
    settle()
    assert form.isVisible()

    page.findChild(QLineEdit, "mcpAddName").setText("weather2")
    page.findChild(QLineEdit, "mcpAddEndpoint").setText("npx -y weather-mcp")
    QTest.mouseClick(page.findChild(QPushButton, "mcpAddSave"), Qt.MouseButton.LeftButton)
    settle()
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert user_servers["weather2"] == {"type": "stdio", "command": "npx", "args": ["-y", "weather-mcp"]}
    assert "weather2" not in project_servers(window.project)
    # 用户级全局服务跨所有项目空间生效，无需项目级信任弹窗
    assert "全局可用" in page.findChild(StatusBadge, "mcpBadge_weather2").text()

    # 重复名在写入前被拦下
    QTest.mouseClick(page.findChild(QPushButton, "mcpAddToggle"), Qt.MouseButton.LeftButton)
    settle()
    page.findChild(QLineEdit, "mcpAddName").setText("echo")
    QTest.mouseClick(page.findChild(QPushButton, "mcpAddSave"), Qt.MouseButton.LeftButton)
    settle()
    error = page.findChild(QLabel, "mcpAddError")
    assert error.isVisible() and "已在配置中" in error.text()
    assert set(project_servers(window.project)) == {"echo", "web"}
    assert set(yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]) == {"shared", "weather2"}


def test_search_reaches_server_names_without_breaking_builtin_counts(window):
    page = window._open_settings_now() or window._settings_dialog
    search = page.findChild(QLineEdit, "settingsSearch")
    search.setText("echo")  # 服务名在未访问工具页时也能触发物化
    settle()
    visible = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert any(isinstance(row, McpServerRow) and row.data["name"] == "echo" for row in visible)
    search.setText("run")
    settle()
    visible = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert len(visible) == 1 and visible[0].control.objectName() == "settingsTool_run"
    search.setText("definitely-nothing-matches")
    settle()
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))


def test_empty_mcp_card_can_add_a_service_and_returns_after_removing_the_last_one(window):
    write_project_servers(window.project, {})
    window.user_config_path.write_text("mcp_servers: {}\n", encoding="utf-8")
    page = open_tools(window)
    section = window._settings_builder._mcp_tools_section
    assert len(section._frames) == 1
    assert not page.findChildren(McpServerRow)
    toggle = page.findChild(QPushButton, "mcpAddToggle")
    assert toggle.isVisible() and toggle.text() == "添加服务"
    assert section._frames[0].isAncestorOf(toggle)
    assert section._frames[0].isAncestorOf(section.add_form)
    search = page.findChild(QLineEdit, "settingsSearch")
    search.setText("mcp")
    settle()
    assert toggle.isVisible()
    search.clear()
    reveal(page, toggle)
    toggle.click()
    settle()
    assert section.add_form.isVisible() and toggle.text() == "收起"
    form = section.add_form
    assert form.parentWidget().rect().contains(form.geometry())
    fields = (form.name, form.kind, form.endpoint, form.kv, form.save)
    for earlier, later in zip(fields, fields[1:]):
        assert earlier.geometry().bottom() < later.geometry().top()
    section.add_form.name.setText("first")
    section.add_form.endpoint.setText("example-server")
    section.add_form.save.click()
    settle()
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert "first" in user_servers
    assert mcp_row(page, "first").isVisible()
    assert not any(label.text() == "尚未添加服务" for label in page.findChildren(QLabel))
    remove = page.findChild(QPushButton, "mcpRemove_first")
    remove.click()
    remove.click()
    settle()
    user_servers = yaml.safe_load(window.user_config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert not user_servers
    assert not project_servers(window.project)
    assert len(section._frames) == 1
    assert page.findChild(QPushButton, "mcpAddToggle").isVisible()
    assert any(label.text() == "尚未添加服务" for label in page.findChildren(QLabel))


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('width', [940, 1400])
def test_mcp_form_resizes_its_card_and_pushes_following_cards_down(window, mode, width):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    window.resize(width, 900)
    open_tools(window)
    mcp = window._settings_builder._mcp_tools_section

    def check_layout():
        settle()
        form = mcp.add_form
        card = form.parentWidget()
        if form.isVisible():
            assert card.rect().contains(form.geometry())
            assert form.height() >= form.minimumSizeHint().height()
            fields = [form.name, form.kind, form.endpoint, form.kv]
            if form.error.isVisible():
                fields.append(form.error)
            fields.append(form.save)
            assert all(first.geometry().bottom() < second.geometry().top()
                       for first, second in zip(fields, fields[1:]))
        return card.height()

    closed_height = check_layout()
    for _ in range(3):
        mcp.add_toggle.click()
        height = check_layout()
        assert height > closed_height
        mcp.add_form._fail('请先填写服务名称')
        error_height = check_layout()
        assert error_height > height
        mcp.add_toggle.click()
        assert check_layout() == closed_height
        mcp.refresh()
        assert check_layout() == closed_height


def test_mcp_test_connection_button_updates_badge_and_detail(window, monkeypatch):
    from codepulse.desktop.settings import desktop_mcp_settings

    async def fake_probe(config, cwd):
        if config.name == "echo":
            return True, "已连接 · 2 个工具", "echo 连接成功，提供 2 个工具：a、b"
        return False, "连接失败 · bad gateway", "web 连接失败：bad gateway"

    monkeypatch.setattr(desktop_mcp_settings, "probe_mcp_server", fake_probe)
    page = open_tools(window)
    row = mcp_row(page, "echo")
    row.set_expanded(True)
    test_btn = page.findChild(QPushButton, "mcpTest_echo")
    assert test_btn is not None and not test_btn.isEnabled()
    trust_btn = page.findChild(QPushButton, "mcpTrust_echo")
    assert trust_btn is not None
    reveal(page, trust_btn)
    QTest.mouseClick(trust_btn, Qt.MouseButton.LeftButton)
    settle()
    row = mcp_row(page, "echo")
    row.set_expanded(True)
    test_btn = page.findChild(QPushButton, "mcpTest_echo")
    assert test_btn is not None and test_btn.isEnabled()
    reveal(page, test_btn)
    QTest.mouseClick(test_btn, Qt.MouseButton.LeftButton)

    for _ in range(40):
        QApplication.processEvents()
        probe_label = page.findChild(QLabel, "mcpProbe_echo")
        if probe_label is not None and probe_label.isVisible() and "连接成功" in probe_label.text():
            break
        QTest.qWait(20)

    probe_label = page.findChild(QLabel, "mcpProbe_echo")
    assert probe_label is not None and "提供 2 个工具" in probe_label.text()
    assert "已连接 · 2 个工具" in page.findChild(StatusBadge, "mcpBadge_echo").text()
    assert dict(window.mcp_summary)["echo"] == "已连接 · 2 个工具"

    # 若服务在后台探测返回前被停用或移除，过期探测结果不得写回 mcp_summary。
    section = window._settings_builder._mcp_tools_section
    QTest.mouseClick(page.findChild(QPushButton, "mcpToggle_echo"), Qt.MouseButton.LeftButton)
    settle()
    assert "echo" not in dict(window.mcp_summary)
    section._on_probe_finished("echo", False, "连接失败 · stale", "stale failure")
    assert "echo" not in dict(window.mcp_summary)


def test_many_mcp_servers_default_to_compact_single_line_and_clean_filter(window):
    """多条 MCP 服务时默认聚焦已启用并折起超额项，且长路径保持单行不折行。"""
    long_cmd = r"C:\Users\admin\Desktop\CodePulse\.venv\Scripts\uvx.exe"
    write_project_servers(window.project, {})
    window.user_config_path.write_text(
        yaml.safe_dump({
            "mcp_servers": {
                "svc1": {"type": "stdio", "command": long_cmd, "args": ["--from", "pkg-one"]},
                "svc2": {"type": "stdio", "command": "npx", "args": ["-y", "pkg-two"]},
                "svc3": {"type": "stdio", "command": "npx", "args": ["-y", "pkg-three"]},
                "svc4": {"type": "stdio", "command": "npx", "args": ["-y", "pkg-four"]},
                "svc5": {"type": "stdio", "command": "npx", "args": ["-y", "pkg-five"]},
                "svc_off": {"type": "http", "url": "https://example.invalid/mcp", "enabled": False},
            }
        }),
        encoding="utf-8",
    )
    page = open_tools(window)
    section = window._settings_builder._mcp_tools_section
    assert section._filter_mode == "enabled"
    # 默认仅展示前 4 项已启用服务，第 5 项与已停用项收起
    assert mcp_row(page, "svc1").isVisible()
    assert not mcp_row(page, "svc5").isVisible()
    assert not mcp_row(page, "svc_off").isVisible()
    more_btn = page.findChild(QPushButton, "mcpExpandMore")
    assert more_btn is not None and more_btn.isVisible()
    # 长 Windows 路径在列表摘要中被精简为单行（不含多行换行或前缀盘符）
    labels = [lbl.text() for lbl in mcp_row(page, "svc1").findChildren(QLabel)]
    assert "STDIO" in labels
    assert any("uvx.exe" in text and "\n" not in text for text in labels)
    more_btn.click()
    settle()
    assert mcp_row(page, "svc5").isVisible()
    all_tab = next(b for b in page.findChildren(QPushButton, "mcpFilterTab") if b.text().startswith("全部"))
    all_tab.click()
    settle()
    assert mcp_row(page, "svc_off").isVisible()
