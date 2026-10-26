"""Real embedded workspace interactions, local files and stale background results."""
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPersistentModelIndex, QPoint, QRect, QSize, Qt, QThreadPool
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass
from codepulse import desktop_theme as theme
from codepulse.desktop_workspace_data import read_preview, search_files, session_changes


@pytest.mark.parametrize('suffix', ['.docx', '.xlsx'])
def test_office_text_fallback_and_save_original_bytes(window, monkeypatch, suffix):
    path = window.project / ('report' + suffix)
    if suffix == '.docx':
        from codepulse.document_layout import RendererUnavailable

        def unavailable():
            raise RendererUnavailable('Test text fallback without renderer')

        monkeypatch.setattr('codepulse.document_layout.renderer_executable', unavailable)
        from docx import Document
        document = Document()
        document.add_paragraph('销售汇总')
        document.save(path)
    else:
        from openpyxl import Workbook
        document = Workbook()
        document.active.append(['销售汇总', 120])
        document.save(path)
        document.close()
    original = path.read_bytes()
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text' and '销售汇总' in workspace.document_text.toPlainText())
    assert '文档文字提取' in workspace.metadata.text()
    assert '不含完整排版' in workspace.metadata.text()
    assert workspace.metadata.isHidden()
    assert workspace.view_modes.tabText(1) == '文字'
    workspace.copy_content()
    assert '销售汇总' in QApplication.clipboard().text()
    target = window.project / ('saved' + suffix)
    monkeypatch.setattr('codepulse.desktop_workspace.QFileDialog.getSaveFileName',
                        lambda *_args: (str(target), ''))
    workspace.save_image()
    assert target.read_bytes() == original == path.read_bytes()
    ordinary = window.project / 'plain.txt'
    ordinary.write_text('普通文本', encoding='utf-8')
    workspace.open_file(ordinary)
    wait_until(lambda: workspace.text.toPlainText() == '普通文本')
    assert '文档文字提取' not in workspace.metadata.text()
    assert workspace.view_modes.tabText(1) == '代码'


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
    QThreadPool.globalInstance().waitForDone(3000)
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def wait_until(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    assert predicate(), "background workspace operation did not finish"


def picture(path, color="blue"):
    image = QImage(640, 360, QImage.Format.Format_ARGB32)
    image.fill(QColor(color))
    assert image.save(str(path))


@pytest.mark.parametrize("width", [940, 1280, 1920, 3200])
def test_workspace_is_embedded_and_chat_remains_usable(window, width):
    window.resize(width, 820)
    workspace = window.file_workspace
    assert workspace.isHidden() and not workspace.poll_timer.isActive()
    assert workspace._root is None
    workspace.toggle_button.click()
    QApplication.processEvents()
    window._layout_stage()
    assert workspace.isVisible() and not workspace.isWindow()
    assert window.workspace_splitter.widget(0) is window.workspace_column
    assert window.workspace_splitter.widget(1) is workspace
    chat_right = window.workspace_column.mapTo(window, QPoint(window.workspace_column.width(), 0)).x()
    workspace_left = workspace.mapTo(window, QPoint()).x()
    assert chat_right == workspace_left
    assert workspace_left + workspace.width() <= window.width()
    assert window.stage.width() >= 380
    assert workspace.width() <= 720
    assert workspace.width() <= window.workspace_column.width()
    window.workspace_splitter.moveSplitter(-100000, 1)
    QApplication.processEvents()
    assert workspace.width() <= 720
    assert workspace.width() <= window.workspace_column.width()
    assert window.stage.width() >= 380
    assert window.input.isVisible() and window.send_button.isVisible()
    assert window.composer.mapTo(window.stage, QPoint()).x() >= 0
    assert window.composer.mapTo(window.stage, QPoint(window.composer.width(), 0)).x() <= window.stage.width()
    workspace.toggle_button.click()
    QApplication.processEvents()
    assert workspace.isHidden() and not workspace.poll_timer.isActive()
    assert window.workspace_column.width() == window.workspace_splitter.width()


@pytest.mark.parametrize('width', [940, 1280, 1920])
@pytest.mark.parametrize('plan', [False, True])
def test_model_picker_stays_on_the_bottom_right_when_workspace_opens(window, qapp, width, plan):
    window.resize(width, 820)
    window.provider_menu.setText('qwen3.8-max-0902-with-a-long-model-name')
    window.plan_mode = plan
    window._layout_stage()
    qapp.processEvents()
    height = window.composer.height()
    for opened in (True, False, True):
        window.file_workspace.set_open(opened)
        qapp.processEvents()
        window._layout_stage()
        assert window.provider_menu.parentWidget() is window.composer
        assert window.toolbar.indexOf(window.provider_menu) > window.toolbar.indexOf(window.permission_menu)
        assert abs(window.provider_menu.geometry().center().y() - window.send_controls.geometry().center().y()) <= 1
        assert window.composer.height() == height
        controls = [window.add_button, window.permission_menu]
        if plan:
            controls.append(window.plan_badge)
        controls += [window.context_ring, window.provider_menu, window.send_controls]
        previous_right = 0
        for control in controls:
            bounds = control.geometry()
            assert control.isVisible()
            assert 0 <= bounds.left() and bounds.right() < window.composer.width()
            assert bounds.left() > previous_right
            previous_right = bounds.right()
        gap = window.send_controls.x() - (window.provider_menu.x() + window.provider_menu.width())
        assert 0 <= gap <= 16


def test_closing_the_workspace_collapses_the_column_in_the_same_call(window):
    """收起面板必须当场收拢，不能留下"面板已隐藏、会话列还没铺开"的中间帧。

    旧实现里 `reflow()` 遇到隐藏的面板直接 return，把收拢交给 QSplitter 的
    延迟重算。于是关闭后会先出现一帧"面板没了、会话列还是原宽"的状态：腾出来
    的那条竖带没人绘制，直接露出窗口背景，表现为关闭面板时的闪烁。这里刻意
    不调 processEvents，断言收拢在 `set_open(False)` 返回前就已经完成。
    """
    workspace = window.file_workspace
    workspace.set_open(True)
    QApplication.processEvents()
    assert workspace.isVisible()
    opened_width = workspace.width()

    workspace.set_open(False)
    assert workspace.isHidden()
    assert window.workspace_splitter.sizes()[1] == 0
    assert window.workspace_column.width() == window.workspace_splitter.width()
    assert window.main_panel.width() == window.workspace_splitter.width()
    # 输入卡片也要在同一帧里按新宽度重新居中，否则会先画一帧旧位置再跳过去。
    left = window.composer.mapTo(window.stage, QPoint(0, 0)).x()
    right = window.composer.mapTo(window.stage, QPoint(window.composer.width(), 0)).x()
    assert abs((left + right) - window.stage.width()) <= 2

    # 收拢不能吃掉记住的宽度：再打开时按原宽度还原。
    workspace.set_open(True)
    QApplication.processEvents()
    assert workspace.isVisible()
    assert workspace.width() == opened_width


def test_nested_search_tabs_read_only_and_file_refresh(window):
    nested = window.project / "nested" / "deeper"
    nested.mkdir(parents=True)
    first = nested / "same.py"
    first.write_text("print('first')\n", encoding="utf-8")
    second = window.project / "same.py"
    second.write_text("print('second')\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.toggle_button.click()
    workspace.search.setText("deeper/same")
    wait_until(lambda: workspace.results.count() == 1)
    item = workspace.results.item(0)
    assert item.text() == "nested/deeper/same.py"
    workspace.results.itemClicked.emit(item)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.text)
    assert workspace.text.toPlainText() == "print('first')\n"
    assert workspace.text.isReadOnly()
    workspace.open_file(second)
    wait_until(lambda: workspace.text.toPlainText() == "print('second')\n")
    assert workspace.tabs.count() == 3
    assert workspace.tabs.tabToolTip(1) != workspace.tabs.tabToolTip(2)
    workspace.tabs.setCurrentIndex(1)
    wait_until(lambda: workspace.text.toPlainText() == "print('first')\n")
    first.write_text("updated from disk\n", encoding="utf-8")
    workspace.sync_context()
    wait_until(lambda: workspace.text.toPlainText() == "updated from disk\n")
    workspace.close_tab(1)
    wait_until(lambda: workspace.text.toPlainText() == "print('second')\n")
    assert first.read_text(encoding="utf-8") == "updated from disk\n"


def test_images_zoom_and_save_without_attaching(window, monkeypatch):
    first, second = window.project / "a.png", window.project / "b.png"
    picture(first)
    picture(second, "red")
    workspace = window.file_workspace
    workspace.open_file(first)
    wait_until(lambda: workspace._preview_kind == "image")
    assert workspace.pages.currentWidget() is workspace.image_scroll
    initial = workspace.canvas.target.width()
    workspace.zoom_in.click()
    assert workspace.canvas.target.width() > initial
    workspace.fit_button.click()
    assert not workspace.fit and workspace.zoom == 100
    assert workspace.canvas.target.width() == 640
    workspace.open_file(second)
    wait_until(lambda: workspace._preview_kind == "image" and workspace.active_path == second)
    target = window.project / "copy.png"
    monkeypatch.setattr(desktop_glass.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(target), ""))
    workspace.save_button.click()
    assert target.read_bytes() == second.read_bytes()
    assert not window._attached_files and not window._attached_images


