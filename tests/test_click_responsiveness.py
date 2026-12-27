"""Bound expensive click work without dropping preview or model data."""
from threading import Event
from time import perf_counter
from unittest.mock import Mock

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
from codepulse.desktop.workspace.desktop_workspace_terminal import PtyWorker
from test_desktop_workspace import qapp, window, wait_until  # noqa: F401


def test_large_model_picker_uses_visible_rows_and_keeps_keyboard_selection(window):
    selector = ModelReasoningSelector()
    selector.setParent(window)
    selector.show()
    for i in range(1000):
        selector.addItem(f'model-{i}', i)
    selector.setCurrentIndex(900)
    selector.showPopup()
    root = selector.popup
    page = root.choice_page
    assert page.view is not None and page.model.rowCount() == 1000
    assert len(page.findChildren(QPushButton)) == 0
    assert page.view.currentIndex().row() == 900
    QTest.keyClick(page.view, Qt.Key.Key_End)
    assert page.view.currentIndex().row() == 999
    QTest.keyClick(page.view, Qt.Key.Key_Down)
    assert page.view.currentIndex().row() == 0
    QTest.keyClick(page.view, Qt.Key.Key_Escape)
    assert selector.popup is None and not root.isVisible()
    QTest.qWait(40)
    selector.showPopup()
    page = selector.popup.choice_page
    QTest.keyClick(page.view, Qt.Key.Key_End)
    QTest.keyClick(page.view, Qt.Key.Key_Return)
    assert selector.currentIndex() == 999 and selector.popup is None
    QTest.qWait(40)
    selector.showPopup()
    page = selector.popup.choice_page
    QApplication.processEvents()
    first = page.model.index(0, 0)
    page.view.scrollTo(first)
    QApplication.processEvents()
    QTest.mouseClick(page.view.viewport(), Qt.MouseButton.LeftButton,
                     pos=page.view.visualRect(first).center())
    assert selector.currentIndex() == 0 and selector.popup is None


def test_large_preview_highlights_visible_blocks_and_recolors_after_scrolling(window):
    workspace = window.file_workspace
    path = window.project/'large.py'
    source = 'value = "hello" # comment\n'*12000
    path.write_text(source, encoding='utf-8')
    workspace.open_file(path)
    wait_until(lambda: not workspace._pending('preview'))
    code = workspace.text
    assert code.toPlainText() == source
    doc = code.document()
    assert doc.firstBlock().userState() == int(theme.is_dark())
    assert doc.findBlockByNumber(10000).userState() == -1
    code.verticalScrollBar().setValue(code.verticalScrollBar().maximum())
    QApplication.processEvents()
    visible = code.firstVisibleBlock()
    assert visible.blockNumber() > 10000
    assert visible.userState() == int(theme.is_dark())
    window.apply_theme('dark' if not theme.is_dark() else 'light')
    assert code.firstVisibleBlock().userState() == int(theme.is_dark())


def test_large_diff_highlights_only_visible_blocks_and_reads_line_kinds_once(qapp):
    """切变更范围时 4000 行补丁不能整篇着色，也不能逐块回读 `_line_kinds`。

    之前每个块调一次 document().property('_line_kinds')，PySide 每次都会把整条
    Python 列表重新封送，4000 行补丁单次点击阻塞 UI 线程 ~1.1s；且 DiffHighlighter
    不理会 visible_blocks，首屏之外的块也全量着色。这里把两件事都钉住。
    """
    from codepulse.desktop.workspace.desktop_workspace import DiffHighlighter
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode

    editor = WorkspaceCode()
    original_theme = theme.current()
    try:
        editor.resize(620, 420)
        editor.show()
        editor.set_diff_bands(True, round_bottom=False)
        editor.highlighter.setDocument(None)
        highlighter = DiffHighlighter(editor.document())
        highlighter.band_mode = True
        highlighter.visible_blocks = (0, 0)
        editor.highlighter = highlighter
        doc = editor.document()
        reads = []
        original_property = doc.property

        def counting_property(name):
            if name == '_line_kinds':
                reads.append(1)
            return original_property(name)

        doc.property = counting_property
        rows = [f'+const value_{i} = "text_{i}"; // note' for i in range(4000)]
        editor.set_patch('@@ -0,0 +1,4000 @@\n' + '\n'.join(rows))
        qapp.processEvents()

        assert editor.blockCount() == 4001
        # 行类型表由 set_patch 直接推给着色器；逐块回读 document.property 会退化成平方级。
        assert len(reads) <= 2, f'4000 个块逐块回读 _line_kinds：{len(reads)} 次'
        assert doc.findBlockByNumber(1).layout().formats()
        far = doc.findBlockByNumber(3900)
        assert far.layout() is None or not far.layout().formats()

        editor.verticalScrollBar().setValue(3000)
        qapp.processEvents()
        visible = editor.firstVisibleBlock()
        assert visible.blockNumber() >= 3000
        assert highlighter.visible_blocks[0] >= 3000
        assert visible.layout().formats()
        assert len(reads) <= 2

        before = {f.format.foreground().color().name() for f in visible.layout().formats()}
        theme.set_theme(theme.LIGHT if original_theme == theme.DARK else theme.DARK)
        highlighter.dark = theme.is_dark()
        highlighter.rehighlight()
        editor.refresh_colors()
        qapp.processEvents()
        after = {f.format.foreground().color().name() for f in visible.layout().formats()}
        assert after and after != before
    finally:
        theme.set_theme(original_theme)
        editor.close()


