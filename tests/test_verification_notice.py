"""验收记录是正文后的旁注：条目要能扫读，命令原文不进正文。"""
from codepulse.verification import completion_notice


def _long_command(root):
    return ('powershell -NoProfile -Command "Get-ChildItem -Path \'' + str(root)
            + '\' -Recurse -File -Include *.png,*.jpg -ErrorAction SilentlyContinue '
              '| Select-Object Name,Length,LastWriteTime | Format-Table"')


def test_long_commands_are_summarised_instead_of_pasted(tmp_path):
    base = tmp_path / 'chats' / 'douyin-jingxuan'
    command = _long_command(tmp_path)
    report = {'status': 'partial',
              'delivery': {'artifacts': [str(base / name) for name in
                                         ('index.html', 'ui-plan.json', 'inspect_page.py', 'fetch_images.py')],
                           'verified_operations': [{}, {}]},
              'failed_operations': [{'tool': 'bash', 'target': command} for _ in range(3)],
              'unverified_operations': [{'tool': 'bash', 'target': command} for _ in range(2)]}
    notice = completion_notice(report)
    # 5 条命令原文约 1100 字符，收敛后整段落在旁注的预算内。
    assert len(notice) <= 360
    assert notice.startswith('验收记录\n· ')
    assert notice.count('\n') >= 4
    assert 'Get-ChildItem' not in notice and 'Format-Table' not in notice
    assert 'powershell ×3' in notice and 'powershell ×2' in notice
    assert '产物 chats/douyin-jingxuan：index.html、ui-plan.json、inspect_page.py 等 4 个' in notice


def test_same_directory_artifacts_share_one_prefix(tmp_path):
    folder = tmp_path / 'users' / 'abc' / 'chats' / 'job'
    report = {'status': 'completed',
              'delivery': {'artifacts': [str(folder / name) for name in ('a.html', 'b.json', 'c.py', 'd.py', 'e.py')],
                           'verified_operations': [{}]}}
    notice = completion_notice(report)
    assert notice.count('chats/job') == 1
    assert 'a.html、b.json、c.py 等 5 个' in notice


def test_pending_files_are_named_then_counted(tmp_path):
    paths = [tmp_path / f'out{index}.html' for index in range(12)]
    report = {'status': 'partial',
              'delivery': {'artifacts': [str(path) for path in paths], 'verified_operations': []},
              'unverified_operations': [{'tool': 'write', 'target': str(path)} for path in paths]}
    notice = completion_notice(report)
    assert len(notice) <= 360
    assert 'out0.html、out1.html、out2.html' in notice
    assert '等 12 个文件' in notice
    assert notice.endswith('验收范围仅覆盖已记录的条件。')


def test_overlong_record_keeps_the_scope_line_and_a_hard_budget(tmp_path):
    artifacts = [str(tmp_path / f'job-{index}' / ('another-level-' * 3) / 'index.html') for index in range(6)]
    report = {'status': 'partial',
              'delivery': {'artifacts': artifacts, 'verified_operations': [{}, {}, {}, {}]},
              'failed_operations': [{'tool': 'bash', 'target': _long_command(tmp_path)}],
              'unverified_operations': [{'tool': 'write', 'target': path} for path in artifacts],
              'unverified_artifacts': [{'path': artifacts[0]}]}
    notice = completion_notice(report)
    assert len(notice) <= 360
    assert notice.endswith('验收范围仅覆盖已记录的条件。')


def test_budget_collapses_the_tail_instead_of_every_item():
    from codepulse.verification import _fit
    kept = _fit(['甲' * 120, '乙' * 120, '丙' * 120], 300)
    assert kept[:2] == ['甲' * 120, '乙' * 120]
    # 第三条截短保留开头，再收一条计数：不整条丢掉"缺了哪一类"。
    assert kept[2].endswith('…') and len(kept[2]) < 120
    assert kept[-1] == '…等 1 项'
    assert sum(len(item) + 2 for item in kept) <= 300


