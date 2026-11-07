import pytest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import TurnSummaryCard
from codepulse.desktop.workspace.desktop_diff import ADDED_COLOR, REMOVED_COLOR, turn_diff_rows
from codepulse.desktop.workspace.desktop_workspace import DiffHighlighter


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
