"""Successful tool outputs remain accessible in replies and clean previews."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.workspace import desktop_artifacts
from codepulse.desktop.workspace.desktop_artifacts import (ArtifactCard, ArtifactPanel, artifact_icon, event_artifact,
                                        history_artifacts)
from codepulse.desktop.theme.desktop_popup import popup_open
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.tool.base import Result
from test_desktop_workspace import picture, qapp, wait_until, window  # noqa: F401
from test_desktop_workspace import picture, wait_until


def output(path, *, name='deliver', failed=False, phase=ToolPhase.END, content='ok'):
    return ToolEvent(str(path), name, {'path': str(path)}, phase, Result(content, failed))


@pytest.mark.parametrize('name', ['write', 'edit', 'write_file', 'edit_file'])
def test_process_file_tools_are_not_artifacts(tmp_path, name):
    """write/edit 是过程修改，不自动成为产物——「模型写过什么就放什么」正是要修掉的口径。"""
    path = tmp_path / 'report.md'
    path.write_text('report', encoding='utf-8')
    assert event_artifact(output(path, name=name), tmp_path) is None
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('report', name, {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('report', Result('saved').to_content())]),
    ]
    assert history_artifacts(history, tmp_path) == []


def test_deliver_declares_the_users_deliverable(tmp_path):
    path = tmp_path / '作业.docx'
    path.write_bytes(b'pk')
    assert event_artifact(output(path), tmp_path) == path
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d1', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('d1', Result('已登记').to_content())]),
    ]
    assert history_artifacts(history, tmp_path) == [path]


def file_menu_action(workspace, title):
    """文件预览的 ⋯ 菜单是玻璃弹层（不是 QMenu）：动作就是 `rows` 里的按钮。

    点一下等于"收起弹层 + 执行回调"，弹层会被销毁，所以每个动作都重新建一次菜单。
    """
    menu = workspace.build_file_menu()
    return next(row for row in menu.rows if row.text() == title)


def test_collect_only_successful_outputs_and_actual_image_path(tmp_path):
    path = tmp_path / 'result.png'
    assert event_artifact(output(path, name='read_file'), tmp_path) is None
    assert event_artifact(output(path, failed=True), tmp_path) is None
    assert event_artifact(output(path, phase=ToolPhase.START), tmp_path) is None
    assert event_artifact(output(path, name='generate_image', content='unconfigured'), tmp_path) is None
    event = output('requested.png', name='generate_image', content=json.dumps({'status': 'ok', 'path': str(path)}))
    assert event_artifact(event, tmp_path) == path
    assert event_artifact(output('relative.md'), tmp_path) == tmp_path / 'relative.md'


@pytest.mark.parametrize('action', ['screenshot', 'download'])
def test_browser_outputs_are_not_artifacts(tmp_path, action):
    """截图/下载是过程材料：用户要它时由 deliver 显式声明，不再自动上榜。"""
    path = tmp_path / 'actual.png'
    event = ToolEvent('b', 'browser', {'action': action, 'path': 'requested.png'}, ToolPhase.END,
                      Result(json.dumps({'status': 'ok', 'path': str(path)})))
    assert event_artifact(event, tmp_path) is None


def test_video_artifacts_get_their_own_play_glyph():
    """`.mp4` 以前落到 file_color（问号纸页），用户看到的就是一个不明文件。"""
    from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS

    assert artifact_icon(Path('beach_wave.mp4')) == 'video_color'
    assert artifact_icon(Path('clip.webm')) == 'video_color'
    assert artifact_icon(Path('capture.MOV')) == 'video_color'
    assert artifact_icon(Path('still.png')) == 'image_color'
    assert artifact_icon(Path('notes.md')) == 'markdown_color'
    assert artifact_icon(Path('archive.bin')) == 'file_color'
    assert FILE_ICONS['video_color'] != FILE_ICONS['file_color']
    assert 'M10.9 11.9' in FILE_ICONS['video_color']      # 播放三角，不是问号


def test_office_deliverables_keep_their_own_glyph(qapp):
    """作业是 .docx、成绩是 .xlsx：产物卡片上要能一眼看出是文档还是表格。"""
    from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS, file_icon_kind

    assert artifact_icon(Path('软件工程作业.docx')) == 'document_color'
    assert artifact_icon(Path('说明.pdf')) == 'pdf_color'
    assert artifact_icon(Path('成绩单.xlsx')) == 'sheet_color'
    assert artifact_icon(Path('导出.csv')) == 'sheet_color'
    # 判定只有一份：卡片与文件树拿到的是同一个种类。
    for name in ('作业.docx', '说明.pdf', '成绩.xlsx', 'notes.md', 'main.py', 'App.java', 'pom.xml', 'data.json', '.env', 'a.bin'):
        assert artifact_icon(Path(name)) == file_icon_kind(Path(name))
    assert FILE_ICONS['document_color'] != FILE_ICONS['file_color']
    assert FILE_ICONS['pdf_color'] != FILE_ICONS['document_color']
    assert FILE_ICONS['sheet_color'] != FILE_ICONS['document_color']
    # 新图标必须真的画得出来：SVG 写错时 pixmap 会整块透明。
    from PySide6.QtCore import QSize
    from codepulse.desktop.workspace.desktop_workspace import icon
    for kind in ('document_color', 'pdf_color', 'sheet_color'):
        image = icon(kind, '#2b579a', 1.5).pixmap(QSize(30, 30), 1.5).toImage()
        assert not image.isNull()
        assert any(image.pixelColor(x, y).alpha() > 32
                   for x in range(image.width()) for y in range(image.height()))


def test_comprehensive_file_icon_coverage_and_rendering(qapp):
    """全面覆盖前后端代码、配置、媒体、文本、表格、演示文稿、压缩包等常见文件类型并均可正常渲染。"""
    from PySide6.QtCore import QSize
    from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS, file_icon_kind
    from codepulse.desktop.workspace.desktop_workspace import icon

    expected = {
        'manual.pdf': 'pdf_color',
        'slides.pptx': 'presentation_color',
        'notes.txt': 'text_color',
        'voice.mp3': 'audio_color',
        'logo.svg': 'vector_color',
        'bundle.zip': 'archive_color',
        'App.java': 'java_color',
        'app.js': 'javascript_color',
        'types.ts': 'typescript_color',
        'App.tsx': 'react_color',
        'Page.vue': 'vue_color',
        'styles.css': 'css_color',
        'data.json': 'json_color',
        'pom.xml': 'xml_color',
        'schema.sql': 'database_color',
        'deploy.sh': 'shell_color',
        'Dockerfile': 'config_color',
        'main.rs': 'code_color',
    }
    for filename, kind in expected.items():
        assert artifact_icon(Path(filename)) == kind
        assert file_icon_kind(Path(filename)) == kind
        image = icon(kind, '#9ca3af', 1.5, size=20).pixmap(QSize(20, 20), 1.5).toImage()
        assert not image.isNull()
        assert any(image.pixelColor(x, y).alpha() > 32
                   for x in range(image.width()) for y in range(image.height())), kind
    assert FILE_ICONS['markdown'] == FILE_ICONS['markdown_color']


def test_delivery_verification_note_comes_from_the_declaration():
    """范围外的成品只能登记、读不到内容：这条标注写在卡片上，不改整轮结论。"""
    from codepulse.desktop.workspace.desktop_artifacts import artifact_note

    def note(status):
        content = json.dumps({'path': '作业.docx', 'verification': {'status': status}}, ensure_ascii=False)
        return artifact_note(output('作业.docx', content=content))

    assert note('unverified') == '内容未校验'
    assert note('unsupported') == '格式未校验'
    assert note('failed') == '校验未通过'
    assert note('passed') == ''
    assert artifact_note(output('作业.docx', content='不是 JSON')) == ''


def test_checked_delivery_shows_evidence_backed_label_live_and_after_restore(window):
    import asyncio
    from codepulse.tool import new_default_registry
    path = window.project / 'checked.md'
    path.write_text('# 检查报告\n正文', encoding='utf-8')
    result = asyncio.run(new_default_registry(window.project).execute('deliver', {'path': str(path)}))
    row = window.transcript.start_message('assistant', '交付文件。')
    row.stream.tool(ToolEvent('d', 'deliver', {'path': str(path)}, ToolPhase.END, result), immediate=True)
    assert row.artifacts.cards[0].note == '文件检查通过'
    assert '文件检查通过' not in row.artifacts.cards[0].accessibleName()
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('d', result.to_content())]),
    ]
    from codepulse.artifacts import history_artifact_entries
    assert history_artifact_entries(history, window.project) == [(path, '文件检查通过')]


@pytest.mark.parametrize('checks', [None, 'passed', [{'kind': 'file', 'passed': True}],
                                    [{'kind': 'file', 'passed': False, 'evidence': {'status': 'structure_valid'}}]])
def test_passed_label_requires_actual_file_validation_evidence(checks):
    from codepulse.artifacts import verification_note
    assert verification_note(json.dumps({'verification': {'status': 'passed', 'checks': checks}})) == ''


@pytest.mark.parametrize('tool', ['validate_file', 'verify_task'])
def test_explicit_validation_in_a_later_turn_updates_the_existing_card(window, tool):
    path = window.project / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    declaration = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}})
    row = window.transcript.start_message('assistant', '交付文件。')
    row.stream.tool(output(path, content=declaration), immediate=True)
    card = row.artifacts.cards[0]
    later = window.transcript.start_message('assistant', '补做检查。')
    def checked(status):
        evidence = {'path': str(path), 'status': status, 'checks': ['text decoded']}
        if tool == 'validate_file':
            return json.dumps(evidence), {'path': str(path)}
        passed = status == 'structure_valid'
        return json.dumps({'status': 'passed' if passed else 'failed', 'checks': [
            {'kind': 'file', 'passed': passed, 'evidence': evidence}]}), {'checks': [
                {'kind': 'file', 'path': str(path)}]}
    report, arguments = checked('structure_valid')
    later.stream.tool(ToolEvent('check', tool, arguments, ToolPhase.END, Result(report)), immediate=True)
    assert card.note == '文件检查通过'
    assert later.artifacts is None
    report, arguments = checked('invalid')
    later.stream.tool(ToolEvent('failed-check', tool, arguments, ToolPhase.END,
                                Result(report, True)), immediate=True)
    assert card.note == '校验未通过'


def test_later_validation_card_update_survives_history_replay(window):
    path = window.project / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    declaration = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}})
    report = json.dumps({'path': str(path), 'status': 'structure_valid', 'checks': ['text decoded']})
    window.conversation.history = [
        Message('user', '生成报告'),
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('d', declaration)]),
        Message('user', '校验文件'),
        Message('assistant', '', tool_uses=[ToolUseBlock('v', 'validate_file', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock('v', report)]),
    ]
    window.conversation_view._build_conversation()
    cards = [card for row in window.transcript.messages if row.artifacts for card in row.artifacts.cards]
    assert len(cards) == 1
    assert cards[0].note == '文件检查通过'


def test_failed_validation_keeps_the_card_instead_of_hiding_the_file(window):
    """成品生成了但结构没通过：文件还是用户要的那个，入口不能连文件名一起消失。

    以前 is_error 一刀切不出卡片，用户只看到一句「部分完成」，不知道是哪个文件、
    也没法打开看看坏在哪。
    """
    path = window.project / '作业.docx'
    path.write_bytes(b'pk')
    content = json.dumps({'path': str(path), 'verification': {'status': 'failed'}},
                         ensure_ascii=False)
    row = window.transcript.start_message('assistant', '成品结构有问题。')
    row.stream.tool(ToolEvent(str(path), 'deliver', {'path': str(path)}, ToolPhase.END,
                              Result(content, True, 'verification_failed')), immediate=True)
    assert row.artifacts.paths == [path]
    assert row.artifacts.cards[0].note == '校验未通过'
    # 重开会话时也一样：失败结果的 to_content 带 envelope，解包后仍要认出这是产物。
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': str(path)})]),
        Message('user', '', tool_results=[ToolResultBlock(
            'd', Result(content, True, 'verification_failed').to_content(), True)]),
    ]
    assert history_artifacts(history, window.project) == [path]


def test_missing_file_delivery_still_shows_no_card(window):
    """文件根本没生成（file_not_found）时没有可交付的东西，不该凭空出现卡片。"""
    row = window.transcript.start_message('assistant', '没能生成。')
    row.stream.tool(ToolEvent('作业.docx', 'deliver', {'path': '作业.docx'}, ToolPhase.END,
                              Result('文件不存在，无法交付：作业.docx', True, 'file_not_found')), immediate=True)
    assert row.artifacts is None      # 产物区是惰性建的：没有产物就连容器都不建


def test_unverified_delivery_keeps_internal_note_out_of_card_labels(window):
    path = window.project / '作业.docx'
    path.write_bytes(b'pk')
    content = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}}, ensure_ascii=False)
    row = window.transcript.start_message('assistant', '已交付。')
    row.stream.tool(ToolEvent(str(path), 'deliver', {'path': str(path)}, ToolPhase.END, Result(content)), immediate=True)
    assert row.artifacts.paths == [path]
    card = row.artifacts.cards[0]
    assert card.note == '内容未校验'
    assert card.accessibleName() == f'{path.name}，{card.size_text}'
    assert card.toolTip() == str(path)


def test_restored_delivery_keeps_the_unverified_note(window):
    """重开会话时标注还在：历史重放走的是同一条产物路径。"""
    path = window.project / '报告.docx'
    path.write_bytes(b'pk')
    content = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}}, ensure_ascii=False)
    window.conversation.history = [
        Message('user', '交付报告'),
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': path.name})]),
        Message('user', '', tool_results=[ToolResultBlock('d', Result(content).to_content())]),
    ]
    window.conversation_view._build_conversation()
    row = next(row for row in window.transcript.messages if row.role == 'assistant')
    assert row.artifacts.paths == [path]
    assert row.artifacts.cards[0].note == '内容未校验'


def test_stored_artifacts_rebuild_as_cards_without_a_live_stream(window):
    """定时任务的历史执行没有实时事件流：路径和标注是存下来的，卡片必须是同一个组件。"""
    path = window.project / '作业.docx'
    path.write_bytes(b'pk')
    note = '10月26日 09:00 · 内容未校验'
    row = window.transcript.start_message('assistant', '结果。')
    row.set_artifacts([(str(path), note)])
    assert row.artifacts.cards[0].note == note
    # 任务详情页每次刷新都整批重算：不能叠出重复卡片，也不能留下已被删除的文件。
    row.set_artifacts([(str(path), note), (str(window.project / '没了.docx'), '')])
    assert len(row.artifacts.cards) == 1
    row.set_artifacts([])
    assert not row.artifacts.isVisible()


def test_history_entries_keep_the_verification_note(tmp_path):
    """工作台只要路径，定时任务要连标注一起存：一条判定，两种取法。"""
    from codepulse.desktop.workspace.desktop_artifacts import history_artifact_entries
    path = tmp_path / '作业.docx'
    path.write_bytes(b'pk')
    content = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}}, ensure_ascii=False)
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('d', 'deliver', {'path': path.name})]),
        Message('user', '', tool_results=[ToolResultBlock('d', Result(content).to_content())]),
    ]
    assert history_artifact_entries(history, tmp_path) == [(path, '内容未校验')]


def test_file_tree_uses_the_shared_glyph_kind(window):
    """文件树不再自己维护一份后缀表：同一个文件在树里和卡片上必须是同一个图标。"""
    model = window.file_workspace.file_model
    for name in ('作业.docx', '成绩.xlsx', 'main.py'):
        path = window.project / name
        path.write_text('x', encoding='utf-8')
        model.path_icon(str(path))
    kinds = {key[0] for key in model.icons}
    assert {'document_color', 'sheet_color', 'python'} <= kinds


def test_history_deduplicates_and_rejects_enveloped_errors(tmp_path):
    history = [
        Message('assistant', '', tool_uses=[ToolUseBlock('a', 'deliver', {'path': 'notes.md'})]),
        Message('user', '', tool_results=[ToolResultBlock('a', Result('ok').to_content())]),
        Message('assistant', '', tool_uses=[ToolUseBlock('b', 'deliver', {'path': 'notes.md'}),
                                          ToolUseBlock('c', 'deliver', {'path': 'failed.md'})]),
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
    row.stream.tool(output(paths[0]), immediate=True)
    panel = row.artifacts
    assert panel.cards[0].size_text == '2.0 KB'
    assert panel.paths == paths
    assert len(panel.cards) == 4
    assert panel.all_button.text() == '全部 5 项  ›'
    assert workspace.isHidden()
    # 产物排在回复正文之后、页脚之前（用户要求：放在对话的最后）。
    assert row.column_layout.indexOf(row.body) < row.column_layout.indexOf(panel)
    assert row.column_layout.indexOf(panel) < row.column_layout.indexOf(row.footer_slot)
    panel.cards[0].click()
    wait_until(lambda: workspace._preview_kind == 'text')
    assert workspace.active_path == paths[0]
    panel.all_button.click()
    assert workspace.pages.currentWidget() is workspace.home
    assert workspace.home.artifact_paths == paths
    workspace.home.artifact_list.itemClicked.emit(workspace.home.artifact_list.item(4))
    wait_until(lambda: workspace.active_path == paths[4] and workspace._preview_kind == 'text')


def test_artifacts_sit_at_the_end_after_the_change_summary(window, qapp):
    """产物卡片是这条回复的落点：正文 → 变更卡片 → 产物 → 页脚。"""
    row = window.transcript.start_message('assistant', '文件已生成。')
    path = window.project / 'tail.md'
    path.write_text('# tail', encoding='utf-8')
    row.stream.tool(output(path), immediate=True)
    row.add_change_summary([(str(path), 1, 0)])
    panel, card = row.artifacts, row.summary_card
    assert row.column_layout.indexOf(row.body) < row.column_layout.indexOf(card)
    assert row.column_layout.indexOf(card) < row.column_layout.indexOf(panel)
    assert row.column_layout.indexOf(panel) < row.column_layout.indexOf(row.footer_slot)


def test_workbench_artifacts_drop_locally_deleted_files(window, qapp):
    """本地删除的文件不再出现在产物列表里，数量标题同步更新。"""
    from codepulse.desktop.workspace.desktop_workspace_widgets import ArtifactChipDelegate

    workspace = window.file_workspace
    row = window.transcript.start_message('assistant', '文件已生成。')
    kept = window.project / 'kept.md'
    kept.write_text('# kept', encoding='utf-8')
    gone = window.project / 'gone.md'
    gone.write_text('# gone', encoding='utf-8')
    row.stream.tool(output(kept), immediate=True)
    row.stream.tool(output(gone), immediate=True)
    assert row.artifacts.paths == [kept, gone]
    workspace.show_artifacts([kept, gone])
    assert workspace.pages.currentWidget() is workspace.home
    assert workspace.home.artifact_paths == [kept, gone]
    assert isinstance(workspace.home.artifact_list.itemDelegate(), ArtifactChipDelegate)
    gone.unlink()
    workspace.show_artifacts([kept, gone])   # 「查看所有产物」与定期刷新都重过存在性
    assert workspace.home.artifact_paths == [kept]
    assert workspace.home.artifact_list.count() == 1
    assert '产物 (1)' in workspace.home.artifact_heading.text()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_artifact_chip_spans_column_width_on_hover_and_selection(window, qapp, mode, request):
    """常驻浅底色与细描边，悬停/选中加深，底色宽度与整列（动作卡）保持一致。"""
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    request.addfinalizer(lambda: theme.set_theme(previous))
    theme.set_theme(mode)
    workspace = window.file_workspace
    path = window.project / 'short.md'
    path.write_text('x', encoding='utf-8')
    workspace.show_artifacts([path])
    workspace.show()
    lst = workspace.home.artifact_list
    for _ in range(6):
        QApplication.processEvents()
    assert lst.isVisible()
    option = QStyleOptionViewItem()
    option.initFrom(lst)
    option.rect = lst.visualItemRect(lst.item(0))
    rest_fill = 'field'
    for state, fill_token, border_token in (
        (QStyle.StateFlag.State_None, rest_fill, 'artifact_border'),
        (QStyle.StateFlag.State_MouseOver, 'hover', 'artifact_border_hover'),
        (QStyle.StateFlag.State_Selected, 'selected', 'artifact_border_hover'),
    ):
        option.state = QStyle.StateFlag.State_Enabled | state
        image = QImage(lst.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(theme.token_color('canvas'))
        painter = QPainter(image)
        lst.itemDelegate().paint(painter, option, lst.model().index(0, 0))
        painter.end()
        background = theme.token_color('canvas')
        # Above the icon and below the rounded top edge, inside the chip.
        assert image.pixelColor(option.rect.x() + 30, option.rect.y() + 5) == theme.token_color(fill_token)
        assert image.pixelColor(option.rect.x() + 30, option.rect.y() + 1) == theme.token_color(border_token)
        right = max(x for x in range(image.width()) for y in (8, 16, 24)
                    if image.pixelColor(x, y) != background)
        assert right >= option.rect.right() - 4
    workspace.show_artifacts([])


def test_workbench_artifact_click_does_not_leave_selected_tint_after_closing_file(window):
    """点击产物打开再关闭文件返回首页后，产物条目不能残留在加深选中态。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QAbstractItemView
    from codepulse.desktop.theme import desktop_theme as theme

    workspace = window.file_workspace
    workspace.set_open(True)
    path = window.project / 'deliverable.html'
    path.write_text('<h1>ok</h1>', encoding='utf-8')
    workspace.show_artifacts([path])
    for _ in range(6):
        QApplication.processEvents()

    lst = workspace.home.artifact_list
    assert lst.selectionMode() == QAbstractItemView.SelectionMode.NoSelection
    rect = lst.visualItemRect(lst.item(0))
    QTest.mouseClick(lst.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    for _ in range(6):
        QApplication.processEvents()
    # 打开了文件标签，再关闭回到工作台首页。
    assert workspace.tabs.count() >= 2
    workspace.close_tab(workspace.tabs.currentIndex())
    QTest.mouseMove(workspace.home, QPoint(2, 2))
    for _ in range(6):
        QApplication.processEvents()

    assert not lst.selectedItems()
    assert lst.currentRow() == -1
    img = lst.viewport().grab().toImage()
    dpr = img.devicePixelRatio()
    assert img.pixelColor(round((rect.x() + 30) * dpr), round((rect.y() + 5) * dpr)) == theme.token_color('field')
    workspace.show_artifacts([])


def test_history_reply_restores_artifacts_without_expanding_tool_details(window):
    path = window.project / 'from-history.md'
    path.write_text('# History', encoding='utf-8')
    window.conversation.history = [
        Message('user', '写个文件'),
        Message('assistant', '', tool_uses=[ToolUseBlock('saved', 'deliver', {'path': path.name})]),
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
        Message('assistant', '', tool_uses=[ToolUseBlock('report', 'deliver', {'path': path.name})]),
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
    """宽屏下固定宽度居中并以双列小卡展示，图文等高同宽，窄屏自动回落单列且不丢路径。"""
    from codepulse.desktop.theme.desktop_typography import ui_px

    panel = ArtifactPanel()
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        for index in range(2):
            img = tmp_path / f'photo-{index}.png'
            picture(img)
            panel.add_path(img, summary=f'示例图片 {index}')
        for index in range(2):
            doc = tmp_path / f'file-{index}.md'
            doc.write_text(f'# File {index}', encoding='utf-8')
            panel.add_path(doc, summary=f'示例文档 {index}')
        panel.set_context(topic='双列卡片布局测试', duration='23m 39s', steps='18 步', space='spaces/kk')
        panel.resize(680, 500)
        panel.show()
        qapp.processEvents()
        assert panel.columns == 2
        assert len(panel.image_cards) == 2
        assert len(panel.file_cards) == 2
        # 图文子卡片完全等高同宽（36px 极简无框行）
        assert panel.image_cards[0].height() == panel.file_cards[0].height() == ui_px(ArtifactCard.ROW_HEIGHT)
        assert abs(panel.image_cards[0].width() - panel.file_cards[0].width()) <= 1
        assert panel.image_cards[0].width() < panel.surface.width()
        # 宽屏下固定 488×158 居中，不铺满整行
        assert panel.surface.width() == ui_px(ArtifactPanel.PANEL_WIDTH)
        assert panel.surface.height() == ui_px(ArtifactPanel.PANEL_HEIGHT)
        assert abs(panel.surface.x() - (panel.width() - panel.surface.width()) // 2) <= 1
        assert panel.header._title_text == '双列卡片布局测试'
        assert panel.header._duration_text == '23m 39s'
        assert panel.header._steps_text == '18 步'
        assert panel.header.space_button.text() == 'spaces/kk'
        assert '4 项' in panel.header._collapsed_pill_text

        panel.resize(330, 500)
        qapp.processEvents()
        assert panel.columns == 1
        assert panel.surface.width() == 330
        assert len(panel.paths) == len(panel.cards) == 4
        assert panel.all_button.isHidden()
    finally:
        panel.close()
        panel.deleteLater()


def test_artifact_cards_fill_width_until_a_third_file_arrives(qapp, tmp_path):
    """面板宽度固定一致，1~4 个文件均采用收缩留白的双列小卡，折叠与重置后布局保持一致。"""
    from codepulse.desktop.theme.desktop_typography import ui_px

    panel = ArtifactPanel()
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.resize(680, 420)
    panel.show()
    try:
        for index in range(4):
            f = tmp_path / f'file-{index}.md'
            f.write_text('hello', encoding='utf-8')
            panel.add_path(f)
            qapp.processEvents()
            cards = panel.cards
            # 无论 1 项还是多项，面板宽度始终固定一致；仅 1 项时整行横跨托盘不留半边空洞
            assert panel.columns == 2
            assert panel.surface.width() == ui_px(ArtifactPanel.PANEL_WIDTH)
            if len(cards) == 1:
                assert cards[0].width() > panel.surface.width() // 2
            else:
                assert cards[0].width() < panel.surface.width() // 2
            if len(cards) >= 2:
                assert cards[0].y() == cards[1].y()
                assert cards[1].x() > cards[0].geometry().right()
                assert abs(cards[0].width() - cards[1].width()) <= 1
                if len(cards) >= 3:
                    assert cards[2].y() > cards[0].geometry().bottom()

        panel.set_expanded(False)
        qapp.processEvents()
        assert not panel.is_expanded()
        assert panel.body.isHidden()
        assert panel.surface.height() == ui_px(ArtifactPanel.COLLAPSED_HEIGHT)
        panel.set_expanded(True)
        qapp.processEvents()
        assert panel.is_expanded()
        assert panel.body.isVisible()
        assert panel.surface.height() == ui_px(ArtifactPanel.PANEL_HEIGHT)

        panel.reset()
        panel.resize(680, 200)
        single = tmp_path / 'single-again.md'
        single.write_text('again', encoding='utf-8')
        panel.add_path(single)
        qapp.processEvents()
        assert len(panel.cards) == 1
        assert panel.columns == 2
        assert panel.surface.width() == ui_px(ArtifactPanel.PANEL_WIDTH)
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


def test_artifact_and_summary_cards_use_compact_bordered_white_idle_and_grey_hover(qapp, tmp_path, request):
    from PySide6.QtGui import QCursor
    from codepulse.desktop.chat.desktop_chat import TurnSummaryCard
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    request.addfinalizer(lambda: theme.set_theme(previous))
    theme.set_theme(theme.LIGHT)
    QCursor.setPos(1800, 1200)

    path = tmp_path / 'index.html'
    path.write_text('<html></html>', encoding='utf-8')
    card = ArtifactCard(path)
    summary = TurnSummaryCard([('index.html', 12, 3)])
    card.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    summary.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    card.move(0, 0)
    summary.move(0, 80)
    card.resize(480, ArtifactCard.COMPACT_HEIGHT)
    summary.resize(480, 44)
    card.show()
    summary.show()
    qapp.processEvents()
    try:
        assert card.height() == ArtifactCard.COMPACT_HEIGHT == 48
        assert not card.underMouse() and not card._keyboard_focus
        idle_img = card.grab().toImage()
        # 顶边 1px 为细腻边缘线（非纯白），卡片内部留白区为纯白底。
        assert idle_img.pixelColor(240, 0) == theme.token_color('artifact_border')
        assert idle_img.pixelColor(240, 24) == theme.token_color('artifact_bg')

        card._keyboard_focus = True
        card.update()
        qapp.processEvents()
        hover_img = card.grab().toImage()
        assert hover_img.pixelColor(240, 0) == theme.token_color('artifact_border_hover')
        assert hover_img.pixelColor(240, 24) == theme.token_color('artifact_hover')

        assert not summary.underMouse()
        s_idle = summary.grab().toImage()
        assert s_idle.pixelColor(240, 0) == theme.token_color('artifact_border')
        assert s_idle.pixelColor(240, 22) == theme.token_color('artifact_bg')

        assert not hasattr(card, 'view_button')
        assert not card.more_button.icon().isNull()

        diffs = []
        summary.diffRequested.connect(diffs.append)
        QTest.mouseClick(summary, Qt.MouseButton.LeftButton, pos=summary.heading.geometry().center())
        assert len(diffs) == 1
    finally:
        card.close()
        summary.close()
        card.deleteLater()
        summary.deleteLater()


def test_artifact_view_button_opens_preview_and_copy_path_action_works(window, qapp, tmp_path):
    path = window.project / 'preview-target.md'
    path.write_text('# Preview\nHello', encoding='utf-8')
    row = window.transcript.start_message('assistant', '已生成。')
    row.stream.tool(output(path), immediate=True)
    card = row.artifacts.cards[0]
    card.click()
    wait_until(lambda: window.file_workspace._preview_kind == 'text')
    assert window.file_workspace.active_path == path

    card.more_button.click()
    menu = card._menu
    assert [r.text() for r in menu.rows] == ['打开文件夹', '复制文件路径']
    menu.rows[1].click()
    assert QApplication.clipboard().text() == str(path)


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
    actions = {row.text(): row for row in menu.rows}
    assert '上一张' not in actions and '下一张' not in actions
    assert '打开文件夹' in actions
    menu.deleteLater()
    file_menu_action(workspace, '放大 · Ctrl+滚轮').click()
    assert workspace.zoom == 125
    file_menu_action(workspace, '复制文件路径').click()
    assert QApplication.clipboard().text() == str(path)
    file_menu_action(workspace, '加入对话').click()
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
    file_menu_action(workspace, '代码').click()
    assert workspace.pages.currentWidget() is workspace.text


def test_file_menu_is_a_glass_popup_that_closes_from_its_own_trigger(window):
    """⋯ 菜单不能用原生 QMenu：黑底直角，而且再点一次收不起来。"""
    from codepulse.desktop import desktop_glass

    path = window.project / 'notes.md'
    path.write_text('# Heading\nSome content', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    QTest.mouseClick(workspace.more_button, Qt.MouseButton.LeftButton)
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, desktop_glass.GlassSessionPopup)
    assert menu.corner_radius >= 12          # 圆角卡片，不是原生直角菜单
    assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    QTest.mouseClick(workspace.more_button, Qt.MouseButton.LeftButton)
    assert QApplication.activePopupWidget() is None


def test_file_menu_matches_compact_panel_edges_and_stays_inside_window(window):
    """文件预览 ⋯ 菜单与概览「自定义显示项」同款紧凑面板：12px 圆角、5/6px 边距、右缘对齐主窗内。"""
    from PySide6.QtCore import QPoint
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    window.show()
    window.resize(1180, 760)
    avail = (window.screen() or QApplication.primaryScreen()).availableGeometry()
    if window.x() + window.width() - 1 > avail.right():
        window.move(avail.right() - window.width() + 1, window.y())
    path = window.project / 'notes.md'
    path.write_text('# Heading\nSome content', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    QApplication.processEvents()

    QTest.mouseClick(workspace.more_button, Qt.MouseButton.LeftButton)
    menu = QApplication.activePopupWidget()
    assert menu is not None and menu.objectName() == 'workspaceFileMenu'
    assert menu.corner_radius == 12
    from codepulse.glass.controls import GlassSessionPopup
    margins = menu.layout().contentsMargins()
    assert margins.left() == POPUP_MARGIN + typography.ui_px(GlassSessionPopup.COMPACT_INSET)
    assert margins.top() == POPUP_MARGIN + typography.ui_px(GlassSessionPopup.COMPACT_INSET)
    assert menu.layout().spacing() == 1
    assert menu.rows[0].height() == typography.ui_px(GlassSessionPopup.COMPACT_ROW_HEIGHT)
    assert not any(bool(row.property('keyboardFocus')) for row in menu.rows)
    assert (menu.width() - 2 * POPUP_MARGIN) <= typography.ui_px(216)

    win_right = window.mapToGlobal(QPoint(window.width(), 0)).x()
    card_right = menu.x() + menu.width() - POPUP_MARGIN
    btn_right = workspace.more_button.mapToGlobal(QPoint(workspace.more_button.width(), 0)).x()
    assert card_right <= win_right
    assert abs(card_right - btn_right) <= typography.ui_px(8)
    menu.close()


def test_preview_folder_action_opens_active_files_parent(window, monkeypatch):
    path = window.project / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_until(lambda: workspace._preview_kind == 'text')
    opened = []
    monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    file_menu_action(workspace, '打开文件夹').click()
    assert len(opened) == 1
    assert Path(opened[0].toLocalFile()) == path.parent.resolve()


def test_deliverable_card_waits_until_the_turn_ends(window):
    """运行中交付的成品先记账，收尾才建卡。

    卡片排在页脚正上方，是这条回复的落点。中途亮出来，画面就是
    「正文结束 → 成品卡片 → 正在准备工具调用…」：成品像已经定稿，底下却还挂着
    进行中的阶段行，用户没法判断任务到底跑完没有。
    """
    path = window.project / 'index.html'
    path.write_text('<html></html>', encoding='utf-8')
    row = window.transcript.start_message('assistant', '生成页面。')
    window.transcript.set_busy(True)
    row.stream.tool(output(path), immediate=True)
    assert row.artifacts is None                      # 还没结束：连容器都不建
    assert row._deferred_artifacts == [(path, '')]
    window.transcript.set_busy(False)
    assert row.artifacts.paths == [path]
    assert row.column_layout.indexOf(row.artifacts) < row.column_layout.indexOf(row.footer_slot)


def test_mid_turn_validation_updates_the_buffered_card(window):
    """同一轮里的校验结果要落在待建条目上，不能因为还没建卡就丢掉标注。"""
    path = window.project / 'report.md'
    path.write_text('# Report', encoding='utf-8')
    declaration = json.dumps({'path': str(path), 'verification': {'status': 'unverified'}})
    report = json.dumps({'path': str(path), 'status': 'structure_valid', 'checks': ['text decoded']})
    row = window.transcript.start_message('assistant', '交付并检查。')
    row.set_generating(True)
    row.stream.tool(output(path, content=declaration), immediate=True)
    row.stream.tool(ToolEvent('v', 'validate_file', {'path': str(path)}, ToolPhase.END,
                              Result(report)), immediate=True)
    assert row.artifacts is None
    assert row._deferred_artifacts == [(path, '文件检查通过')]
    row.set_generating(False)
    assert row.artifacts.cards[0].note == '文件检查通过'


def test_artifact_card_and_more_button_render_crisp_single_pixel_hairline(qapp, tmp_path, request):
    """奇数位置/宽高的产物卡及其「更多」按钮描边必须严格对齐 1 物理像素，不跨行发虚。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.theme import desktop_theme as theme

    previous = theme.current()
    request.addfinalizer(lambda: theme.set_theme(previous))
    theme.set_theme(theme.DARK)

    path = tmp_path / 'pelican-bicycle.html'
    path.write_text('<html></html>', encoding='utf-8')
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setStyleSheet('background: #111113;')
    host.resize(520, 100)
    card = ArtifactCard(path, host)
    card.setGeometry(11, 15, 499, ArtifactCard.COMPACT_HEIGHT)
    host.show()
    qapp.processEvents()
    try:
        qapp.sendEvent(card, QEnterEvent(QPointF(470, 24), QPointF(470, 24), QPointF(470, 24)))
        qapp.sendEvent(card.more_button, QEnterEvent(QPointF(14, 14), QPointF(14, 14), QPointF(14, 14)))
        card.more_button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        qapp.processEvents()

        img = host.grab().toImage()
        dpr = img.devicePixelRatio()
        bg = img.pixelColor(2, 2)
        card_fill = theme.token_color('artifact_hover')
        btn_fill = theme.token_color('artifact_pill_hover')

        mid_x = img.width() // 2
        card_top_rows = [
            y for y in range(round(15 * dpr) - 3, round(15 * dpr) + 5)
            if img.pixelColor(mid_x, y) not in (bg, card_fill)
        ]
        card_bot_rows = [
            y for y in range(round((15 + card.height()) * dpr) - 5, round((15 + card.height()) * dpr) + 3)
            if img.pixelColor(mid_x, y) not in (bg, card_fill)
        ]
        assert len(card_top_rows) == 1
        assert len(card_bot_rows) == 1

        mb = card.more_button.geometry()
        mb_cx = round((11 + mb.center().x()) * dpr)
        mb_top_y = round((15 + mb.top()) * dpr)
        btn_top_rows = [
            y for y in range(mb_top_y - 3, mb_top_y + 4)
            if img.pixelColor(mb_cx, y) not in (card_fill, btn_fill)
        ]
        assert len(btn_top_rows) == 1
    finally:
        host.close()
        host.deleteLater()


def test_deliver_summary_and_image_gallery_flow_live_and_restored(window, qapp):
    """deliver 的 summary 与生图的 prompt 简介应进入面板，图片生成异步缩略图并支持会话全部入口。"""
    import asyncio
    from codepulse.artifacts import history_artifact_records
    from codepulse.desktop.workspace.desktop_artifacts import ArtifactImageCard
    from codepulse.tool import new_default_registry

    html_path = window.project / 'landing.html'
    html_path.write_text('<!doctype html><title>Demo</title><h1>Hi</h1>', encoding='utf-8')
    img_path = window.project / 'hero.png'
    picture(img_path)

    deliver_res = asyncio.run(new_default_registry(window.project).execute(
        'deliver', {'path': str(html_path), 'summary': '完整可交互的产品落地页入口'},
    ))
    img_payload = json.dumps({'status': 'ok', 'path': str(img_path), 'width': 4, 'height': 4})

    row1 = window.transcript.start_message('assistant', '已生成首图。')
    row1.stream.tool(
        ToolEvent('g1', 'generate_image', {'prompt': '霓虹赛博城市夜景横幅', 'path': str(img_path)},
                  ToolPhase.END, Result(img_payload)),
        immediate=True,
    )
    assert len(row1.artifacts.image_cards) == 1
    img_card = row1.artifacts.image_cards[0]
    assert isinstance(img_card, ArtifactImageCard)
    assert img_card.summary == '霓虹赛博城市夜景横幅'
    wait_until(lambda: img_card._pixmap is not None and not img_card._pixmap.isNull())

    # Simulate conversation history having both turns so session_all_button activates on turn 2
    window.conversation.history = [
        Message('user', '先画张图'),
        Message('assistant', '', tool_uses=[
            ToolUseBlock('g1', 'generate_image', {'prompt': '霓虹赛博城市夜景横幅', 'path': str(img_path)}),
        ]),
        Message('user', '', tool_results=[ToolResultBlock('g1', Result(img_payload).to_content())]),
        Message('user', '再做网页'),
        Message('assistant', '', tool_uses=[
            ToolUseBlock('d1', 'deliver', {'path': str(html_path), 'summary': '完整可交互的产品落地页入口'}),
        ]),
        Message('user', '', tool_results=[ToolResultBlock('d1', deliver_res.to_content())]),
    ]

    row2 = window.transcript.start_message('assistant', '已交付网页。')
    row2.set_generating(True)
    row2.stream.tool(
        ToolEvent('d1', 'deliver', {'path': str(html_path), 'summary': '完整可交互的产品落地页入口'},
                  ToolPhase.END, deliver_res),
        immediate=True,
    )
    assert row2.artifacts is None
    row2.set_generating(False)
    assert row2.artifacts is not None
    assert len(row2.artifacts.file_cards) == 1
    assert row2.artifacts.file_cards[0].summary == '完整可交互的产品落地页入口'
    assert not row2.artifacts.session_all_button.isHidden()
    assert '会话全部 (2)' in row2.artifacts.session_all_button.text()

    row2.artifacts.session_all_button.click()
    assert window.file_workspace.pages.currentWidget() is window.file_workspace.home
    assert window.file_workspace.home.artifact_paths == [img_path, html_path]

    records = history_artifact_records(window.conversation.history, window.project)
    assert [r.summary for r in records] == ['霓虹赛博城市夜景横幅', '完整可交互的产品落地页入口']


def test_artifact_panel_quick_copy_and_header_folder_action(qapp, tmp_path, monkeypatch):
    """图文小卡等高对齐，支持快捷复制路径（带对勾反馈）、点击工作区路径复制与头部一键打开所在目录。"""
    img = tmp_path / 'preview.png'
    picture(img)
    doc = tmp_path / 'index.html'
    doc.write_text('<html></html>', encoding='utf-8')
    opened = []
    monkeypatch.setattr(desktop_artifacts.QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)

    panel = ArtifactPanel()
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.resize(620, 400)
    panel.set_context(topic='封面与落地页交付', duration='5m 10s', steps='8 步', space='spaces/demo')
    panel.add_path(img, summary='封面预览图', root=tmp_path)
    panel.add_path(doc, summary='交互式网页入口', root=tmp_path)
    panel.show()
    qapp.processEvents()
    try:
        img_card = panel.image_cards[0]
        file_card = panel.file_cards[0]
        assert img_card.isVisible() and file_card.isVisible()
        assert img_card.height() == file_card.height()
        assert panel.columns == 2
        assert panel.header._title_text == '封面与落地页交付'
        assert panel.header.space_button.isVisible()

        panel.header.space_button.click()
        assert QApplication.clipboard().text() == str(tmp_path.resolve())
        assert panel.header.space_button._copied is True

        assert file_card.copy_button is not None
        file_card.copy_button.click()
        assert QApplication.clipboard().text() == str(doc)
        assert file_card.copy_button._checked_flash is True

        panel.folder_button.click()
        assert len(opened) == 1
        assert Path(opened[0].toLocalFile()) == tmp_path.resolve()

        # Pointer move inside a child card propagates through eventFilter into surface sheen state
        local_center = QPointF(file_card.rect().center())
        hover_ev = QMouseEvent(
            QEvent.Type.MouseMove, local_center, file_card.mapToGlobal(local_center.toPoint()),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(file_card, hover_ev)
        for _ in range(10):
            panel.surface._step_sheen()
        expected_pos = QPointF(file_card.mapTo(panel.surface, local_center.toPoint()))
        assert panel.surface._hovered is True
        assert abs(panel.surface._pointer_pos.x() - expected_pos.x()) <= 1.0
        assert abs(panel.surface._pointer_pos.y() - expected_pos.y()) <= 1.0
        assert panel.surface._sheen_opacity > 0.8
    finally:
        panel.close()
        panel.deleteLater()