def test_read_only_retries_do_not_become_an_acceptance_record():
    """三个读不到的网页不是「尚未解决」：用户要的是查到的结果，不是失败的账。"""
    report = {'status': 'partial', 'delivery': {'artifacts': [], 'verified_operations': []},
              'failed_operations': [{'tool': 'web_fetch', 'target': url, 'failed': True,
                                     'code': 'web_fetch_error'}
                                    for url in ('https://www.deepseek.com/', 'https://post.smzdm.com/p/a82rqwx7/',
                                                'https://www.360kuai.com/pc/958833')]}
    assert completion_notice(report) == ''


def test_a_real_failure_keeps_its_name_and_the_retries_fold_into_one_clause():
    report = {'status': 'partial', 'delivery': {'artifacts': [], 'verified_operations': []},
              'failed_operations': [{'tool': 'web_fetch', 'target': 'https://a.example/', 'failed': True,
                                     'code': 'web_fetch_error'},
                                    {'tool': 'write', 'target': 'src/app.py', 'failed': True,
                                     'code': 'read_error'}]}
    notice = completion_notice(report)
    assert notice.startswith('验收记录\n· 尚未解决 1 项：src/app.py')
    assert '另有 1 项读取未成功' in notice
    assert 'a.example' not in notice


def test_readonly_powershell_grouped_measurement_and_retried_git_status_are_completed(tmp_path):
    from types import SimpleNamespace
    from codepulse.tool import Result
    from codepulse.verification import CompletionTracker, _is_readonly_run_command

    measure = (
        'powershell -NoProfile -Command '
        '"(Get-Content web\\index.html | Measure-Object -Line).Lines; '
        '(Get-ChildItem src -Recurse -Filter *.java | Measure-Object -Property Line -Sum).Sum"'
    )
    assert _is_readonly_run_command(measure)
    assert _is_readonly_run_command('git status --short | find /c /v ""')
    for unsafe in (
        '(Get-Content a.py; Remove-Item b.py).Lines',
        '(Get-Content a.py | Out-File b.py).Lines',
        'Get-Content $(Remove-Item b.py)',
        '(Get-Content a.py | ForEach-Object { Remove-Item $_ }).Lines',
        'powershell -NoProfile -Command "(Remove-Item a.py).Count"',
        'find . -name "*.tmp" -delete',
        'find . -exec rm {} ;',
    ):
        assert not _is_readonly_run_command(unsafe), unsafe

    tracker = CompletionTracker(tmp_path)
    tracker.observe(
        SimpleNamespace(tool_id='c1', tool_name='run',
                        arguments={'command': 'git status --short | head -40 && echo ---- && git log --oneline -8'}),
        Result('head missing', True, 'nonzero_exit'),
        read_only=False,
    )
    assert tracker.assessment()['status'] == 'partial'

    tracker.observe(
        SimpleNamespace(tool_id='c2', tool_name='run',
                        arguments={'command': 'git -c core.quotepath=false status --short; echo ----; git log --oneline -10; echo ----; git ls-files | Measure-Object -Line'}),
        Result('{"exit_code":0}', False, 'ok'),
        read_only=False,
    )
    tracker.observe(
        SimpleNamespace(tool_id='c3', tool_name='run', arguments={'command': measure}),
        Result('{"exit_code":0}', False, 'ok'),
        read_only=False,
    )
    report = tracker.assessment()
    assert report['status'] == 'completed'
    assert report['failed_operations'] == []
    assert report['unverified_operations'] == []

    # Unrecovered git status failure must stay partial.
    unrecovered = CompletionTracker(tmp_path)
    unrecovered.observe(
        SimpleNamespace(tool_id='u1', tool_name='run',
                        arguments={'command': 'git status --short | head -40 && echo ---- && git log --oneline -8'}),
        Result('head missing', True, 'nonzero_exit'),
        read_only=False,
    )
    unrecovered.observe(
        SimpleNamespace(tool_id='u2', tool_name='run', arguments={'command': 'git log --oneline -5'}),
        Result('{"exit_code":0}', False, 'ok'),
        read_only=False,
    )
    assert unrecovered.assessment()['status'] == 'partial'
