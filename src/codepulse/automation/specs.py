"""Shared, closed schemas for model tools and the local service boundary."""
from __future__ import annotations


def obj(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def string(description='', **kwargs):
    return {'type': 'string', 'description': description, **kwargs}


LOCATOR = obj({
    'by': string(enum=['role', 'label', 'text', 'placeholder', 'test_id', 'css']),
    'value': string('可访问名称、文字或 CSS；来自刚取得的页面信息', minLength=1, maxLength=2000),
    'role': string('by=role 时的角色，如 button、link、textbox', maxLength=80),
}, ['by', 'value'])
BROWSER_SCHEMA = obj({
    'action': string(enum=['open', 'navigate', 'click', 'fill', 'press', 'select', 'back', 'screenshot', 'download', 'close']),
    'page_id': string('由浏览器工具返回的页面 ID，不传时使用当前页', maxLength=64),
    'url': string('仅 HTTP/HTTPS 网址', maxLength=8000),
    'locator': LOCATOR,
    'value': string('输入文本、按键（如 Enter）或选项的 value', maxLength=16000),
    'path': string('截图或下载的保存位置；已有文件不会被覆盖', maxLength=4096),
    'headless': {'type': 'boolean', 'description': '仅 open 使用；默认 true（后台无头模式，不在桌面弹窗）。仅在用户明确要求弹出桌面浏览器窗口时才传 false'},
    'full_page': {'type': 'boolean', 'description': 'screenshot 可截取整页，默认仅当前视口；不能与 locator 同用'},
}, ['action'])
BROWSER_READ_SCHEMA = obj({
    'page_id': string('页面 ID；不传时返回当前页及全部标签', maxLength=64),
    'locator': LOCATOR,
    'offset': {'type': 'integer', 'minimum': 0, 'maximum': 10000000, 'description': '快照字符起点，按 next_offset 继续读取'},
    'limit': {'type': 'integer', 'minimum': 128, 'maximum': 24000, 'description': '单次最多字符数，默认 18000'},
    'snapshot_id': string('翻页时回传上一页 ID；页面变化时拒绝继续，需从头重新观察', maxLength=64),
}, [])
SCHEDULE_SCHEMA = obj({
    'action': string(enum=['create', 'update', 'pause', 'resume', 'delete', 'run_now', 'continue_run']),
    'run_id': string('continue_run 需要续做的执行 ID；不传则选择最近执行', pattern='^[a-f0-9]{32}$'),
    'task_id': string('由调度工具返回的任务 ID', pattern='^[a-f0-9]{32}$'),
    'name': string('任务名称', minLength=1, maxLength=120),
    'kind': string('reminder 产生提醒记录；agent 自动执行任务并保存结果', enum=['reminder', 'agent']),
    'prompt': string('提醒内容或独立完整的 Agent 任务', minLength=1, maxLength=16000),
    'trigger': string(enum=['date', 'interval', 'cron']),
    'run_at': string('一次性任务 ISO 8601 日期时间，推荐带 UTC 偏移', maxLength=80),
    'seconds': {'type': 'integer', 'minimum': 60, 'maximum': 31536000},
    'cron': string('五段 crontab：分 时 日 月 周；周一=0、周日=6', maxLength=120),
    'timezone': string('IANA 时区，如 Asia/Shanghai；不传时使用本机 IANA 时区', maxLength=80),
    'timeout_seconds': {'type': 'integer', 'minimum': 30, 'maximum': 3600, 'description': 'Agent 单次最长运行秒数，默认 900'},
    'max_iterations': {'type': 'integer', 'minimum': 1, 'maximum': 200, 'description': '单次工具循环轮数，默认 60'},
    'max_tokens': {'type': 'integer', 'minimum': 10000, 'maximum': 5000000, 'description': '单次任务累计 Token 预算上限，默认 500000'},
    'terminate_running': {'type': 'boolean', 'description': 'delete/pause 时是否同时终止正在运行的任务子进程，默认 true'},
    'end_at': {'type': ['string', 'null'], 'maxLength': 80,
               'description': '重复任务的有效期截止时间，ISO 8601；null 表示长期有效'},
    'notifications': string('系统通知方式：all 每次结果；important 仅异常；none 不通知', enum=['all', 'important', 'none']),
}, ['action'])
SCHEDULE_READ_SCHEMA = obj({
    'task_id': string('可选；仅查看指定任务', pattern='^[a-f0-9]{32}$'),
    'run_id': string('指定执行记录', pattern='^[a-f0-9]{32}$'),
    'task_offset': {'type': 'integer', 'minimum': 0, 'maximum': 10000000},
    'run_offset': {'type': 'integer', 'minimum': 0, 'maximum': 10000000},
    'run_limit': {'type': 'integer', 'minimum': 1, 'maximum': 30},
}, [])
TOOL_SCHEMAS = {'browser': BROWSER_SCHEMA, 'browser_snapshot': BROWSER_READ_SCHEMA,
                'schedule': SCHEDULE_SCHEMA, 'schedule_list': SCHEDULE_READ_SCHEMA}
_VALIDATORS: dict[str, object] = {}


def validate(tool: str, arguments):
    if tool not in TOOL_SCHEMAS:
        raise ValueError('未知自动化工具')
    validator = _VALIDATORS.get(tool)
    if validator is None:
        # 这里只是登记 schema；jsonschema 等到真的校验一次再加载并缓存。
        from jsonschema import Draft202012Validator

        validator = Draft202012Validator(TOOL_SCHEMAS[tool])
        _VALIDATORS[tool] = validator

    error = next(validator.iter_errors(arguments), None)
    if error:
        raise ValueError(f'自动化参数无效：{error.message}')
    if tool == 'browser':
        action = arguments['action']
        required = (('url',) if action in {'open', 'navigate'} else
                    ('locator', 'value') if action in {'fill', 'press', 'select'} else
                    ('locator', 'path') if action == 'download' else
                    ('locator',) if action == 'click' else ('path',) if action == 'screenshot' else ())
        if any(not arguments.get(key) for key in required if key != 'value') or any(key not in arguments for key in required):
            raise ValueError(f'{action} 缺少参数：{", ".join(required)}')
        if action in {'open', 'navigate'}:
            from .browser import http_url
            http_url(arguments['url'])
        if arguments.get('locator', {}).get('by') == 'role' and not arguments['locator'].get('role'):
            raise ValueError('角色定位需要 role')
        if arguments.get('full_page') and arguments.get('locator'):
            raise ValueError('整页截图与局部定位不能同时使用')
    if tool == 'browser_snapshot' and arguments.get('locator', {}).get('by') == 'role' and not arguments['locator'].get('role'):
        raise ValueError('角色定位需要 role')
    if tool == 'schedule':
        if arguments['action'] != 'create' and not arguments.get('task_id'):
            raise ValueError('管理已有任务必须提供 task_id')
        if arguments['action'] == 'create' and any(not arguments.get(key) for key in ('name', 'kind', 'prompt', 'trigger')):
            raise ValueError('创建任务需要 name、kind、prompt、trigger')
    return arguments
