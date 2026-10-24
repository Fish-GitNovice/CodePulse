"""Successful tool outputs remain accessible in replies and clean previews."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from codepulse.agent import Phase, ToolEvent
from codepulse.conversation import Conversation
from codepulse.desktop_chat import ChatTranscript
from codepulse import desktop_artifacts
from codepulse.desktop_artifacts import ArtifactCard, ArtifactPanel, event_artifact, history_artifacts
from codepulse.desktop_popup import popup_open
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.tool.base import Result
from test_desktop_workspace import picture, qapp, wait_until, window


def output(path, *, name='write_file', failed=False, phase=Phase.END, content='ok'):
    return ToolEvent(str(path), name, {'path': str(path)}, phase, Result(content, failed))


def test_collect_only_successful_outputs_and_actual_image_path(tmp_path):
    path = tmp_path / 'result.png'
    assert event_artifact(output(path, name='read_file'), tmp_path) is None
    assert event_artifact(output(path, failed=True), tmp_path) is None
    assert event_artifact(output(path, phase=Phase.START), tmp_path) is None
    assert event_artifact(output(path, name='generate_image', content='unconfigured'), tmp_path) is None
    event = output('requested.png', name='generate_image', content=json.dumps({'status': 'ok', 'path': str(path)}))
    assert event_artifact(event, tmp_path) == path
    assert event_artifact(output('relative.md'), tmp_path) == tmp_path / 'relative.md'


def test_history_deduplicates_and_rejects_enveloped_errors(tmp_path):
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('a', 'write_file', {'path': 'notes.md'})]),
        Message('user', '', tool_results=[ToolResultBlock('a', Result('ok').to_content())]),
        Message('assistant', '', tool_uses=[ToolUseBlock('b', 'edit_file', {'path': 'notes.md'}),
                                          ToolUseBlock('c', 'write_file', {'path': 'failed.md'})]),
        Message('user', '', tool_results=[ToolResultBlock('b', 'ok'),
                                         ToolResultBlock('c', Result('denied', True).to_content())]),
    ]
    assert history_artifacts(history, tmp_path) == [tmp_path / 'notes.md']


def test_reply_cards_open_files_and_show_all_without_auto_expansion(window, qapp):
    workspace = window.file_workspace
    workspace.auto_expand_artifacts = False
    row = window.transcript.start_message('assistant', '文件已生成。')
    paths = []
    for index in range(5):
        path = window.project / f'output-{index}.md'
        path.write_text(f'# Output {index}', encoding='utf-8')
        paths.append(path)
        row.stream.tool(output(path), immediate=True)
    paths[0].write_bytes(b'x' * 2000)
    row.stream.tool(output(paths[0], name='edit_file'), immediate=True)
    panel = row.artifacts
    assert panel.cards[0].size_text == '2.0 KB'
    assert panel.paths == paths
    assert len(panel.cards) == 4
    assert panel.all_button.text() == '查看所有产物 (5)  ›'
    assert workspace.isHidden()
    assert row.column_layout.indexOf(panel) < row.column_layout.indexOf(row.footer_slot)
    panel.cards[0].click()
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.active_path == paths[0]
    panel.all_button.click()
    assert workspace.pages.currentWidget() is workspace.home
    assert workspace.home.artifact_paths == paths
    workspace.home.artifact_list.itemClicked.emit(workspace.home.artifact_list.item(4))
    wait_until(lambda: workspace.active_path == paths[4] and workspace._preview_kind == 'text')


def test_history_reply_restores_artifacts_without_expanding_tool_details(window):
    path = window.project / 'from-history.md'
    path.write_text('# History', encoding='utf-8')
    window.conversation.history = [
        Message('user', '写个文件'),
        Message('assistant', '', tool_uses=[ToolUseBlock('saved', 'write_file', {'path': path.name})]),
        Message('user', '', tool_results=[ToolResultBlock('saved', Result('ok').to_content())]),
        Message('assistant', '已完成'),
    ]
    window.conversation_view._build_conversation()
    row = next(row for row in window.transcript.messages if row.role == 'assistant')
    assert row.artifacts.paths == [path]
    workspace = window.file_workspace
    workspace.set_open(True)
    workspace.new_tab()
    assert workspace.home.artifact_paths == [path]
    window.conversation.history = []
    workspace.new_tab()
    assert workspace.home.artifact_paths == []
    assert workspace.home.artifact_section.isHidden()


def test_staged_history_uses_its_target_project_and_live_rows_follow_current_project(window, tmp_path):
    target = tmp_path / 'other-project'
    target.mkdir()
    path = target / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    conversation = Conversation.from_messages([
        Message('user', '生成报告'),
        Message('assistant', '', tool_uses=[ToolUseBlock('report', 'write_file', {'path': path.name})]),
        Message('user', '', tool_results=[ToolResultBlock('report', Result('ok').to_content())]),
    ])
    page = ChatTranscript(window.stage)
    page.artifact_root = target
    with page.restore_batch():
        list(window.conversation_view._iter_build_conversation(transcript=page, conversation=conversation))
    historical = next(row for row in page.messages if row.role == 'assistant')
    assert historical.artifacts.paths == [path]
    assert page.start_message('assistant').artifact_root == window.project
    page.deleteLater()


def test_artifact_cards_reflow_without_losing_paths(qapp, tmp_path):
    panel = ArtifactPanel()
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        for index in range(4):
            panel.add_path(tmp_path / f'file-{index}.md')
        panel.resize(620, 400)
        panel.show()
        qapp.processEvents()
        assert panel.columns == 2
        panel.resize(330, 400)
        qapp.processEvents()
        assert panel.columns == 1
        assert len(panel.paths) == len(panel.cards) == 4
        assert panel.all_button.isHidden()
    finally:
        panel.close()
        panel.deleteLater()


@pytest.mark.parametrize('suffix', ['.md', '.png'])
def test_artifact_more_menu_opens_containing_folder_without_opening_file(qapp, tmp_path, monkeypatch, suffix):
    folder = tmp_path / '生成文件 (输出) & results'
    folder.mkdir()
    path = folder / ('result' + suffix)
    path.write_bytes(b'generated')
    opened, previews = [], []
    monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    monkeypatch.setattr(desktop_artifacts, 'open_artifact', lambda *args: previews.append(args))
    card = ArtifactCard(path)
    card.resize(260, 76)
    card.show()
    qapp.processEvents()
    try:
        QTest.mouseClick(card.more_button, Qt.MouseButton.LeftButton)
        menu = card._menu
        assert popup_open(menu)
        assert menu.rows[0].text() == '打开文件夹'
        assert not menu.rows[0].icon().isNull()
        assert card.more_button.geometry().right() < card.width()
        assert not opened and not previews
        QTest.mouseClick(menu.rows[0], Qt.MouseButton.LeftButton)
        assert not popup_open(menu)
        assert len(opened) == 1 and opened[0].isLocalFile()
        assert Path(opened[0].toLocalFile()) == folder.resolve()
        assert not previews
    finally:
        card.close()
        card.deleteLater()


def test_artifact_more_menu_can_be_cancelled_reopened_and_closed_with_card(qapp, tmp_path):
    card = ArtifactCard(tmp_path / 'file.md')
    card.resize(260, 76)
    card.show()
    qapp.processEvents()
    try:
        card.more_button.click()
        first = card._menu
        QTest.keyClick(first, Qt.Key.Key_Escape)
        assert not popup_open(first)
        card.more_button.click()
        assert popup_open(card._menu)
        card.hide()
        assert not popup_open(card._menu)
    finally:
        card.close()
        card.deleteLater()


def test_open_artifact_folder_handles_deleted_file_missing_directory_and_launch_failure(qapp, tmp_path, monkeypatch):
    widget = QWidget()
    statuses, opened = [], []
    widget.file_workspace = SimpleNamespace(host=SimpleNamespace(_set_status=statuses.append))
    monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    try:
        assert desktop_artifacts.open_artifact_folder(widget, tmp_path / 'deleted.md')
        assert len(opened) == 1 and not statuses
        assert not desktop_artifacts.open_artifact_folder(widget, tmp_path / 'missing' / 'file.md')
        assert len(opened) == 1 and '无法打开文件夹' in statuses[-1]
        monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: False)
        assert not desktop_artifacts.open_artifact_folder(widget, tmp_path / 'file.md')
        assert len(statuses) == 2
    finally:
        widget.deleteLater()


@pytest.mark.parametrize('width', [1000, 1920])
def test_preview_has_clean_header_and_no_directory_toggle(window, qapp, width):
    window.resize(width, 820)
    window._settings.setValue('workspace/explorer', True)
    path = window.project / 'preview-image-with-a-very-long-name.png'
    picture(path)
    workspace = window.file_workspace
    workspace.explorer_enabled = True
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'image')
    qapp.processEvents()
    assert workspace.explorer.isHidden()
    assert not workspace.findChild(QPushButton, 'workspaceExplorerToggle')
    assert workspace.viewer_name.isVisible()
    assert workspace.breadcrumb.isHidden()
    assert not workspace.view_modes.isVisible()
    assert not workspace.zoom_in.isVisible()
    assert workspace.more_button.isVisible() and workspace.save_button.isVisible()
    assert workspace.more_button.geometry().right() < workspace.viewer.width()
    menu = workspace.build_file_menu()
    actions = {action.text(): action for action in menu.actions()}
    assert '上一张' not in actions and '下一张' not in actions
    assert '打开文件夹' in actions
    actions['放大 · Ctrl+滚轮'].trigger()
    assert workspace.zoom == 125
    actions['复制文件路径'].trigger()
    assert QApplication.clipboard().text() == str(path)
    actions['加入对话'].trigger()
    assert str(path) in window._attached_images
    workspace.reveal_workspace()
    assert workspace.pages.currentWidget() is workspace.workspace_page
    assert workspace.explorer.isHidden()


def test_document_preview_source_toggle_is_available_in_menu(window):
    path = window.project / 'notes.md'
    path.write_text('# Heading\nSome content', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.pages.currentWidget() is workspace.document_preview
    actions = {action.text(): action for action in workspace.build_file_menu().actions()}
    actions['代码'].trigger()
    assert workspace.pages.currentWidget() is workspace.text


def test_preview_folder_action_opens_active_files_parent(window, monkeypatch):
    path = window.project / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    opened = []
    monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    actions = {action.text(): action for action in workspace.build_file_menu().actions()}
    actions['打开文件夹'].trigger()
    assert len(opened) == 1
    assert Path(opened[0].toLocalFile()) == path.parent.resolve()
