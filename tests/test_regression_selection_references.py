import pytest
from test_desktop_workspace import qapp, wait_until, window  # noqa: F401


@pytest.fixture(autouse=True)
def clean(_isolate_codepulse_home):
    (_isolate_codepulse_home / "desktop.ini").write_text("[storage]\nversion=1\n", encoding="utf8")


@pytest.mark.parametrize("case", ["different_lines", "same_line", "markdown", "duplicate"])
def test_reference(window, case, monkeypatch):
    root = window.project
    path = root / ("notes.md" if case == "markdown" else "items.py")
    text = "LEFT_ITEM = 1\nRIGHT_ITEM = 2\n"
    if case == "same_line":
        text = "total = LEFT_ITEM + RIGHT_ITEM\n"
    if case == "markdown":
        text = "# 项目记录\n\nLEFT_ITEM\n\nRIGHT_ITEM\n"
    path.write_text(text, encoding="utf8")
    ws = window.file_workspace
    ws.open_file(path)
    page = ws.document_preview if case == "markdown" else ws.text
    wait_until(
        lambda: ws._preview_kind == "text" and ws.pages.currentWidget() is page and "RIGHT_ITEM" in page.toPlainText()
    )
    window.input.setPlainText("对比我刚选中的这两处")
    messages = []
    monkeypatch.setattr(window, "_set_status", lambda msg, *a, **kw: messages.append(msg))
    for marker in ["LEFT_ITEM", "LEFT_ITEM" if case == "duplicate" else "RIGHT_ITEM"]:
        cursor = page.document().find(marker)
        assert cursor.selectedText() == marker
        page.setTextCursor(cursor)
        ws.attach_button.click()
        assert marker in str(window._attached_files)
    if case == "duplicate":
        assert len(window._attached_files) == 1
    else:
        assert "LEFT_ITEM" in str(window._attached_files) and "RIGHT_ITEM" in str(window._attached_files)
