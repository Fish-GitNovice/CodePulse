import time
from copy import deepcopy
from types import SimpleNamespace

from PySide6.QtCore import QDateTime, QPoint, QSettings, QThreadPool, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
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


def click_widget(widget):
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=widget.rect().center())


def create_from_template(app, page, index=0):
    click_widget(page.hub.cards[index])
    app.processEvents()
    page.form.save_button.click()
    page.form.save_button.click()  # A second click during save cannot create a duplicate.
    wait_for(app, lambda: not page.jobs)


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
                if arguments['action'] == 'pause':
                    task['state'] = 'paused'
                    task['next_run_time'] = None
                elif arguments['action'] == 'resume':
                    task['state'] = 'active'
                    task['next_run_time'] = '2026-10-31T08:00:00+08:00'
                elif arguments['action'] == 'delete':
                    tasks[:] = [item for item in tasks if item['id'] != arguments['task_id']]
                    return {'deleted': arguments['task_id']}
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


def test_template_prefills_codepulse_scenario_and_saves_task(task_workspace):
    app, page, calls = task_workspace
    assert page.tasks_heading.text() == '暂无安排的任务'
    assert page.content.currentWidget() is page.hub_scroll
    assert page.hub.templates_section.isVisible()
    assert len(page.hub.cards) == 6

    click_widget(page.hub.cards[0])
    app.processEvents()
    assert page.creating and page.content.currentWidget() is page.form_scroll
    assert page.form.name.text() == '代码变更日报'
    assert page.form.cron.text() == '30 18 * * *'

    page.form.save_button.click()
    page.form.save_button.click()  # Duplicate click during save must not double-create.
    wait_for(app, lambda: not page.jobs)

    created = next(args for method, _project, args in calls if method == 'schedule')
    assert created['trigger'] == 'cron' and created['cron'] == '30 18 * * *'
    assert sum(method == 'schedule' for method, _project, _args in calls) == 1
    assert created['_execution'] == {
        'permission_mode': 'default',
        'allowed_tools': ['deliver', 'read', 'web_search'],
        'mcp_servers': {},
        'mcp_tool_scope': 'servers',
        'provider_name': 'local',
        'provider_model': 'test-model',
        'model_scope': 'workspace',
        'model_config_path': str(page.host.project / '.codepulse' / 'config.yaml'),
    }
    assert page.selected_id() == 'b' * 32
    assert '共 1 项已安排' in page.tasks_heading.text()
    assert len(page.hub.task_cards) == 1
    assert page.hub.task_cards[0].title_label.text() == '代码变更日报'
    assert '10月31日 · 星期六 08:00' in page.hub.task_cards[0].timing_label.text()
    assert page.content.currentWidget() is page.detail
    assert page.detail.prompt.toPlainText() == created['prompt']
    assert 'Git' in created['prompt']
    assert '已设置：每天 18:30' in page.detail.confirmation.toPlainText()
    assert page.detail.open_button.isEnabled()
    assert not page.results.isVisible()

    from codepulse.desktop.chat.desktop_chat import ChatTranscript
    from codepulse.glass import PromptEdit
    assert isinstance(page.detail.transcript, ChatTranscript)
    assert isinstance(page.detail.input, PromptEdit)
    assert not page.detail.input.toolTip()

    # Returning to hub shows the populated task deck without a redundant second sidebar.
    page.detail.back_button.click()
    app.processEvents()
    assert page.content.currentWidget() is page.hub_scroll
    assert page.hub.tasks_section.isVisible()
    assert not page.hub.templates_section.isVisible()


def test_hub_card_inline_switch_run_now_and_filters(task_workspace):
    app, page, calls = task_workspace
    create_from_template(app, page, 0)
    page.detail.back_button.click()
    app.processEvents()
    assert page.content.currentWidget() is page.hub_scroll
    card = page.hub.task_cards[0]
    assert card.switch.isChecked()

    # Toggle pause via card switch directly from hub.
    card.switch.click()
    wait_for(app, lambda: not page.jobs)
    assert ('schedule', page.project, {'action': 'pause', 'task_id': 'b' * 32}) in calls
    assert not page.hub.task_cards[0].switch.isChecked()

    # Filter tabs narrow down visible cards.
    page.hub.filter_tabs['active'].click()
    app.processEvents()
    assert page.hub.task_empty.isVisible()
    page.hub.filter_tabs['paused'].click()
    app.processEvents()
    assert not page.hub.task_empty.isVisible()
    assert page.hub.task_cards[0].isVisible()

    # Run now button triggers run_now RPC.
    page.hub.task_cards[0].run_btn.click()
    wait_for(app, lambda: not page.jobs)
    assert ('schedule', page.project, {'action': 'run_now', 'task_id': 'b' * 32}) in calls

    # Search narrows down cards.
    page.hub.search.setText('不存在的任务关键词')
    app.processEvents()
    assert page.hub.task_empty.isVisible()
    page.hub.search.clear()
    app.processEvents()
    assert not page.hub.task_empty.isVisible()


