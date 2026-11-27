"""Project menu actions operate on the right path and preserve project contents."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint
from PySide6.QtGui import QContextMenuEvent, QColor, QImage
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.conversation import Conversation
from codepulse.sessions import get_session_file_path, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def open_menu(window, project=None):
    project = project or window.project
    button = window.project_buttons[project]
    position = QPoint(20, 16)
    QApplication.sendEvent(button, QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                                    position, button.mapToGlobal(position)))
    QApplication.processEvents()
    return window._project_menu


def action(menu, title):
    return next(item for item in menu.actions() if item.text() == title)


def add_history(root, identity, text):
    conversation = Conversation()
    conversation.add_user(text)
    save_session(str(root), identity, conversation)
    path = get_session_file_path(root, identity)
    return path, path.read_bytes()


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_right_click_opens_the_project_menu_in_both_themes(window, appearance):
    window.apply_theme(appearance)
    menu = open_menu(window)
    assert menu.isVisible()
    # 工作区右键只有这三件事（2026-11-02）：置顶、分区、归档聊天都不在菜单里了。
    assert [item.text() for item in menu.actions() if not item.isSeparator()] == [
        "打开文件夹", "重命名", "移除项目"]
    assert not any(item.menu() is not None for item in menu.actions()), "子菜单应该一并去掉"
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_menu import MENU_SHADOW_RING

    # 卡面颜色只能验像素：投影环那版起，QMenu 面板本身是 transparent（卡片由
    # RoundedMenu.paintEvent 自绘，环里留给投影），style 里的 transparent 会
    # 把 palette 的 Window 刷成全透明——palette 已经不是"卡面"的载体了。
    image = menu.grab().toImage()
    ring = round(MENU_SHADOW_RING * image.devicePixelRatio())
    card = image.pixelColor(image.width() // 2, ring + 3)
    assert card == QColor(theme.token("sheet"))


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_menu_group_rules_are_actually_drawn(window, appearance):
    """分组线要落到像素上：菜单里得真有一条 `divider` 色的横线。

    只查样式表里写了 `separator` 等于什么都没验——2026-11-02 那版样式表里一直
    有 separator 规则，画的却是和卡面同色的 `@border`，四张截图都看不出分组。
    这里数像素：横线上半幅以上都是 `divider` 色，才算一条读得出来的分组线。
    """
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.controls import GlassSessionPopup

    window.apply_theme(appearance)
    divider = theme.token_color("divider")

    def rule_rows(image):
        return [y for y in range(image.height())
                if sum(1 for x in range(image.width())
                       if image.pixelColor(x, y) == divider) > image.width() * 0.5]

    menu_image = open_menu(window).grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    # 打开文件夹/重命名 | 移除项目：危险项前面一条分组线。
    assert len(rule_rows(menu_image)) >= 1, f"{appearance} 档项目菜单没画出分组线"

    popup = GlassSessionPopup(window, [("重命名", lambda: None), ("置顶", lambda: None),
                                       (None, None), ("分享", lambda: None)])
    popup_image = popup.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    popup.deleteLater()
    assert len(rule_rows(popup_image)) >= 1, f"{appearance} 档弹窗没画出分组线"


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_project_menu_is_a_rounded_card(window, appearance):
    """右键菜单必须是圆角卡片（用户 2026-11-02 截图报的方角）。

    断言看窗口自己的像素：QSS 里的 `border-radius` 只有在窗口能透（translucent）
    时才裁得出圆角，只查样式表等于什么都没验。
    """
    from codepulse.desktop.theme.desktop_menu import RoundedMenu

    window.apply_theme(appearance)
    menu = open_menu(window)
    assert isinstance(menu, RoundedMenu)
    image = menu.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    corners = [image.pixelColor(x, y).alpha()
               for x, y in ((0, 0), (image.width() - 1, 0),
                            (0, image.height() - 1), (image.width() - 1, image.height() - 1))]
    assert corners == [0, 0, 0, 0], f"{appearance} 档四角没有透出来：{corners}"


def test_edit_targets_the_clicked_project_and_never_renames_its_folder(window, monkeypatch):
    original = window.project
    second = original / "second"
    second.mkdir()
    file = second / "keep.txt"
    file.write_text("keep", encoding="utf-8")
    window.project_registry.add(second)
    window._refresh_projects()
    menu = open_menu(window, second)
    rename = action(menu, "重命名")
    window._refresh_projects()  # Replacing the row must not retarget the open menu.

    # 「重命名」走紧凑表单窗（改名 + 源文件夹 + 移除都在同一个弹窗），
    # 这里替换掉弹窗本体，只验证它拿到的是**被右键的那个项目**。
    from PySide6.QtWidgets import QDialog
    from codepulse.desktop.shell import desktop_project_editor
    seen = {}

    class FakeEditor:
        removed = False

        def __init__(self, parent, project, *, initial_name="", extra_folders=(), dpr=1.0):
            seen["project"] = Path(project)
            seen["name"] = initial_name

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_name(self):
            return "后端项目"

        def folder_diff(self):
            return [], []

    monkeypatch.setattr(desktop_project_editor, "ProjectEditorDialog", FakeEditor)
    rename.trigger()
    assert seen["project"] == second
    assert window.project == original
    assert window.project_buttons[second].text() == "后端项目"
    assert second.is_dir() and file.read_text(encoding="utf-8") == "keep"
    window._set_project(second, opened=True)


def test_reveal_opens_the_right_clicked_folder(window, monkeypatch):
    second = window.project / "second"
    second.mkdir()
    window.project_registry.add(second)
    window._refresh_projects()
    seen = []
    monkeypatch.setattr(window, "_reveal_folder", lambda path: seen.append(path))
    action(open_menu(window, second), "打开文件夹").trigger()
    assert seen == [second]
    assert window.project != second


def test_legacy_archive_records_no_longer_hide_chats(window):
    """归档入口没了，旧归档记录必须失效——否则那些聊天就永久隐身。

    2026-11-02 之前工作区右键有「归档聊天」，它只是在 QSettings 里记一串
    session id，`_iter_recent_sessions` 见到就跳过。菜单收窄后既没有归档、也没有
    恢复，这条过滤要一并去掉，档案一个都不许少。
    """
    root = window.project
    path, data = add_history(root, "old", "old chat")
    window.project_registry.settings.setValue(
        window.project_registry.metadata_key(root) + "/archived", ["old"])
    window._refresh_sessions()
    assert [session.session_id for session, _ in window._iter_recent_sessions()] == ["old"]
    assert path.read_bytes() == data


def test_remove_deletes_the_chat_archive_and_stays_removed_on_restart(window):
    """移除项目＝删这个项目的聊天记录，项目文件夹自身不动（2026-11-16 用户口径）。

    旧契约是"文件和聊天历史全留"，用户重新添加同一个文件夹时十几天的旧会话
    又原样回到侧栏，于是报成"删了项目还保存着原来的项目"。
    """
    root = window.project
    path, _data = add_history(root, "preserved", "do not delete")
    keep = root / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    other = root / "other-project"
    other.mkdir()
    other_path, other_data = add_history(other, "neighbour", "another project's chat")
    window.project_registry.add(other)
    window._confirm = lambda *args, **kwargs: True
    window._refresh_sessions()
    action(open_menu(window), "移除项目").trigger()
    assert window.selected_project is None
    assert root not in window.project_paths and root not in window.project_buttons
    assert not path.exists(), "移除项目后聊天档案必须删掉"
    assert root.is_dir() and keep.read_text(encoding="utf-8") == "keep"
    # 只删这个项目的档：隔壁项目的聊天一条都不能少。
    assert other_path.read_bytes() == other_data
    restored = desktop_glass.SilverDesktopApp(root)
    try:
        assert root not in restored.project_paths
        assert restored.selected_project is None
        restored._set_project(root, opened=True)
        assert root in restored.project_paths
        assert not restored.project_registry.is_removed(root)
        # 重新添加是同一个文件夹、干净的项目：旧会话不会跟着回来。
        assert [session.session_id for session, _ in restored._iter_recent_sessions()
                if session.session_id == "preserved"] == []
        assert not path.exists()
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_remove_project_with_an_open_chat_releases_the_writer_and_deletes_it(window):
    """移除前正在聊的那一场也要删掉：Writer 常开 jsonl，Windows 必须先把句柄放掉。

    顺序与侧栏删会话一致——先切走项目（`session_controller.close()`），再删目录，
    否则「刚聊完就移除项目」只会留下一条 WinError 32 的失败提示。
    """
    from codepulse.sessions import get_session_file_path

    window.new_chat()
    window.conversation.add_user("移除前正在聊的一场")
    window.session_controller.save()
    session_id, project = window.session_id, window.project
    archive = get_session_file_path(project, session_id)
    assert archive.exists() and window.session_controller.writer is not None
    window._confirm = lambda *args, **kwargs: True
    action(open_menu(window), "移除项目").trigger()
    assert not archive.exists() and not archive.parent.exists()
    assert window.selected_project is None
    assert window.session_id is None


def test_remove_from_the_editor_dialog_deletes_history_too(window, monkeypatch):
    """「重命名项目」弹窗里的「移除本地项目」走的是同一条删档流程。

    两个入口共用一个闸门（`ProjectActions.remove`），入口多一处、档案少一份
    这种事最容易在第二个入口漏掉——这里钉住它。
    """
    from PySide6.QtWidgets import QDialog
    from codepulse.desktop.shell import desktop_project_editor

    root = window.project
    path, _data = add_history(root, "preserved", "from the editor dialog")
    window._confirm = lambda *args, **kwargs: True

    class FakeEditor:
        removed = True

        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_name(self):
            return ""

        def folder_diff(self):
            return [], []

    monkeypatch.setattr(desktop_project_editor, "ProjectEditorDialog", FakeEditor)
    action(open_menu(window), "重命名").trigger()
    assert not path.exists()
    assert window.selected_project is None
    assert root not in window.project_paths


def test_remove_keeps_everything_when_the_confirmation_is_declined(window):
    """确认框是唯一的刹车：取消之后档案、侧栏、项目注册表都不许动。"""
    root = window.project
    path, data = add_history(root, "preserved", "still here")
    window._confirm = lambda *args, **kwargs: False
    window._refresh_sessions()
    action(open_menu(window), "移除项目").trigger()
    assert window.project == root
    assert root in window.project_paths
    assert not window.project_registry.is_removed(root)
    assert path.read_bytes() == data



def test_remove_aborts_when_the_current_chat_cannot_be_saved(window, monkeypatch):
    root = window.project
    path, data = add_history(root, "preserved", "do not delete")
    def fail():
        raise PermissionError("disk unavailable")
    monkeypatch.setattr(window.session_controller, "save", fail)
    window._confirm = lambda *args, **kwargs: True
    action(open_menu(window), "移除项目").trigger()
    assert window.project == root and root in window.project_paths
    assert not window.project_registry.is_removed(root)
    assert path.read_bytes() == data, "落盘失败时不许动聊天档案"


def test_running_chat_disables_its_project_removal(window):
    window.busy = True
    menu = open_menu(window)
    assert not action(menu, "移除项目").isEnabled()
    assert action(menu, "打开文件夹").isEnabled()
    window.busy = False


def test_remove_releases_watcher_and_preview_handles_for_rmtree(window, tmp_path):
    """移除项目后不得继续锁住项目目录句柄，Windows 上立即 rmtree 必须成功。"""
    import shutil
    from codepulse.config import project_config_path
    from codepulse.tool.static_preview import previews

    # 真实环境里 user_config_path 在用户目录，项目空间是独立子目录。
    root = tmp_path / "space-to-delete"
    root.mkdir()
    window._set_project(root, opened=True, silent=True)
    cfg = project_config_path(root)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('providers: []\n', encoding='utf-8')
    (root / 'index.html').write_text('<!doctype html><p>hi</p>', encoding='utf-8')
    window._model_config_watch.reset()
    assert str(root.resolve()) not in window._model_config_watch.watcher.directories()

    previews.start(root / 'index.html')
    window._confirm = lambda *args, **kwargs: True
    action(open_menu(window, root), "移除项目").trigger()

    watched = window._model_config_watch.watcher.files() + window._model_config_watch.watcher.directories()
    assert not any(str(root.resolve()).lower() in item.lower() for item in watched)
    assert not any(Path(r).resolve().is_relative_to(root.resolve()) for r in previews._servers)
    shutil.rmtree(root)
    assert not root.exists()
