"""Tests for the centered CreateProjectDialog supporting both space creation modes."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import userdirs
from codepulse.desktop.shell import desktop_create_project_dialog as dialog_mod
from test_desktop_workspace import qapp, window  # noqa: F401 (fixtures)


def test_sidebar_plus_opens_centered_dialog_and_binds_existing_folder(window, tmp_path, monkeypatch):
    """方式一：选择本地源文件夹（可选自定义名称）创建空间。"""
    window.resize(1100, 720)
    window.show()
    QApplication.processEvents()

    window.spaces_heading_row.reveal(True)
    add_btn = window.sidebar_navigation.add_project
    assert add_btn.isVisible()
    QTest.mouseClick(add_btn, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    dlg = getattr(window, "_create_project_dialog", None)
    assert dlg is not None and dlg.isVisible()
    assert dlg.title_label.text() == "创建空间"
    assert dlg.name_label.text() == "空间名称"
    assert dlg.name_input.placeholderText() == "新空间"
    assert dlg.create_button.text() == "创建空间"
    assert not hasattr(dlg, "device_combo")

    # Dialog is centered over the host window.
    host_center = window.frameGeometry().center()
    dlg_center = dlg.frameGeometry().center()
    assert abs(dlg_center.x() - host_center.x()) <= 4
    assert abs(dlg_center.y() - host_center.y()) <= 4

    # Submitting when BOTH name and folder are empty shows inline validation and stays open.
    QTest.mouseClick(dlg.create_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert dlg.isVisible()
    assert dlg.error_label.isVisible()
    assert "空间名称" in dlg.error_label.text() and "源文件夹" in dlg.error_label.text()

    # Picking a folder via the dashed card auto-fills the name and shows the clear button.
    target = tmp_path / "demo-space"
    target.mkdir()
    monkeypatch.setattr(dialog_mod.QFileDialog, "getExistingDirectory", lambda *args: str(target))
    dlg.folder_card.clicked.emit()
    QApplication.processEvents()
    assert dlg.selected_folder() == target.resolve()
    assert dlg.name_input.text() == "demo-space"
    assert dlg.folder_card.clear_button.isVisible()
    assert not dlg.error_label.isVisible()

    # Custom name is persisted on the registered space after clicking Create.
    dlg.name_input.setText("前端演示空间")
    QTest.mouseClick(dlg.create_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    assert window.project == target.resolve()
    assert target.resolve() in window.project_registry.ordered_projects()
    assert window.project_registry.display_name(target.resolve()) == "前端演示空间"


def test_create_space_by_name_only_creates_managed_directories_and_handles_duplicates(window, tmp_path, monkeypatch):
    """方式二：仅填空间名称（不选源文件夹）直接创建托管空间，支持重名、特殊字符与持久化。"""
    monkeypatch.setenv(userdirs.ENV_HOME, str(tmp_path / "cp_home"))

    # 1) Create first space named "会话" without picking any folder.
    dlg1 = window.open_create_project_dialog()
    QApplication.processEvents()
    dlg1.name_input.setText("会话")
    QTest.mouseClick(dlg1.create_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    first_dir = window.project
    spaces_root = (tmp_path / "cp_home" / "spaces").resolve()
    assert first_dir.is_dir()
    assert first_dir.parent == spaces_root
    assert first_dir.name == "会话"
    assert first_dir in window.project_registry.ordered_projects()
    assert window.project_registry.display_name(first_dir) == "会话"

    # 2) Creating a second space with the same name "会话" allocates a distinct directory cleanly.
    dlg2 = window.open_create_project_dialog()
    QApplication.processEvents()
    dlg2.name_input.setText("会话")
    QTest.mouseClick(dlg2.create_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    second_dir = window.project
    assert second_dir.is_dir()
    assert second_dir != first_dir
    assert second_dir.parent == spaces_root
    assert second_dir in window.project_registry.ordered_projects()
    assert window.project_registry.display_name(second_dir) == "会话"

    # 3) Special/invalid filename characters are sanitized on disk while preserving exact display name.
    dlg3 = window.open_create_project_dialog()
    QApplication.processEvents()
    dlg3.name_input.setText('设计/评审:2026?')
    dlg3.name_input.returnPressed.emit()
    QApplication.processEvents()

    third_dir = window.project
    assert third_dir.is_dir()
    assert third_dir.parent == spaces_root
    assert window.project_registry.display_name(third_dir) == '设计/评审:2026?'


def test_create_space_can_clear_picked_folder_and_switch_to_name_only(window, tmp_path, monkeypatch):
    """先选了文件夹又点清除 × 后，仍可直接改用名称方式创建独立空间。"""
    monkeypatch.setenv(userdirs.ENV_HOME, str(tmp_path / "cp_home"))
    picked = tmp_path / "existing-repo"
    picked.mkdir()

    dlg = window.open_create_project_dialog()
    QApplication.processEvents()
    dlg.set_folder(picked)
    assert dlg.selected_folder() == picked.resolve()
    assert dlg.name_input.text() == "existing-repo"

    QTest.mouseClick(dlg.folder_card.clear_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert dlg.selected_folder() is None
    assert dlg.name_input.text() == ""
    assert not dlg.folder_card.clear_button.isVisible()

    dlg.name_input.setText("独立空间")
    QTest.mouseClick(dlg.create_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    assert window.project != picked.resolve()
    assert window.project.parent == (tmp_path / "cp_home" / "spaces").resolve()
    assert window.project_registry.display_name(window.project) == "独立空间"


def test_create_project_dialog_cancel_leaves_current_project_unchanged(window):
    original = window.project
    dlg = window.open_create_project_dialog()
    QApplication.processEvents()
    assert dlg.isVisible()

    QTest.mouseClick(dlg.cancel_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert getattr(window, "_create_project_dialog", None) is None
    assert window.project == original