def test_template_drawer_and_search_with_existing_tasks(task_workspace):
    app, page, _calls = task_workspace
    create_from_template(app, page, 0)
    page.detail.back_button.click()
    app.processEvents()
    assert not page.hub.templates_section.isVisible()
    page.hub.templates_toggle.click()
    app.processEvents()
    assert page.hub.templates_section.isVisible()

    page.hub.search.setText('安全')
    app.processEvents()
    visible = [c for c in page.hub.cards if c.isVisible()]
    assert len(visible) == 1
    assert visible[0].accessibleName() == '依赖与安全检查'


def test_task_model_alias_refresh_keeps_the_execution_id(task_workspace):
    app, page, calls = task_workspace
    create_from_template(app, page, 0)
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
    create_from_template(app, page, 0)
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


def test_task_chat_permission_selector_persists_full_policy(task_workspace, monkeypatch):
    """任务聊天的权限下拉与会话输入栏同款：直接切档，带着完整执行策略保存。"""
    app, page, calls = task_workspace
    create_from_template(app, page, 0)
    detail = page.detail
    assert detail.permission.isVisible() and detail.permission.currentData() == 'default'
    assert detail.model.isVisible()
    assert detail.model.full_title() == 'Test-Model'
    assert detail.model.currentData()[1] == 'test-model'
    mode_index = next(index for index in range(detail.permission.count())
                      if detail.permission.itemData(index) == 'bypassPermissions')
    gate = "codepulse.desktop.chat.desktop_full_access.confirm_access_change"
    monkeypatch.setattr(gate, lambda *_a, **_kw: False)
    detail.permission.setCurrentIndex(mode_index)
    assert detail.permission.currentData() == "default"
    assert not any(method == "schedule" and args.get("action") == "update" for method, _, args in calls)
    monkeypatch.setattr(gate, lambda *_a, **_kw: True)
    detail.permission.setCurrentIndex(mode_index)
    wait_for(app, lambda: not page.jobs)
    update = next(args for method, _project, args in calls
                  if method == 'schedule' and args.get('action') == 'update')
    assert update['_execution']['permission_mode'] == 'bypassPermissions'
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


def test_save_failure_does_not_show_success_or_add_task(task_workspace, monkeypatch):
    app, page, _calls = task_workspace

    def unavailable(*_args):
        raise ValueError('服务暂时不可用')

    monkeypatch.setattr(desktop_automation, 'call', unavailable)
    click_widget(page.hub.cards[0])
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    assert page.status.text() == '服务暂时不可用'
    assert page.content.currentWidget() is page.form_scroll
    assert len(page.hub.task_cards) == 0


def test_saved_task_still_shows_confirmation_if_subsequent_list_fails(task_workspace, monkeypatch):
    app, page, _calls = task_workspace
    original = desktop_automation.call

    def rpc(method, project, arguments=None):
        if method == 'schedule_list':
            raise ValueError('读取列表失败')
        return original(method, project, arguments)

    monkeypatch.setattr(desktop_automation, 'call', rpc)
    create_from_template(app, page, 0)
    assert page.status.text() == '读取列表失败'
    assert page.content.currentWidget() is page.detail
    assert page.selected_id() == 'b' * 32
    assert len(page.hub.task_cards) == 1
    assert '已设置' in page.detail.confirmation.toPlainText()


def test_open_card_edits_existing_task_after_refresh(task_workspace):
    app, page, calls = task_workspace
    create_from_template(app, page, 0)
    page.detail.open_button.click()
    assert page.editing_id == 'b' * 32
    assert page.form.heading.text() == '设置定时任务'
    assert page.form.name.text() == '代码变更日报'
    assert page.form.cron.text() == '30 18 * * *'
    page.form.name.setText('我的提交日报')
    page.form.cron.setText('45 18 * * *')
    page.refresh()
    wait_for(app, lambda: not page.jobs)
    assert page.form.name.text() == '我的提交日报'
    page.form.save_button.click()
    wait_for(app, lambda: not page.jobs)
    assert page.content.currentWidget() is page.detail
    assert page.detail_title.text() == '我的提交日报'
    assert '每天 18:45' in page.detail.confirmation.toPlainText()
    args = [args for method, _project, args in calls if method == 'schedule'][-1]
    assert args['action'] == 'update' and args['task_id'] == 'b' * 32
    assert args['_execution']['allowed_tools'] == ['deliver', 'read', 'web_search']
    assert len(page.hub.task_cards) == 1


