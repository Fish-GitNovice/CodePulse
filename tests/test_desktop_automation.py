import time
from copy import deepcopy
from types import SimpleNamespace

from PySide6.QtCore import QDateTime, QPoint, QThreadPool, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtCore import QSettings
import pytest

from codepulse.desktop.automation import desktop_automation


def test_desktop_automation_opt_out_survives_settings_reads(tmp_path):
    from codepulse.desktop.shell.desktop_panels import _apply_stored_preferences, _preference_key
    from codepulse.preferences import Preferences
    settings = QSettings(str(tmp_path / 'preferences.ini'), QSettings.Format.IniFormat)
    old = [name for name in Preferences.enabled_tools if name not in {'browser', 'browser_snapshot', 'schedule', 'schedule_list'}]
    settings.setValue(_preference_key('enabled_tools'), old)
    settings.setValue(_preference_key('automation_tools_version'), 1)
    settings.setValue(_preference_key('network_tools_version'), 2)
    assert _apply_stored_preferences(Preferences(), settings, 1).enabled_tools == tuple(old)
    assert _apply_stored_preferences(Preferences(), settings, 1).enabled_tools == tuple(old)


def wait_for(app, condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert condition()


@pytest.fixture
def task_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr('tzlocal.get_localzone_name', lambda: 'Asia/Shanghai')
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.project = tmp_path
    owner.permission_mode = 'default'
    owner.enabled_tools = {'read', 'web_search'}
    owner.providers = [SimpleNamespace(name='local', model='test-model')]
    owner.provider_index = 0
    owner.resize(1100, 760)
    tasks, calls = [], []

    def rpc(method, project, arguments=None):
        calls.append((method, project, arguments))
        if method == 'schedule':
            if arguments['action'] == 'create':
                task = {'id': 'b' * 32, 'spec': {}, 'state': 'active',
                        'next_run_time': '2026-10-31T08:00:00+08:00'}
                tasks.append(task)
            else:
                task = next(task for task in tasks if task['id'] == arguments['task_id'])
            task['spec'].update({key: value for key, value in arguments.items()
                                 if key not in {'action', 'task_id', '_execution'}})
            if '_execution' in arguments:
                task['spec']['execution'] = arguments['_execution']
            return {'task': deepcopy(task)}
        return {'tasks': deepcopy(tasks), 'runs': []}

    monkeypatch.setattr(desktop_automation, 'call', rpc)
    page = desktop_automation.AutomationPage(owner)
    page.resize(owner.size())
    owner.show()
    page.show()
    wait_for(app, lambda: not page.jobs)
    yield app, page, calls
    page.close()
    QThreadPool.globalInstance().waitForDone(5000)
    page.deleteLater()
    owner.close()
    owner.deleteLater()
    app.processEvents()


def test_template_saves_task_and_selects_returned_id(task_workspace):
    app, page, calls = task_workspace
    assert page.tasks_heading.text() == '暂无安排的任务'
    page.gallery.cards[0].click()
    page.gallery.cards[0].click()  # A second click during the save cannot create a duplicate.
    wait_for(app, lambda: not page.jobs)
    created = next(args for method, _project, args in calls if method == 'schedule')
    assert created['trigger'] == 'cron' and created['cron'] == '0 8 * * 5'
    assert sum(method == 'schedule' for method, _project, _args in calls) == 1
    assert created['_execution'] == {'permission_mode': 'default', 'allowed_tools': ['deliver', 'read', 'web_search'], 'mcp_servers': {}, 'mcp_tool_scope': 'servers',
                                      'provider_name': 'local', 'provider_model': 'test-model',
                                      'model_scope': 'workspace', 'model_config_path': str(page.host.project / '.codepulse' / 'config.yaml')}
    assert page.selected_id() == 'b' * 32
    assert page.tasks_heading.text() == '已安排'
    assert page.task_list.item(0).text() == '周末好文推荐\n10月31日 · 星期六 08:00'
    row = page.task_list.itemWidget(page.task_list.item(0))
    timing = row.findChild(type(page.next_run), 'taskMuted')
    assert timing.text() == '10月31日 · 星期六 08:00'
    assert timing.isVisible()
    assert timing.geometry().bottom() < row.height()
    assert page.content.currentWidget() is page.detail
    assert page.detail.prompt.toPlainText() == created['prompt']
    assert '免费阅读' in created['prompt'] and '最近两周' in created['prompt']
    assert '已设置：每周六 08:00' in page.detail.confirmation.toPlainText()
    assert page.detail.open_button.isEnabled()
    assert not page.results.isVisible()  # No fabricated article or execution report.
    from codepulse.desktop.chat.desktop_chat import ChatTranscript
    from codepulse.glass import PromptEdit
    assert isinstance(page.detail.transcript, ChatTranscript)
    assert isinstance(page.detail.input, PromptEdit)
    assert not page.detail.input.toolTip()


def test_task_model_alias_refresh_keeps_the_execution_id(task_workspace):
    app, page, calls = task_workspace
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    original = page.detail.model.currentData()
    page.host.providers[0].model_label = '我的主模型'
    page.show_result()
    assert page.detail.model.full_title() == '我的主模型'
    assert page.detail.model.currentData() == original
    assert original[1] == 'test-model'
    page.detail.input.setPlainText('继续执行')
    page.save_followup()
    wait_for(app, lambda: not page.jobs)
    updated = [args for method, _, args in calls if method == 'schedule'][-1]
    assert updated['_execution']['provider_model'] == 'test-model'


def test_task_form_freezes_global_model_source(task_workspace):
    app, page, calls = task_workspace
    page.host.model_scope = 'global'
    page.host.user_config_path = page.host.project / 'global.yaml'
    page.new_task()
    assert page.form.model.itemText(0) == 'Test-Model · local'
    assert page.form.model.itemData(0) == 0
    source = dict(page.form.model_source)
    page.host.model_scope = 'workspace'
    page.form.name.setText('来源快照')
    page.form.prompt.setPlainText('离线检查')
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    created = next(args for method, _, args in calls if method == 'schedule')
    assert source['model_scope'] == 'global'
    assert all(created['_execution'][key] == value for key, value in source.items())


def test_edit_and_followup_preserve_source_until_model_is_reselected(task_workspace):
    app, page, calls = task_workspace
    page.host.model_scope = 'global'
    page.host.user_config_path = page.host.project / 'global.yaml'
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    original = next(args['_execution'] for method, _, args in calls if method == 'schedule')
    page.host.model_scope = 'workspace'
    page.edit_task()
    assert page.form.model.currentData() is None
    page.form.prompt.setPlainText('只改任务内容')
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    edited = [args for method, _, args in calls if method == 'schedule'][-1]
    assert edited['_execution']['model_config_path'] == original['model_config_path']
    assert edited['_execution']['model_scope'] == 'global'
    page.detail.input.setPlainText('继续保留来源')
    page.save_followup()
    wait_for(app, lambda: not page.jobs)
    followup = [args for method, _, args in calls if method == 'schedule'][-1]
    assert followup['_execution']['model_scope'] == 'global'
    page.detail.model.setCurrentIndex(0)
    page.detail.input.setPlainText('明确换用当前工作区模型')
    page.save_followup()
    wait_for(app, lambda: not page.jobs)
    changed = [args for method, _, args in calls if method == 'schedule'][-1]
    assert changed['_execution']['provider_name'] == original['provider_name']
    assert changed['_execution']['model_scope'] == 'workspace'
    assert changed['_execution']['model_config_path'] != original['model_config_path']


def test_task_chat_permission_selector_persists_full_policy(task_workspace):
    """任务聊天的权限下拉与会话输入栏同款：直接切档，带着完整执行策略保存。"""
    app, page, calls = task_workspace
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    detail = page.detail
    assert detail.permission.isVisible() and detail.permission.currentData() == 'default'
    assert detail.model.isVisible()
    assert detail.model.full_title() == 'Test-Model'
    assert detail.model.currentData()[1] == 'test-model'
    mode_index = next(index for index in range(detail.permission.count())
                      if detail.permission.itemData(index) == 'bypassPermissions')
    detail.permission.setCurrentIndex(mode_index)
    wait_for(app, lambda: not page.jobs)
    update = next(args for method, _project, args in calls
                  if method == 'schedule' and args.get('action') == 'update')
    assert update['_execution']['permission_mode'] == 'bypassPermissions'
    # 切权限不得重置已保存的模型与工具清单。
    assert update['_execution']['provider_model'] == 'test-model'
    assert update['_execution']['provider_name'] == 'local'
    assert update['_execution']['allowed_tools'] == ['deliver', 'read', 'web_search']
    wait_for(app, lambda: detail.permission.currentData() == 'bypassPermissions')


def test_refresh_keeps_creation_draft_and_failed_save(task_workspace, monkeypatch):
    app, page, _calls = task_workspace
    page.new_task()
    page.form.name.setText('不能被刷新丢掉的草稿')
    page.form.prompt.setPlainText('提醒我休息')
    page.refresh()
    wait_for(app, lambda: not page.jobs)
    assert page.creating and page.content.currentWidget() is page.form_scroll
    assert page.form.name.text() == '不能被刷新丢掉的草稿'

    def unavailable(*_args):
        raise ValueError('服务暂时不可用')

    monkeypatch.setattr(desktop_automation, 'call', unavailable)
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    assert page.form.error.text() == '服务暂时不可用'
    assert page.status.isVisible()
    assert page.status.text() == '服务暂时不可用'
    assert page.form.name.text() == '不能被刷新丢掉的草稿'
    assert page.form.save_button.isEnabled()


def test_template_failure_does_not_show_success_or_add_task(task_workspace, monkeypatch):
    app, page, _calls = task_workspace

    def unavailable(*_args):
        raise ValueError('服务暂时不可用')

    monkeypatch.setattr(desktop_automation, 'call', unavailable)
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    assert page.status.text() == '服务暂时不可用'
    assert page.content.currentWidget() is page.gallery_scroll
    assert page.task_list.count() == 0
    assert page.gallery.cards[0].isEnabled()


def test_saved_template_still_shows_confirmation_if_subsequent_list_fails(task_workspace, monkeypatch):
    app, page, _calls = task_workspace
    original = desktop_automation.call

    def rpc(method, project, arguments=None):
        if method == 'schedule_list':
            raise ValueError('读取列表失败')
        return original(method, project, arguments)

    monkeypatch.setattr(desktop_automation, 'call', rpc)
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    assert page.status.text() == '读取列表失败'
    assert page.content.currentWidget() is page.detail
    assert page.selected_id() == 'b' * 32
    assert page.task_list.count() == 1
    assert '已设置' in page.detail.confirmation.toPlainText()


def test_open_card_edits_existing_task_after_refresh(task_workspace):
    app, page, calls = task_workspace
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    page.detail.open_button.click()
    assert page.editing_id == 'b' * 32
    assert page.form.heading.text() == '设置定时任务'
    assert page.form.name.text() == '周末好文推荐'
    assert page.form.cron.text() == '0 8 * * 5'
    page.form.name.setText('我的周末阅读')
    page.form.cron.setText('30 8 * * 5')
    page.refresh()
    wait_for(app, lambda: not page.jobs)
    assert page.form.name.text() == '我的周末阅读'
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    assert page.content.currentWidget() is page.detail
    assert page.detail_title.text() == '我的周末阅读'
    assert '每周六 08:30' in page.detail.confirmation.toPlainText()
    args = [args for method, _project, args in calls if method == 'schedule'][-1]
    assert args['action'] == 'update' and args['task_id'] == 'b' * 32
    assert args['_execution']['allowed_tools'] == ['deliver', 'read', 'web_search']
    assert page.task_list.count() == 1


def test_followup_saves_to_task_and_keeps_draft_on_failure(task_workspace, monkeypatch):
    app, page, calls = task_workspace
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    page.detail.input.setPlainText('优先推荐科学类文章')
    page.refresh()
    wait_for(app, lambda: not page.jobs)
    assert page.detail.input.toPlainText() == '优先推荐科学类文章'
    page.detail.input.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(page.detail.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert page.detail.input.toPlainText().endswith('\n')
    QTest.keyClick(page.detail.input, Qt.Key.Key_Return)
    wait_for(app, lambda: not page.jobs)
    args = [args for method, _project, args in calls if method == 'schedule'][-1]
    assert args['action'] == 'update' and args['task_id'] == page.selected_id()
    assert args['prompt'].endswith('补充要求：\n优先推荐科学类文章')
    assert args['_execution']['allowed_tools'] == ['deliver', 'read', 'web_search']
    assert '科学类文章' in page.detail.prompt.toPlainText()
    assert not page.detail.input.toPlainText()
    assert not page.detail.send_button.isEnabled()
    page.detail.input.setPlainText('第二次补充')

    def unavailable(*_args):
        raise ValueError('保存失败')

    monkeypatch.setattr(desktop_automation, 'call', unavailable)
    page.detail.send_button.click()
    wait_for(app, lambda: not page.jobs)
    assert page.status.text() == '保存失败'
    assert page.detail.input.toPlainText() == '第二次补充'
    assert page.detail.send_button.isEnabled()


def test_template_roundtrip_uses_real_persistent_scheduler(task_workspace, monkeypatch, tmp_path):
    from codepulse.automation.server import AutomationService
    from codepulse.automation.store import Store
    app, page, _calls = task_workspace
    service = AutomationService(tmp_path / 'automation')
    service.start()
    monkeypatch.setattr(desktop_automation, 'call', lambda method, project, args=None:
                        service.dispatch(method, project, args or {}))
    try:
        page.gallery.cards[0].click()
        wait_for(app, lambda: not page.jobs)
        task_id = page.selected_id()
        assert task_id
        stored = Store(service.home).get(task_id, str(page.project.resolve()))
        assert stored['spec']['cron'] == '0 8 * * 5'
        actual_next = service.scheduler.get_job(task_id).next_run_time
        assert actual_next.weekday() == 5 and actual_next.hour == 8
        assert f'{actual_next.month}月{actual_next.day}日' in page.next_run.text()
        assert '已设置' in page.detail.confirmation.toPlainText()
        page.detail.input.setPlainText('避免推荐付费文章')
        page.detail.send_button.click()
        wait_for(app, lambda: not page.jobs)
        page.detail.open_button.click()
        assert page.form.prompt.toPlainText().endswith('避免推荐付费文章')
        page.form.name.setText('周末阅读安排')
        page.form.save_button.click()
        wait_for(app, lambda: not page.jobs)
        assert page.selected_id() == task_id
        stored = Store(service.home).get(task_id)
        assert stored['spec']['name'] == '周末阅读安排'
        assert stored['spec']['prompt'].endswith('避免推荐付费文章')
        assert len(service.store.tasks(str(page.project.resolve()))) == 1
        # Reopening reads the saved definition; the confirmation is not transient UI state.
        page.detail.rendered = None
        page.refresh()
        wait_for(app, lambda: not page.jobs)
        assert page.detail_title.text() == '周末阅读安排'
        assert '避免推荐付费文章' in page.detail.prompt.toPlainText()
    finally:
        page.timer.stop()
        QThreadPool.globalInstance().waitForDone(5000)
        service.close()


@pytest.mark.parametrize('width', [700, 1300])
def test_task_conversation_remains_inside_content_and_keeps_composer_visible(task_workspace, width):
    app, page, _calls = task_workspace
    page.host.resize(width, 900)
    page.resize(width, 900)
    page.gallery.cards[0].click()
    wait_for(app, lambda: not page.jobs)
    for _ in range(5):
        app.processEvents()
    assert page.detail.scroll.horizontalScrollBar().maximum() == 0
    for control in (page.detail.input, page.detail.send_button, page.detail.open_button):
        position = control.mapTo(page, QPoint())
        assert 230 <= position.x() < page.width()
        assert position.x() + control.width() <= page.width()
        assert 0 <= position.y() and position.y() + control.height() <= page.height()


def test_gallery_recenters_and_scrolls_after_window_size_changes(task_workspace):
    app, page, _calls = task_workspace
    scroll = page.gallery_scroll
    gallery = page.gallery
    # Reuse one page to catch a stale single-column height after restoring or
    # maximizing, including a short window that needs vertical scrolling.
    for width, height, columns, scrolls in (
        (1300, 900, 2, False),
        (980, 720, 2, False),
        (700, 650, 1, True),
        (1300, 900, 2, False),
        (1300, 480, 2, True),
        (980, 720, 2, False),
    ):
        page.host.resize(width, height)
        page.resize(width, height)
        for _ in range(10):
            app.processEvents()
        viewport = scroll.viewport()
        assert gallery.columns == columns
        assert scroll.horizontalScrollBar().maximum() == 0
        assert (scroll.verticalScrollBar().maximum() > 0) == scrolls
        if scrolls:
            assert gallery.inner.y() == gallery.layout().contentsMargins().top()
            scroll.ensureWidgetVisible(gallery.cards[-1], 0, 0)
            app.processEvents()
            last = gallery.cards[-1]
            position = last.mapTo(viewport, QPoint())
            assert position.y() >= 0
            assert position.y() + last.height() <= viewport.height()
        else:
            assert gallery.height() == viewport.height()
            assert scroll.verticalScrollBar().value() == 0
            assert abs(gallery.inner.geometry().center().y() - viewport.rect().center().y()) <= 1
            for card in gallery.cards:
                position = card.mapTo(viewport, QPoint())
                assert viewport.rect().contains(position)
                assert position.x() + card.width() <= viewport.width()
                assert position.y() + card.height() <= viewport.height()


def test_invalid_creation_does_not_call_service(task_workspace):
    _app, page, calls = task_workspace
    before = len(calls)
    page.new_task()
    assert not page.form.save_button.isEnabled()
    page.form.save_button.click()
    assert len(calls) == before
    page.create_task()
    assert page.form.error.text()


def test_form_advanced_options_are_saved_with_selected_model(task_workspace):
    from codepulse.config import ProviderConfig
    app, page, calls = task_workspace
    page.host.providers.append(ProviderConfig('second', 'openai', 'unused', 'gpt-6.1-sol'))
    page.new_task()
    form = page.form
    assert not form.advanced.isVisible()
    form.advanced_button.click()
    assert form.advanced.isVisible()
    form.name.setText('每日报告')
    form.prompt.setPlainText('生成报告并保存')
    form.model.setCurrentIndex(1)
    assert [form.effort.itemText(index) for index in range(form.effort.count())] == ['Default', 'Low', 'High', 'Max']
    form.permission.setCurrentIndex(form.permission.findData('acceptEdits'))
    form.effort.setCurrentIndex(form.effort.findData('high'))
    form.expiry.setCurrentIndex(form.expiry.findData('until'))
    form.end_at.setDateTime(QDateTime(2030, 2, 1, 12, 0, 0))
    assert form.end_at.isVisible() and form.save_button.isEnabled()
    form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    args = next(args for method, _project, args in calls if method == 'schedule')
    assert args['end_at'] == '2030-02-01T12:00:00'
    assert args['timezone'] == 'Asia/Shanghai'
    from codepulse.automation.triggers import normalize_spec
    spec = normalize_spec(args)
    assert spec.get('notifications', 'all') == 'all' and spec['timeout_seconds'] == 300
    assert args['_execution'] == {'permission_mode': 'acceptEdits', 'allowed_tools': ['deliver', 'read', 'web_search'], 'mcp_servers': {}, 'mcp_tool_scope': 'servers',
                                  'provider_name': 'second', 'provider_model': 'gpt-6.1-sol', 'reasoning_level': 'high',
                                  'model_scope': 'workspace', 'model_config_path': str(page.host.project / '.codepulse' / 'config.yaml')}


def test_form_reminder_and_one_off_ignore_agent_and_expiry_controls(task_workspace):
    _app, page, _calls = task_workspace
    page.new_task()
    form = page.form
    form.name.setText('喝水')
    form.prompt.setPlainText('喝一杯水')
    form.kind.setCurrentIndex(form.kind.findData('reminder'))
    assert not form.model.isEnabled() and not form.permission.isEnabled()
    form.expiry.setCurrentIndex(form.expiry.findData('until'))
    form.trigger.setCurrentIndex(form.trigger.findData('date'))
    assert not form.expiry.isEnabled() and form.end_at.isHidden()
    assert 'end_at' not in form.arguments()
    form.close_button.click()
    assert not page.creating and page.content.currentWidget() is page.gallery_scroll


@pytest.mark.parametrize('field', ['kind', 'permission', 'trigger', 'expiry', 'model', 'effort'])
def test_task_dropdown_uses_shared_popup_and_applies_selection(task_workspace, field):
    from codepulse.config import ProviderConfig
    from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
    app, page, _calls = task_workspace
    page.host.providers.append(ProviderConfig('reasoning', 'openai', 'unused', 'gpt-6.1-sol'))
    page.host.provider_index = 1
    page.new_task()
    page.form.advanced_button.click()
    choice = getattr(page.form, field)
    page.form_scroll.ensureWidgetVisible(choice)
    app.processEvents()
    QTest.mouseClick(choice, Qt.MouseButton.LeftButton, pos=choice.rect().center())
    app.processEvents()
    popup = choice._choice_popup
    assert isinstance(popup, ComboPopup) and popup.isVisible()
    index = 0 if choice.currentIndex() != 0 else 1
    expected = choice.itemData(index)
    view_index = popup.view.model().index(index, 0)
    QTest.mouseClick(popup.view.viewport(), Qt.MouseButton.LeftButton,
                     pos=popup.view.visualRect(view_index).center())
    app.processEvents()
    assert choice._choice_popup is None
    assert choice.currentData() == expected
    choice.showPopup()
    app.processEvents()
    assert choice._choice_popup.view.currentIndex().row() == index
    choice.hidePopup()


@pytest.mark.parametrize('width,columns', [(700, 1), (1300, 3)])
def test_creation_schedule_reflows_inside_content(task_workspace, width, columns):
    app, page, _calls = task_workspace
    page.new_task()
    page.resize(width, 900)
    app.processEvents()
    form = page.form
    assert form.schedule_columns == columns
    assert page.form_scroll.horizontalScrollBar().maximum() == 0
    for card in form.schedule_cards:
        assert card.geometry().right() < form.width()


@pytest.mark.parametrize(('width', 'height', 'scrolls'),
                         [(700, 900, True), (980, 900, False), (1300, 820, True), (1600, 820, True)])
def test_advanced_expansion_keeps_existing_fields_in_place(task_workspace, width, height, scrolls):
    app, page, _calls = task_workspace
    page.host.resize(width, height)
    page.resize(width, height)
    page.new_task()
    form = page.form
    controls = [form.name, form.prompt, form.permission, *form.schedule_cards, form.advanced_button]

    def geometry():
        for _ in range(5):
            app.processEvents()
        return [(control.mapTo(page, QPoint()).toTuple(), control.size().toTuple()) for control in controls]

    before = geometry()
    viewport_width = page.form_scroll.viewport().width()
    columns = form.schedule_columns
    for _ in range(2):
        form.advanced_button.click()
        assert geometry() == before
        assert form.advanced.isVisible()
        assert page.form_scroll.viewport().width() == viewport_width
        assert form.schedule_columns == columns
        assert (page.form_scroll.verticalScrollBar().maximum() > 0) == scrolls
        assert page.form_scroll.horizontalScrollBar().maximum() == 0
        form.advanced_button.click()
        assert geometry() == before
        assert not form.advanced.isVisible()


@pytest.mark.parametrize(('trigger', 'expected'), [
    ('daily', {'trigger': 'cron', 'cron': '30 9 * * *'}),
    ('weekly', {'trigger': 'cron', 'cron': '30 9 * * 0'}),
    ('interval', {'trigger': 'interval', 'seconds': 3600}),
    ('date', {'trigger': 'date', 'run_at': '2030-01-07T09:30:00'}),
])
def test_form_time_choices_submit_scheduler_definitions(task_workspace, trigger, expected):
    _app, page, _calls = task_workspace
    page.new_task()
    form = page.form
    form.name.setText('提醒')
    form.prompt.setPlainText('喝水')
    form.when.setDateTime(QDateTime(2030, 1, 7, 9, 30, 0))
    form.trigger.setCurrentIndex(form.trigger.findData(trigger))
    arguments = form.arguments()
    assert all(arguments.get(key) == value for key, value in expected.items())


def test_removed_task_cannot_mutate_a_stale_selection(task_workspace):
    app, page, calls = task_workspace
    page.new_task(0)
    page.create_task()
    wait_for(app, lambda: not page.jobs)
    assert page.selected_id()
    page.data = {'tasks': [], 'runs': []}
    page.render_list()
    assert page.tasks_heading.text() == '暂无安排的任务'
    assert page.selected_id() is None
    assert not any(control.isEnabled() for control in page.controls)
    before = len(calls)
    page.mutate('delete')
    assert len(calls) == before


def test_delete_task_goes_through_a_confirmation_gate(task_workspace):
    """「⋯ → 删除」点下去要先过确认门：取消就没有任何 RPC，确认才提交。

    删除任务连同执行历史一起清掉且不可逆，菜单红字只是提示不是拦截。
    """
    app, page, calls = task_workspace
    page.new_task(0)
    page.create_task()
    wait_for(app, lambda: not page.jobs)
    assert page.selected_id()
    confirmed = {}

    def fake_confirm(title, detail, accept_text="确认"):
        confirmed['detail'] = detail
        return confirmed['answer']

    page.host._confirm = fake_confirm
    confirmed['answer'] = False
    before = len(calls)
    page.mutate('delete')
    assert len(calls) == before                      # 取消：不发 RPC
    assert '不可撤销' in confirmed['detail']

    confirmed['answer'] = True
    page.mutate('delete')
    wait_for(app, lambda: not page.jobs)
    assert any(method == 'schedule' and args.get('action') == 'delete'
               for method, _, args in calls)


def test_task_panel_displays_results_and_controls_real_ids(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.project = tmp_path
    owner.resize(1100, 760)
    owner.show()
    calls = []
    task_id = 'a' * 32
    report = tmp_path / '报告.md'
    report.write_text('# 报告\n', encoding='utf-8')

    def fake_call(method, project, args=None):
        calls.append((method, project, args))
        return {'tasks': [{'id': task_id, 'spec': {'name': 'Daily', 'kind': 'agent', 'prompt': 'Summarize'},
                          'state': 'active', 'next_run_time': '2026-10-25T09:00:00+08:00'}],
                'runs': [{'task_id': task_id, 'result': 'Actual result', 'status': 'completed',
                          'started': '2026-10-26T09:00:00+08:00',
                          'artifacts': [{'path': str(report), 'note': ''}]}]}

    monkeypatch.setattr(desktop_automation, 'call', fake_call)
    dialog = desktop_automation.AutomationPage(owner)
    dialog.resize(1100, 760)
    dialog.show()
    try:
        wait_for(app, lambda: dialog.task_list.count() == 1)
        assert '10月25日 · 星期日 09:00' in dialog.next_run.text()
        dialog.task_list.setCurrentRow(0)
        wait_for(app, lambda: not dialog.jobs)
        assert 'Actual result' in dialog.results.toPlainText()
        # 无人值守的成品也要有展示处：卡片和聊天里是同一个组件，标注带执行时间。
        panel = dialog.detail.results_message.artifacts
        assert panel is not None and panel.paths == [report.resolve()]
        assert panel.cards[0].note == '2026-10-26 09:00'
        dialog.mutate('pause')
        wait_for(app, lambda: not dialog.jobs)
        assert ('schedule', tmp_path, {'action': 'pause', 'task_id': task_id}) in calls
    finally:
        dialog.close()
        QThreadPool.globalInstance().waitForDone(5000)
        dialog.deleteLater()
        owner.deleteLater()
        app.processEvents()