def test_real_session_changes_refresh_after_edit_and_rewind(window):
    path = window.project / "demo.txt"
    path.write_text("base\n", encoding="utf-8")
    history = window.file_history
    history.make_snapshot([], "first")
    history.track_edit("demo.txt")
    path.write_text("base\nadded\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.toggle_button.click()
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: len(workspace.change_rows) == 1)
    assert workspace.change_rows[0][:3] == ("demo.txt", 1, 0)
    workspace.change_list.setCurrentRow(0)
    assert "+added" in workspace.diff.toPlainText()
    history.rewind(0)
    workspace.refresh()
    wait_until(lambda: not workspace.change_rows)
    assert workspace.diff.toPlainText() == ""


def test_turn_card_opens_exact_checkpoint_in_right_panel(window):
    path = window.project / 'turn.py'
    path.write_text('first\n', encoding='utf-8')
    history = window.file_history
    history.make_snapshot([], 'session start')
    history.track_edit('turn.py')
    path.write_text('first\nprevious\n', encoding='utf-8')
    history.make_snapshot([], 'current turn')
    path.write_text('first\ncurrent\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.change_source.setCurrentIndex(1)
    window._show_turn_diff([('turn.py', 1, 1)])
    assert workspace.isVisible()
    assert workspace.change_source.currentIndex() == 2
    assert workspace.changes_caption.text() == '本轮代码变更'
    patch = workspace.diff.toPlainText()
    assert '-previous' in patch and '+current' in patch
    workspace.sync_context()  # A poll must not replace this with session/Git data.
    wait_until(lambda: not workspace._pending('changes'))
    assert workspace.diff.toPlainText() == patch
    assert workspace._patch_text().startswith('本轮文件变更')
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: workspace.change_rows)
    workspace.change_list.setCurrentRow(0)
    wait_until(lambda: '+current' in workspace.diff.toPlainText())
    assert '-previous' not in workspace.diff.toPlainText()