def test_followup_saves_to_task_and_keeps_draft_on_failure(task_workspace, monkeypatch):
    app, page, calls = task_workspace
    create_from_template(app, page, 0)
    page.detail.input.setPlainText('重点检查未提交的测试文件')
    page.refresh()
    wait_for(app, lambda: not page.jobs)
    assert page.detail.input.toPlainText() == '重点检查未提交的测试文件'
    page.detail.input.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(page.detail.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert page.detail.input.toPlainText().endswith('\n')
    QTest.keyClick(page.detail.input, Qt.Key.Key_Return)
    wait_for(app, lambda: not page.jobs)
    args = [args for method, _project, args in calls if method == 'schedule'][-1]
    assert args['action'] == 'update' and args['task_id'] == page.selected_id()
    assert args['prompt'].endswith('补充要求：\n重点检查未提交的测试文件')
    assert args['_execution']['allowed_tools'] == ['deliver', 'read', 'web_search']
    assert '测试文件' in page.detail.prompt.toPlainText()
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
        create_from_template(app, page, 2)  # 依赖与安全巡检: 30 9 * * 0 (周一 09:30)
        task_id = page.selected_id()
        assert task_id
        stored = Store(service.home).get(task_id, str(page.project.resolve()))
        assert stored['spec']['cron'] == '30 9 * * 0'
        actual_next = service.scheduler.get_job(task_id).next_run_time
        assert actual_next.weekday() == 0 and actual_next.hour == 9 and actual_next.minute == 30
        assert f'{actual_next.month}月{actual_next.day}日' in page.next_run.text()
        assert '已设置' in page.detail.confirmation.toPlainText()
        page.detail.input.setPlainText('忽略 devDependencies')
        page.detail.send_button.click()
        wait_for(app, lambda: not page.jobs)
        page.detail.open_button.click()
        assert page.form.prompt.toPlainText().endswith('忽略 devDependencies')
        page.form.name.setText('每周安全巡检')
        page.form.save_button.click()
        wait_for(app, lambda: not page.jobs)
        assert page.selected_id() == task_id
        stored = Store(service.home).get(task_id)
        assert stored['spec']['name'] == '每周安全巡检'
        assert stored['spec']['prompt'].endswith('忽略 devDependencies')
        assert len(service.store.tasks(str(page.project.resolve()))) == 1
        page.detail.rendered = None
        page.refresh()
        wait_for(app, lambda: not page.jobs)
        assert page.detail_title.text() == '每周安全巡检'
        assert '忽略 devDependencies' in page.detail.prompt.toPlainText()
    finally:
        page.timer.stop()
        QThreadPool.globalInstance().waitForDone(5000)
        service.close()


@pytest.mark.parametrize('width', [700, 1300])
def test_task_conversation_remains_inside_content_and_keeps_composer_visible(task_workspace, width):
    app, page, _calls = task_workspace
    page.host.resize(width, 900)
    page.resize(width, 900)
    create_from_template(app, page, 0)
    for _ in range(5):
        app.processEvents()
    assert page.detail.scroll.horizontalScrollBar().maximum() == 0
    for control in (page.detail.input, page.detail.send_button, page.detail.open_button, page.detail.back_button):
        position = control.mapTo(page, QPoint())
        assert 0 <= position.x() < page.width()
        assert position.x() + control.width() <= page.width()
        assert 0 <= position.y() and position.y() + control.height() <= page.height()


def test_hub_reflows_and_scrolls_after_window_size_changes(task_workspace):
    app, page, _calls = task_workspace
    scroll = page.hub_scroll
    hub = page.hub
    for width, height, columns in (
        (1300, 900, 2),
        (980, 720, 2),
        (680, 650, 1),
        (1300, 900, 2),
        (1300, 480, 2),
        (980, 720, 2),
    ):
        page.host.resize(width, height)
        page.resize(width, height)
        for _ in range(10):
            app.processEvents()
        viewport = scroll.viewport()
        assert hub.columns == columns
        assert scroll.horizontalScrollBar().maximum() == 0
        for card in hub.cards:
            assert card.width() <= viewport.width()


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
    assert spec.get('notifications', 'all') == 'all' and spec['timeout_seconds'] == 900
    assert spec['max_iterations'] == 60 and spec['max_tokens'] == 500000
    assert args['_execution'] == {
        'permission_mode': 'acceptEdits',
        'allowed_tools': ['deliver', 'read', 'web_search'],
        'mcp_servers': {},
        'mcp_tool_scope': 'servers',
        'provider_name': 'second',
        'provider_model': 'gpt-6.1-sol',
        'reasoning_level': 'high',
        'model_scope': 'workspace',
        'model_config_path': str(page.host.project / '.codepulse' / 'config.yaml'),
    }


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
    assert not page.creating and page.content.currentWidget() is page.hub_scroll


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


@pytest.mark.parametrize('width,columns', [(520, 1), (1300, 3)])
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
                         [(700, 520, True), (980, 900, False), (1300, 820, True), (1300, 560, True), (1600, 560, True)])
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
    """「⋯ → 删除」点下去要先过确认门：取消就没有任何 RPC，确认才提交。"""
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
    assert len(calls) == before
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
        return {
            'tasks': [{
                'id': task_id,
                'spec': {'name': 'Daily', 'kind': 'agent', 'prompt': 'Summarize',
                         'trigger': 'cron', 'cron': '0 9 * * *'},
                'state': 'active',
                'next_run_time': '2026-10-25T09:00:00+08:00',
            }],
            'runs': [{
                'task_id': task_id,
                'result': 'Actual result',
                'status': 'completed',
                'started': '2026-10-26T09:00:00+08:00',
                'artifacts': [{'path': str(report), 'note': ''}],
            }],
        }

    monkeypatch.setattr(desktop_automation, 'call', fake_call)
    dialog = desktop_automation.AutomationPage(owner)
    dialog.resize(1100, 760)
    dialog.show()
    try:
        wait_for(app, lambda: len(dialog.hub.task_cards) == 1)
        assert '10月25日 · 星期日 09:00' in dialog.hub.task_cards[0].timing_label.text()
        dialog.open_task(task_id)
        wait_for(app, lambda: not dialog.jobs)
        assert '10月25日 · 星期日 09:00' in dialog.next_run.text()
        assert 'Actual result' in dialog.results.toPlainText()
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


