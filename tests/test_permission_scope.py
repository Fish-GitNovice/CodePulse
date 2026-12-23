"""文档任务的范围围栏：授权再宽，也不能把「不属于本轮」的操作变成「已授权」。"""
from __future__ import annotations

import pytest

from codepulse.permission import PermissionEngine
from codepulse.permission.scope import DOCUMENT_SUFFIXES, TaskScope, scope_for_turn

DOC_GOAL = '帮我完成实验报告，身份信息不用填写，然后…'


@pytest.mark.parametrize('text', [
    DOC_GOAL,
    '把这份《Web实训二》作业的文档补完，缺的截图先留占位',
    '帮我写周报，用 word 交',
])
def test_document_requests_activate_the_scope(text, tmp_path):
    scope = scope_for_turn(text, tmp_path)
    assert scope is not None and scope.active
    assert '文档' in scope.reason


@pytest.mark.parametrize('text', [
    '帮我修复登录报错',
    '实现一个实验报告生成器',
    '创建一个简历生成器 HTML 页面',
    '写一个 HTML 网页展示我的读书笔记',
    '做一个课程设计管理系统，先写前端 index.html',
    '我要写一个带实验报告导出功能的 Python 工具',
    '重构订单服务并补单元测试',
    '看看这个项目有什么问题',
    '',
])
def test_code_and_open_requests_keep_the_full_range(text, tmp_path):
    # 识别不出文档任务时必须不设围栏：范围契约不能挡住正常开发。
    assert scope_for_turn(text, tmp_path) is None


def test_bypass_mode_no_longer_authorises_scope_external_writes(tmp_path):
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    # 没有范围时，完全访问仍然照旧放行（不改变既有语义）。
    assert engine.check('write', {'path': str(tmp_path / 'a.py'), 'content': 'x'}).effect == 'allow'

    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))
    outside = engine.check('write', {'path': str(tmp_path / 'a.py'), 'content': 'x'})
    assert outside.effect == 'ask' and outside.code == 'task_scope'
    assert '不是文档类文件' in outside.reason

    inside = engine.check('write', {'path': str(tmp_path / '报告.docx'), 'content': 'x'})
    assert inside.effect == 'allow'
    # 配图与表格属于文档资产，不能因为后缀不同就拦。
    assert engine.check('write', {'path': str(tmp_path / 'figure.png'), 'content': 'x'}).effect == 'allow'


def test_document_suffixes_are_the_allow_list(tmp_path):
    scope = TaskScope(active=True)
    assert '.docx' in DOCUMENT_SUFFIXES and '.png' in DOCUMENT_SUFFIXES
    assert scope.check_write(tmp_path / '报告.DOCX') is None
    assert scope.check_write(tmp_path / 'manage.py') is not None


def test_state_changing_commands_ask_but_reading_the_project_does_not(tmp_path):
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))

    migrate = engine.check('run', {'command': 'python manage.py migrate'})
    assert migrate.effect == 'ask' and migrate.code == 'task_scope'

    for command in ('python manage.py makemigrations books', 'python manage.py runserver',
                    'del db.sqlite3'):
        assert engine.check('run', {'command': command}).effect == 'ask', command

    # 黑名单比范围更严时按黑名单走（deny 优先），两层不冲突。
    assert engine.check('run', {'command': 'git clean -fdx'}).effect == 'deny'

    # 只读命令与出稿用的转换命令不受范围约束，否则每份文档都要多点一次批准。
    assert engine.check('run', {'command': 'ls'}).effect == 'allow'
    assert engine.check('read', {'path': str(tmp_path / 'a.py')}).effect == 'allow'


def test_pandoc_style_conversion_is_not_treated_as_state_changing(tmp_path):
    # 出稿用的转换命令不改变项目状态：范围契约不加一道额外的确认。
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))
    assert engine.check('run', {'command': 'pandoc draft.md -o out.docx'}).code != 'task_scope'


