"""紧凑表单弹窗：项目设置弹窗与一句话输入框的结构与真实落盘行为。"""
from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_project_editor
from codepulse.desktop.shell.desktop_project_editor import (
    ProjectEditorDialog, apply_folder_changes, source_folders,
)
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.glass.form import FormDialog, FormField


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "lab-agent"
    root.mkdir()
    return root


def test_project_editor_lists_root_extra_folders_and_name(project, tmp_path, qapp):
    extra = tmp_path / "shared-docs"
    extra.mkdir()
    dialog = ProjectEditorDialog(None, project, initial_name="lab-agent", extra_folders=[extra])
    try:
        assert dialog.result_name() == "lab-agent"
        # 项目根 + 一个附加目录 + 「添加文件夹」行。
        assert dialog.card.count() == 3
        assert dialog.folders == [project, extra]
        assert dialog.width() == ui_px(452)
    finally:
        dialog.deleteLater()


def test_project_editor_adds_then_drops_a_source_folder(project, tmp_path, monkeypatch, qapp):
    picked = tmp_path / "picked"
    picked.mkdir()
    monkeypatch.setattr(desktop_project_editor.QFileDialog, "getExistingDirectory",
                        lambda *args, **kwargs: str(picked))
    dialog = ProjectEditorDialog(None, project, initial_name="lab-agent")
    try:
        assert dialog.folder_diff() == ([], [])
        dialog._choose_folder()
        assert dialog.folder_diff() == ([picked], [])
        assert dialog.card.count() == 3
        dialog._drop_folder(picked)
        assert dialog.folder_diff() == ([], [])
        assert dialog.card.count() == 2
    finally:
        dialog.deleteLater()


def test_apply_folder_changes_writes_local_permission_config(project, tmp_path):
    extra = tmp_path / "docs"
    extra.mkdir()

    class FakeWindow:
        live_permission = None

    apply_folder_changes(FakeWindow(), project, [extra], [])
    assert source_folders(project) == [extra]
    policy = project / ".codepulse" / "permissions.local.yaml"
    assert policy.exists() and "docs" in policy.read_text(encoding="utf-8")

    apply_folder_changes(FakeWindow(), project, [], [extra])
    assert source_folders(project) == []
    assert "docs" not in policy.read_text(encoding="utf-8")


def test_apply_folder_changes_reloads_the_live_engine(project, tmp_path):
    reloaded = []

    class FakeRules:
        def approve_local_directory(self, path):
            reloaded.append(("approve", Path(path).name))

    class FakeEngine:
        rules = FakeRules()

        def reload_rules(self):
            reloaded.append(("reload", ""))

    class FakeWindow:
        live_permission = FakeEngine()

    extra = tmp_path / "libs"
    extra.mkdir()
    apply_folder_changes(FakeWindow(), project, [extra], [])
    # 目录级授权必须先于 reload：否则追加的根目录要等用户再确认一遍整份配置。
    assert reloaded == [("approve", "libs"), ("reload", "")]


def test_ask_text_defaults_to_one_line_field(qapp, monkeypatch):
    opened = []

    def fake_exec(self):
        opened.append(self)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(FormDialog, "exec", fake_exec)
    host = QWidget()
    host.resize(800, 600)

    assert desktop_glass.SilverDesktopApp._ask_text(host, "新建分区", "", "分区名称", "创建") is None
    dialog = opened[-1]
    try:
        assert dialog.width() == ui_px(420)
        field = dialog.findChild(FormField)
        assert field is not None
        # 一行输入：不再是过去那块 145px 的多行文本框。
        assert field.height() <= ui_px(48)
        assert dialog.findChild(QPlainTextEdit) is None
    finally:
        dialog.deleteLater()
        host.deleteLater()


