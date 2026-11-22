"""桌面端偏好是**应用级**的：新建 / 切换会话只该动会话本身。

用户报的问题：切到另一个项目里的会话时，模型（provider_index）、权限模式、
能力模式、最大轮数、工具开关、主题会一起被那个项目的 `.codepulse/settings.yaml`
覆盖——"只是换了个会话，别的设置全变了"。

口径：`Preferences` 描述"用户怎么用这个应用"，存 QSettings（应用级），和壁纸、
窗口几何同级；项目目录里只留会话、记忆、hook、skill 这些**项目数据**。
"""
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels as panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.preferences import (
    APPEARANCE_FIELDS,
    PREFERENCE_FIELDS,
    Preferences,
    save_preferences,
)
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def _write_settings(project: Path, **values):
    path = project / ".codepulse" / "settings.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": 3, **values}, sort_keys=False), encoding="utf-8")


# 目标项目故意写一份"和当前完全不同"的设置：换会话不该被它带跑。
OTHER_PROJECT_SETTINGS = dict(
    theme="system", provider_index=0, permission_mode="default",
    capability_mode="balanced", max_iterations=25,
    enabled_tools=["read", "read_image", "write", "edit", "run", "find", "search"],
    glass_opacity=40, chat_font_family="Noto Sans SC", show_usage=True,
)