def test_background_list_refresh_keeps_new_button_enabled(task_workspace, monkeypatch):
    import threading
    app, page, _calls = task_workspace
    gate = threading.Event()
    started = threading.Event()

    def slow_list(method, project, arguments=None):
        if method == 'schedule_list':
            started.set()
            gate.wait(2)
        return {'tasks': [], 'runs': []}

    monkeypatch.setattr(desktop_automation, 'call', slow_list)
    page.refresh()
    assert started.wait(2)
    # Background list polling must never disable primary buttons (prevents 5s grey flicker).
    assert page.hub.new_button.isEnabled()
    gate.set()
    wait_for(app, lambda: not page.jobs)


def test_theme_toggle_preserves_automation_button_and_card_font_sizes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.theme.desktop_theme_transition import toggle_theme

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(desktop_glass, 'load', lambda *_a, **_kw: SimpleNamespace(
        providers=[SimpleNamespace(name='local', model='test-model')]
    ))
    monkeypatch.setattr(desktop_automation, 'call', lambda *_a, **_kw: {'tasks': [], 'runs': []})
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.resize(1220, 820)
    win.show()
    app.processEvents()
    try:
        win._open_automation()
        wait_for(app, lambda: not win._automation_page.jobs)
        page = win._automation_page
        btn = page.hub.new_button
        sched = page.hub.cards[0].findChild(type(page.hub.page_title), 'taskFaint')
        before_btn_size = btn.size()
        before_btn_px = btn.font().pixelSize()
        before_sched_px = sched.font().pixelSize()
        toggle_theme(win)
        if getattr(win, '_theme_reveal', None):
            win._theme_reveal.animation.setCurrentTime(win._theme_reveal.animation.duration())
        for _ in range(8):
            app.processEvents()
        assert btn.size() == before_btn_size
        assert btn.font().pixelSize() == before_btn_px
        assert sched.font().pixelSize() == before_sched_px
    finally:
        win.close()
        QThreadPool.globalInstance().waitForDone(5000)
        win.deleteLater()
        app.processEvents()


def _make_owner(project):
    owner = QWidget()
    owner.project = project
    owner.permission_mode = 'default'
    owner.enabled_tools = {'read', 'web_search'}
    owner.providers = [SimpleNamespace(name='local', model='test-model')]
    owner.provider_index = 0
    owner._confirm = lambda *_a, **_kw: True
    return owner