def test_turn_diff_handles_deleted_files_and_context_switch(window):
    from codepulse.desktop_diff import show_turn_diff
    workspace = show_turn_diff(window, '检查点变更', [('deleted.py', 'old line\n', '')])
    assert '-old line' in workspace.diff.toPlainText()
    assert workspace.change_rows[0][1:3] == (0, 1)
    other = window.project / 'other-project'
    other.mkdir()
    window._set_project(other, opened=True)
    wait_until(lambda: workspace._root == other.resolve())
    assert workspace._turn_changes is None
    assert not workspace.change_source.isTabEnabled(2)
    assert '-old line' not in workspace.diff.toPlainText()


def test_changes_empty_state_hides_editor_and_actions_and_restores_them(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: not workspace._pending('changes'))
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    assert not workspace.diff.isVisible()
    assert not workspace.open_changed.isVisible()
    assert workspace.change_menu.isVisible()
    assert not workspace.changes_caption.isVisible()
    assert not workspace.change_source.isTabVisible(2)
    workspace.show_turn_changes([('demo.py', 1, 0, '@@ -0,0 +1 @@\n+hello\n')], title='本轮代码变更')
    QApplication.processEvents()
    assert workspace.change_data.isVisible()
    assert workspace.diff.isVisible() and workspace.open_changed.isVisible()
    assert workspace.change_list.isVisible()
    assert '+hello' in workspace.diff.toPlainText()
    assert workspace.change_source.isTabVisible(2)
    workspace.show_turn_changes([], title='本轮代码变更')
    QApplication.processEvents()
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    assert not workspace.diff.isVisible() and not workspace.open_changed.isVisible()