def test_theme_switch_preserves_parsed_markdown_selection_and_scroll(window, monkeypatch):
    workspace = window.file_workspace
    path = window.project/'article.md'
    path.write_text('# Heading\n\nSome **text** and `code`.\n\n'*1000, encoding='utf-8')
    workspace.open_file(path)
    wait_until(lambda: not workspace._pending('preview'))
    preview = workspace.document_preview
    cursor = preview.textCursor()
    cursor.setPosition(10)
    cursor.setPosition(30, cursor.MoveMode.KeepAnchor)
    preview.setTextCursor(cursor)
    preview.verticalScrollBar().setValue(100)
    before = preview.textCursor().selectedText(), preview.verticalScrollBar().value()
    parse = Mock(wraps=preview.setMarkdown)
    monkeypatch.setattr(preview, 'setMarkdown', parse)
    for mode in ('dark', 'light'):
        window.apply_theme(mode)
        QApplication.processEvents()
        assert preview.palette().color(QPalette.ColorRole.Text) == theme.token_color('ink')
        assert preview.textCursor().selectedText() == before[0]
        assert preview.verticalScrollBar().value() == before[1]
    parse.assert_not_called()
    path.write_text('# New content', encoding='utf-8')
    workspace.refresh()
    wait_until(lambda: not workspace._pending('preview'))
    assert 'New content' in preview.toPlainText()
    assert parse.call_count == 1


def test_terminal_close_returns_before_slow_cleanup_and_ignores_retired_output(window, monkeypatch):
    terminal = window.file_workspace.terminal_page
    release = Event()
    entered = Event()

    def reader(_worker):
        entered.set()
        release.wait(3)

    monkeypatch.setattr(PtyWorker, 'run', reader)
    worker = PtyWorker([], window.project, (24, 80), terminal)
    monkeypatch.setattr(worker, '_kill', lambda: release.wait(3))
    received = []
    worker.data.connect(received.append)
    worker.ready.connect(lambda _: None)
    worker.finished.connect(lambda _: None)
    terminal.worker = worker
    worker.start()
    assert entered.wait(1)
    try:
        started = perf_counter()
        terminal.shutdown()
        assert perf_counter()-started < .15
        assert terminal.worker is None and worker.stopped.is_set()
        assert not worker.cleanup_done.is_set()
        worker.data.emit('stale output')
        QApplication.processEvents()
        assert received == []
    finally:
        release.set()
        terminal.shutdown(wait=True)
    assert worker.cleanup_done.is_set() and not worker.thread.is_alive()


def test_mcp_layer_and_skill_dir_caches_invalidate_on_change(tmp_path, monkeypatch):
    from codepulse import bounded_yaml
    from codepulse import config as cfg
    from codepulse.skills import parser as skill_parser
    from codepulse.skills.types import SkillSource

    cfg._MCP_LAYER_CACHE.clear()
    skill_parser._SKILL_DIR_CACHE.clear()

    mcp_file = tmp_path / ".codepulse.yaml"
    mcp_file.write_text("mcp_servers:\n  alpha:\n    command: echo\n", encoding="utf-8")
    load_calls = 0
    orig_loads = bounded_yaml.loads

    def counted_load(text):
        nonlocal load_calls
        load_calls += 1
        return orig_loads(text)

    monkeypatch.setattr(bounded_yaml, "loads", counted_load)
    assert cfg.project_mcp_server_names(tmp_path) == {"alpha"}
    assert cfg.project_mcp_server_names(tmp_path) == {"alpha"}
    assert load_calls == 1

    mcp_file.write_text("mcp_servers:\n  alpha:\n    command: echo\n  beta:\n    command: echo\n", encoding="utf-8")
    assert cfg.project_mcp_server_names(tmp_path) == {"alpha", "beta"}
    assert load_calls == 2

    mcp_file.unlink()
    assert cfg.project_mcp_server_names(tmp_path) == set()

    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: demo-skill\ndescription: first\n---\nBody 1\n", encoding="utf-8")

    s1 = skill_parser.parse_skill_dir(skill_dir, SkillSource.PROJECT)
    assert s1.meta.description == "first"
    assert load_calls == 3
    before_calls = load_calls
    s2 = skill_parser.parse_skill_dir(skill_dir, SkillSource.PROJECT)
    assert s2.meta.description == "first"
    assert load_calls == before_calls

    skill_md.write_text("---\nname: demo-skill\ndescription: updated description\n---\nBody 2\n", encoding="utf-8")
    s3 = skill_parser.parse_skill_dir(skill_dir, SkillSource.PROJECT)
    assert s3.meta.description == "updated description"
    assert load_calls == before_calls + 1


def test_first_click_lazyload_and_overview_dock_premount(window):
    import sys
    from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller, hold_typography

    # OverviewController pre-mounts content on dock_frame when pinned is default
    ctrl = window.overview_controller
    assert ctrl.is_pinned()
    assert ctrl.content.parentWidget() is ctrl.dock_frame.card

    # hold_typography restores eventFilter even when body raises
    sc = scaling_controller()
    if sc is not None:
        assert sc._filter_installed is True
        try:
            with hold_typography():
                assert sc._filter_installed is False
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        assert sc._filter_installed is True

    # image_generation & comfyui_image keep httpx lazy on config/module access
    assert "codepulse.media.image_generation" not in sys.modules or hasattr(sys.modules["codepulse.media.image_generation"], "image_config_path")
    from codepulse.media import image_generation as ig
    from codepulse.media import comfyui_image as ci
    assert callable(ig.image_config_path)
    assert callable(ci.probe)
    assert ig.httpx is ci.httpx