@pytest.fixture
def two_projects(qapp, monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setattr(
        desktop_glass, "load",
        lambda _path: SimpleNamespace(providers=[
            SimpleNamespace(name="local", model="m1"),
            SimpleNamespace(name="other", model="m2"),
        ]),
    )
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    _write_settings(proj_a, theme="dark", glass_opacity=30,
                    chat_font_family="Resource Han Rounded CN",
                    enabled_tools=["read", "edit"])
    _write_settings(proj_b, **OTHER_PROJECT_SETTINGS)

    for proj, sid in ((proj_a, "alpha"), (proj_b, "beta")):
        # 会话记录按客户端分域：这些档案要给桌面端窗口看，必须写进桌面端的作用域。
        session_store.set_client(session_store.CLIENT_DESKTOP)
        conv = Conversation()
        conv.add_user("问题")
        conv.add_assistant("回答")
        save_session(str(proj), sid, conv, title=f"会话 {sid}")

    client = desktop_glass.SilverDesktopApp(proj_a)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    client.project_registry.add(proj_b)
    client.project_registry.touch_activity(proj_a, "alpha")
    client.project_registry.touch_activity(proj_b, "beta")
    client._refresh_projects()
    client._refresh_sessions()
    qapp.processEvents()

    # 先真的打开一个会话，让对话区里有历史——否则"新建会话只清空对话"这条
    # 断言在空对话上恒真，测不出东西。
    _switch_to(client, proj_a, "alpha")
    qapp.processEvents()

    # 用户显式调过的偏好：全都是"不该被换会话带走"的。
    client._apply_settings(replace(
        client.preferences, theme="dark", provider_index=1,
        permission_mode="bypassPermissions", capability_mode="thorough",
        max_iterations=42, enabled_tools=("read", "run"),
    ))
    qapp.processEvents()

    yield client, proj_a, proj_b

    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _switch_to(client, project, session_id):
    client._set_project(project, opened=True)
    client._refresh_sessions()
    for row in range(client.sessions_box.count()):
        item = client.sessions_box.item(row)
        if item.data(Qt.ItemDataRole.UserRole) == session_id:
            client._open_selected_session(item)
            break
    QApplication.processEvents()


def test_every_preference_field_survives_a_session_switch(two_projects, qapp):
    client, _proj_a, proj_b = two_projects
    before = {name: getattr(client.preferences, name) for name in PREFERENCE_FIELDS}

    _switch_to(client, proj_b, "beta")

    after = {name: getattr(client.preferences, name) for name in PREFERENCE_FIELDS}
    changed = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    assert not changed, f"换会话改动了这些设置：{changed}"


def test_the_runtime_mirrors_are_unchanged_too(two_projects, qapp):
    """窗口上的运行时镜像（下拉框 / 权限 / 工具集合）也得跟着不变。"""
    client, _proj_a, proj_b = two_projects
    before = (client.provider_index, client.permission_mode, client.capability_mode,
              client.max_iterations, sorted(client.enabled_tools))

    _switch_to(client, proj_b, "beta")

    after = (client.provider_index, client.permission_mode, client.capability_mode,
             client.max_iterations, sorted(client.enabled_tools))
    assert after == before, f"运行时参数被换会话改动了：{before} -> {after}"


def test_switching_keeps_the_theme_and_appearance(two_projects, qapp):
    client, _proj_a, proj_b = two_projects
    before = {name: getattr(client.preferences, name) for name in APPEARANCE_FIELDS}
    assert theme.is_dark()

    _switch_to(client, proj_b, "beta")

    after = {name: getattr(client.preferences, name) for name in APPEARANCE_FIELDS}
    assert after == before, f"外观被换会话改动了：{before} -> {after}"
    assert theme.is_dark()


def test_a_new_session_changes_nothing_but_the_conversation(two_projects, qapp):
    client, _proj_a, _proj_b = two_projects
    before = {name: getattr(client.preferences, name) for name in PREFERENCE_FIELDS}
    before_runtime = (client.provider_index, client.permission_mode, client.capability_mode,
                      client.max_iterations, sorted(client.enabled_tools))
    assert client.transcript.messages

    client.sidebar_navigation.new_chat()
    qapp.processEvents()

    assert client.transcript.messages == []
    assert client.session_id != "alpha"
    after = {name: getattr(client.preferences, name) for name in PREFERENCE_FIELDS}
    assert after == before, f"新建会话改动了设置：{after}"
    assert (client.provider_index, client.permission_mode, client.capability_mode,
            client.max_iterations, sorted(client.enabled_tools)) == before_runtime


def test_preferences_are_stored_app_level_not_per_project(two_projects, qapp):
    """应用级存储里得有这些键——项目文件只是同步写一份，读的时候以应用级为准。"""
    client, _proj_a, proj_b = two_projects
    settings = client._settings
    for name in PREFERENCE_FIELDS:
        assert settings.value("preferences/" + name, None) is not None, f"缺少 preferences/{name}"

    # 改一个偏好 → 目标项目的文件跟着同步，但读回来仍是用户设的值。
    client._apply_settings(replace(client.preferences, capability_mode="fast"))
    qapp.processEvents()
    assert settings.value("preferences/capability_mode") == "fast"
    _switch_to(client, proj_b, "beta")
    assert client.preferences.capability_mode == "fast"


def test_changing_the_model_dropdown_persists_without_error(two_projects, qapp):
    """回归：`_persist_preferences` 曾把 `appearance=` 传给已改签名的保存函数，
    用户点一下模型下拉框就 `TypeError`——而它只捕获 `OSError`，异常会直接冒到
    Qt 事件循环里。这里走真实的控件信号，而不是直接调私有方法。
    """
    client, _proj_a, _proj_b = two_projects
    assert client.provider_menu.count() >= 2
    assert client.provider_index == 1

    client.provider_menu.setCurrentIndex(0)
    qapp.processEvents()

    assert client.provider_index == 0, "下拉框信号没有走到 _provider_changed"
    assert int(client._settings.value("preferences/provider_index")) == 0


def test_preference_fields_cover_user_choices_and_exclude_runtime_policy():
    """用户偏好都需跨会话保存，内部执行策略不从偏好文件恢复。"""
    from dataclasses import fields

    runtime_fields = {"max_iterations", "auto_expand_artifacts"}
    assert set(PREFERENCE_FIELDS) == {f.name for f in fields(Preferences)} - runtime_fields
    assert len(PREFERENCE_FIELDS) == len(set(PREFERENCE_FIELDS))


# ── 首次迁移的边界：别拿"默认值"当用户意图 ──────────────────────────────
#
# 真实事故：应用级存储为空时会把"当前项目的偏好"当初始值写进去；而项目里没有
# `.codepulse/settings.yaml` 时 `load_preferences` 返回的是一整套默认值。于是一个
# 没有设置文件的临时项目（或刚建的空目录）在"首次迁移"时，把用户设好的深色主题 /
# 完全访问 / 工具开关整份抹成了默认 —— 界面看起来就是"主题变回之前的了"。

def _ini(tmp_path, name="app.ini"):
    return QSettings(str(tmp_path / name), QSettings.Format.IniFormat)


def test_a_settings_less_project_cannot_hijack_the_first_migration(tmp_path):
    """完整还原事故链路，也是最有价值的一条。

    先读一个**没有** `.codepulse/settings.yaml` 的项目（应用级存储此刻还是空的），
    再读真正有设置文件的项目——后者必须赢。修复前，第一步会把一整套默认值写成
    应用级偏好，第二步就再也读不到用户真正的设置了：界面表现正是"主题变回之前的了"
    （深色 → 跟随系统，完全访问 → 请求批准，工具开关也被还原）。
    """
    settings = _ini(tmp_path, "sequence.ini")
    empty = tmp_path / "no-settings"
    empty.mkdir()
    real = tmp_path / "real"
    (real / ".codepulse").mkdir(parents=True)
    save_preferences(panels.preferences_path(real), Preferences(
        theme="dark", permission_mode="bypassPermissions",
        enabled_tools=("read", "edit"), glass_opacity=30))

    panels.load_window_preferences(empty, 2, settings=settings)      # 先撞上空项目
    loaded = panels.load_window_preferences(real, 2, settings=settings)

    assert loaded.theme == "dark", "深色主题被空项目的默认值顶掉了"
    # 权限模式是用户级意图：项目 settings.yaml 里的值不再参与迁移。
    assert loaded.permission_mode == "default"
    assert loaded.enabled_tools == ("read", "edit")
    assert loaded.glass_opacity == 30
    assert settings.value("preferences/theme") == "dark"


def test_a_project_without_settings_yaml_keeps_an_existing_profile_intact(tmp_path):
    """已经有应用级偏好时，读一个没有设置文件的项目不许改动它。"""
    settings = _ini(tmp_path, "existing.ini")
    panels._store_preferences(settings, Preferences(
        theme="dark", permission_mode="bypassPermissions",
        enabled_tools=("read", "edit"), glass_opacity=30))
    empty = tmp_path / "no-settings"
    empty.mkdir()

    loaded = panels.load_window_preferences(empty, 2, settings=settings)

    assert loaded.theme == "dark"
    assert loaded.permission_mode == "bypassPermissions"
    assert loaded.enabled_tools == ("read", "edit")
    assert loaded.glass_opacity == 30
    assert settings.value("preferences/theme") == "dark"


def test_an_empty_store_is_not_seeded_from_a_defaults_only_project(tmp_path):
    """存储为空 + 项目没有设置文件 → 不许把默认值写进应用级存储。"""
    settings = _ini(tmp_path, "fresh.ini")
    empty = tmp_path / "no-settings"
    empty.mkdir()

    loaded = panels.load_window_preferences(empty, 2, settings=settings)

    assert loaded == Preferences()
    assert not settings.contains("preferences/theme"), "不该拿默认值去填应用级存储"


def test_a_project_with_settings_yaml_still_migrates_on_first_read(tmp_path):
    """有设置文件时迁移照旧：第一次读就把它提升为应用级偏好。"""
    settings = _ini(tmp_path, "migrate.ini")
    project = tmp_path / "with-settings"
    (project / ".codepulse").mkdir(parents=True)
    save_preferences(panels.preferences_path(project),
                     Preferences(theme="dark", glass_opacity=30))

    loaded = panels.load_window_preferences(project, 2, settings=settings)

    assert loaded.theme == "dark" and loaded.glass_opacity == 30
    assert settings.value("preferences/theme") == "dark"