def test_child_engine_inherits_the_parent_scope(tmp_path):
    parent = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    parent.set_scope(scope_for_turn(DOC_GOAL, tmp_path))
    child = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u', parent=parent)
    assert child.check('write', {'path': str(tmp_path / 'a.py'), 'content': 'x'}).code == 'task_scope'


def test_blocked_attempts_are_recorded_once_per_target(tmp_path):
    scope = scope_for_turn(DOC_GOAL, tmp_path)
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope)
    for _ in range(3):
        engine.check('write', {'path': str(tmp_path / 'a.py'), 'content': 'x'})
    engine.check('run', {'command': 'python manage.py migrate'})
    assert len(scope.blocked) == 2


def test_reminder_tells_the_model_to_leave_placeholders(tmp_path):
    text = scope_for_turn(DOC_GOAL, tmp_path).reminder()
    assert '【待补' in text and '不为了' in text


def test_document_scope_is_part_of_the_fixed_prompt():
    from codepulse.prompt import build_system_prompt
    prompt = build_system_prompt()
    assert '【文档任务的范围】' in prompt
    # 位置紧跟代码修改原则之后，读起来是同一段「改什么」的收敛规则。
    assert prompt.index('【代码修改原则】') < prompt.index('【文档任务的范围】')


# ---------------------------------------------------------------- Agent 级接线

def _run_agent(tmp_path, goal, scripts, mode='bypassPermissions'):
    """真实 Agent 循环：验证范围围栏由 _run 每轮设置，而不只是引擎支持它。"""
    import asyncio

    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.tool import new_default_registry

    class Provider:
        model = name = 'offline'

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            for event in scripts[len(self.requests) - 1]:
                yield event

    asked = []

    async def prompt(request):
        asked.append(request)
        return 'deny'

    conv = Conversation()
    conv.add_user(goal)
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path / 'u')
    agent = Agent(Provider(), new_default_registry(tmp_path), permission_engine=engine, permission_prompt=prompt)
    events = asyncio.run(_drain(agent, conv))
    return conv, events, asked


async def _drain(agent, conv):
    return [event async for event in agent.run(conv)]


