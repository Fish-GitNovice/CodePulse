import os
import subprocess
import time

import pytest


@pytest.fixture(autouse=True)
def isolate_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "demo@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "demo@example.com")


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=True, text=True, encoding="utf8"
    ).stdout.strip()


@pytest.fixture(scope="session")
def qt():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def wait_for(app, condition):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("Qt did not finish")


@pytest.mark.parametrize("case", ["conflict", "amend", "after_open", "ordinary", "stage_only", "stale_counts"])
def test_commit(tmp_path, qt, case):
    from PySide6.QtWidgets import QWidget

    from codepulse.desktop.workspace.desktop_commit_dialog import CommitDialog

    root = tmp_path / "repo"
    root.mkdir()

    def run(*args):
        return git(root, *args)

    run("init", "-q", "-b", "main")
    f = root / "note.txt"
    f.write_bytes(b"base\n")
    run("add", ".")
    run("commit", "-qm", "base")
    if case == "conflict":
        run("switch", "-qc", "second")
        f.write_bytes(b"second\n")
        run("commit", "-am", "second")
        run("switch", "-q", "main")
        f.write_bytes(b"main\n")
        run("commit", "-am", "main")
        with pytest.raises(subprocess.CalledProcessError):
            run("merge", "second")
        assert run("ls-files", "-u") and "<<<<<<<" in f.read_text()
    elif case != "amend":
        f.write_bytes(b"changed\n")
        if case == "stage_only":
            run("add", "note.txt")
    if case == "stale_counts":
        (root / "extra.txt").write_bytes(b"new file")
    host = QWidget()
    host.on_git_mutated = lambda: None
    d = CommitDialog(host, root, [("note.txt", 1, 1)], amend=(case == "amend"))
    wait_for(qt, lambda: not d._jobs)
    assert d._has_head and d._branch_name == "main"
    if case == "stale_counts":
        assert d.stats_label.text().startswith("2 个文件")
        d.include_unstaged.setChecked(False)
        assert d.stats_label.text() == "0 个文件"
        d.include_unstaged.setChecked(True)
    if case == "amend":
        assert d.message.toPlainText() == "base"
        f.write_bytes(b"by another editor")
        run("commit", "-am", "independent commit")
    if case in ("after_open", "stage_only"):
        (root / "late.txt").write_bytes(b"not in the original review")
        d.include_unstaged.setChecked(case != "stage_only")
    d.message.setPlainText("local submit")
    before = run("rev-parse", "HEAD")
    d.submit_button.click()
    wait_for(qt, lambda: not d._jobs)
    after = run("rev-parse", "HEAD")
    head = run("log", "-1", "--format=%s")
    unmerged = bool(run("ls-files", "-u"))
    files = run("ls-tree", "-r", "--name-only", "HEAD")
    d.close()
    host.close()
    if case == "conflict":
        assert after == before and unmerged
    elif case == "amend":
        assert after == before and head == "independent commit"
    elif case == "stale_counts":
        assert after != before and "extra.txt" in files
    elif case == "after_open":
        assert "late.txt" not in files
    else:
        assert after != before and head == "local submit" and "late.txt" not in files


@pytest.mark.parametrize(
    "case", ["streamed", "standard", "error_early", "error_first", "dimension_small", "normal_read"]
)
def test_excel(tmp_path, case):
    from zipfile import ZIP_DEFLATED, ZipFile

    from openpyxl import Workbook, load_workbook

    from codepulse.documents.document_text import read_document
    from codepulse.documents.document_validation import validate_file

    f = tmp_path / "records.xlsx"
    w = Workbook(write_only=case == "streamed")
    s = w.create_sheet("items") if case == "streamed" else w.active
    s.append(["header", "value"])
    if case in ("error_early", "error_first"):
        s.append(["item", "#DIV/0!"])
        if case == "error_early":
            for i in range(2530):
                s.append([i, i])
    else:
        s.append(["invoice-456", "=2+3"])
    w.save(f)
    if case == "dimension_small":
        source = f.read_bytes()
        import io

        with ZipFile(io.BytesIO(source)) as before, ZipFile(f, "w", ZIP_DEFLATED) as after:
            for name in before.namelist():
                data = before.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    assert b'dimension ref="A1:B2"' in data
                    data = data.replace(b'dimension ref="A1:B2"', b'dimension ref="A1:A1"')
                after.writestr(name, data)
    bk = load_workbook(f, read_only=False)
    bk.close()
    if case in ("dimension_small", "normal_read"):
        doc = read_document(f)
        assert "invoice-456" in doc.text or doc.truncated
        return
    report = validate_file(f)
    if case in ("error_early", "error_first"):
        assert report.get("cell_errors") and report["status"] == "issues_found"
    else:
        assert report.get("formula_count") == 1 or report["calculation"]["status"] == "unverified"


def test_card_identifies_changed_live_file_without_snapshot(tmp_path, qt):
    from hashlib import sha256

    from codepulse.desktop.workspace.desktop_artifacts import ArtifactPanel

    path = tmp_path / "report.json"
    path.write_bytes(b"original")
    panel = ArtifactPanel()
    try:
        panel.add_path(path, "文件检查通过", digest=sha256(b"original").hexdigest())
        card = panel.cards[0]
        assert card.note == "文件检查通过"
        assert card.toolTip() == str(path)
        path.write_bytes(b"replaced")
        card._refresh_source()
        assert "未经核验" in card.note and card.note in card.toolTip()
        panel.add_path(path, "新交付", digest=sha256(b"replaced").hexdigest())
        assert card.note == "新交付"
        assert card.toolTip() == str(path)
    finally:
        panel.close()