def test_project_switch_discards_slow_preview(window, monkeypatch):
    import codepulse.desktop_workspace as module
    original = module.read_preview
    entered, release = threading.Event(), threading.Event()

    def slow(path, cancel):
        entered.set()
        release.wait(3)
        return original(path, cancel)

    first = window.project / "private.txt"
    first.write_text("old project", encoding="utf-8")
    monkeypatch.setattr(module, "read_preview", slow)
    workspace = window.file_workspace
    workspace.open_file(first)
    wait_until(entered.is_set)
    other = window.project / "other"
    other.mkdir()
    try:
        window._set_project(other, opened=True)
        workspace.sync_context()
    finally:
        release.set()
    wait_until(lambda: not workspace._pending("preview"))
    assert workspace._root == other.resolve()
    assert workspace.active_path is None and workspace.tabs.count() == 1
    assert workspace.pages.currentWidget() is workspace.home
    assert "old project" not in workspace.text.toPlainText()


def test_workspace_width_is_remembered_but_panel_starts_closed(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    window.resize(1920, 900)
    QApplication.processEvents()
    window.workspace_splitter.moveSplitter(700, 1)
    preferred = window.workspace_splitter.preferred_width
    window._settings.setValue("workspace/theme", "light" if theme.is_dark() else "dark")
    window._settings.sync()
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    try:
        reopened.show()
        QApplication.processEvents()
        assert reopened.file_workspace.isHidden()
        assert not reopened.file_workspace.requested_open
        assert not reopened.file_workspace.toggle_button.isChecked()
        assert reopened.file_workspace.dark == theme.is_dark()
        assert reopened.workspace_splitter.preferred_width == preferred
        reopened.resize(940, 820)
        QApplication.processEvents()
        assert reopened.workspace_splitter.preferred_width == preferred
        reopened.file_workspace.toggle_button.click()
        assert reopened.file_workspace.isVisible()
    finally:
        reopened.close()
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_workspace_follows_app_theme_while_open_and_hidden(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    for chosen in ("light", "dark", "light"):
        window.apply_theme(chosen)
        assert workspace.dark == (chosen == "dark")
        assert workspace.canvas.dark == workspace.dark
        assert workspace.diff_highlighter.dark == workspace.dark
        assert theme.token("ink") in workspace.styleSheet()
    workspace.set_open(False)
    window.apply_theme("dark")
    workspace.set_open(True)
    assert workspace.dark
    assert not hasattr(workspace, "theme_button")
    assert not [button for button in workspace.findChildren(desktop_glass.QPushButton)
                if button.accessibleName() == "切换工作区明暗主题"]


@pytest.mark.parametrize("appearance", ["light", "dark"])
@pytest.mark.parametrize("width", [940, 1920])
def test_workspace_toggle_sits_in_the_topbar(window, width, appearance):
    window.resize(width, 820)
    window.apply_theme(appearance)
    QApplication.processEvents()
    toggle = window.file_workspace.toggle_button
    assert toggle.isVisible() and toggle.parentWidget() is window.topbar
    # Pane commands stay with the conversation; OS controls own the window strip.
    topbar = window.topbar.layout()
    assert topbar.indexOf(toggle) > 0
    assert window.window_controls.parentWidget() is window.window_bar
    assert topbar.indexOf(window.window_controls) == -1
    assert 0 <= toggle.y() and toggle.y() + toggle.height() <= window.topbar.height()
    toggle.click()
    QApplication.processEvents()
    assert window.file_workspace.isVisible()
    assert toggle.parentWidget() is window.topbar


def test_settings_hides_workspace_then_restores_it(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    window._open_settings_now()
    QApplication.processEvents()
    assert workspace.isHidden() and not workspace.poll_timer.isActive()
    assert workspace.toggle_button.isChecked()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert workspace.isVisible() and workspace.poll_timer.isActive()


def test_read_errors_truncation_and_search_ignore_dependencies(window):
    path = window.project / "binary.bin"
    path.write_bytes(b"hello\x00world")
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: "二进制" in workspace.empty.text())
    assert workspace.pages.currentWidget() is workspace.empty
    path.unlink()
    workspace.refresh()
    wait_until(lambda: "二进制" not in workspace.empty.text() and "正在读取" not in workspace.empty.text())
    large = window.project / "large.txt"
    large.write_text("x" * 2_000_001, encoding="utf-8")
    result = read_preview(large, threading.Event())
    assert result["truncated"] and len(result["text"]) == 2_000_000
    deps = window.project / "node_modules"
    deps.mkdir()
    (deps / "needle.txt").write_text("ignore", encoding="utf-8")
    (window.project / "needle.txt").write_text("found", encoding="utf-8")
    found, _ = search_files(window.project, "needle", threading.Event())
    assert found == [window.project / "needle.txt"]


def test_file_tree_opens_real_file(window):
    path = window.project / "click.txt"
    path.write_text("opened from tree", encoding="utf-8")
    workspace = window.file_workspace
    workspace.set_open(True)
    wait_until(lambda: workspace.file_model.index(str(path)).isValid())
    workspace.tree.clicked.emit(workspace.file_model.index(str(path)))
    wait_until(lambda: workspace.text.toPlainText() == "opened from tree")


def test_quick_close_reopen_and_keyboard_toggle(window):
    path = window.project / "readme.md"
    path.write_text("# Preview", encoding="utf-8")
    workspace = window.file_workspace
    workspace.open_file(path)
    workspace.set_open(False)
    workspace.set_open(True)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    window.activateWindow()
    window.setFocus()
    QTest.keyClick(window, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert workspace.isHidden()
    QTest.keyClick(window, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert workspace.isVisible()


def test_unchanged_diff_is_reused_and_disk_edits_invalidate_it(window, monkeypatch):
    import codepulse.desktop_workspace_data as module
    path = window.project / "counts.txt"
    path.write_text("before\n", encoding="utf-8")
    history = window.file_history
    history.make_snapshot([], "start")
    history.track_edit("counts.txt")
    path.write_text("++plus\n--minus\n", encoding="utf-8")
    cache = {}
    context = (window.project, window.context_runtime.session_id, threading.Event())
    first, omitted = session_changes(*context, cache)
    assert first[0][1:3] == (2, 1) and omitted == 0
    original = module.difflib.unified_diff
    monkeypatch.setattr(module.difflib, "unified_diff", lambda *a, **kw: pytest.fail("unchanged file diff was recalculated"))
    assert session_changes(*context, cache) == (first, 0)
    monkeypatch.setattr(module.difflib, "unified_diff", original)
    path.write_text("before\n", encoding="utf-8")
    assert session_changes(*context, cache) == ([], 0)


def test_cancelled_search_restarts_after_reopening(window, monkeypatch):
    import codepulse.desktop_workspace as module
    original = module.search_files
    entered, release = threading.Event(), threading.Event()
    (window.project / "target.py").write_text("pass", encoding="utf-8")

    def slow(root, query, cancel):
        entered.set()
        release.wait(3)
        return original(root, query, cancel)

    monkeypatch.setattr(module, "search_files", slow)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.search.setText("target.py")
    wait_until(entered.is_set)
    workspace.set_open(False)
    release.set()
    workspace.set_open(True)
    wait_until(lambda: workspace.results.count() == 1)
    assert workspace.results.item(0).text() == "target.py"


def test_switching_sessions_clears_the_previous_sessions_changes(window):
    path = window.project / "session.txt"
    path.write_text("before\n", encoding="utf-8")
    history = window.file_history
    history.make_snapshot([], "first")
    history.track_edit("session.txt")
    path.write_text("after\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    workspace.change_source.setCurrentIndex(0)
    wait_until(lambda: len(workspace.change_rows) == 1)
    window.new_chat()
    assert not workspace.change_rows and workspace.diff.toPlainText() == ""
    wait_until(lambda: not workspace._pending("changes"))
    assert not workspace.change_rows


def test_workspace_has_a_visible_separator_from_the_conversation(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    QApplication.processEvents()
    assert workspace.isVisible()
    assert workspace.divider.parentWidget() is workspace
    assert workspace.divider.isVisible()
    assert workspace.divider.width() == 1
    assert workspace.divider.geometry().height() == workspace.height()
    assert workspace.divider.geometry().left() == 0


def test_new_workspace_starts_with_a_new_tab_and_changes_stay_reachable(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    # 打开面板就是一张「新标签页」：带图标、可关闭，没有查看栏。
    assert workspace.tabs.count() == 1
    assert workspace.tabs.tabText(0) == "新标签页"
    assert workspace._tab_kind(0) == workspace.TAB_HOME
    assert not workspace.tabs.tabIcon(0).isNull()
    assert workspace.pages.currentWidget() is workspace.home
    assert workspace.viewer_bar.isHidden()
    workspace.show_changes()
    assert workspace.tabs.count() == 2
    assert workspace.tabs.tabText(1) == "变更"
    assert workspace._tab_kind(1) == workspace.TAB_CHANGES
    assert workspace.pages.currentWidget() is workspace.changes_page
    assert workspace.viewer_name.text() == "工作区变更"
    assert workspace.viewer_bar.isHidden()
    workspace.close_tab(1)
    assert workspace.tabs.count() == 1
    assert workspace.pages.currentWidget() is workspace.home


def test_plus_adds_a_tab_and_file_tabs_keep_their_own_icon(window, qapp):
    path = window.project / "main.py"
    path.write_text("value = 1\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_button.click()
    assert workspace.tabs.count() == 2
    assert workspace._tab_kind(1) == workspace.TAB_HOME
    assert workspace.pages.currentWidget() is workspace.home
    workspace.open_file(path)
    assert workspace.tabs.count() == 3
    assert workspace._tab_kind(2) == workspace.TAB_FILE
    assert workspace.tabs.currentIndex() == 2
    # 图标按标签页种类取：文件标签是文件字形，新标签页是加号方块。
    assert workspace.tabs.tabIcon(2).cacheKey() != workspace.tabs.tabIcon(1).cacheKey()
    workspace.close_tab(2)
    assert workspace.tabs.count() == 2
    assert workspace.pages.currentWidget() is workspace.home


def test_workspace_action_opens_a_dedicated_tab(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.reveal_workspace()
    index = workspace.tabs.currentIndex()
    assert workspace._tab_kind(index) == workspace.TAB_WORKSPACE
    assert workspace.tabs.tabText(index) == "文件"
    assert not workspace.tabs.tabIcon(index).isNull()
    assert workspace.pages.currentWidget() is workspace.workspace_page
    assert workspace.viewer_bar.isHidden()
    assert workspace.workspace_page.tree.isVisible()
    workspace.reveal_workspace()
    assert sum(1 for kind, _ in workspace._tab_kinds if kind == workspace.TAB_WORKSPACE) == 1


def test_browser_tab_opens_local_pages_inside_the_panel(window):
    page = window.project / 'index.html'
    page.write_text('<title>Embedded page</title><h1>ok</h1>', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_in_browser()
    index = workspace.tabs.currentIndex()
    assert workspace._tab_kind(index) == workspace.TAB_BROWSER
    assert workspace.tabs.tabText(index) == "新标签页"
    assert workspace.pages.currentWidget() is workspace.browser_page
    assert workspace.viewer_bar.isHidden()
    workspace.browser_page.open_path(page)
    wait_until(lambda: workspace.browser_page.view.title() == 'Embedded page', timeout=12)
    assert workspace.browser_page.pages.currentWidget() is workspace.browser_page.view


def test_terminal_tab_runs_commands_in_a_persistent_shell(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    index = workspace.tabs.currentIndex()
    assert workspace._tab_kind(index) == workspace.TAB_TERMINAL
    assert workspace.tabs.tabText(index) == 'xterm-256color'
    terminal = workspace.terminal_page
    wait_until(lambda: terminal.process is not None and '$' in terminal.output.toPlainText(), timeout=12)
    terminal.write("printf '\\nWORKBENCH_OK\\n'\r")
    wait_until(lambda: '\nWORKBENCH_OK' in terminal.output.toPlainText())
    nested = window.project / 'nested'
    nested.mkdir()
    terminal.write('cd nested\r')
    wait_until(lambda: terminal.cwd.resolve() == nested.resolve())
    workspace.close_tab(index)
    assert terminal.process is None
    workspace.open_terminal()
    assert workspace.pages.currentWidget() is terminal


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize("kind", ["folder", "folder_open", "file", "code", "directory", "project",
                                   "workspace", "refresh", "search", "image"])
def test_workspace_icons_keep_all_edges_at_high_dpi(qapp, kind, dpr):
    from codepulse.desktop_workspace import icon

    rendered = icon(kind, "#ffffff", dpr).pixmap(QSize(18, 18), dpr).toImage()
    assert not rendered.isNull()
    points = [(x, y) for x in range(rendered.width()) for y in range(rendered.height())
              if rendered.pixelColor(x, y).alpha() > 32]
    assert points
    assert all(0 < x < rendered.width() - 1 and 0 < y < rendered.height() - 1 for x, y in points)


def test_directory_icon_follows_expansion_without_changing_open_file(window):
    folder = window.project / 'source'
    folder.mkdir()
    path = folder / 'main.py'
    path.write_text('value = 1\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.open_file(path)
    wait_until(lambda: workspace.file_model.index(str(folder)).isValid())
    index = workspace.file_model.index(str(folder))
    workspace.tree.collapse(index)
    closed = workspace.file_model.data(index, Qt.ItemDataRole.DecorationRole).cacheKey()
    workspace.tree.expand(index)
    opened = workspace.file_model.data(index, Qt.ItemDataRole.DecorationRole).cacheKey()
    assert closed != opened
    workspace.tree.collapse(index)
    assert workspace.file_model.data(index, Qt.ItemDataRole.DecorationRole).cacheKey() == closed
    assert workspace.active_path == path


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_tree_branch_keeps_selection_color_and_visible_expansion_arrow(window, mode):
    folder = window.project / 'videos'
    folder.mkdir()
    path = folder / 'clip.txt'
    path.write_text('preview', encoding='utf-8')
    window.apply_theme(mode)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.reveal_workspace()
    page = workspace.workspace_page
    tree = page.tree
    wait_until(lambda: page.file_model.index(str(path)).isValid())
    wait_until(lambda: not tree.visualRect(page.file_model.index(str(folder))).isEmpty())
    index = QPersistentModelIndex(page.file_model.index(str(folder)))
    tree.setCurrentIndex(index)
    tree.collapse(index)
    QApplication.processEvents()
    row = tree.visualRect(index)
    branch = QPoint(row.left()-tree.indentation()//2, row.center().y())
    QTest.mouseMove(tree.viewport(), branch)
    QApplication.processEvents()

    def check_row(index, expected):
        row = tree.visualRect(index)
        image = window.grab(QRect(tree.viewport().mapTo(window, QPoint()), tree.viewport().size())).toImage()
        ratio = image.devicePixelRatio()
        for x in (2, row.left()-tree.indentation()+2, row.left()+2):
            assert image.pixelColor(round(x*ratio), round((row.top()+3)*ratio)) == expected
        return image, ratio

    selected = theme.token_color('selected')
    image, ratio = check_row(index, selected)

    def arrow_pixels(image, ratio, background=selected):
        return [(x, y) for x in range(-6, 7) for y in range(-6, 7)
                if image.pixelColor(round((branch.x()+x)*ratio), round((branch.y()+y)*ratio)) != background]

    closed = arrow_pixels(image, ratio)
    assert closed, 'Selected folders must retain their expand arrow'
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=branch)
    QApplication.processEvents()
    assert tree.isExpanded(index)
    image, ratio = check_row(index, selected)
    opened = arrow_pixels(image, ratio)
    assert opened and opened != closed
    leaf = page.file_model.index(str(path))
    tree.setCurrentIndex(leaf)
    row = tree.visualRect(leaf)
    QTest.mouseMove(tree.viewport(), QPoint(row.left()-tree.indentation()//2, row.center().y()))
    QApplication.processEvents()
    check_row(leaf, selected)
    tree.clearSelection()
    QTest.mouseMove(tree.viewport(), branch)
    QApplication.processEvents()
    # Hovering only the arrow highlights the whole row evenly: no separate
    # rectangular swatch around the branch, and nothing left behind on leave.
    hover = theme.token_color('hover')
    image, ratio = check_row(index, hover)
    assert arrow_pixels(image, ratio, hover)
    QTest.mouseMove(tree.viewport(), QPoint(tree.viewport().width()-10, tree.viewport().height()-10))
    QApplication.processEvents()
    image, ratio = check_row(index, theme.token_color('canvas'))
    assert arrow_pixels(image, ratio, theme.token_color('canvas'))


def test_workspace_has_one_collapse_entry_without_directory_toggle(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    assert workspace.toggle_button.parentWidget() is window.topbar
    assert [button for button in workspace.findChildren(desktop_glass.QPushButton)
            if button.property("workspaceIcon") == "workspace"] == [workspace.close_panel]
    assert workspace.findChild(desktop_glass.QPushButton, 'workspaceExplorerToggle') is None
    workspace.toggle_button.click()
    assert workspace.isHidden()


def test_saved_directory_preference_does_not_add_a_preview_sidebar(window, qapp):
    window.resize(1920, 900)
    path = window.project / "main.py"
    path.write_text("value = 1\n", encoding="utf-8")
    workspace = window.file_workspace
    window._settings.setValue('workspace/explorer', True)
    workspace.explorer_enabled = True
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "text")
    workspace.text.selectAll()
    qapp.processEvents()
    original_tab = workspace.tabs.currentIndex()
    assert workspace.explorer.isHidden() and workspace.viewer.isVisible()
    assert workspace.text.textCursor().selectedText() == "value = 1\u2029"
    workspace.resize(600, 800)
    workspace._sync_explorer()
    assert workspace.tabs.currentIndex() == original_tab
    assert workspace.active_path == path
    assert workspace.explorer.isHidden() and workspace.viewer.isVisible()


def test_narrow_workspace_tab_opens_file_without_a_preview_sidebar(window, qapp):
    path = window.project / "main.py"
    path.write_text("value = 2\n", encoding="utf-8")
    window.resize(1000, 820)
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.set_open(True)
    qapp.processEvents()
    assert workspace.width() < 520 and workspace.explorer.isHidden()
    workspace.reveal_workspace()
    qapp.processEvents()
    page = workspace.workspace_page
    assert page.isVisible() and workspace.explorer.isHidden()
    wait_until(lambda: page.file_model.index(str(path)).isValid())
    index = page.file_model.index(str(path))
    page.tree.scrollTo(index)
    qapp.processEvents()
    page.tree.clicked.emit(index)
    wait_until(lambda: workspace._preview_kind == "text")
    assert workspace.active_path == path
    assert workspace.explorer.isHidden() and workspace.viewer.isVisible()
    assert workspace.pages.currentWidget() is workspace.text


def test_escape_closes_find_before_closing_workspace(window, qapp):
    path = window.project / "find.py"
    path.write_text("needle = 1\n", encoding="utf-8")
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "text")
    window.activateWindow()
    workspace.text.setFocus()
    qapp.processEvents()
    QTest.keyClick(workspace.text, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert workspace.code_find.isVisible()
    QTest.keyClick(workspace.code_find.query, Qt.Key.Key_Escape)
    assert workspace.code_find.isHidden() and workspace.isVisible()
    assert workspace.text.hasFocus()
    QTest.keyClick(workspace.text, Qt.Key.Key_Escape)
    assert workspace.isHidden()


def test_escape_closes_workspace_tab_without_opening_a_preview_sidebar(window, qapp):
    window.resize(1000, 820)
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.reveal_workspace()
    window.activateWindow()
    workspace.workspace_page.tree.setFocus()
    qapp.processEvents()
    QTest.keyClick(workspace.workspace_page.tree, Qt.Key.Key_Escape)
    assert workspace.isHidden()


def test_find_shortcut_does_not_open_a_hidden_editor_on_workbench_home(window, qapp):
    workspace = window.file_workspace
    workspace.set_open(True)
    assert workspace.pages.currentWidget() is workspace.home
    workspace.code_find.open()
    assert workspace.code_find.isHidden()


def test_relaunch_starts_with_empty_workbench_instead_of_previous_image(window):
    folder = window.project / "images" / "screenshots"
    folder.mkdir(parents=True)
    path = folder / "preview.png"
    picture(path)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "image")
    assert "640 × 360" in workspace.metadata.text()
    assert workspace.metadata.parentWidget() is workspace.viewer
    window._settings.sync()
    reopened = desktop_glass.SilverDesktopApp(window.project)
    reopened.user_config_path = window.user_config_path
    try:
        reopened.show()
        current = reopened.file_workspace
        assert current.isHidden()
        current.set_open(True)
        QApplication.processEvents()
        assert current.active_path is None
        assert current.tabs.count() == 1
        assert current.pages.currentWidget() is current.home
        # The image is still available when explicitly opened.
        current.open_file(path)
        wait_until(lambda: current._preview_kind == "image")
        assert current.active_path == path
        assert current.tabs.currentIndex() == 1
        wait_until(lambda: current.file_model.filePath(current.tree.currentIndex()) == path.as_posix())
        assert current.tree.isExpanded(current.file_model.index(str(folder)))
        assert current.pages.currentWidget() is current.image_scroll
        assert not current.tabs.drawBase()
    finally:
        reopened.close()
        QThreadPool.globalInstance().waitForDone(3000)
        reopened.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_preview_is_remembered_separately_for_each_project(window):
    first_root = window.project
    first = first_root / "one.txt"
    first.write_text("first project", encoding="utf-8")
    second_root = first_root / "other-project"
    second_root.mkdir()
    second = second_root / "two.txt"
    second.write_text("second project", encoding="utf-8")
    workspace = window.file_workspace
    workspace.open_file(first)
    wait_until(lambda: workspace.text.toPlainText() == "first project")
    window._set_project(second_root, opened=True)
    workspace.open_file(second)
    wait_until(lambda: workspace.text.toPlainText() == "second project")
    window._set_project(first_root, opened=True)
    wait_until(lambda: workspace.text.toPlainText() == "first project")
    assert workspace.active_path == first
    assert workspace.tabs.count() == 2
