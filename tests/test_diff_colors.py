import pytest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import TurnSummaryCard
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR, turn_diff_rows
from codepulse.desktop.workspace.desktop_workspace import DiffHighlighter
from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize('chosen', [theme.LIGHT, theme.DARK])
def test_diff_code_and_summary_counts_have_green_and_red_ink(app, chosen):
    original = theme.current()
    theme.set_theme(chosen)
    editor = QPlainTextEdit()
    card = TurnSummaryCard([('demo.py', 34, 12)])
    try:
        editor.setPlainText('--- a/demo.py\n+++ b/demo.py\n@@ -1 +1 @@\n-old_code\n+new_code\n unchanged')
        highlighter = DiffHighlighter(editor.document())
        highlighter.dark = chosen == theme.DARK
        highlighter.rehighlight()
        for number, expected in [(0, theme.token_color('muted')), (1, theme.token_color('muted')),
                                 (3, theme.color(REMOVED_COLOR)), (4, theme.color(ADDED_COLOR))]:
            formats = editor.document().findBlockByNumber(number).layout().formats()
            assert formats and formats[0].format.foreground().color() == expected
        card.show()
        app.processEvents()
        pixels = card.stats.grab().toImage()
        colors = {pixels.pixelColor(x, y).name() for y in range(pixels.height()) for x in range(pixels.width())}
        assert theme.color(ADDED_COLOR).name() in colors
        assert theme.color(REMOVED_COLOR).name() in colors
    finally:
        editor.close()
        card.close()
        theme.set_theme(original)


@pytest.mark.parametrize('chosen', [theme.LIGHT, theme.DARK])
def test_diff_angle_brackets_render_without_lcd_color_fringes(app, chosen):
    from PySide6.QtGui import QFontInfo
    from codepulse.font_catalog import DIFF_FONT_STACK

    original = theme.current()
    theme.set_theme(chosen)
    editor = WorkspaceCode()
    try:
        editor.set_diff_bands(True)
        editor.ensurePolished()
        assert editor.document().defaultFont().families() == list(DIFF_FONT_STACK)
        assert QFontInfo(editor.font()).family() == 'Google Sans Code'
        editor.highlighter.setDocument(None)
        highlighter = DiffHighlighter(editor.document())
        highlighter.band_mode = True
        rows = ['<?xml version="1.0" encoding="UTF-8"?>', 'result = left < middle > right']
        editor.set_patch('@@ -0,0 +1,2 @@\n' + '\n'.join('+' + row for row in rows))
        editor.resize(500, 140)
        editor.show()
        app.processEvents()
        image = editor.viewport().grab().toImage()
        scale = image.devicePixelRatio()

        for index, text in enumerate(rows, start=1):
            block = editor.document().findBlockByNumber(index)
            area = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
            line = block.layout().lineAt(0)
            background = editor.diff_row_band(text, index)[0].getRgb()[:3]
            for glyph in '<>':
                start = text.index(glyph)
                ranges = block.layout().formats()
                style = next(item.format for item in ranges if item.start <= start < item.start + item.length)
                ink = style.foreground().color().getRgb()[:3]
                left = round(line.cursorToX(start)[0] * scale)
                right = round(line.cursorToX(start + 1)[0] * scale)
                top = round((area.top() + line.y()) * scale)
                bottom = round((area.top() + line.y() + line.height()) * scale)
                coverage = []
                for y in range(top, bottom):
                    for x in range(left, right):
                        pixel = image.pixelColor(x, y).getRgb()[:3]
                        if pixel != background:
                            coverage.append([(p - b) / (i - b) for p, b, i in zip(pixel, background, ink)])
                assert any(min(channels) > .8 for channels in coverage)
                assert all(max(channels) - min(channels) < .08 for channels in coverage)
                # A grayscale edge can still be visibly stepped if its mask
                # contains only the six ink levels produced by vertical hinting.
                assert len({round(sum(channels) / 3, 2) for channels in coverage}) > 6
    finally:
        editor.close()
        theme.set_theme(original)