def test_cards_stay_parented_without_top_level_window_popups(tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent, QObject
    app = QApplication.instance() or QApplication([])
    top_level_card_shows = []

    class PopupDetector(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Type.Show and hasattr(obj, 'isWindow') and obj.isWindow():
                if type(obj).__name__ in {'TemplateCard', 'TaskCard'}:
                    top_level_card_shows.append(type(obj).__name__)
            return False

    detector = PopupDetector()
    app.installEventFilter(detector)
    task = {
        'id': 't-parent', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '巡检', 'prompt': '检查代码', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    monkeypatch.setattr(desktop_automation, 'call', lambda *_a, **_kw: {'tasks': [task], 'runs': []})
    owner = _make_owner(tmp_path)
    owner.resize(1100, 760)
    page = desktop_automation.AutomationPage(owner)
    page.resize(1100, 760)
    owner.show()
    page.show()
    try:
        wait_for(app, lambda: not page.jobs and len(page.hub.task_cards) == 1)
        assert top_level_card_shows == []
        assert all(not c.isWindow() and c.parent() is page.hub.templates_section for c in page.hub.cards)
        assert all(not c.isWindow() and c.parent() is page.hub.tasks_section for c in page.hub.task_cards)
    finally:
        app.removeEventFilter(detector)
        page.close()
        owner.close()
        QThreadPool.globalInstance().waitForDone(5000)
        page.deleteLater()
        owner.deleteLater()
        app.processEvents()



def test_initial_hub_defers_empty_templates_when_tasks_exist_on_disk(tmp_path, monkeypatch):
    import threading
    from codepulse.automation.store import Store

    app = QApplication.instance() or QApplication([])
    home = tmp_path / 'auto'
    project = tmp_path / 'proj'
    project.mkdir()
    monkeypatch.setenv('CODEPULSE_AUTOMATION_HOME', str(home))
    Store(home).put('t-saved', str(project.resolve()), {
        'name': '已保存任务', 'prompt': '汇总', 'kind': 'agent', 'trigger': 'cron',
        'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'},
    })
    task = {
        'id': 't-saved', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '已保存任务', 'prompt': '汇总', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    started = threading.Event()
    gate = threading.Event()

    def slow_list(method, *_a, **_kw):
        started.set()
        gate.wait(2)
        return {'tasks': [task], 'runs': []}

    monkeypatch.setattr(desktop_automation, 'call', slow_list)
    owner = _make_owner(project)
    owner.resize(1100, 760)
    page = desktop_automation.AutomationPage(owner)
    page.resize(1100, 760)
    owner.show()
    page.show()
    try:
        assert started.wait(2)
        assert not page.hub.templates_section.isVisible()
        assert page.hub.tasks_section.isVisible()
        assert len(page.hub.task_cards) == 1
        gate.set()
        wait_for(app, lambda: not page.jobs and page.data['tasks'][0]['next_run_time'] == task['next_run_time'])
        assert page.hub.tasks_section.isVisible()
        assert not page.hub.templates_section.isVisible()
    finally:
        gate.set()
        page.close()
        owner.close()
        QThreadPool.globalInstance().waitForDone(5000)
        page.deleteLater()
        owner.deleteLater()
        app.processEvents()



def test_delete_task_leaves_detail_immediately_and_background_refresh_keeps_cache(tmp_path, monkeypatch):
    import threading

    app = QApplication.instance() or QApplication([])
    task_id = 't-del'
    task = {
        'id': task_id, 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '待删除任务', 'prompt': '内容', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    state = {'tasks': [task]}
    gate = threading.Event()
    gate.set()

    def rpc(method, _project, args=None):
        args = args or {}
        if method == 'schedule' and args.get('action') == 'delete':
            state['tasks'] = []
            gate.clear()
            return {'status': 'ok', 'task_id': task_id, 'deleted': True}
        if method == 'schedule_list' and not state['tasks']:
            gate.wait(2)
        return {'tasks': list(state['tasks']), 'runs': []}

    monkeypatch.setattr(desktop_automation, 'call', rpc)
    owner = _make_owner(tmp_path)
    owner.resize(1100, 760)
    page = desktop_automation.AutomationPage(owner)
    page.resize(1100, 760)
    owner.show()
    page.show()
    try:
        wait_for(app, lambda: not page.jobs and len(page.hub.task_cards) == 1)
        page.open_task(task_id)
        wait_for(app, lambda: not page.jobs and task_id in page.details)
        # Unchanged background list poll must preserve detail cache and keep detail ready.
        page.refresh()
        wait_for(app, lambda: not page.jobs)
        assert task_id in page.details
        assert not page.detail.busy
        # Deleting must return to hub before the follow-up list RPC finishes.
        page.mutate('delete')
        wait_for(app, lambda: page.content.currentWidget() is page.hub_scroll)
        assert page.hub.templates_section.isVisible()
        gate.set()
        wait_for(app, lambda: not page.jobs)
    finally:
        gate.set()
        page.close()
        owner.close()
        QThreadPool.globalInstance().waitForDone(5000)
        page.deleteLater()
        owner.deleteLater()
        app.processEvents()



def test_task_card_hover_stays_stable_across_child_buttons(tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent

    app = QApplication.instance() or QApplication([])
    task = {
        'id': 't-hover', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '悬停测试', 'prompt': '内容', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    monkeypatch.setattr(desktop_automation, 'call', lambda *_a, **_kw: {'tasks': [task], 'runs': []})
    owner = _make_owner(tmp_path)
    owner.resize(1100, 760)
    page = desktop_automation.AutomationPage(owner)
    page.resize(1100, 760)
    owner.show()
    page.show()
    try:
        wait_for(app, lambda: not page.jobs and len(page.hub.task_cards) == 1)
        card = page.hub.task_cards[0]
        card.enterEvent(QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10)))
        assert card._hovered
        monkeypatch.setattr(QApplication, 'widgetAt', staticmethod(lambda *_a: card.switch))
        card.leaveEvent(QEvent(QEvent.Type.Leave))
        assert card._hovered
        monkeypatch.setattr(QApplication, 'widgetAt', staticmethod(lambda *_a: None))
        card.leaveEvent(QEvent(QEvent.Type.Leave))
        assert not card._hovered
    finally:
        page.close()
        owner.close()
        QThreadPool.globalInstance().waitForDone(5000)
        page.deleteLater()
        owner.deleteLater()
        app.processEvents()



def test_automation_cards_paint_visible_strong_border_when_unhovered():
    from codepulse.desktop.automation.desktop_automation_ui import TEMPLATES, TaskCard, TemplateCard
    from codepulse.desktop.theme import desktop_theme as theme

    app = QApplication.instance() or QApplication([])
    previous_theme = theme.LIGHT if not theme.is_dark() else theme.DARK
    previous_animation = theme.animation_enabled()
    task = {
        'id': 't-border', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '边框巡检', 'prompt': '检查卡片边缘线', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    try:
        theme.set_animation_theme(False)
        for mode in (theme.LIGHT, theme.DARK):
            theme.set_theme(mode)
            expected = theme.token_color('border_strong')
            noop = lambda *_a: None  # noqa: E731
            tmpl = TemplateCard(0, TEMPLATES[0], noop)
            card = TaskCard(
                task,
                [],
                on_open=noop,
                on_toggle=noop,
                on_run_now=noop,
                on_edit=noop,
                on_continue=noop,
                on_delete=noop,
            )
            for widget in (tmpl, card):
                widget.resize(420, 110)
                for hovered in (False, True):
                    widget._hovered = hovered
                    image = widget.grab().toImage()
                    dpr = image.devicePixelRatio() or 1.0
                    mid_x = image.width() // 2
                    mid_y = image.height() // 2
                    right_x = min(image.width() - 1, int(widget.width() * dpr) - 1)
                    bottom_y = min(image.height() - 1, int(widget.height() * dpr) - 1)
                    assert image.pixelColor(0, mid_y) == expected
                    assert image.pixelColor(right_x, mid_y) == expected
                    assert image.pixelColor(mid_x, 0) == expected
                    assert image.pixelColor(mid_x, bottom_y) == expected
            tmpl.deleteLater()
            card.deleteLater()
        app.processEvents()
    finally:
        theme.set_theme(previous_theme)
        theme.set_animation_theme(previous_animation)
        app.processEvents()


def test_task_hub_sections_stay_paintable_after_relayout_inside_set_data():
    from codepulse.desktop.automation.desktop_automation_ui import TaskHub

    app = QApplication.instance() or QApplication([])
    noop = lambda *_a: None  # noqa: E731
    hub = TaskHub(
        on_new=noop,
        on_choose_template=noop,
        on_open=noop,
        on_toggle=noop,
        on_run_now=noop,
        on_edit=noop,
        on_continue=noop,
        on_delete=noop,
    )
    try:
        hub.resize(1100, 760)
        # Simulate the column change happening during set_data while outer TaskHub suspends updates.
        hub._template_layout_key = None
        hub.set_data([], [])
        assert hub.updatesEnabled()
        assert hub.templates_section.updatesEnabled()
        assert hub.tasks_section.updatesEnabled()

        task = {
            'id': 't-paint', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
            'spec': {'name': '绘制回归', 'prompt': '内容', 'kind': 'agent', 'trigger': 'cron',
                     'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
        }
        hub.set_data([task], [])
        assert hub.updatesEnabled()
        assert hub.tasks_section.updatesEnabled()
        assert hub.templates_section.updatesEnabled()
    finally:
        hub.deleteLater()
        app.processEvents()


def test_template_and_task_cards_clear_hover_without_sticking(monkeypatch):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent, QHoverEvent
    from codepulse.desktop.automation.desktop_automation_ui import TEMPLATES, PulseSwitch, TaskCard, TemplateCard

    app = QApplication.instance() or QApplication([])
    noop = lambda *_a: None  # noqa: E731
    tmpl = TemplateCard(0, TEMPLATES[0], noop)
    switch = PulseSwitch()
    task = {
        'id': 't-sticky', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '悬停清理', 'prompt': '内容', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    card = TaskCard(
        task, [], on_open=noop, on_toggle=noop, on_run_now=noop,
        on_edit=noop, on_continue=noop, on_delete=noop,
    )
    try:
        # Even if QApplication.widgetAt still returns self during Leave, TemplateCard & PulseSwitch must clear hover.
        for widget in (tmpl, switch):
            widget.show()
            widget.enterEvent(QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
            assert widget._hovered
            monkeypatch.setattr(QApplication, 'widgetAt', staticmethod(lambda *_a, w=widget: w))
            widget.leaveEvent(QEvent(QEvent.Type.Leave))
            assert not widget._hovered
            widget.enterEvent(QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
            widget.event(QHoverEvent(QEvent.Type.HoverLeave, QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
            assert not widget._hovered
            widget.enterEvent(QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
            widget.hide()
            assert not widget._hovered

        # Leaving directly from a TaskCard child button outside TaskCard must also clear TaskCard._hovered.
        card.show()
        card.enterEvent(QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
        assert card._hovered
        monkeypatch.setattr(QApplication, 'widgetAt', staticmethod(lambda *_a: None))
        QApplication.sendEvent(card.run_btn, QEvent(QEvent.Type.Leave))
        assert not card._hovered
    finally:
        tmpl.deleteLater()
        switch.deleteLater()
        card.deleteLater()
        app.processEvents()


def test_task_detail_formats_run_timestamps_and_refreshes_dark_theme(tmp_path, monkeypatch):
    from codepulse.desktop.theme import desktop_theme as theme

    app = QApplication.instance() or QApplication([])
    previous_theme = theme.LIGHT if not theme.is_dark() else theme.DARK
    task = {
        'id': 't-detail', 'state': 'active', 'next_run_time': '2026-11-30T09:00:00+08:00',
        'spec': {'name': '详情检查', 'prompt': '汇总代码变更', 'kind': 'agent', 'trigger': 'cron',
                 'cron': '0 9 * * *', 'timezone': 'Asia/Shanghai', 'execution': {'permission_mode': 'default'}},
    }
    runs = [{'task_id': 't-detail', 'status': 'completed', 'started': '2026-11-24T18:30:00+08:00',
             'result': '巡检全部通过', 'artifacts': []}]
    monkeypatch.setattr(desktop_automation, 'call', lambda *_a, **_kw: {'tasks': [task], 'runs': runs})
    owner = QWidget()
    owner.project = tmp_path
    owner.permission_mode = 'default'
    owner.providers = [SimpleNamespace(name='local', model='test-model')]
    owner.provider_index = 0
    owner.resize(1100, 760)
    page = desktop_automation.AutomationPage(owner)
    page.resize(1100, 760)
    owner.show()
    page.show()
    try:
        wait_for(app, lambda: not page.jobs and len(page.hub.task_cards) == 1)
        page.open_task('t-detail')
        app.processEvents()
        results_text = page.detail.results.toPlainText()
        assert '2026-11-24 18:30' in results_text
        assert '2026-11-24T18:30:00+08:00' not in results_text

        theme.set_theme(theme.DARK)
        page._refresh_theme_palette()
        app.processEvents()
        assert page.detail.card_title.palette().color(page.detail.card_title.foregroundRole()) == theme.token_color('ink')
    finally:
        theme.set_theme(previous_theme)
        page.close()
        owner.close()
        QThreadPool.globalInstance().waitForDone(5000)
        page.deleteLater()
        owner.deleteLater()
        app.processEvents()



def test_automation_page_preloads_saved_tasks_snapshot_and_shows_loading_fallback(tmp_path, monkeypatch):
    from codepulse.automation.store import Store

    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path / 'auto_home')
    proj = tmp_path / 'proj'
    proj.mkdir()
    resolved = str(proj.resolve())
    store.put(
        't-snap',
        resolved,
        {
            'name': '每日简报',
            'kind': 'agent',
            'prompt': '总结昨日提交' * 100,
            'trigger': 'interval',
            'seconds': 3600,
            'timezone': 'Asia/Shanghai',
            'execution': {'allowed_tools': [f'tool_{i}' for i in range(35)]},
        },
        state='active',
    )
    run_id = store.begin({'id': 't-snap', 'project': resolved, 'spec': {'name': '每日简报'}})
    store.finish(run_id, 'completed', '已完成汇总')

    monkeypatch.setattr(desktop_automation, 'automation_home', lambda: tmp_path / 'auto_home')
    owner = QWidget()
    owner.project = proj
    owner.permission_mode = 'default'
    owner.providers = []
    owner.provider_index = 0

    # Snapshot preload renders cards immediately before any daemon call completes.
    page = desktop_automation.AutomationPage(owner)
    try:
        assert page.hub._loaded is True
        assert len(page.hub.task_cards) == 1
        assert page.data['tasks'][0]['next_run_time'] is None
        assert page.data['tasks'][0]['prompt_truncated'] is True
        assert len(page.data['tasks'][0]['spec']['prompt']) == 512
        assert page.data['tasks'][0]['tools_truncated'] is True
        assert len(page.data['tasks'][0]['spec']['execution']['allowed_tools']) == 30
        assert '共 1 项已安排' in page.tasks_heading.text()
    finally:
        page.close()
        page.deleteLater()

    # Fallback when snapshot read fails while DB has saved tasks displays explicit loading text.
    monkeypatch.setattr(desktop_automation, '_load_saved_tasks_snapshot', lambda _p: None)
    page2 = desktop_automation.AutomationPage(owner)
    try:
        assert page2.hub._loaded is False
        assert page2.tasks_heading.text() == '正在加载定时任务…'
    finally:
        page2.close()
        owner.close()
        page2.deleteLater()
        owner.deleteLater()
        app.processEvents()

@pytest.mark.parametrize("length,tool_count", [(511, 29), (512, 30), (513, 31), (800, 40)])
def test_card_edit_loads_complete_definition_and_preserves_schedule(
    task_workspace, tmp_path, monkeypatch, length, tool_count
):
    from codepulse.automation.server import AutomationService

    app, page, _ = task_workspace
    service = AutomationService(tmp_path / "service")
    service.scheduler.start(paused=True)
    monkeypatch.setattr(desktop_automation, "call", lambda m, p, args=None: service.dispatch(m, p, args or {}))
    try:
        task = service.dispatch("schedule", tmp_path, dict(
            action="create", kind="agent", name="任务", prompt="文" * length, notifications="none",
            timezone="Asia/Shanghai", trigger="date", run_at="2091-08-01T13:45:59+08:00",
            _execution={"allowed_tools": [f"tool{i}" for i in range(tool_count)], "mcp_tool_scope": "servers"},
        ))["task"]
        page.refresh()
        wait_for(app, lambda: not page.jobs)
        assert task["id"] not in page.details
        assert len(page.data["tasks"][0]["spec"]["prompt"]) == min(length, 512)
        page.edit_task(task["id"])
        wait_for(app, lambda: not page.jobs)
        assert page.form.prompt.toPlainText() == task["spec"]["prompt"]
        assert page.form.when.dateTime().toString("yyyy-MM-dd HH:mm:ss") == "2091-08-01 13:45:59"
        page.form.name.setText("改名")
        page.form.save_button.click()
        wait_for(app, lambda: not page.jobs)
        saved = service.store.get(task["id"])["spec"]
        assert saved == dict(task["spec"], name="改名", revision=saved["revision"])
        assert saved["revision"] != task["spec"]["revision"]
        with pytest.raises(ValueError, match="重新打开"):
            service.dispatch("schedule", tmp_path, dict(action="update", task_id=task["id"], name="旧版",
                                                       _expected_revision=task["spec"]["revision"]))
        assert service.store.get(task["id"])["spec"] == saved
    finally:
        service.close()


def test_weekly_day_changes_after_daily_mode(task_workspace):
    _, page, _ = task_workspace
    page.new_task()
    form = page.form
    form.name.setText("每周")
    form.prompt.setPlainText("提醒")
    for key in ("weekly", "daily", "date", "daily", "weekly"):
        form.trigger.setCurrentIndex(form.trigger.findData(key))
    for day in range(7):
        stamp = QDateTime(2091, 8, 1 + day, 11, 25, 0)
        form.when.setDateTime(stamp)
        assert form.arguments()["cron"] == f"25 11 * * {stamp.date().dayOfWeek() - 1}"


def test_preview_cannot_be_saved_when_detail_request_fails(task_workspace, monkeypatch):
    app, page, _ = task_workspace
    create_from_template(app, page)
    task_id = page.current_task_id
    page.back_to_hub()
    page.details.clear()
    preview = dict(page.data["tasks"][0], prompt_truncated=True)
    calls = []

    def preview_only(method, project, arguments):
        calls.append((method, arguments))
        return {"tasks": [preview], "runs": []}

    monkeypatch.setattr(desktop_automation, "call", preview_only)
    page.edit_task(task_id)
    wait_for(app, lambda: not page.jobs)
    assert calls == [("schedule_list", {"task_id": task_id})]
    assert not page.creating and page.editing_id is None
    assert "完整任务" in page.status.text()


def test_interval_action_keeps_precision_and_expiry_when_form_hidden(task_workspace, tmp_path, monkeypatch):
    from codepulse.automation.server import AutomationService

    app, page, _ = task_workspace
    service = AutomationService(tmp_path / "service")
    service.scheduler.start(paused=True)
    monkeypatch.setattr(desktop_automation, "call", lambda m, p, args=None: service.dispatch(m, p, args or {}))
    try:
        task = service.dispatch("schedule", tmp_path, dict(
            action="create", kind="reminder", name="定时提醒", prompt="  前后空格  ", notifications="none",
            timezone="Asia/Shanghai", trigger="interval", seconds=95, end_at="2091-08-01T13:45:59+08:00",
        ))["task"]
        page.refresh()
        wait_for(app, lambda: not page.jobs)
        page.open_task(task["id"])
        wait_for(app, lambda: not page.jobs)
        page.edit_task(task["id"])
        assert page.form.minutes.value() == 1 and page.form.seconds.value() == 35
        assert page.form.arguments()["seconds"] == 95
        page.form.seconds.setValue(0)
        assert page.form.arguments()["seconds"] == 60
        page.form.seconds.setValue(35)
        page.form.hide()
        page.form.name.setText("只改名")
        page.create_task()
        wait_for(app, lambda: not page.jobs)
        saved = service.store.get(task["id"])["spec"]
        assert saved == dict(task["spec"], name="只改名", revision=saved["revision"])
    finally:
        service.close()
