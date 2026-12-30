"""Document delivery -> paginated preview and readable selection."""
from concurrent.futures import CancelledError
from io import BytesIO
from threading import Event

import pytest
from docx import Document
from docx.shared import Inches
from PIL import Image
from PySide6.QtCore import Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.workspace import desktop_document_preview as preview
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace_data import read_preview
from test_document_layout import converter  # noqa: F401
from test_desktop_workspace import qapp, wait_until, window  # noqa: F401
from test_desktop_workspace import wait_until


def homework(path, color='red'):
    document = Document()
    document.add_paragraph('Homework with regenerated diagrams')
    for fill in (color, 'green', 'blue'):
        image = Image.new('RGB', (320, 180), fill)
        data = BytesIO()
        image.save(data, 'PNG')
        data.seek(0)
        document.add_picture(data, width=Inches(4))
    document.add_table(rows=2, cols=2).cell(0, 0).text = 'Data flow'
    document.save(path)
    return path


@pytest.fixture
def pdf_view(monkeypatch):
    class Viewer(QWidget):
        failed = Signal(str)
        selected = ''

        def load(self, data):
            self.data = data

        def selected_text(self):
            return self.selected

        def copy_selection(self):
            QApplication.clipboard().setText(self.selected)

        def shutdown(self):
            pass

    monkeypatch.setattr(preview, 'PaginatedPreview', Viewer)


def test_word_preview_converts_to_pdf_and_preserves_original(tmp_path, converter):
    path = homework(tmp_path / 'report.docx')
    original = path.read_bytes()
    result = read_preview(path, Event())
    assert result['kind'] == 'pdf' and result['pdf'].startswith(b'%PDF-')
    assert 'Homework' in result['text'] and path.read_bytes() == original
    assert len(converter) == 1
    assert read_preview(path, Event())['pdf'] == result['pdf']
    assert len(converter) == 1


def test_worker_cancellation_is_not_misreported_as_text_fallback(tmp_path, converter):
    path = homework(tmp_path / 'report.docx')
    cancel = Event()
    cancel.set()
    with pytest.raises(CancelledError):
        read_preview(path, cancel)
    assert not converter


def test_missing_renderer_has_explicit_text_fallback(tmp_path, monkeypatch):
    from codepulse.documents import document_layout
    path = homework(tmp_path / 'report.docx')

    def unavailable():
        raise document_layout.RendererUnavailable('renderer missing')

    monkeypatch.setattr(document_layout, 'renderer_executable', unavailable)
    result = read_preview(path, Event())
    assert result['kind'] == 'text' and 'Homework' in result['text']
    assert result['layout_error'] == 'renderer missing'


def test_workspace_defaults_to_actual_layout_and_can_copy_attach_selection(window, converter, pdf_view):
    path = homework(window.project / 'report.docx')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'pdf')
    assert workspace.pages.currentWidget() is workspace.paginated_preview
    assert workspace.paginated_preview.data.startswith(b'%PDF-')
    assert workspace.view_modes.currentIndex() == 0
    assert workspace.metadata.isHidden()
    menu = workspace.build_file_menu()
    assert {'原文排版', '文字'} <= {row.text() for row in menu.rows}
    next(row for row in menu.rows if row.text() == '文字').click()
    assert workspace.pages.currentWidget() is workspace.document_text
    workspace.view_modes.setCurrentIndex(0)
    workspace.paginated_preview.selected = 'Selected diagram description'
    workspace.copy_content()
    assert QApplication.clipboard().text() == 'Selected diagram description'
    workspace.attach_context()
    assert any('Selected diagram description' in text for text in window._attached_files.values())
    workspace.view_modes.setCurrentIndex(1)
    assert workspace.pages.currentWidget() is workspace.document_text
    assert not hasattr(workspace.document_text, 'highlighter')
    workspace.document_text.selectAll()
    workspace.copy_content()
    assert 'Homework' in QApplication.clipboard().text()
    workspace.paginated_preview.failed.emit('failed')
    assert workspace.pages.currentWidget() is workspace.document_text
    assert not workspace.view_modes.isTabEnabled(0)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_selection_has_contrasting_foreground_in_text_and_code(window, qapp, mode):
    previous = theme.current()
    try:
        theme.set_theme(mode, app=qapp)
        workspace = window.file_workspace
        workspace.apply_palette()
        for editor in (workspace.text, workspace.document_text, workspace.document_preview):
            editor.setPlainText('Selected text 123')
            editor.selectAll()
            editor.ensurePolished()
            for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                palette = editor.palette()
                foreground = palette.color(group, QPalette.ColorRole.HighlightedText)
                background = palette.color(group, QPalette.ColorRole.Highlight)
                assert foreground.name() == theme.token('text_selection_ink')
                assert abs(foreground.lightness() - background.lightness()) > 100
    finally:
        theme.set_theme(previous, app=qapp)


def test_delivered_docx_shows_only_a_compact_artifact_card(window):
    """交付的 Word 不在对话底部挂卡片，显式 set_artifacts 仍保持单行紧凑卡片（不铺内嵌大图）。"""
    from test_desktop_artifacts import output
    path = homework(window.project / 'report.docx')
    window._set_chat_mode(True)
    row = window.transcript.start_message('assistant', 'Rewritten homework')
    row.stream.tool(output(path), immediate=True)
    assert row.artifacts is None
    row.set_artifacts([(path, '')])
    panel = row.artifacts
    assert [card.path for card in panel.cards] == [path]
    assert not hasattr(panel, 'document_figures')
    # 卡片 48px 高、单行排列；铺内嵌图时这里会是几百像素。
    assert panel.sizeHint().height() < 200