def test_ask_text_multiline_stays_compact(qapp, monkeypatch):
    opened = []

    def fake_exec(self):
        opened.append(self)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(FormDialog, "exec", fake_exec)
    host = QWidget()
    desktop_glass.SilverDesktopApp._ask_text(host, "反馈当前会话", "", "描述哪里需要调整", "发送",
                                             multiline=True, hint="会作为消息发送。")
    dialog = opened[-1]
    try:
        editor = dialog.findChild(QPlainTextEdit)
        assert editor is not None and editor.height() == ui_px(104)
        assert dialog.hint_label is not None
    finally:
        dialog.deleteLater()
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_form_dialog_dims_its_host_while_open(qapp):
    """模态表单显示期间宿主压暗一层、遮罩铺满窗口并压在子控件之上。

    删除会话的确认窗和底下的输入卡是同一种白纸，只隔一条 1px 的浅边，截图里
    会读成互相穿插的一整块。这里守住三件事：遮罩在、几何跟宿主一致、栈顶就是它
    （否则遮罩被输入卡之类后创建/后 raise 的子控件盖住等于没加）。
    """
    from codepulse.glass.dialog import ModalScrim

    host = QWidget()
    host.resize(900, 620)
    host.show()
    QApplication.processEvents()

    dialog = FormDialog(host, "删除会话", hint="删除会话「新任务」？此操作不可撤销。", width=408)
    dialog.footer.addStretch(1)
    dialog.add_footer("取消", dialog.reject, "outline")
    observed = {}

    def inspect():
        scrims = host.findChildren(ModalScrim)
        observed["count"] = len(scrims)
        if scrims:
            scrim = scrims[0]
            observed["fills_host"] = scrim.geometry() == host.rect()
            # raise_() 把控件挪到父控件 children 的末尾，也就是同一窗内的栈顶。
            observed["topmost"] = host.children()[-1] is scrim
            observed["alpha"] = scrim._alpha
        dialog.reject()

    try:
        QTimer.singleShot(260, inspect)
        dialog.exec()
        assert observed.get("count") == 1
        assert observed["fills_host"] is True
        assert observed["topmost"] is True
        assert observed["alpha"] > 0
        # 弹窗关掉后遮罩淡出并自毁，不会留一层灰盖在窗口上。
        QTest.qWait(260)
        assert host.findChildren(ModalScrim) == []
    finally:
        dialog.deleteLater()
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_form_dialog_footer_actions_stay_compact(qapp):
    """确认窗底部按钮不得继承窗口 QWidget 的 15px 正文规则，字号/高度按紧凑档走。"""
    host = QWidget()
    host.resize(1280, 820)
    dialog = FormDialog(host, "删除会话", hint="删除会话「新任务」？此操作不可撤销。", width=408)
    dialog.footer.addStretch(1)
    cancel = dialog.add_footer("取消", dialog.reject, "outline")
    confirm = dialog.add_footer("删除", dialog.accept, "dangerSolid")
    dialog.show()
    QApplication.processEvents()
    try:
        for button in (cancel, confirm):
            assert button.font().pixelSize() == ui_px(13)
            assert button.height() == ui_px(28)
            assert button.width() == ui_px(56)
    finally:
        dialog.close()
        dialog.deleteLater()
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_form_dialog_without_visible_host_skips_the_scrim(qapp, monkeypatch):
    """宿主还没显示过（或被最小化）时不造遮罩：没有窗口可压暗，只会多一个孤儿。"""
    from codepulse.glass.dialog import ModalScrim

    host = QWidget()
    host.resize(800, 600)
    opened = []

    def fake_exec(self):
        opened.append(self)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(FormDialog, "exec", fake_exec)
    desktop_glass.SilverDesktopApp._confirm(host, "删除会话", "删除会话「新任务」？此操作不可撤销。", "删除")
    assert host.findChildren(ModalScrim) == []
    opened[-1].deleteLater()
    host.deleteLater()


