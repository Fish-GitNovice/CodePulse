"""Real embedded workspace interactions, local files and stale background results."""
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPersistentModelIndex, QPoint, QPointF, QSize, Qt, QThreadPool
from PySide6.QtGui import QColor, QEnterEvent, QHoverEvent, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace import (
    CHAT_MIN_WIDTH, WORKSPACE_MIN_WIDTH, default_panel_width,
)
from codepulse.desktop.workspace.desktop_workspace_data import read_preview, search_files, session_changes


@pytest.mark.parametrize('suffix', ['.docx', '.xlsx'])
def test_office_text_fallback_and_save_original_bytes(window, monkeypatch, suffix):
    path = window.project / ('report' + suffix)
    if suffix == '.docx':
        from codepulse.documents.document_layout import RendererUnavailable

        def unavailable():
            raise RendererUnavailable('Test text fallback without renderer')

        monkeypatch.setattr('codepulse.documents.document_layout.renderer_executable', unavailable)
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
    monkeypatch.setattr('codepulse.desktop.workspace.desktop_workspace.QFileDialog.getSaveFileName',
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
        time.sleep(.001)  # QTest's native wait alone can starve Python workers.
    assert predicate(), "background workspace operation did not finish"


TERMINAL_MARKER = 'CP_TERM_READY'


def terminal_ready(terminal, timeout=15):
    """等 PTY 起来并跑完一次往返，再认为终端可用。

    不能用「输出里有 `$`」判断就绪：bash 的 PS1 带完整路径时，提示符会在窄
    终端里软折行，`$` 正好落在被折掉的那一列上（MINGW64 的 `user@host MINGW64
    /path $ ` 在 80 列里实测会丢），断言就成了假失败。这里改成发一条标记命令
    等它回来——能回来就说明 shell 真的在跑。
    """
    wait_until(lambda: terminal.process is not None, timeout=timeout)
    wait_until(lambda: terminal.output.toPlainText().strip() != '', timeout=timeout)
    terminal.write(f"printf '\\n{TERMINAL_MARKER}\\n'\r")
    # The echoed printf command contains the marker too. Require its actual
    # output line before sending interactive input to the newly started shell.
    wait_until(lambda: TERMINAL_MARKER in terminal.output.toPlainText().splitlines(), timeout=timeout)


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
    available = window.workspace_splitter.width() - window.workspace_splitter.handleWidth()
    minimum_chat = min(CHAT_MIN_WIDTH, available - WORKSPACE_MIN_WIDTH)
    assert window.stage.width() >= minimum_chat
    # 默认宽度是分割条的一半（以前写死 720：1920 的窗口里面板 720、会话列 903，
    # 面板反而更窄）；窄窗口里由策略/物理下限兜底。
    panel_min, panel_max = window.workspace_splitter.width_limits()
    assert workspace.width() == max(panel_min, min(default_panel_width(available), panel_max))
    if available - CHAT_MIN_WIDTH >= WORKSPACE_MIN_WIDTH:
        assert workspace.width() == round(available * .5)
    # In the smallest window the sidebar stays open, so the workbench's
    # minimum can occupy more than half of the remaining width.
    assert workspace.width() <= max(WORKSPACE_MIN_WIDTH, window.workspace_column.width())
    window.workspace_splitter.moveSplitter(-100000, 1)
    QApplication.processEvents()
    # Dragging can make the workbench wider than the conversation; the chat
    # keeps its usable minimum rather than imposing a permanent 50% cap.
    assert workspace.width() <= available - minimum_chat
    assert window.workspace_column.width() >= minimum_chat
    assert window.stage.width() >= minimum_chat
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
    # 对话态才显示上下文圆环；这里量的是真实对话里的工具条排布。
    window._set_chat_mode(True)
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
    assert workspace.change_source.currentIndex() == 1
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
    from codepulse.desktop.workspace.desktop_diff import show_turn_diff
    workspace = show_turn_diff(window, '检查点变更', [('deleted.py', 'old line\n', '')])
    assert '-old line' in workspace.diff.toPlainText()
    assert workspace.change_rows[0][1:3] == (0, 1)
    other = window.project / 'other-project'
    other.mkdir()
    window._set_project(other, opened=True)
    wait_until(lambda: workspace._root == other.resolve())
    assert workspace._turn_changes is None
    assert not workspace.change_source.isTabEnabled(1)
    assert '-old line' not in workspace.diff.toPlainText()


def test_changes_empty_state_hides_editor_and_actions_and_restores_them(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_changes()
    wait_until(lambda: not workspace._pending('changes'))
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    assert not workspace.diff.isVisible()
    assert not workspace.open_changed.isVisible()
    assert not workspace.changes_caption.isVisible()
    assert not workspace.change_source.isTabVisible(1)
    workspace.show_turn_changes([('demo.py', 1, 0, '@@ -0,0 +1 @@\n+hello\n')], title='本轮代码变更')
    QApplication.processEvents()
    assert workspace.change_data.isVisible()
    assert workspace.diff.isVisible() and not workspace.open_changed.isVisible()
    assert workspace.change_list.isVisible()
    assert '+hello' in workspace.diff.toPlainText()
    assert workspace.change_source.isTabVisible(1)
    workspace.show_turn_changes([], title='本轮代码变更')
    QApplication.processEvents()
    assert workspace.change_detail.currentWidget() is workspace.change_prompt
    assert not workspace.diff.isVisible() and not workspace.open_changed.isVisible()


def test_project_switch_discards_slow_preview(window, monkeypatch):
    import codepulse.desktop.workspace.desktop_workspace as module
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


def test_settings_preserves_workspace_state_with_the_current_shell(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    if dialog.isWindow():
        # Settings now uses an owned nonmodal window. The workbench remains
        # available underneath; only an embedded page replaces the chat pane.
        assert workspace.isVisible() and workspace.poll_timer.isActive()
        assert window.main_stack.currentWidget() is window.chat_panel
    else:
        assert workspace.isHidden() and not workspace.poll_timer.isActive()
    assert workspace.toggle_button.isChecked()
    assert workspace.requested_open
    dialog.reject()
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


def test_html_preview_is_served_over_loopback_not_file(window):
    """`.html` 预览走本机静态服务，不用 `file://`。

    `file://` 页面在 Chromium 里是不透明源：页内 `<script type="module">` 的外链
    导入不会发起请求，Three.js 类产物打开后只剩 HUD、画布永远不画（实测 canvas
    停在默认 300×150、时间码 00:00）。同一个目录换成 http 之后模块脚本才跑。
    """
    from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
    path = window.project / "scene.html"
    path.write_text("<!DOCTYPE html><p>hi</p>", encoding="utf-8")
    url = HtmlPreview.page_url(path)
    assert url.scheme() == "http"
    assert url.host() in {"127.0.0.1", "localhost"}
    assert url.path().endswith("/scene.html")
    # 面板里打开的必须是这条地址，而不是 file://。
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._html_preview_page is not None
               and str(workspace._html_preview_page._requested.toString()))
    assert workspace._html_preview_page._requested.scheme() == "http"


def test_html_preview_falls_back_to_file_when_the_server_cannot_start(monkeypatch):
    """静态服务起不来（端口耗尽、组件缺失）时退回 file://，不能让预览直接失败。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
    from codepulse.tool import static_preview
    def boom(entry):
        raise ValueError("静态入口探活失败")
    monkeypatch.setattr(static_preview.previews, "start", boom)
    url = HtmlPreview.page_url(Path("C:/tmp/notes.html"))
    assert url.isLocalFile()


def _sample(widget, x, y):
    """离屏渲染一枚控件并取逻辑坐标 (x, y) 的像素颜色。"""
    pixmap = widget.grab()
    image = pixmap.toImage()
    ratio = pixmap.devicePixelRatio() or 1.0
    return image.pixelColor(round(x * ratio), round(y * ratio))


def test_html_preview_covers_the_chromium_lag_strip_with_canvas(window):
    """拖拽变宽面板时 Chromium 的合成帧跟不上，未渲染到的那条区域是透明的。

    这条透明条一路漏到 FileWorkspace 的壁纸玻璃上：亮色海天动态壁纸从页面
    右侧被"拉"出来一竖条（2026-11-14 录屏）。视图活着时 HtmlPreview 必须在
    自己的整个矩形上先铺实心 canvas——正常渲染时被视口完全盖住，只有滞后条
    显出来。视图不在（错误提示页）时不能铺：那一页要保持壁纸玻璃。
    """
    workspace = window.file_workspace
    preview = workspace._html_page()
    try:
        workspace.set_open(True)
        workspace.pages.setCurrentWidget(preview)
        QApplication.processEvents()
        assert preview.isVisible()
        preview.resize(240, 160)
        # 视图不在：不铺 canvas，露出的是壁纸玻璃。
        assert preview.view is None
        bare = _sample(preview, 120, 80)
        assert bare.alpha() == 0 or bare != QColor(theme.token('canvas'))
        # 视图活着（测试里用普通控件替身模拟 Chromium 视口）：整块铺 canvas。
        stub = QWidget(preview)
        stub.setGeometry(preview.rect())
        preview.view = stub
        stub.show()
        QApplication.processEvents()
        assert stub.isVisible()
        covered = _sample(preview, 120, 80)
        assert covered == QColor(theme.token('canvas'))
    finally:
        # shutdown() 会对 view 调 stop()；替身不是真视口，摘掉再走收尾。
        preview.view = None


def test_workspace_browser_covers_the_chromium_lag_strip_in_its_pages_area(window):
    """「浏览器」标签的滞后条同样要被 canvas 盖住，但只盖 pages 区域——
    地址栏那条仍保持壁纸玻璃。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser
    workspace = window.file_workspace
    browser = WorkspaceBrowser(workspace)
    browser.resize(260, 200)
    stub = QWidget(browser.pages)
    browser.view = stub
    browser.pages.addWidget(stub)
    browser.pages.setCurrentWidget(stub)
    browser.show()
    QApplication.processEvents()
    assert stub.isVisible()
    pages_top = browser.pages.mapTo(browser, QPoint()).y()
    covered = _sample(browser, 130, pages_top + 60)
    assert covered == QColor(theme.token('canvas'))
    bar_pixel = _sample(browser, 130, pages_top // 2)
    assert bar_pixel != QColor(theme.token('canvas'))
    browser.deleteLater()


def test_chromium_render_delegate_is_not_left_opaque(window):
    """渲染委托自称不透明时，Qt 会跳过父控件的重绘——兜底铺底等于没写。

    实测：子控件重绘时，清掉 `WA_OpaquePaintEvent` 父控件收到一次全矩形
    重绘；留着就是零次。真机 `QWebEngineView` 里那层 `QQuickWidget` 正是带着
    这一位，所以"拖宽面板漏出壁纸"的兜底一直没被执行到——离屏用例里的替身
    控件不是不透明的，测试绿、真机仍漏。
    """
    from codepulse.desktop.workspace.desktop_workspace_browser import release_opaque_backdrop
    host = QWidget()
    delegate = QWidget(host)          # 替身：QWebEngineView 里的 QQuickWidget
    delegate.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
    release_opaque_backdrop(host)
    assert not delegate.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    host.deleteLater()


def test_browser_pages_is_an_opaque_backplate_only_behind_a_page(window):
    """`pages` 只有在网页页在前面时才铺实心底：空状态页要露出壁纸玻璃。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import BrowserPages
    pages = BrowserPages()
    pages.resize(200, 120)
    empty = QWidget(pages)
    pages.addWidget(empty)
    pages.show()
    QApplication.processEvents()
    assert not pages.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    # 空状态页：不铺底（真机上露出的就是工作台的壁纸玻璃，不是 canvas）。
    assert _sample(pages, 100, 60) != QColor(theme.token('canvas'))
    pages.set_solid(True)
    QApplication.processEvents()
    assert pages.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    assert _sample(pages, 100, 60) == QColor(theme.token('canvas'))
    pages.set_solid(False)
    QApplication.processEvents()
    assert not pages.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    pages.deleteLater()


def test_workspace_browser_backplate_follows_the_current_page(window):
    """网页页在前 → pages 实心；切回空状态页 → 撤掉实心底。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import WorkspaceBrowser
    browser = WorkspaceBrowser(window.file_workspace)
    stub = QWidget(browser.pages)
    browser.view = stub
    browser.pages.addWidget(stub)
    browser.pages.setCurrentWidget(stub)
    assert browser.pages._solid
    browser.pages.setCurrentWidget(browser.empty)
    assert not browser.pages._solid
    browser.view = None
    browser.deleteLater()


def test_file_tree_opens_real_file(window):
    path = window.project / "click.txt"

    path.write_text("opened from tree", encoding="utf-8")
    workspace = window.file_workspace
    workspace.set_open(True)
    wait_until(lambda: workspace.file_model.index(str(path)).isValid())
    workspace.tree.clicked.emit(workspace.file_model.index(str(path)))
    wait_until(lambda: workspace.text.toPlainText() == "opened from tree")


def _ink_bands(widget, left, right, step=2):
    """把 [left, right) 这条竖带里连续有墨迹的行折成 (top, bottom)，逻辑坐标。

    底色按这条带里出现最多的颜色算：工作台的代码区是透明底、行号栏是白底，
    取左上角一个像素当底色会被第一枚字形带偏。
    """
    pixmap = widget.grab()
    image = pixmap.toImage()
    ratio = pixmap.devicePixelRatio() or 1.0
    x0 = max(0, round(left * ratio))
    x1 = min(image.width(), round(right * ratio))
    xs = range(x0, x1, step)
    tally = {}
    for y in range(0, image.height(), step):
        for x in xs:
            colour = image.pixelColor(x, y).rgb()
            tally[colour] = tally.get(colour, 0) + 1
    background = max(tally, key=tally.get) if tally else 0
    bands, start = [], None
    for y in range(image.height()):
        inked = any(image.pixelColor(x, y).rgb() != background for x in xs)
        if inked and start is None:
            start = y
        elif not inked and start is not None:
            bands.append((start / ratio, (y - 1) / ratio))
            start = None
    if start is not None:
        bands.append((start / ratio, (image.height() - 1) / ratio))
    return bands


def test_file_view_line_numbers_sit_on_their_own_lines(window):
    """行号栏挂在**视口**左上角，不是编辑器原点。

    `#fileWorkspace QPlainTextEdit { padding:12px }` 把视口整体内缩；行号栏
    钉在 (0, 0) 时会比代码高出一整块内边距，看着像编号早了一行（2026-11-17
    用户截图）。右缘同样要留在代码左缘以外，不能被内边距顶进正文。
    """
    path = window.project / "mcp.json"
    path.write_text('{\n  "a": [\n    1,\n    2\n  ]\n}\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_file(path)
    wait_until(lambda: workspace.text.toPlainText().startswith('{'))
    editor = workspace.text
    QApplication.processEvents()
    viewport, gutter = editor.viewport(), editor.gutter
    assert viewport.y() > 0, "工作台样式不再给编辑器加内边距的话，这条用例就测不到东西了"
    assert gutter.geometry().top() == viewport.geometry().top()
    assert gutter.geometry().right() < viewport.geometry().left()
    # 再按真实渲染核一遍：每行数字的行带要和它那行代码的行带同高。
    digits = _ink_bands(editor, gutter.geometry().right() - 40, gutter.geometry().right())
    lines = _ink_bands(editor, viewport.geometry().left(), viewport.geometry().left() + 200)
    assert len(lines) >= 5 and len(digits) >= len(lines) - 1
    for index, line in enumerate(lines):
        assert abs((digits[index][0] + digits[index][1]) - (line[0] + line[1])) <= 3, (
            f"第 {index + 1} 行的编号没跟代码同高：编号 {digits[index]}，代码 {line}")


@pytest.mark.parametrize('view', ['file', 'diff', 'read', 'edit'])
def test_code_gutter_renders_on_the_text_baseline(qapp, view):
    from PySide6.QtWidgets import QVBoxLayout
    from codepulse.desktop.workspace.desktop_edit_preview import EditCode
    from codepulse.desktop.workspace.desktop_file_preview import NumberedCode
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode

    host = QWidget()
    original_theme = theme.current()
    theme.set_theme(theme.LIGHT)
    try:
        editor = NumberedCode(host, max_height=125) if view == 'read' else (
            EditCode(host) if view == 'edit' else WorkspaceCode(host))
        QVBoxLayout(host).addWidget(editor)
        rows = [(i, str(i) + (' 中文 segment' * 15 if i == 2 else '')) for i in range(1, 41)]
        if view == 'diff':
            editor.set_diff_bands(True)
            editor.set_patch('@@ -0,0 +1,40 @@\n' + '\n'.join('+' + text for _, text in rows))
        elif view == 'edit':
            editor.set_diff(rows, ['added'] * len(rows))
        elif view == 'read':
            editor.set_rows(rows)
        else:
            editor.setPlainText('\n'.join(text for _, text in rows))
        editor.highlighter.setDocument(None)
        editor.setStyleSheet(editor.styleSheet() + ' QPlainTextEdit { padding-top:7px; color:#101010; }')
        host.setStyleSheet('background:white;')
        host.resize(340, 200)
        host.show()
        qapp.processEvents()
        if view != 'read':
            assert editor.document().findBlockByNumber(editor.line_numbers.index(2)).layout().lineCount() > 1

        for scroll in (0, 5):
            editor.verticalScrollBar().setValue(scroll)
            qapp.processEvents()
            image = editor.grab().toImage()
            scale = image.devicePixelRatio()
            viewport = editor.viewport()
            code_left = viewport.x() + editor.document().documentMargin()
            block = editor.firstVisibleBlock()
            checked = 0
            while block.isValid() and checked < 3:
                number = editor.line_numbers[block.blockNumber()]
                if block.isVisible() and number is not None:
                    top = (editor.blockBoundingGeometry(block).top() + editor.contentOffset().y() + viewport.y())
                    height = block.layout().lineAt(0).height()
                    if top >= viewport.y() and top + height <= viewport.y() + viewport.height():
                        digit_width = editor.fontMetrics().horizontalAdvance(str(number))
                        ys = range(round(top * scale), round((top + height) * scale))

                        def ink_bottom(left, right):
                            xs = range(round(left * scale), round(right * scale))
                            return max(y for y in ys if any(image.pixelColor(x, y).lightness() < 170 for x in xs))

                        gutter_bottom = ink_bottom(4, editor.gutter.width() - (10 if view == 'diff' else 4))
                        code_bottom = ink_bottom(code_left, code_left + digit_width)
                        assert abs(gutter_bottom - code_bottom) <= 1, (view, scroll, number, gutter_bottom, code_bottom)
                        checked += 1
                block = block.next()
            assert checked == 3
    finally:
        host.close()
        theme.set_theme(original_theme)


def open_static_document(workspace, markup):
    """把 HTML 片段喂给静态文档预览（`QTextDocument`），返回该控件。

    `.html` 文件的「预览」已经改走 Chromium（见 `HtmlPreview`）——宽表格、
    背景色这类"静态排版"用例不该再借一份 html 文件当载体，直接在文档控件上
    喂同一段标记即可，测的还是滚动条与像素那几条断言。
    """
    stub = Path(workspace.host.project) / 'static-document.md'
    stub.write_text('# 静态文档\n', encoding='utf-8')
    workspace.open_file(stub)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    preview.setHtml(markup)
    return preview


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


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_document_scrollbars_match_transcript_geometry_hover_and_fade(window, qapp, mode):
    from dataclasses import replace
    from codepulse.desktop.chat.desktop_chat import RevealScrollBar

    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
    workspace = window.file_workspace
    preview = open_static_document(
        workspace,
        '<table width="3000">' + ('<tr><td>RiskGuard</td><td>Directory</td></tr>' * 100) + '</table>')
    vertical, horizontal = preview.verticalScrollBar(), preview.horizontalScrollBar()
    wait_until(lambda: vertical.maximum() > 0 and horizontal.maximum() > 0)
    for bar, orientation in ((vertical, Qt.Orientation.Vertical), (horizontal, Qt.Orientation.Horizontal)):
        assert isinstance(bar, RevealScrollBar)
        handle = bar.handle_rect()
        thickness = handle.width() if orientation == Qt.Orientation.Vertical else handle.height()
        assert thickness == RevealScrollBar.HANDLE_WIDTH
        assert (bar.width() if orientation == Qt.Orientation.Vertical else bar.height()) == (
            window.transcript.verticalScrollBar().width() if orientation == Qt.Orientation.Vertical
            else RevealScrollBar.HORIZONTAL_HEIGHT)
        assert (bar.width() - handle.right() - 1 if orientation == Qt.Orientation.Vertical else
                bar.height() - handle.bottom() - 1) == RevealScrollBar.HANDLE_RIGHT_GAP
        assert bar.FADE_MS == window.transcript.verticalScrollBar().FADE_MS
        colors = {QColor(theme.token(name)).rgb() for name in ('scrollbar', 'scrollbar_hover')}

        def visible_pixels():
            image = bar.grab().toImage()
            ratio = image.devicePixelRatio()
            if orientation == Qt.Orientation.Vertical:
                pixels = [image.pixelColor(x, round(handle.center().y() * ratio)).rgb()
                          for x in range(image.width())]
            else:
                pixels = [image.pixelColor(round(handle.center().x() * ratio), y).rgb()
                          for y in range(image.height())]
            return sum(color in colors for color in pixels), ratio

        QTest.mouseMove(preview.viewport(), preview.viewport().rect().center())
        QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
        QTest.qWait(bar.FADE_MS + 40)
        assert visible_pixels()[0] == 0
        QTest.mouseMove(bar, handle.center())
        QApplication.sendEvent(bar, QEnterEvent(QPointF(handle.center()), QPointF(handle.center()),
                                              QPointF(bar.mapToGlobal(handle.center()))))
        QTest.qWait(bar.FADE_MS + 40)
        assert bar.ink_token() == 'scrollbar_hover'
        ink, ratio = visible_pixels()
        assert ink >= round(4 * ratio)
        bar.sync_handle_hover(QPoint(0, handle.center().y()) if orientation == Qt.Orientation.Vertical
                              else QPoint(handle.center().x(), 0))
        assert bar.ink_token() == 'scrollbar'
        bar.setSliderDown(True)
        QTest.mouseMove(preview.viewport(), preview.viewport().rect().center())
        QApplication.sendEvent(bar, QEvent(QEvent.Type.Leave))
        assert bar.reveal_target() == 1.0
        bar.setSliderDown(False)
        bar.sync_reveal()
        QTest.qWait(bar.FADE_MS + 40)
        assert visible_pixels()[0] == 0
    assert vertical.mapTo(preview, QPoint(vertical.width(), 0)).x() == preview.width()
    assert horizontal.mapTo(preview, QPoint(0, horizontal.height())).y() == preview.height()
    assert preview.mapTo(workspace.pages, QPoint()).y() + preview.height() == workspace.pages.height()
    # Content padding belongs to the document, leaving no outer strip under the scrollbar.
    assert preview.contentsMargins().bottom() == 0
    assert preview.document().documentMargin() >= 12
    horizontal.setValue(horizontal.maximum())
    vertical.setValue(vertical.maximum())
    qapp.processEvents()
    assert horizontal.value() == horizontal.maximum() and vertical.value() == vertical.maximum()


def test_workspace_scrollbar_grab_width_follows_transcript_setting(window):
    from dataclasses import replace
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar
    from codepulse.desktop.workspace.desktop_document_preview import PaginatedPreview

    workspace = window.file_workspace
    workspace.paginated_preview = PaginatedPreview(workspace.pages)
    workspace.pages.addWidget(workspace.paginated_preview)
    for width in (16, 10):
        window._apply_settings(replace(window.preferences, scrollbar_width=width),
                               changed_fields={'scrollbar_width'})
        for area in (workspace.document_preview, workspace.text, workspace.document_text,
                     workspace.change_list, workspace.results, workspace.tree,
                     workspace.workspace_page.tree, workspace.home.artifact_list,
                     workspace.terminal_page.output, workspace.image_scroll,
                     workspace.paginated_preview.scroll):
            for bar in (area.verticalScrollBar(), area.horizontalScrollBar()):
                assert isinstance(bar, RevealScrollBar)
                assert (f'width:{width}px' if bar.orientation() == Qt.Orientation.Vertical else
                        f'height:{RevealScrollBar.HORIZONTAL_HEIGHT}px') in bar.styleSheet()
                assert 'background:transparent' in bar.styleSheet()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_document_scrollbars_overlay_content_without_edge_strips(window, qapp, mode):
    from dataclasses import replace

    window._apply_settings(replace(window.preferences, theme=mode, scrollbar_width=16),
                           changed_fields={'theme', 'scrollbar_width'})
    workspace = window.file_workspace
    fill = '#e0e7ed' if mode == 'light' else '#303842'
    preview = open_static_document(
        workspace,
        f'<table width="3000" bgcolor="{fill}" cellspacing="0" cellpadding="0">'
        + '<tr><td height="32">Content under the scrollbar</td></tr>' * 100
        + '</table>')
    wait_until(lambda: preview.horizontalScrollBar().maximum() > 0)
    qapp.processEvents()
    viewport = preview.viewport().geometry()
    # Both edges belong to the actual content viewport, even with a wide grab
    # target. Transparent CSS alone leaves a reserved white strip here.
    assert viewport.right() == preview.contentsRect().right()
    assert viewport.bottom() == preview.contentsRect().bottom()
    image = preview.grab().toImage()
    ratio = image.devicePixelRatio()
    for point in (QPoint(viewport.right() - 1, viewport.center().y()),
                  QPoint(viewport.right() - 24, viewport.bottom() - 1)):
        assert image.pixelColor(round(point.x() * ratio), round(point.y() * ratio)) == QColor(fill)

    for bar in (preview.verticalScrollBar(), preview.horizontalScrollBar()):
        start = bar.handle_rect().center()
        end = start + (QPoint(0, 60) if bar.orientation() == Qt.Orientation.Vertical else QPoint(60, 0))
        QTest.mouseMove(bar, start)
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(bar, end, delay=20)
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=end)
        assert bar.value() > 0
    preview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    wait_until(preview.horizontalScrollBar().isHidden)
    preview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    wait_until(preview.horizontalScrollBar().isVisible)
    preview.resize(preview.width() - 60, preview.height() - 40)
    qapp.processEvents()
    assert preview.viewport().geometry().right() == preview.contentsRect().right()
    assert preview.viewport().geometry().bottom() == preview.contentsRect().bottom()
    preview.setPlainText('short')
    wait_until(lambda: preview.verticalScrollBar().isHidden() and preview.horizontalScrollBar().isHidden())


def test_document_preview_background_matches_workspace_canvas(window, qapp):
    # 只覆盖 Markdown：`.html` 的「预览」是 Chromium 页面，不再是 QTextDocument
    # （见 test_html_preview_runs_scripts_inside_the_panel）。
    path = window.project / 'preview-background.md'
    path.write_text('# 文档标题\n\n正文。', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)

    def preview_background():
        viewport = workspace.document_preview.viewport()
        point = viewport.mapTo(window, QPoint(viewport.width() // 2, viewport.height() - 20))
        pixels = window.grab().toImage()
        scale = pixels.devicePixelRatio()
        return pixels.pixelColor(round(point.x() * scale), round(point.y() * scale))

    from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token
    for appearance in ('dark', 'light', 'dark'):
        window.apply_theme(appearance)
        qapp.processEvents()
        # Sample empty document space, away from text, borders and scrollbars.
        assert preview_background() == theme.token_color(workspace_bg_token())

    workspace.set_open(False)
    window.apply_theme('light')
    workspace.set_open(True)
    qapp.processEvents()
    assert preview_background() == theme.token_color(workspace_bg_token())


def test_html_preview_runs_scripts_inside_the_panel(window, qapp):
    """`.html` 的「预览」必须是真渲染：canvas 要画出来，脚本要跑。

    QTextDocument 只贴静态文字——单文件网页产物（Three.js 场景之类）在它那里
    是一张纯黑的空页。用户双击产物卡片看到空面板，以为文件坏了。
    """
    scene = window.project / 'scene.html'
    scene.write_text(
        '<!doctype html><html><head><meta charset="utf-8"><title>场景</title></head>'
        '<body style="margin:0;background:#05060a">'
        '<canvas id="c" width="200" height="120"></canvas>'
        '<script>const g=document.getElementById("c").getContext("2d");'
        'g.fillStyle="#ffcc66";g.fillRect(0,0,200,120);'
        'document.title="绘制完成";</script></body></html>', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(scene)
    wait_until(lambda: workspace._preview_kind == 'text', timeout=12)
    assert workspace.view_modes.isTabEnabled(0)
    preview = workspace.pages.currentWidget()
    assert preview is workspace._html_preview_page
    wait_until(lambda: preview.view is not None and preview.view.title() == '绘制完成', timeout=20)

    probe = {}
    preview.view.page().runJavaScript(
        '(function(){const c=document.getElementById("c");const d=c.getContext("2d")'
        '.getImageData(50,50,1,1).data;return [d[0],d[1],d[2]].join(",");})()',
        0, lambda value: probe.setdefault('pixel', value))
    wait_until(lambda: probe.get('pixel') == '255,204,102', timeout=20)

    # 「代码」仍然是源码，两个视图互不影响。
    workspace.view_modes.setCurrentIndex(1)
    qapp.processEvents()
    assert workspace.pages.currentWidget() is workspace.text
    assert '<canvas id="c"' in workspace.text.toPlainText()
    workspace.view_modes.setCurrentIndex(0)
    qapp.processEvents()
    assert workspace.pages.currentWidget() is preview
    # 网页预览里没有可选文字：查找要落到「代码」上，否则按钮点了没反应。
    workspace.code_find.open()
    qapp.processEvents()
    assert workspace.pages.currentWidget() is workspace.text
    assert workspace.code_find.isVisible()


def test_markdown_preview_preserves_structure_code_spacing_and_original_source(window, qapp):
    from PySide6.QtGui import QTextTable

    source = ('# AI 助手接入说明\n\n> 项目路径：`C:\\project\\lab-agent`\n\n'
              '正文 **重点** 和 `inline_code`。\n\n## 调用链路\n\n'
              '```text\nBrowser  frontend/AiAssistant.vue\n'
              '    | fetch("/api/chat/stream")\n    v\nFastAPI  chat_stream\n```\n\n'
              '| 路径 | 状态 |\n| --- | --- |\n| /books | 200 |\n\n'
              '- 模型负责理解意图\n- 后端负责执行业务\n')
    path = window.project / 'markdown-layout.md'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    document = preview.document()
    plain = preview.toPlainText()
    assert '    | fetch("/api/chat/stream")\n    v\nFastAPI' in plain
    assert '```' not in plain and '**重点**' not in plain
    table = next(frame for frame in document.rootFrame().childFrames() if isinstance(frame, QTextTable))
    assert (table.rows(), table.columns()) == (2, 2)
    heading = document.firstBlock().begin().fragment().charFormat().font()
    code = document.find('Browser').charFormat().font()
    inline = document.find('inline_code').charFormat().font()
    assert heading.pixelSize() <= 2 * document.defaultFont().pixelSize()
    from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK
    assert code.families()[0] == inline.families()[0] == WORKSPACE_MONO_FONT_STACK[0]
    assert code.pixelSize() <= document.defaultFont().pixelSize()
    assert any(selection.format.background().color() == theme.token_color('field')
               for selection in preview.extraSelections())
    workspace.view_modes.setCurrentIndex(1)
    assert workspace.text.toPlainText() == source
    workspace.view_modes.setCurrentIndex(0)
    assert path.read_text(encoding='utf-8') == source


def test_markdown_grid_stays_visible_on_all_edges_when_switching_themes(window, qapp):
    from dataclasses import replace
    from PySide6.QtGui import QTextTable
    from codepulse.desktop.workspace.desktop_tables import table_geometry

    source = ('| 事件 | 数据 |\n| --- | --- |\n'
              '| `status` | 正在思考 |\n| `done` | 完成 |\n\n' + '后续正文。\n\n' * 60)
    path = window.project / 'theme-grid.md'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    document = preview.document()
    table = next(frame for frame in document.rootFrame().childFrames() if isinstance(frame, QTextTable))
    preview.setTextCursor(document.find('status'))

    def visible_lines(colors):
        # Count continuous strokes, including both outer edges. A beveled
        # native grid loses its top/left strokes against a light canvas.
        matches = [max(abs(color.red() - border.red()), abs(color.green() - border.green()),
                       abs(color.blue() - border.blue())) < 8 for color in colors]
        return sum(match and (index == 0 or not matches[index - 1])
                   for index, match in enumerate(matches))

    for mode in ('light', 'dark', 'light'):
        window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
        preview.verticalScrollBar().setValue(0)
        qapp.processEvents()
        border = theme.token_color('border_strong')
        layout = document.documentLayout()
        cell = layout.blockBoundingRect(table.cellAt(0, 0).firstCursorPosition().block())
        padding = table.format().cellPadding()
        origin = preview.viewport().mapTo(window, QPoint(0, 0))
        pixels = window.grab().toImage()
        scale = pixels.devicePixelRatio()

        # Round the viewport origin once. At 150% scaling, rounding each
        # translated coordinate separately can skip every other physical pixel.
        ox = round((origin.x() - preview.horizontalScrollBar().value()) * scale)
        oy = round((origin.y() - preview.verticalScrollBar().value()) * scale)
        table_rect, _, _ = table_geometry(document, table)
        horizontal = [pixels.pixelColor(ox + x, oy + round((cell.top() - 4) * scale))
                      for x in range(round((cell.left() - padding - 4) * scale), round(table_rect.right() * scale) + 2)]
        vertical = [pixels.pixelColor(ox + round((cell.left() - 4) * scale), oy + y)
                    for y in range(round((cell.top() - padding - 4) * scale), round(table_rect.bottom() * scale) + 2)]
        assert visible_lines(horizontal) == table.columns() + 1
        assert visible_lines(vertical) == table.rows() + 1
        assert preview.document() is document
        assert preview.textCursor().selectedText() == 'status'
        assert path.read_text(encoding='utf-8') == source


def test_markdown_panel_fonts_keep_clear_native_rendering_and_emphasis(window, qapp):
    from codepulse.desktop.theme import desktop_typography as typography

    path = window.project / 'reading-fonts.md'
    path.write_text('# 标题\n\n正文 **加粗** *斜体* `inline_code`\n\n'
                    '| 表头 | 值 |\n| --- | --- |\n| 内容 | `status` |\n\n'
                    '```text\n确认预约 / ASCII glyphs 0123\n```\n', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    document = workspace.document_preview.document()
    assert workspace.text.font().pixelSize() == workspace.text.CODE_FONT_SIZE
    assert workspace.text.font().styleStrategy() == typography.TEXT_STRATEGY
    for appearance in ('light', 'dark'):
        window.apply_theme(appearance)
        qapp.processEvents()
        for text, mono in [('正文', False), ('加粗', False), ('斜体', False),
                           ('inline_code', True), ('status', True), ('确认预约', True)]:
            style = document.find(text).charFormat()
            expected = (typography.workspace_mono_font(window.preferences.chat_font_size, scaled=False) if mono
                        else typography.text_font(window.preferences.chat_font_size,
                                                  family=window.preferences.chat_font_family, scaled=False))
            assert style.font().families() == expected.families()
            assert style.fontStyleStrategy() == expected.styleStrategy()
            assert style.fontHintingPreference() == expected.hintingPreference()
            assert style.fontStyleHint() == expected.styleHint()
            assert style.font().pixelSize() == expected.pixelSize()
            assert style.fontFixedPitch() == mono
        assert document.find('加粗').charFormat().fontWeight() == 700
        assert document.find('表头').charFormat().fontWeight() == 700
        assert document.find('斜体').charFormat().fontItalic()


def test_markdown_panel_font_size_updates_without_rebuilding_frames(window, qapp):
    from dataclasses import replace
    from codepulse.desktop.chat.desktop_markdown import markdown_code_frames

    source = '# 标题\n\n正文 `inline_code`\n\n```text\n代码内容\n```\n\n---\n\n结尾\n'
    path = window.project / 'reading-scale.md'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    document = preview.document()
    frames = tuple(markdown_code_frames(document.rootFrame()))
    cursor = document.find('代码内容')
    preview.setTextCursor(cursor)
    preferences = window.preferences
    try:
        for size in (18, 12, 24, 14):
            window._apply_appearance(replace(preferences, chat_font_size=size), fields={'chat_font_size'})
            qapp.processEvents()
            assert document.find('正文').charFormat().font().pixelSize() == size
            assert document.find('inline_code').charFormat().font().pixelSize() == size
            assert document.find('代码内容').charFormat().font().pixelSize() == size
            assert tuple(markdown_code_frames(document.rootFrame())) == frames
            from codepulse.desktop.chat.desktop_markdown import RULE_BLOCK
            rule = document.firstBlock()
            while rule.isValid() and not rule.blockFormat().boolProperty(RULE_BLOCK):
                rule = rule.next()
            assert rule.isValid() and rule.blockFormat().topMargin() == 12
            assert preview.textCursor().selectedText() == '代码内容'
            assert path.read_text(encoding='utf-8') == source
    finally:
        window._apply_appearance(preferences, fields={'chat_font_size'})


def test_markdown_inline_code_colors_follow_theme_together(window, qapp):
    from PySide6.QtGui import QTextCursor
    from codepulse.desktop.chat.desktop_markdown import CODE_FRAME

    source = ('正文 `inline code`。\n\n| 事件 | 数据 |\n| --- | --- |\n'
              '| `tool start` | `{"type": "status"}` |\n\n```text\ncode block\n```\n')
    path = window.project / 'inline-background.md'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    document = preview.document()
    from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK
    for appearance in ('light', 'dark', 'light'):
        window.apply_theme(appearance)
        qapp.processEvents()
        assert preview.document() is document
        for text in ('inline code', 'tool start', '{"type": "status"}'):
            match = document.find(text)
            assert match.hasSelection()
            assert match.charFormat().font().families()[0] == WORKSPACE_MONO_FONT_STACK[0]
            overlay = next(selection for selection in preview.extraSelections()
                           if selection.cursor.selectionStart() <= match.selectionStart()
                           and selection.cursor.selectionEnd() >= match.selectionEnd())
            assert overlay.format.foreground().color() == theme.token_color('inline_code')
            assert overlay.format.background().color() == theme.token_color('field')
            # Check the rendered highlight too, rather than only the palette.
            cursor = QTextCursor(document)
            cursor.setPosition(match.selectionStart() + text.index(' '))
            left = preview.cursorRect(cursor)
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter)
            right = preview.cursorRect(cursor)
            point = preview.viewport().mapTo(window, QPoint((left.x() + right.x()) // 2, left.center().y()))
            pixels = window.grab().toImage()
            scale = pixels.devicePixelRatio()
            assert pixels.pixelColor(round(point.x() * scale), round(point.y() * scale)) == theme.token_color('field')
        frame = next(frame for frame in document.rootFrame().childFrames()
                     if frame.frameFormat().boolProperty(CODE_FRAME))
        assert frame.frameFormat().background().style() == Qt.BrushStyle.NoBrush
    workspace.copy_content()
    assert QApplication.clipboard().text() == preview.toPlainText()
    assert path.read_text(encoding='utf-8') == source


def test_markdown_reading_page_centers_on_expand_and_reflows_after_restore(window, qapp):
    from codepulse.desktop.chat.desktop_markdown import CODE_FRAME, READING_WIDTH

    source = ('# Reading page\n\n> Project: `lab-agent`\n> Updated: 2026-10-28\n\n'
              'A paragraph with **emphasis**.\n\n## Call flow\n\n'
              '```text\nBrowser\n    | fetch()\n    v\nFastAPI\n```\n\n---\n\nAfter code.\n')
    path = window.project / 'centered-reading.md'
    path.write_text(source, encoding='utf-8')
    panel = window.file_workspace
    panel.open_file(path)
    wait_until(lambda: panel.pages.currentWidget() is panel.document_preview)
    preview = panel.document_preview
    assert 'Project: lab-agent\nUpdated: 2026-10-28' in preview.toPlainText()
    cursor = preview.document().find('fetch()')
    preview.setTextCursor(cursor)
    selected = cursor.selectedText()
    panel.toggle_expanded()
    for width in (1800, 1000, 1800):
        window.resize(width, 960)
        qapp.processEvents()
        root = preview.document().rootFrame()
        style = root.frameFormat()
        side = max(20, (preview.viewport().width() - READING_WIDTH) / 2)
        assert style.leftMargin() == style.rightMargin() == side
        assert abs(preview.document().documentLayout().blockBoundingRect(preview.document().firstBlock()).width()
                   - min(READING_WIDTH, preview.viewport().width() - 40)) <= 1
        assert preview.textCursor().selectedText() == selected
    frame = next(frame for frame in preview.document().rootFrame().childFrames()
                 if frame.frameFormat().boolProperty(CODE_FRAME))
    bounds = preview.document().documentLayout().frameBoundingRect(frame)
    block = preview.document().find('Browser').block()
    text_bounds = preview.document().documentLayout().blockBoundingRect(block)
    assert text_bounds.left() - bounds.left() >= 12
    assert text_bounds.top() - bounds.top() >= 12
    assert frame.frameFormat().background().style() == Qt.BrushStyle.NoBrush
    assert 'Browser\n    | fetch()\n    v\nFastAPI' in preview.toPlainText()
    assert preview.document().find('After code.').hasSelection()
    panel.toggle_expanded()
    qapp.processEvents()
    assert preview.textCursor().selectedText() == selected
    panel.view_modes.setCurrentIndex(1)
    assert panel.text.toPlainText() == source
    panel.view_modes.setCurrentIndex(0)
    # 换成非 Markdown 的静态文档时不该继续按阅读页留白（`.html` 文件已改走
    # Chromium，这条复位语义仍由静态文档控件自己负责）。
    panel.document_preview.setHtml('<p>HTML preview</p>')
    assert preview.toPlainText() == 'HTML preview'
    assert preview.document().rootFrame().frameFormat().leftMargin() == 16


@pytest.mark.parametrize('content', [
    '确认预约 / 确认预订 / 确定预约 / 就这样预约 / 确认提交',
    'ASCII glyphs gyjpq\n\n    indented line',
])
def test_markdown_code_card_has_balanced_padding_and_subtle_corners(window, qapp, content):
    from codepulse.desktop.chat.desktop_markdown import CODE_FRAME

    path = window.project / 'code-card.md'
    source = f'```text\n{content}\n```\n'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    preview = workspace.document_preview
    document = preview.document()
    for appearance in ('dark', 'light'):
        window.apply_theme(appearance)
        qapp.processEvents()
        frame = next(frame for frame in document.rootFrame().childFrames()
                     if frame.frameFormat().boolProperty(CODE_FRAME))
        style = frame.frameFormat()
        area = document.documentLayout().frameBoundingRect(frame).adjusted(
            0, style.topMargin(), 0, -style.bottomMargin())
        first = document.findBlock(frame.firstPosition())
        last = document.findBlock(frame.lastPosition())
        layout = document.documentLayout()
        above = layout.blockBoundingRect(first).top() - area.top()
        below = area.bottom() - layout.blockBoundingRect(last).bottom()
        assert min(above, below) > 0 and abs(above - below) <= 3
        area.translate(-preview.horizontalScrollBar().value(), -preview.verticalScrollBar().value())
        # Capture the window so the transparent rounded corners include the
        # canvas painted by the ancestor, as they do on screen.
        origin = preview.viewport().mapTo(window, QPoint())
        area.translate(origin.x(), origin.y())
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()

        def color_at(x, y):
            return image.pixelColor(round(x * ratio), round(y * ratio))

        from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token
        assert color_at(area.left(), area.top()) == theme.token_color(workspace_bg_token())
        assert color_at(area.left() + 6, area.top() + 6) == theme.token_color('field')
        # Syntax colours vary by theme. Check both ends of the painted text
        # against the field, independently of glyph ascenders and descenders.
        field = theme.token_color('field')
        left, right = round((area.left() + 6) * ratio), round((area.right() - 6) * ratio)
        top, bottom = round((area.top() + 1) * ratio), round((area.bottom() - 1) * ratio)
        rows = []
        for y in range(top, bottom):
            for x in range(left, right):
                color = image.pixelColor(x, y)
                if sum(abs(a - b) for a, b in zip(color.getRgb()[:3], field.getRgb()[:3])) > 150:
                    rows.append(y)
                    break
        assert rows, 'code text must remain visible'
        assert above - 2 <= (rows[0] - top) / ratio <= above + first.layout().lineAt(0).height()
        assert below - 2 <= (bottom - 1 - rows[-1]) / ratio <= below + last.layout().lineAt(0).height()
    assert content in preview.toPlainText()
    cursor = document.find(content.splitlines()[0])
    preview.setTextCursor(cursor)
    preview.copy()
    assert QApplication.clipboard().text() == content.splitlines()[0]
    assert path.read_text(encoding='utf-8') == source


def test_unchanged_diff_is_reused_and_disk_edits_invalidate_it(window, monkeypatch):
    import codepulse.desktop.workspace.desktop_workspace_data as module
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
    import codepulse.desktop.workspace.desktop_workspace as module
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
    from PySide6.QtCore import QEvent
    from codepulse.desktop.workspace.desktop_workspace import WORKSPACE_RESIZE_GRIP

    workspace = window.file_workspace
    workspace.set_open(True)
    QApplication.processEvents()
    assert workspace.isVisible()
    assert workspace.divider.parentWidget() is workspace
    assert workspace.divider.isVisible()
    assert workspace.divider.testAttribute(Qt.WidgetAttribute.WA_Hover)
    assert workspace.divider.hasMouseTracking()
    assert workspace.divider.width() == WORKSPACE_RESIZE_GRIP
    assert workspace.divider.geometry().height() == workspace.height()
    assert workspace.divider.geometry().left() == 0
    # 静息态画 1 物理像素淡色分隔线，悬停态提亮、离开后恢复静息亮度，相邻 x=1 保持透明。
    idle = workspace.divider.grab().toImage()
    middle = idle.height() // 2
    assert idle.pixelColor(0, middle).alpha() > 0
    assert idle.pixelColor(1, middle).alpha() == 0
    assert idle.pixelColor(0, middle) != idle.pixelColor(1, middle)
    # 悬停态提亮分隔线，离开后恢复静息态。
    QApplication.sendEvent(workspace.divider, QEvent(QEvent.Type.HoverEnter))
    QApplication.processEvents()
    hovered = workspace.divider.grab().toImage()
    assert hovered.pixelColor(0, middle) != idle.pixelColor(0, middle)
    assert hovered.pixelColor(1, middle) == idle.pixelColor(1, middle)
    QApplication.sendEvent(workspace.divider, QEvent(QEvent.Type.HoverLeave))
    QApplication.processEvents()
    after_leave = workspace.divider.grab().toImage()
    assert after_leave.pixelColor(0, middle) == idle.pixelColor(0, middle)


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
    assert workspace.tabs.count() == 1
    assert workspace.tabs.tabText(0) == "变更"
    assert workspace._tab_kind(0) == workspace.TAB_CHANGES
    assert workspace.pages.currentWidget() is workspace.changes_page
    assert workspace.viewer_name.text() == "工作区变更"
    assert workspace.viewer_bar.isHidden()
    workspace.close_tab(0)
    assert not workspace.requested_open
    assert workspace.isHidden()
    assert workspace.tabs.count() == 0
    workspace.set_open(True)
    assert workspace.tabs.count() == 1
    assert workspace.pages.currentWidget() is workspace.home


def test_closing_last_new_tab_closes_panel_and_reopening_creates_new_tab(window, qapp):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QHoverEvent
    from PySide6.QtWidgets import QTabBar
    workspace = window.file_workspace
    workspace.set_open(True)
    assert workspace.isVisible()
    assert workspace.tabs.count() == 1
    assert workspace._tab_kind(0) == workspace.TAB_HOME

    close = workspace.tabs.tabButton(0, QTabBar.ButtonPosition.RightSide)
    assert close is not None and not close.isVisible()
    tab_center = QPointF(workspace.tabs.tabRect(0).center())
    QApplication.sendEvent(workspace.tabs, QHoverEvent(QEvent.Type.HoverMove, tab_center, tab_center))
    qapp.processEvents()
    assert close.isVisible()
    close.click()
    qapp.processEvents()

    assert not workspace.requested_open
    assert workspace.isHidden()
    assert workspace.tabs.count() == 0
    assert workspace.toggle_button.isVisible()
    assert not workspace.toggle_button.isChecked()

    workspace.toggle_button.click()
    qapp.processEvents()

    assert workspace.requested_open
    assert workspace.isVisible()
    assert workspace.tabs.count() == 1
    assert workspace.tabs.tabText(0) == "新标签页"
    assert workspace._tab_kind(0) == workspace.TAB_HOME
    assert workspace.pages.currentWidget() is workspace.home

    # 从「新标签页」进入浏览器后只剩这一张标签时点 ×，同样直接关闭右侧面板。
    workspace.open_in_browser()
    assert workspace.tabs.count() == 1
    assert workspace._tab_kind(0) == workspace.TAB_BROWSER
    workspace.tabs.tabButton(0, QTabBar.ButtonPosition.RightSide).click()
    qapp.processEvents()
    assert not workspace.requested_open
    assert workspace.isHidden()
    assert workspace.tabs.count() == 0

    workspace.toggle_button.click()
    qapp.processEvents()
    assert workspace.isVisible()
    assert workspace.tabs.count() == 1
    assert workspace._tab_kind(0) == workspace.TAB_HOME

    # 展开态点「新标签页」的 × 同样先还原布局再收起，且再开时不会多出重复标签。
    workspace.toggle_expanded()
    assert workspace.expanded
    workspace.tabs.tabButton(0, QTabBar.ButtonPosition.RightSide).click()
    qapp.processEvents()
    assert not workspace.expanded
    assert workspace.isHidden()
    assert workspace.tabs.count() == 0

    workspace.new_tab()
    qapp.processEvents()
    assert workspace.isVisible()
    assert workspace.tabs.count() == 1
    assert workspace._tab_kind(0) == workspace.TAB_HOME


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


def test_opening_file_while_panel_closed_uses_first_tab(window, qapp):
    """右侧面板未打开时点击文件，应直接作为第一个标签打开，不残留空「新标签页」。"""
    first = window.project / "first.md"
    first.write_text("# first\n", encoding="utf-8")
    second = window.project / "second.md"
    second.write_text("# second\n", encoding="utf-8")
    third = window.project / "third.md"
    third.write_text("# third\n", encoding="utf-8")
    workspace = window.file_workspace
    assert not workspace.requested_open
    assert workspace.isHidden()

    workspace.open_file(first)
    wait_until(lambda: workspace._preview_kind == "text" and workspace.active_path == first)
    assert workspace.tabs.count() == 1
    assert workspace.tabs.currentIndex() == 0
    assert workspace._tab_kind(0) == workspace.TAB_FILE
    assert workspace.tabs.tabText(0) == first.name
    assert workspace.viewer_bar.isVisible()

    # 关掉唯一的标签会收起右侧栏；再次从收起态打开文件，同样直接是第一个标签。
    workspace.close_tab(0)
    assert not workspace.requested_open
    assert workspace.tabs.count() == 0

    workspace.open_file(second)
    wait_until(lambda: workspace._preview_kind == "text" and workspace.active_path == second)
    assert workspace.tabs.count() == 1
    assert workspace.tabs.currentIndex() == 0
    assert workspace._tab_kind(0) == workspace.TAB_FILE
    assert workspace.tabs.tabText(0) == second.name

    # 收起面板但仍保留已有文件标签时，再点另一个文件不能覆盖原有标签。
    workspace.set_open(False)
    workspace.open_file(third)
    wait_until(lambda: workspace._preview_kind == "text" and workspace.active_path == third)
    assert workspace.tabs.count() == 2
    assert workspace.tabs.currentIndex() == 1
    assert workspace.tabs.tabText(0) == second.name
    assert workspace.tabs.tabText(1) == third.name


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


@pytest.mark.parametrize('action,kind', [(0, 'browser'), (1, 'workspace'), (2, 'changes'), (3, 'terminal')])
def test_home_action_replaces_current_tab_and_close_button_still_works(window, monkeypatch, action, kind):
    from PySide6.QtWidgets import QTabBar
    from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal
    monkeypatch.setattr(WorkspaceTerminal, 'focus_input', lambda self: None)
    workspace = window.file_workspace
    workspace.set_open(True)
    index = workspace.new_tab()
    count = workspace.tabs.count()
    close = workspace.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
    workspace.home.actions[action].click()
    assert workspace.tabs.count() == count
    assert workspace.tabs.currentIndex() == index
    assert workspace._tab_kind(index) == kind
    close.click()
    assert workspace.tabs.count() == count - 1
    assert workspace._tab_kind(workspace.tabs.currentIndex()) == workspace.TAB_HOME


def test_multiple_browser_tabs_keep_pages_titles_and_navigation_separate(window):
    from PySide6.QtWidgets import QTabBar
    workspace = window.file_workspace
    workspace.set_open(True)
    first_index = workspace.open_in_browser()
    first = workspace.browser_page
    first_file = window.project / 'first.html'
    second_file = window.project / 'second.html'
    first_file.write_text('<title>First browser</title><p>first page</p>', encoding='utf-8')
    second_file.write_text('<title>Second browser</title><p>second page</p>', encoding='utf-8')
    first.open_path(first_file)
    wait_until(lambda: first.view.title() == 'First browser', timeout=12)
    second_index = workspace.new_tab()
    count = workspace.tabs.count()
    workspace.home.actions[0].click()
    second = workspace.browser_page
    assert workspace.tabs.count() == count
    assert workspace.tabs.currentIndex() == second_index
    assert second is not first and second.view is None
    second.open_path(second_file)
    wait_until(lambda: second.view.title() == 'Second browser'
               and workspace.tabs.tabText(second_index) == 'Second browser', timeout=12)
    assert second.view is not first.view
    assert workspace.tabs.tabText(first_index) == 'First browser'
    assert workspace.tabs.tabText(second_index) == 'Second browser'
    workspace.tabs.setCurrentIndex(first_index)
    assert workspace.pages.currentWidget() is first
    assert workspace.browser_page is first
    assert first.view.url().path().endswith('/first.html')
    assert first._entry_url.toLocalFile() and Path(first._entry_url.toLocalFile()) == first_file
    # A background title update must only rename its own tab.
    second._title_changed('Updated second browser')
    assert workspace.tabs.tabText(first_index) == 'First browser'
    assert workspace.tabs.tabText(second_index) == 'Updated second browser'
    workspace.tabs.tabButton(second_index, QTabBar.ButtonPosition.RightSide).click()
    assert workspace.pages.currentWidget() is first
    assert first.view.title() == 'First browser'
    assert first.view.url().path().endswith('/first.html')
    assert first._entry_url.toLocalFile() and Path(first._entry_url.toLocalFile()) == first_file
    assert workspace.open_in_browser() != first_index
    assert workspace.browser_page is not first


def test_new_terminal_tab_has_independent_state(window, monkeypatch):
    from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal
    monkeypatch.setattr(WorkspaceTerminal, 'focus_input', lambda self: None)
    workspace = window.file_workspace
    workspace.set_open(True)
    first_index = workspace.open_terminal()
    first = workspace.terminal_page
    first.output.setPlainText('first terminal')
    workspace.new_tab()
    second_index = workspace.open_terminal()
    second = workspace.terminal_page
    assert second is not first
    assert second.output.toPlainText() == ''
    workspace.close_tab(second_index)
    workspace.tabs.setCurrentIndex(first_index)
    assert workspace.terminal_page is first
    assert first.output.toPlainText() == 'first terminal'


def test_terminal_tab_runs_commands_in_a_persistent_shell(window):
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    index = workspace.tabs.currentIndex()
    assert workspace._tab_kind(index) == workspace.TAB_TERMINAL
    assert workspace.tabs.tabText(index) == 'xterm-256color'
    terminal = workspace.terminal_page
    terminal_ready(terminal)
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


def test_first_open_terminal_warms_before_show_without_host_layout_request(window, monkeypatch):
    """即便启动期跳过了预热，面板展开前也必须先预热终端，首次与后续打开终端的布局开销一致。"""
    from PySide6.QtCore import QEvent, QObject
    from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal

    monkeypatch.setattr(WorkspaceTerminal, 'focus_input', lambda self: None)
    workspace = window.file_workspace
    assert not workspace._terminal_warmed
    workspace.set_open(True)
    assert workspace._terminal_warmed
    QTest.qWait(200)

    class Spy(QObject):
        def __init__(self):
            super().__init__()
            self.host_layouts = 0
            self.terminal_events = []

        def eventFilter(self, obj, event):
            if obj is window and event.type() == QEvent.Type.LayoutRequest:
                self.host_layouts += 1
            elif obj in (workspace.terminal_page, workspace.terminal_page.output) and event.type() in (
                QEvent.Type.LayoutRequest, QEvent.Type.PolishRequest,
            ):
                self.terminal_events.append(event.type())
            return False

    spy = Spy()
    window.installEventFilter(spy)
    workspace.terminal_page.installEventFilter(spy)
    workspace.terminal_page.output.installEventFilter(spy)
    try:
        index = workspace.open_terminal()
        QTest.qWait(50)
        first_host_layouts = spy.host_layouts
        assert spy.terminal_events == []

        spy.host_layouts = 0
        workspace.close_tab(index)
        workspace.set_open(True)
        QTest.qWait(50)
        spy.host_layouts = 0
        workspace.open_terminal()
        QTest.qWait(50)
        assert first_host_layouts == spy.host_layouts
        assert spy.terminal_events == []
    finally:
        window.removeEventFilter(spy)
        workspace.terminal_page.removeEventFilter(spy)
        workspace.terminal_page.output.removeEventFilter(spy)


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize("kind", ["folder", "folder_open", "file", "code", "directory", "project",
                                   "workspace", "refresh", "search", "image", "html_color",
                                   "css_color", "javascript_color", "typescript_color", "react_color",
                                   "vue_color", "json_color", "xml_color", "database_color", "shell_color",
                                   "code_color", "java_color", "pdf_color", "document_color", "sheet_color", "presentation_color",
                                   "text_color", "file_color", "archive_color", "markdown_color",
                                   "python", "config_color", "image_color", "video_color",
                                   "audio_color", "vector_color"])
def test_workspace_icons_keep_all_edges_at_high_dpi(qapp, kind, dpr):
    from codepulse.desktop.workspace.desktop_workspace import icon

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
    corner = QPoint(tree.viewport().width()-10, tree.viewport().height()-10)

    def hover_at(pos):
        """把光标「放到」pos：直接投递给 viewport 一个 HoverMove。

        不用 `QTest.mouseMove`：hover 状态要等平台层把「光标位置变了」翻译成
        HoverMove 才生效，抓图稍早就会拍到上一帧（实测要连发两三次才对），
        在无焦点 / 半透明窗口下还会整个丢掉。这里投的就是 Qt 之后会投给
        viewport 的那个事件，结果确定。
        """
        viewport = tree.viewport()
        QApplication.sendEvent(viewport, QHoverEvent(
            QEvent.Type.HoverMove, QPointF(pos), QPointF(viewport.mapToGlobal(pos)), QPointF(corner)))
        QApplication.processEvents()

    hover_at(branch)

    from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token
    bg_color = theme.token_color(workspace_bg_token())

    def check_row(index, expected, *, check_pill_corner=False):
        row = tree.visualRect(index)
        # 抓 viewport，不抓 window：这个窗口是半透明的顶层窗口，`window.grab()`
        # 会在绘制**之前**把子控件的 WA_UnderMouse 清掉，`::item:hover` 就永远
        # 拍不出来，hover 断言必然假失败。抓 leaf 子控件没有这个副作用。
        shot = tree.viewport().grab().toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        # 行没上色时 viewport 这一格是透明的（底色其实由面板画），补一层工作台底色，
        # 才是屏幕上看到的样子。
        image = QImage(shot.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(shot.devicePixelRatio())
        image.fill(bg_color)
        painter = QPainter(image)
        painter.drawImage(0, 0, shot)
        painter.end()
        ratio = shot.devicePixelRatio()
        mid_y = round(row.center().y() * ratio)
        # Sample along the row midline so oval pill corners do not interfere;
        # the outer corner itself must show the rounded-off workspace background.
        for x in (4, row.left() - tree.indentation() + 4, row.left() + 2):
            assert image.pixelColor(round(x * ratio), mid_y) == expected
        if check_pill_corner:
            assert image.pixelColor(round(2 * ratio), round((row.top() + 2) * ratio)) == bg_color
        return image, ratio

    selected = theme.token_color('sidebar_selected' if theme.is_dark() else 'session_selected')
    image, ratio = check_row(index, selected, check_pill_corner=True)

    def arrow_pixels(image, ratio, background=selected):
        return [(x, y) for x in range(-6, 7) for y in range(-6, 7)
                if image.pixelColor(round((branch.x()+x)*ratio), round((branch.y()+y)*ratio)) != background]

    closed = arrow_pixels(image, ratio)
    assert closed, 'Selected folders must retain their expand arrow'
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=branch)
    QApplication.processEvents()
    assert tree.isExpanded(index)
    image, ratio = check_row(index, selected, check_pill_corner=True)
    opened = arrow_pixels(image, ratio)
    assert opened and opened != closed
    leaf = page.file_model.index(str(path))
    tree.setCurrentIndex(leaf)
    row = tree.visualRect(leaf)
    hover_at(QPoint(row.left()-tree.indentation()//2, row.center().y()))
    check_row(leaf, selected, check_pill_corner=True)
    tree.clearSelection()
    hover_at(branch)
    # Hovering only the arrow highlights the whole row evenly: no separate
    # rectangular swatch around the branch, and nothing left behind on leave.
    hover = theme.token_color('sidebar_hover')
    image, ratio = check_row(index, hover, check_pill_corner=True)
    assert arrow_pixels(image, ratio, hover)
    hover_at(corner)
    image, ratio = check_row(index, bg_color)
    assert arrow_pixels(image, ratio, bg_color)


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


def test_toolbar_workspace_toggle_steps_aside_while_the_panel_is_open(window):
    """面板打开后，太阳（主题开关）旁边那枚「右侧栏」开关必须让位。

    收起入口已经在面板自己的标题栏里（`close_panel`），顶栏再挂一枚同语义的
    开关就是重复件（用户截图指出太阳右边那枚要去掉）。反过来，面板收起时它
    必须回来：除了 Ctrl+B / 视图菜单，这是鼠标唯一能点到的重新打开入口。
    """
    workspace = window.file_workspace
    button = workspace.toggle_button
    assert button.parent() is window.topbar
    workspace.set_open(False)
    QApplication.processEvents()
    assert not button.isHidden(), "面板收起时顶栏必须留着打开开关"

    workspace.set_open(True)
    QApplication.processEvents()
    assert not workspace.isHidden()
    assert button.isHidden(), "面板打开后顶栏仍留着重复的面板开关"
    assert workspace.close_panel.isVisibleTo(window), "面板自己的收起开关必须还在"

    # 隐藏只作用于顶栏那枚：快捷键 / 视图菜单走的是同一条 toggled 路径。
    window._toggle_file_workspace()
    QApplication.processEvents()
    assert not workspace.requested_open
    assert not button.isHidden(), "面板收起后开关没有回来"


def test_image_preview_paints_a_rounded_media_card(window):
    """图片页与视频页同一档圆角：四角露底、中心仍是画面。

    2026-11-18 起图片不再是一块直角色块：圆角 + 一像素描边 + 极淡投影，
    与视频卡片共用 `theme.paint_media_shadow` 和同一个 12px 半径。
    """
    path = window.project / "rounded.png"
    picture(path)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "image")
    canvas = workspace.canvas
    canvas.update()
    QApplication.processEvents()
    shot = canvas.grab().toImage()
    scale = shot.devicePixelRatio()

    def pixel(x, y):
        ix = min(max(round(x * scale), 0), shot.width() - 1)
        iy = min(max(round(y * scale), 0), shot.height() - 1)
        return shot.pixelColor(ix, iy)

    target = canvas.target
    assert pixel(target.center().x(), target.center().y()).name() == "#0000ff"
    outside = pixel(2, 2)          # 画布底色（透明），投影不会铺到这里
    for x, y in ((target.x() + .5, target.y() + .5),
                 (target.right() - .5, target.y() + .5),
                 (target.x() + .5, target.bottom() - .5),
                 (target.right() - .5, target.bottom() - .5)):
        corner = pixel(x, y)
        assert abs(corner.alpha() - outside.alpha()) <= 40, (x, y, corner.name(), outside.name())


def test_image_card_hugs_the_stage_margin_instead_of_floating(window):
    """图片页的卡片总有一对边贴到 `STAGE_MARGIN`，不会又飘回去。

    2026-11-18 第三轮反馈：屏幕小时图片按高度缩，左右只剩 (面板-卡片)/2 的
    富余边，24/16 两版都嫌远；留白收到 8 之后，紧的那一侧必须正好是 8。
    """
    from codepulse.desktop.workspace.desktop_video import STAGE_MARGIN

    path = window.project / "hug.png"
    # 大图才会走"缩到适应"，小图（小于面板）不放大，边距是居中的富余量。
    image = QImage(1600, 900, QImage.Format.Format_ARGB32)
    image.fill(QColor("blue"))
    assert image.save(str(path))
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == "image")
    scroll = workspace.image_scroll
    for size in ((500, 291), (760, 520)):
        scroll.setGeometry(0, 0, *size)
        QApplication.processEvents()
        workspace._size_image()
        QApplication.processEvents()
        viewport = scroll.viewport()
        target = workspace.canvas.target
        margins = (target.left(), viewport.width() - 1 - target.right(),
                   target.top(), viewport.height() - 1 - target.bottom())
        assert min(margins) == pytest.approx(STAGE_MARGIN, abs=1), (size, margins)
        # 等比：卡片宽高比忠实原图，不被拉扁。
        assert abs(target.width() / target.height() - 1600 / 900) < .02, (size, target)


def test_workspace_code_scrollbars_hug_outer_edges_despite_padding(window, qapp):
    """Padded workspace editors still dock overlay scrollbars to the outer right/bottom edges."""
    from PySide6.QtWidgets import QPlainTextEdit
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar

    path = window.project / 'scroll_edge.py'
    path.write_text('\n'.join(f'line_{i} = {i}' for i in range(120)), encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_file(path)
    wait_until(lambda: workspace.text.toPlainText().startswith('line_0'))
    qapp.processEvents()

    editor = workspace.text
    vertical = editor.verticalScrollBar()
    assert isinstance(vertical, RevealScrollBar)
    assert vertical.maximum() > 0
    assert editor.viewport().geometry().right() < editor.rect().right()
    assert vertical.geometry().right() == editor.rect().right()
    assert vertical.geometry().top() == editor.rect().top()
    # The right panel reserves the lower 8 px for its rounded corner.
    assert vertical.geometry().bottom() == editor.rect().bottom() - 8

    doc_text = workspace.document_text
    doc_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    doc_text.setPlainText('\n'.join('wide_column ' * 40 for _ in range(80)))
    workspace.pages.setCurrentWidget(doc_text)
    wait_until(lambda: doc_text.verticalScrollBar().maximum() > 0 and doc_text.horizontalScrollBar().maximum() > 0)
    qapp.processEvents()
    vbar, hbar = doc_text.verticalScrollBar(), doc_text.horizontalScrollBar()
    assert vbar.geometry().right() == doc_text.rect().right()
    assert hbar.geometry().bottom() == doc_text.rect().bottom()
    assert hbar.geometry().right() == vbar.geometry().left() - 1


def test_workspace_code_wraps_on_shrink_and_keeps_numbers_at_first_line(window, qapp):
    """Shrinking the right panel wraps code instead of sliding it behind line numbers."""
    from PySide6.QtGui import QTextOption
    from PySide6.QtWidgets import QPlainTextEdit

    long_line = 'sys.path.insert(0, ' + repr('segment/' * 18) + ')'
    source = f'import sys\n{long_line}\nprint("done")\n'
    path = window.project / 'wrap_check.py'
    path.write_text(source, encoding='utf-8')
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_file(path)
    wait_until(lambda: workspace.text.toPlainText() == source)
    qapp.processEvents()

    for code in (workspace.text, workspace.diff):
        assert code.lineWrapMode() == QPlainTextEdit.LineWrapMode.WidgetWidth
        assert code.wordWrapMode() == QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere
        assert code.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff

    editor = workspace.text
    splitter = window.workspace_splitter
    available = max(1, splitter.width() - splitter.handleWidth())
    splitter.setSizes([available - WORKSPACE_MIN_WIDTH, WORKSPACE_MIN_WIDTH])
    qapp.processEvents()

    assert editor.horizontalScrollBar().maximum() == 0
    wrapped_block = editor.document().findBlockByNumber(1)
    assert wrapped_block.layout().lineCount() > 1

    # Line number 2 must sit on the first visual line of block 1, not centered across all wrapped lines.
    digits = _ink_bands(editor, editor.gutter.geometry().right() - 40, editor.gutter.geometry().right())
    first_visual_y = editor.blockBoundingGeometry(wrapped_block).translated(editor.contentOffset()).top()
    first_visual_y += editor.viewport().geometry().top()
    first_line_h = wrapped_block.layout().lineAt(0).height()
    assert len(digits) >= 3
    number_mid = (digits[1][0] + digits[1][1]) / 2
    assert first_visual_y <= number_mid <= first_visual_y + first_line_h


def test_markdown_preview_batches_render_avoids_text_flash_and_reuses_unchanged_reopen(window, monkeypatch):
    """打开 .md 时不先闪出源码页、禁用只读撤销栈，且未改文件重新展开面板不重复重载。"""
    chunks = [
        f"## Title {i}\n\nParagraph with **bold** and `code_{i}()`.\n\n> quoted line {i}\n\n```py\nx = {i}\n```\n\n"
        for i in range(40)
    ]
    md_path = window.project / "doc.md"
    md_path.write_text("".join(chunks), encoding="utf-8")
    workspace = window.file_workspace
    assert not workspace.document_preview.document().isUndoRedoEnabled()

    switched = []
    original_set_current = workspace.pages.setCurrentWidget

    def track_page(widget):
        switched.append(widget)
        return original_set_current(widget)

    monkeypatch.setattr(workspace.pages, "setCurrentWidget", track_page)
    workspace.open_file(md_path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    assert workspace.text not in switched
    assert workspace.document_preview._code_frames
    assert workspace.document_preview.extraSelections()

    reloads = []
    original_load = workspace._load_preview
    monkeypatch.setattr(workspace, "_load_preview", lambda p: (reloads.append(p), original_load(p))[1])
    workspace.set_open(False)
    workspace.set_open(True)
    assert reloads == []
    assert workspace.pages.currentWidget() is workspace.document_preview


def test_right_panel_monospace_widgets_use_their_font_stacks(window, qapp):
    from PySide6.QtGui import QFont, QFontInfo
    from codepulse.font_catalog import DIFF_FONT_STACK, WORKSPACE_MONO_FONT_STACK

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_turn_changes(
        [("Book.java", 1, 0, "@@ -0,0 +1 @@\n+package com.library.model;\n")],
        title="本轮代码变更",
    )
    qapp.processEvents()

    expected = list(WORKSPACE_MONO_FONT_STACK)
    for widget in (
        workspace.text,
        workspace.terminal_page.output,
        workspace.terminal_page._shell_badge,
    ):
        widget.ensurePolished()
        assert widget.font().families() == expected
        assert QFontInfo(widget.font()).family() == WORKSPACE_MONO_FONT_STACK[0]
    workspace._change_file_stats.ensurePolished()
    assert workspace._change_file_stats.font().families() == expected

    for mode in ('light', 'dark', 'light'):
        window.apply_theme(mode, smooth=False)
        workspace.diff.ensurePolished()
        font = workspace.diff.document().defaultFont()
        assert font.families() == list(DIFF_FONT_STACK)
        assert QFontInfo(font).family() == 'Google Sans Code'
        assert font.hintingPreference() == QFont.HintingPreference.PreferFullHinting
        workspace.text.ensurePolished()
        text_font = workspace.text.document().defaultFont()
        assert text_font.weight() == QFont.Weight.Normal
        assert QFontInfo(text_font).styleName() == 'Regular'
        assert text_font.hintingPreference() == QFont.HintingPreference.PreferFullHinting
        assert text_font.pixelSize() == workspace.text.CODE_FONT_SIZE


def test_change_totals_never_clips_or_overlaps_refresh_button(window, qapp):
    """Change sidebar header keeps +added -removed separated from the refresh button."""
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.show_turn_changes(
        [("Book.java", 1212, 0, "@@ -0,0 +1 @@\n+package com.library.model;\n")],
        title="本轮代码变更",
    )
    qapp.processEvents()
    totals = workspace.change_totals
    refresh = workspace.change_refresh_button
    assert totals.geometry().right() < refresh.geometry().left()
    assert totals.contentsRect().width() >= totals.fontMetrics().horizontalAdvance(totals.text())


def test_diff_keeps_its_font_size_and_terminal_shell_chip_rescales(window, qapp):
    from dataclasses import replace

    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.open_terminal()
    workspace.show_turn_changes(
        [("Big.java", 1000, 0, "@@ -0,0 +1,1000 @@\n" + "".join(f"+int x{i} = {i};\n" for i in range(1000)))],
        title="本轮代码变更",
    )
    qapp.processEvents()
    gutter_14 = workspace.diff.gutter_width
    chip = workspace.terminal_page._shell_badge
    chip_w_14 = chip.width()
    prefs = window.preferences
    try:
        window._apply_appearance(replace(prefs, ui_font_size=18), fields={"ui_font_size"})
        qapp.processEvents()
        assert workspace.diff.document().defaultFont().pixelSize() == workspace.diff.DIFF_FONT_SIZE
        assert workspace.diff.gutter_width == gutter_14
        assert chip.width() > chip_w_14
        assert chip.width() >= chip.fontMetrics().horizontalAdvance(chip.text()) + 10
    finally:
        window._apply_appearance(prefs, fields={"ui_font_size"})


def test_diff_bottom_edge_keeps_uniform_card_border(window, qapp):
    workspace = window.file_workspace
    patch = '@@ -0,0 +1,100 @@\n' + ''.join(f'+value_{i} = {i}\n' for i in range(100))
    workspace.show_turn_changes([('example.py', 100, 0, patch)], title='Diff')
    qapp.processEvents()
    diff = workspace.diff
    assert diff.toPlainText() == patch
    assert diff.document().lastBlock().text() == 'value_99 = 99'

    card = window.main_card
    viewport = diff.viewport()
    origin = viewport.mapTo(card, QPoint())
    for mode in ('dark', 'light'):
        window.apply_theme(mode, smooth=False)
        qapp.processEvents()
        image = card.grab().toImage()
        scale = image.devicePixelRatio()
        x_gutter = round((origin.x() - 4) * scale)
        x_viewport = round((origin.x() + viewport.width() - 24) * scale)
        last_y = int(card.height() * scale) - 1
        border = theme.token_color('canvas_border')
        assert image.pixelColor(x_gutter, last_y) == border
        assert image.pixelColor(x_viewport, last_y) == border
        inside = image.pixelColor(x_viewport, last_y - 2)
        assert inside.green() > inside.red() + 10


def test_ensure_hidden_console_uses_windowless_mode_and_falls_back_cleanly(monkeypatch):
    """GUI 进程（pythonw.exe）无控制台时优先走无窗控制台，旧系统回退到 AllocConsole+SW_HIDE。"""
    import types
    import codepulse.desktop.workspace.desktop_workspace_terminal as term_mod

    monkeypatch.setattr(term_mod.os, 'name', 'nt')

    # 1. 已有控制台：直接返回 False，不调用任何分配 API。
    calls = []
    fake_k32 = types.SimpleNamespace(
        GetConsoleWindow=lambda: 0x1234,
        GetConsoleProcessList=lambda *_a: 1,
        AllocConsole=lambda: calls.append('AllocConsole') or 1,
    )
    monkeypatch.setattr(term_mod.ctypes, 'windll', types.SimpleNamespace(kernel32=fake_k32), raising=False)
    assert term_mod.ensure_hidden_console() is False
    assert calls == []

    # 2. 无控制台 + 支持 AllocConsoleWithOptions：优先以 NO_WINDOW(2) 分配，不调 AllocConsole。
    opt_modes = []
    class FakeAllocOpts:
        def __call__(self, opts_ptr, res_ptr):
            opt_modes.append((opts_ptr._obj.mode, bool(opts_ptr._obj.useShowWindow), opts_ptr._obj.showWindow))
            return 0  # S_OK

    fake_k32_opts = types.SimpleNamespace(
        GetConsoleWindow=lambda: 0,
        GetConsoleProcessList=lambda *_a: 0,
        AllocConsoleWithOptions=FakeAllocOpts(),
        AllocConsole=lambda: calls.append('AllocConsole') or 1,
    )
    monkeypatch.setattr(term_mod.ctypes, 'windll', types.SimpleNamespace(kernel32=fake_k32_opts), raising=False)
    assert term_mod.ensure_hidden_console() is True
    assert opt_modes == [(term_mod._ALLOC_CONSOLE_MODE_NO_WINDOW, False, 0)]
    assert calls == []

    # 3. 无控制台 + 旧 Windows 无 AllocConsoleWithOptions：回退到 AllocConsole + ShowWindow(SW_HIDE)。
    shown = []
    hwnd_state = [0]
    def fake_alloc():
        hwnd_state[0] = 0x5678
        return 1
    fake_k32_old = types.SimpleNamespace(
        GetConsoleWindow=lambda: hwnd_state[0],
        GetConsoleProcessList=lambda *_a: 0,
        AllocConsole=fake_alloc,
    )
    fake_u32 = types.SimpleNamespace(ShowWindow=lambda hwnd, cmd: shown.append((hwnd, cmd)))
    monkeypatch.setattr(
        term_mod.ctypes, 'windll',
        types.SimpleNamespace(kernel32=fake_k32_old, user32=fake_u32),
        raising=False,
    )
    assert term_mod.ensure_hidden_console() is True
    assert shown == [(0x5678, term_mod._SW_HIDE)]


def test_pty_worker_ensures_hidden_console_before_spawning(monkeypatch, tmp_path):
    """PtyWorker 在 Windows 拉起 PtyProcess 之前必须先确保隐形控制台，避免首次弹黑窗。"""
    import sys
    import types
    import codepulse.desktop.workspace.desktop_workspace_terminal as term_mod

    order = []
    monkeypatch.setattr(term_mod.os, 'name', 'nt')
    monkeypatch.setattr(term_mod, 'ensure_hidden_console', lambda: order.append('ensure_hidden_console') or True)

    class FakeProc:
        pid = 999
        def read(self, _n):
            raise EOFError()
        def isalive(self):
            return False
        def close(self, force=False):
            pass

    class FakePtyProcess:
        @staticmethod
        def spawn(*_a, **_kw):
            order.append('PtyProcess.spawn')
            return FakeProc()

    monkeypatch.setitem(sys.modules, 'winpty', types.SimpleNamespace(PtyProcess=FakePtyProcess))
    worker = term_mod.PtyWorker(['cmd.exe'], tmp_path, (24, 80), None)
    worker.run()
    assert order == ['ensure_hidden_console', 'PtyProcess.spawn']


def test_workspace_terminal_has_no_screen_cycle_and_palette_sync_skips_idle_hidden(window, qapp, monkeypatch):
    """TerminalScreen._write 不强引用 WorkspaceTerminal；未渲染的隐藏终端不参与调色板重绘。"""
    import gc

    workspace = window.file_workspace
    terminal = workspace.terminal_page
    # TerminalScreen._write must not hold a direct bound-method reference back to the QWidget.
    assert getattr(terminal.screen._write, "__self__", None) is not terminal
    assert terminal not in gc.get_referents(terminal.screen._write)

    # Reset terminal to idle hidden state and confirm apply_palette skips _render().
    terminal.reset(window.project)
    terminal.hide()
    calls = []
    orig_render = terminal._render
    monkeypatch.setattr(terminal, "_render", lambda: (calls.append("render"), orig_render()))
    workspace.apply_palette()
    assert calls == []