def test_diff_gutter_keeps_patch_line_numbers_across_relayout(app):
    """换字号 / 换行偏好会重新排版文档，行号必须仍是补丁里的文件行号。

    行号来自 hunk 头（`@@ -4,8 +4,13 @@` → 4..13）。曾经 `_sync_lines` 把
    `line_numbers` 无条件写成 `range(1, blockCount+1)`，而补丁头（`diff --git`
    / `index` / `---` / `+++` / `@@`）是隐藏块，于是可见行号整体后移了隐藏行数
    —— 同一份补丁在换主题、改字号后显示另一套编号，正是用户截图里的漂移。
    """
    editor = WorkspaceCode()
    try:
        editor.set_diff_bands(True)
        editor.highlighter.setDocument(None)
        patch = '\n'.join([
            'diff --git a/src/gate.py b/src/gate.py',
            'index 1111111..2222222 100644',
            '--- a/src/gate.py',
            '+++ b/src/gate.py',
            '@@ -4,8 +4,13 @@',
            ' """Three-layer authorization evaluator."""',
            ' from pathlib import Path',
            ' ',
            '-def check_scope(target: Path,',
            '-    allowed_roots: tuple[Path, ...]) -> bool:',
            '-    resolved = target.resolve()',
            '+def check_scope(target: Path,',
            '+    allowed_roots: tuple[Path, ...], *,',
            '+    strict: bool = True) -> bool:',
            '+    resolved = target.resolve(strict=False)',
            '+    if strict and not allowed_roots:',
            '+        return False',
            '+    return any(resolved.is_relative_to(r.resolve()) for r in allowed_roots)',
        ])
        editor.set_patch(patch)
        before = list(editor.line_numbers)
        assert 4 in before and 13 in before
        assert max(n for n in before if n is not None) == 13

        editor.apply_code_preferences()      # 改字号 / 换行偏好会走这里
        after = list(editor.line_numbers)
        assert after == before, f"重排后行号漂移：{before} -> {after}"

        editor.setLineWrapMode(editor.LineWrapMode.NoWrap)
        app.processEvents()
        assert list(editor.line_numbers) == before

        editor.setPlainText('x\ny')
        assert list(editor.line_numbers) == [1, 2], "退出补丁后应回到按块编号"
    finally:
        editor.close()


def test_appearance_change_does_not_stack_scroll_handlers(app, monkeypatch):
    """换主题会重跑 apply_code_preferences，滚动条信号不能被重复连。

    以前这两条 connect 写在 apply_code_preferences 里，切几次主题后滚动一次
    就要刷 N 遍装饰与行号栏——肉眼看不出来，但每次滚动都白烧。
    """
    calls = []
    original = WorkspaceCode.refresh_colors

    def counting(self, *args, **kwargs):
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(WorkspaceCode, 'refresh_colors', counting)
    editor = WorkspaceCode()
    try:
        editor.set_diff_bands(True)
        editor.highlighter.setDocument(None)
        editor.set_patch('@@ -1,20 +1,20 @@\n' + '\n'.join('+row %d' % i for i in range(20)))
        for _ in range(3):
            editor.apply_code_preferences()      # 模拟切三次主题 / 改字号
        app.processEvents()
        calls.clear()
        editor.verticalScrollBar().setValue(4)
        app.processEvents()
        assert len(calls) == 1, f"一次滚动触发了 {len(calls)} 次刷新，信号被重复连接了"
    finally:
        editor.close()


def test_turn_diff_rows_keep_full_counts_and_deduplicate_files():
    rows = turn_diff_rows([('demo.py', 'old\n', 'new\n'), ('demo.py', '', 'ignored')])
    assert len(rows) == 1
    assert rows[0][:3] == ('demo.py', 1, 1)
    assert '-old' in rows[0][3] and '+new' in rows[0][3]


def test_turn_checkpoints_capture_each_turn_start_and_rewind_correctly(tmp_path):
    from codepulse.filehistory import FileHistory
    history = FileHistory(tmp_path, 'turn-baselines')
    target = tmp_path/'demo.py'
    target.write_text('first', encoding='utf-8')
    history.make_snapshot([], 'first turn')
    history.track_edit('demo.py')
    target.write_text('second', encoding='utf-8')
    history.make_snapshot([], 'second turn')
    history.track_edit('demo.py')
    target.write_text('third', encoding='utf-8')
    history.rewind(1)
    assert target.read_text(encoding='utf-8') == 'second'
    history.rewind(0)
    assert target.read_text(encoding='utf-8') == 'first'


def test_light_diff_uses_soft_comment_ink_for_plain_cjk_but_preserves_green_strings(app):
    original = theme.current()
    theme.set_theme(theme.LIGHT)
    editor = WorkspaceCode()
    try:
        editor.set_diff_bands(True)
        editor.highlighter.setDocument(None)
        highlighter = DiffHighlighter(editor.document())
        highlighter.band_mode = True
        rows = [
            '<h1>植物大战僵尸</h1>',
            '<canvas aria-label="植物大战僵尸游戏画面"></canvas>',
            'rows = []',
        ]
        editor.set_patch('@@ -0,0 +1,3 @@\n' + '\n'.join('+' + r for r in rows))
        highlighter.rehighlight()

        def color_at(block_idx, needle):
            block = editor.document().findBlockByNumber(block_idx)
            pos = block.text().index(needle)
            ranges = block.layout().formats()
            match = next(
                r for r in reversed(ranges)
                if r.start <= pos < r.start + r.length
            )
            brush = match.format.foreground()
            return brush.color().name()

        assert color_at(1, '植物大战僵尸') == theme.token('code_comment')
        assert color_at(2, '植物大战僵尸游戏画面') == theme.token('code_string')
        assert color_at(3, 'rows') == '#1f2328'
    finally:
        editor.close()
        theme.set_theme(original)