def test_connector_and_form_dialogs_scale_across_small_normal_and_fullscreen_host(qapp):
    """添加连接器与表单弹窗必须随宿主缩小、常规、最大化/全屏同步缩放并保底不溢界。"""

    from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog
    from codepulse.glass.dialog import visible_dialog_area

    host = QWidget()
    host.resize(1280, 820)
    host.show()
    QApplication.processEvents()

    widths = {}
    kv_heights = {}
    try:
        for mode, action in (
            ("small", lambda: (host.showNormal(), host.resize(560, 420))),
            ("normal", lambda: (host.showNormal(), host.resize(1280, 820))),
            ("maximized", lambda: host.showMaximized()),
        ):
            action()
            QApplication.processEvents()
            QTest.qWait(40)

            observed = {}

            def capture():
                dialog = QApplication.activeModalWidget()
                observed["dialog"] = dialog
                observed["width"] = dialog.width()
                observed["height"] = dialog.height()
                observed["area"] = visible_dialog_area(dialog)
                observed["frame"] = dialog.frameGeometry()
                kv = dialog.findChild(QPlainTextEdit, "connectorKv")
                observed["kv_h"] = kv.height() if kv is not None else 0
                dialog.reject()

            QTimer.singleShot(80, capture)
            ConnectorEditorDialog.open(host)
            QApplication.processEvents()
            widths[mode] = observed["width"]
            kv_heights[mode] = observed["kv_h"]
            assert observed["area"].contains(observed["frame"])
            assert observed["height"] <= observed["area"].height()

        assert widths["small"] < widths["normal"] < widths["maximized"]
        assert kv_heights["small"] <= kv_heights["normal"] <= kv_heights["maximized"]
    finally:
        host.showNormal()
        host.close()
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_connector_editor_opens_with_full_body_visible_without_clicking_save(qapp):
    """无顶部 hint 的表单弹窗（如添加连接器）打开即须展开全部表单控件，不能缩成只剩标题和按钮。"""
    from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog

    host = QWidget()
    host.resize(1280, 820)
    host.show()
    QApplication.processEvents()

    for parent in (host, None):
        observed = {}

        def capture():
            dialog = QApplication.activeModalWidget()
            observed["scroll_h"] = dialog._body_scroll.height()
            observed["body_sh_h"] = dialog._body_container.sizeHint().height()
            observed["fields_visible"] = all(
                (w := dialog.findChild(QWidget, name)) is not None and w.isVisible() and w.height() > 0
                for name in ("connectorNameField", "connectorKind", "connectorEndpoint", "connectorKv")
            )
            dialog.reject()

        QTimer.singleShot(40, capture)
        ConnectorEditorDialog.open(parent)
        QApplication.processEvents()
        assert observed["scroll_h"] >= observed["body_sh_h"] > 0
        assert observed["fields_visible"] is True

    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_open_dialogs_resize_live_when_host_shrinks_or_maximizes(qapp):
    """弹窗打开期间宿窗实时缩小或最大化，弹窗应跟着缩放并重新居中。"""
    from codepulse.desktop.shell.desktop_shortcuts import ShortcutsDialog
    from codepulse.glass.dialog import visible_dialog_area

    host = QWidget()
    host.resize(1280, 820)
    host.show()
    QApplication.processEvents()

    dialogs = [
        FormDialog(host, "实时缩放测试", width=440),
        ShortcutsDialog(host),
    ]
    try:
        for dlg in dialogs:
            dlg.show()
            QApplication.processEvents()
            QTest.qWait(40)
            normal_size = dlg.size()

            host.resize(560, 440)
            QApplication.processEvents()
            QTest.qWait(60)
            small_size = dlg.size()
            small_area = visible_dialog_area(dlg)
            assert small_size.width() < normal_size.width()
            assert small_area.contains(dlg.frameGeometry())

            host.showMaximized()
            QApplication.processEvents()
            QTest.qWait(60)
            max_size = dlg.size()
            max_area = visible_dialog_area(dlg)
            assert max_size.width() > normal_size.width()
            assert max_area.contains(dlg.frameGeometry())

            host.showNormal()
            host.resize(1280, 820)
            QApplication.processEvents()
            QTest.qWait(40)
            dlg.close()
            dlg.deleteLater()
    finally:
        host.showNormal()
        host.close()
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