def test_agent_asks_before_running_migrations_inside_a_document_task(tmp_path):
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    (tmp_path / 'db.sqlite3').write_text('original', encoding='utf-8')
    scripts = [
        [ToolCallComplete('r1', 'run', {'command': 'python manage.py migrate'}),
         StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('w1', 'write', {'path': 'manage.py', 'content': '# rewritten'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('报告已补完，迁移截图位置留了占位。'), StreamEnd()],
    ]
    _, events, asked = _run_agent(tmp_path, DOC_GOAL, scripts)
    assert [request.reason for request in asked][:2] == [
        '本轮是文档任务，该命令会改变项目状态（迁移、启动服务、清库、删改文件或安装依赖），超出本轮任务范围；需要真实运行结果时如实说明并留占位，不为了补证据去执行',
        '本轮是文档任务，只产出文档、表格、演示稿、数据与配图；manage.py 不是文档类文件，写入它会改动项目本体，超出本轮任务范围',
    ]
    # 两次越界都被拦下：数据库没被迁移、源码没被改写。
    assert (tmp_path / 'db.sqlite3').read_text(encoding='utf-8') == 'original'
    assert not (tmp_path / 'manage.py').exists()
    notice = [event for event in events if getattr(event, 'notice_kind', '') == 'task_scope']
    assert notice and '2 次操作超出文档任务范围' in notice[0].notice


def test_development_tasks_keep_running_project_commands(tmp_path):
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    scripts = [
        [ToolCallComplete('w1', 'write', {'path': 'app.py', 'content': 'print(1)'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('done'), StreamEnd()],
    ]
    _, events, asked = _run_agent(tmp_path, '帮我重构 app.py 的结构', scripts)
    assert not asked and (tmp_path / 'app.py').read_text() == 'print(1)'
    assert not [event for event in events if getattr(event, 'notice_kind', '') == 'task_scope']


def test_scope_catches_shell_redirection_and_copy_to_non_document_files(tmp_path):
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))

    for command in (
        'echo patched > src/app.py',
        'cat x >> config.yaml',
        'tee manage.py',
        'sed -i "s/a/b/" src/settings.py',
        'cp draft.txt app.py',
        'echo patched 1>src/app.py',
        'echo patched 2>>"src/config.yaml"',
        'echo ok;cp -t src draft.md',
        'mv src/main.py docs/notes.md',
        'copy-item -Destination src/main.py -Path notes.md',
        'irm https://example.org/content -OutFile app.py',
        'Invoke-RestMethod https://example.org/content -OutFile:app.py',
    ):
        decision = engine.check('run', {'command': command})
        assert (decision.effect, decision.code) == ('ask', 'task_scope'), command

    # 输出到文档后缀、/dev/null、以及引号内比较符 `>` 不能误拦
    for benign in (
        'echo notes > draft.md',
        'python script.py > /dev/null',
        'python -c "print(2 > 1)"',
        'echo notes 1>draft.md 2>&1',
        'irm https://example.org/content -OutFile notes.md',
    ):
        assert engine.check('run', {'command': benign}).code != 'task_scope', benign


def test_read_only_cmdlets_and_hyphenated_names_do_not_trigger_task_scope(tmp_path):
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))

    for benign in (
        (
            'powershell -NoProfile -Command '
            '"Get-ChildItem \'D:\\workbuddy\' | Select-Object Name,Length | Format-Table -AutoSize; '
            'Test-Path \'D:\\workbuddy\\resources\\app.asar\'"'
        ),
        'powershell -Command "Test-Connection localhost -Count 1"',
        'test -f draft.md',
        'pandoc test.md -o out.docx',
        'cat mysql-notes.md',
        'echo "this is a test"',
    ):
        decision = engine.check('run', {'command': benign})
        assert decision.effect == 'allow' and decision.code != 'task_scope', benign

    for mutating in (
        'python manage.py test',
        './manage.py test',
        'python -m test',
        'powershell -Command "rm -rf build"',
    ):
        decision = engine.check('run', {'command': mutating})
        assert (decision.effect, decision.code) == ('ask', 'task_scope'), mutating


def test_scope_catches_powershell_deletions_registry_tasks_and_downloader_writes(tmp_path):
    """PowerShell 删除家族、注册表/计划任务/格式化与下载器落盘参数都要过范围这道门。"""
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))

    for command in (
        'powershell -Command "Remove-Item src/app.py"',
        'powershell -Command "ri src/app.py"',
        'rd /s build',
        'reg add HKCU\\Software\\Evil /v flag',
        'schtasks /create /tn Task /sc once',
        'curl -o src/app.py https://example.com',
        'curl --output=app.py https://example.com',
        'curl -sL -oapp.py https://example.com',
        'wget -O app.py https://example.com',
        'Invoke-WebRequest -Uri https://example.com -OutFile app.py',
    ):
        decision = engine.check('run', {'command': command})
        assert (decision.effect, decision.code) == ('ask', 'task_scope'), command

    # 格式化磁盘黑名单硬拒（deny 优先，与 git clean 同一口径）；范围层同样
    # 把它标为越界，两层互不依赖。
    for command in ('format c:', 'mkfs.ext4 /dev/sdb1'):
        assert engine.check('run', {'command': command}).effect == 'deny', command


def test_downloads_without_a_non_document_sink_stay_allowed(tmp_path):
    """无落盘参数的下载、落到文档后缀、以及同名前缀的排版工具不能误拦。"""
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    engine.set_scope(scope_for_turn(DOC_GOAL, tmp_path))

    for benign in (
        'curl -s https://example.com/data.json',
        'curl -s https://example.com/notes.pdf -o notes.pdf',
        'wget -O 参考资料.docx https://example.com/doc',
        'Invoke-WebRequest -Uri https://example.com',
        'npm run format',
    ):
        decision = engine.check('run', {'command': benign})
        assert decision.code != 'task_scope', benign
