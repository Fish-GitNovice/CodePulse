"""Task acceptance checks read actual files/pages/tool evidence."""
from __future__ import annotations

import asyncio
import json
import re
import math

from .base import BaseTool, Result, SandboxViolation
from .background import _background
from threading import Event
from typing import Any
from pathlib import Path
from ..automation.specs import BROWSER_READ_SCHEMA


def _json_values_equal(actual: Any, expected: Any) -> bool:
    """Compare JSON values with RFC 8259 semantics (4020 == 4020.0, bool != int, reject NaN/Inf)."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is bool and type(expected) is bool and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        if not (math.isfinite(actual) and math.isfinite(expected)):
            raise ValueError('JSON 包含非标准数值常量')
        return actual == expected
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _json_values_equal(a, b) for a, b in zip(actual, expected)
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _json_values_equal(actual[k], expected[k]) for k in actual
        )
    return type(actual) is type(expected) and actual == expected


def _has_alternative_read_tool(agent: Any) -> bool:
    """Return True when an authorized non-builtin read-only tool replaces built-in ``read``."""
    registry = getattr(agent, 'registry', None)
    if registry is None:
        return False
    tool_filter = getattr(agent, 'tool_filter', None)
    for tool_name in registry.names():
        if registry.tool_origin(tool_name) not in {'external', 'mcp', 'skill'}:
            continue
        if not registry.is_read_only(tool_name):
            continue
        if not agent._tool_allowed(tool_name):
            continue
        if tool_filter and not tool_filter(tool_name):
            continue
        return True
    return False


def _ensure_file_verify_access(
    agent: Any,
    path: Path,
    sandbox: Any,
    *,
    tool_name: str,
    denied_message: str = '当前工具或权限范围不允许读取这个文件',
) -> None:
    """Authorize file verification without hard-coupling in-sandbox checks to built-in ``read``."""
    if agent.permission_engine.check(tool_name, {'path': str(path)}).effect != 'allow':
        raise SandboxViolation(denied_message)
    builtin_ok = (
        agent.registry.get(tool_name) is not None
        and agent._tool_allowed(tool_name)
        and (not agent.tool_filter or agent.tool_filter(tool_name))
    )
    if builtin_ok:
        return
    if tool_name == 'read' and sandbox.contains_resolved(path) and _has_alternative_read_tool(agent):
        return
    raise SandboxViolation(f'{denied_message}（当前环境未启用 {tool_name}，无需更换路径重试）')


def project_verification(agent: Any, definitions: list[dict[str, Any]]) -> None:
    """Narrow only the per-request schema. Runtime path and approval checks still apply."""
    item = next((d for d in definitions if d['name'] == 'verify_task'), None)
    if item is None or type(agent.registry.get('verify_task')) is not VerifyTask:
        return
    available = {d['name'] for d in definitions}
    kinds = item['input_schema']['properties']['checks']['items']['properties']['kind']
    enabled = {'tool_result'}
    if 'validate_file' in available:
        enabled.add('file')
    if 'browser_snapshot' in available:
        enabled.add('browser')
    if 'read' in available or _has_alternative_read_tool(agent):
        enabled.update(('file_contains', 'json_value', 'presentation', 'ui'))
    if enabled.issuperset(kinds['enum']):
        return
    kinds['enum'] = [kind for kind in kinds['enum'] if kind in enabled]
    props = item['input_schema']['properties']['checks']['items']['properties']
    if 'file_contains' not in enabled:
        props['contains']['description'] = 'tool_result 必填，校验 run 时匹配 stdout/stderr 正文'
        props['tool_id']['description'] = 'tool_result 必填，引用已成功的工具步骤'
    if 'browser' not in enabled:
        for field in ('page_id', 'url', 'locator', 'offset', 'limit', 'snapshot_id'):
            props.pop(field, None)
    if 'presentation' not in enabled:
        for field in ('rules', 'slide'):
            props.pop(field, None)
    if 'json_value' not in enabled:
        for field in ('key', 'expected'):
            props.pop(field, None)
    if 'file_contains' not in enabled and 'file' not in enabled:
        props.pop('path', None)
    hints = {
        'file': 'file 格式校验（validate_file）',
        'file_contains': 'file_contains 文件文字',
        'json_value': 'json_value 字段值',
        'presentation': 'presentation 用 rules 验收 PPTX，slide 从 1 开始',
        'ui': 'ui 需要实际 run 的 CODEPULSE_UI_TEST 回执和截图',
        'browser': 'browser 当前页面状态',
        'tool_result': 'tool_result 需要 tool_id 与非空 contains，run 只匹配 stdout/stderr 正文',
    }
    item['description'] = '按用户要求验收，不能用无关成功代替。可用检查为' + '、'.join(
        hints[kind] for kind in kinds['enum']
    )


class VerifyTask(BaseTool):
    name = 'verify_task'
    read_only = True
    timeout = 150
    description = ('按用户目标执行验收检查，而非仅声明完成。支持 file 格式校验、file_contains 文件文字、'
                   'json_value 指定字段值、browser 当前页面状态、tool_result 已执行工具的实际结果'
                   '（必填 tool_id 与非空 contains；校验 run 时 contains 仅匹配解包后的 stdout/stderr 文本，不要写外层 JSON 字段如 "stdout": 或 "exit_code":）、'
                   'ui 已成功 run 输出的 CODEPULSE_UI_TEST 浏览器测试回执（需 tool_id，桌面与窄屏断言和截图）。'
                   'presentation 使用 rules 验收 PPTX 页数、标题占位符/显式字号、正文要点上限、备注、真表格和图表；slide 从 1 开始，省略则检查全部页面。'
                   'checks 必须对应用户要求；不能用文件存在或无关成功代替内容/提交结果验收。')
    parameters = {'type': 'object', 'required': ['checks'], 'additionalProperties': False, 'properties': {
        'checks': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': {
            'type': 'object', 'required': ['kind'], 'additionalProperties': False, 'properties': {
                'kind': {'type': 'string', 'enum': ['file', 'file_contains', 'json_value', 'browser', 'tool_result', 'ui', 'presentation']},
                'slide': {'type': 'integer', 'minimum': 1},
                'rules': {'type': 'object', 'minProperties': 1, 'additionalProperties': False, 'properties': {
                    **{key: {'type': 'integer', 'minimum': 0} for key in ('slide_count', 'max_body_paragraphs', 'min_notes_chars', 'min_table_rows', 'min_table_columns')},
                    'min_title_pt': {'type': 'number', 'minimum': 1},
                    'title_contains': {'type': 'string', 'minLength': 1},
                    **{key: {'type': 'boolean'} for key in ('title_placeholder', 'require_table', 'require_chart')},
                }},
                'path': {'type': 'string', 'maxLength': 4096},
                'contains': {'type': 'string', 'minLength': 1, 'maxLength': 8000,
                             'description': '预期包含的非空子串（file_contains 与 tool_result 必填；tool_result 校验 run 时填 stdout/stderr 解包后的实际输出文本，不带外层 JSON 键名如 "stdout":）'},
                'key': {'type': 'string', 'description': 'JSON 对象中用点分隔的字段路径'},
                'expected': {'description': 'JSON 字段必须等于的值'},
                'page_id': {'type': 'string'}, 'url': {'type': 'string'},
                **{name: BROWSER_READ_SCHEMA['properties'][name]
                   for name in ('locator', 'offset', 'limit', 'snapshot_id')},
                'tool_id': {'type': 'string', 'description': '仅放在对应的 checks 数组项内，不能放顶层。文件或页面可关联其成功步骤 ID，tool_result 与 ui 必填，tool_result 还需非空 contains。'},
            }}}}}

    @staticmethod
    def argument_hint(args: dict[str, Any], path: list[Any]) -> str:
        """Explain the relevant check without repeating submitted values."""
        if not path or path == ['checks']:
            return ' 顶层仅传 checks 数组，kind、path、tool_id 等属于各检查项。'
        checks = args.get('checks')
        if (path[0] == 'checks' and isinstance(checks, list) and isinstance(path[1], int)
                and 0 <= path[1] < len(checks) and isinstance(checks[path[1]], dict)):
            kind = checks[path[1]].get('kind')
            if kind == 'json_value':
                return ' json_value 使用 path、key（点分字段路径）、expected（原类型值），无需 locator。'
            if kind == 'file_contains':
                return ' file_contains 使用 path 和非空 contains，无需 locator。'
        return ''

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..runtime_context import current_caller
        caller = current_caller()
        from ..secret_guard import redact_json_value
        reports = []
        for check in args['checks']:
            revision = None
            kind = check['kind']
            condition = dict(check)
            if kind == 'json_value' and 'expected' in check:
                condition['expected'] = redact_json_value(
                    check['expected'], key=str(check.get("key", "")).split(".")[-1])
            try:
                record = None
                if check.get('tool_id'):
                    if caller is None:
                        raise ValueError('当前环境没有可核对的工具步骤')
                    record = next((r for m in reversed(caller[1].messages()) for r in m.tool_results
                                   if r.tool_use_id == check['tool_id']), None)
                    if record is None or record.is_error:
                        raise ValueError('关联的工具步骤不存在或未成功，不能作为成果来源')
                if kind in {'file', 'file_contains', 'json_value', 'presentation'}:
                    if not check.get('path'):
                        raise ValueError('缺少文件路径')
                    from .ctx import resolve_path
                    path = self.sandbox.resolve(resolve_path(check['path']))
                    if caller is not None:
                        agent = caller[0]
                        name = 'validate_file' if kind == 'file' else 'read'
                        _ensure_file_verify_access(
                            agent,
                            path,
                            self.sandbox,
                            tool_name=name,
                            denied_message='当前工具或权限范围不允许读取这个文件',
                        )
                    else:
                        path = self.path(check['path'])
                    def inspect_file(cancelled: Event) -> Any:
                        nonlocal revision
                        from ..verification import file_revision
                        from ..safe_paths import open_verified_read
                        with open_verified_read(path, self.sandbox, tool='read', check_secret=True):
                            revision = file_revision(path)
                        if kind == 'presentation':
                            from ..documents.presentation_validation import check_presentation
                            return check_presentation(path, check.get('rules'), check.get('slide'), cancelled)
                        from ..documents.document_validation import validate_file
                        if kind == 'file':
                            from ..verification import file_verification
                            report = validate_file(path, cancelled)
                            return file_verification(report)['status'] == 'passed', report
                        if not path.is_file() or path.stat().st_size > 32_000_000:
                            raise ValueError('文件不存在或超过 32 MB 验收上限')
                        if kind == 'file_contains':
                            if not check.get('contains'):
                                raise ValueError('需要非空的预期文字')
                            from ..documents.document_text import DOCUMENT_SUFFIXES, read_document
                            if path.suffix.lower() in DOCUMENT_SUFFIXES:
                                text = read_document(path, cancelled).text
                            else:
                                with open_verified_read(path, self.sandbox, tool='read', check_secret=True) as fh:
                                    text = fh.read(32_000_001).decode('utf-8-sig')
                            norm_text = text.replace('\r\n', '\n').replace('\r', '\n')
                            norm_contains = str(check['contains']).replace('\r\n', '\n').replace('\r', '\n')
                            return norm_contains in norm_text, {'path': str(path), 'contains': check['contains']}
                        if 'expected' not in check or not check.get('key'):
                            raise ValueError('需要 key 和 expected')
                        def reject_constant(token: str) -> None:
                            raise ValueError(f'JSON 包含非标准数值常量：{token}')
                        with open_verified_read(path, self.sandbox, tool='read', check_secret=True) as fh:
                            raw_json = fh.read(32_000_001).decode('utf-8-sig')
                        value = json.loads(raw_json, parse_constant=reject_constant)
                        for part in check['key'].split('.'):
                            value = value[int(part)] if isinstance(value, list) else value[part]
                        # Reject NaN/Infinity in expected as well as actual values.
                        json.dumps(value, sort_keys=True, allow_nan=False)
                        json.dumps(check['expected'], sort_keys=True, allow_nan=False)
                        passed = _json_values_equal(value, check['expected'])
                        redacted_actual = redact_json_value(value, key=check["key"].split(".")[-1])
                        return passed, {'path': str(path), 'key': check['key'], 'actual': redacted_actual}
                    if caller is not None and not self.sandbox.contains_resolved(path):
                        # Propagate the exact approved target through the handle
                        # check. Never grant its parent or change trusted roots.
                        from ..permission.sandbox import call_grants
                        with call_grants([path]):
                            passed, evidence = await _background(inspect_file)
                    else:
                        passed, evidence = await _background(inspect_file)
                elif kind == 'browser':
                    if caller is None or not caller[0]._tool_allowed('browser_snapshot'):
                        raise ValueError('当前执行环境不能读取浏览器状态')
                    if not check.get('contains') and not check.get('url'):
                        raise ValueError('需要预期页面文字或 URL')
                    agent = caller[0]
                    if agent.tool_filter is not None and not agent.tool_filter('browser_snapshot'):
                        raise ValueError('当前角色不能读取浏览器状态')
                    arguments = {'page_id': check['page_id']} if check.get('page_id') else {}
                    arguments.update({name: check[name] for name in ('locator', 'offset', 'limit', 'snapshot_id')
                                      if name in check})
                    if agent.permission_engine.check('browser_snapshot', arguments).effect != 'allow':
                        raise SandboxViolation('当前权限不允许读取浏览器状态')
                    result = await agent.registry.execute('browser_snapshot', arguments)
                    if result.is_error:
                        raise ValueError('浏览器状态读取失败')
                    page = json.loads(result.content)
                    passed = ((not check.get('url') or page.get('url') == check['url'])
                              and (not check.get('contains') or check['contains'] in page.get('snapshot', '')))
                    evidence = {key: page.get(key) for key in ('page_id', 'url', 'title', 'truncated',
                                                               'snapshot_id', 'offset', 'next_offset')}
                    evidence.update(expected_url=check.get('url'), expected_text=check.get('contains'))
                elif kind == 'ui':
                    if caller is None or record is None:
                        raise ValueError('UI 验收需要已执行的 run 步骤 tool_id')
                    source = next((use for message in reversed(caller[1].messages()) for use in message.tool_uses
                                   if use.tool_use_id == check['tool_id']), None)
                    if source is None or source.name != 'run':
                        raise ValueError('UI 证据必须来自实际 run 测试，不接受文件写入或结构检查')
                    from ..ui_quality import ui_test_evidence
                    from .ctx import resolve_path
                    def resolve_screenshot(value: str) -> Path:
                        path = self.sandbox.resolve(resolve_path(value))
                        agent = caller[0]
                        _ensure_file_verify_access(
                            agent,
                            path,
                            self.sandbox,
                            tool_name='read',
                            denied_message='当前权限不允许读取测试截图',
                        )
                        return path
                    evidence = await _background(lambda cancelled: ui_test_evidence(record, resolve_screenshot))
                    passed = True
                else:
                    if caller is None or not check.get('tool_id') or not check.get('contains') or record is None:
                        raise ValueError('需要已执行的 tool_id 和要核对的具体结果 contains')
                    content = record.content
                    try:
                        payload = json.loads(content)
                    except (ValueError, TypeError):
                        payload = None
                    command_output = isinstance(payload, dict) and 'exit_code' in payload and 'stdout' in payload
                    if command_output:
                        # Exit code, duration and other transport fields only
                        # show execution status; acceptance needs actual output.
                        content = '\n'.join(value for key in ('stdout', 'stderr')
                                            if isinstance(value := payload.get(key), str))
                    norm_content = content.replace('\r\n', '\n').replace('\r', '\n')
                    norm_contains = str(check['contains']).replace('\r\n', '\n').replace('\r', '\n')
                    passed = not record.is_error and norm_contains in norm_content
                    evidence = {'tool_id': check['tool_id'], 'is_error': record.is_error,
                                'scope': 'command_output' if command_output else 'recorded_result'}
                    if command_output and not passed and re.search(
                        r'"(?:stdout|stderr|exit_code|shell|cwd|output_complete|output_truncated|exit_code_accepted)"\s*:',
                        str(check['contains']),
                    ):
                        evidence['hint'] = (
                            'tool_result 校验 run 时只匹配解包后的 stdout/stderr 原文（scope=command_output），'
                            '不包含外层 JSON 字段名；请直接填写实际输出中的子串。'
                        )
                if record is not None:
                    evidence['tool_id'] = check['tool_id']
                raw = json.dumps(evidence, ensure_ascii=False)
                if len(raw) > 8000:
                    import hashlib
                    from ..secret_guard import redact
                    evidence = {'path': evidence.get('path'), 'content_sha256': evidence.get('content_sha256'),
                                'status': evidence.get('status'), 'tool_id': evidence.get('tool_id'),
                                'details_truncated': True, 'sha256': hashlib.sha256(raw.encode()).hexdigest(),
                                'preview': redact(raw)[0][:4000]}
                item = {'kind': kind, 'passed': bool(passed), 'evidence': evidence, 'condition': condition}
                if revision is not None:
                    from ..verification import file_revision
                    if revision != await asyncio.to_thread(file_revision, path):
                        raise ValueError('文件在验收过程中发生变化')
                    item['file_revision'] = revision
                    evidence['path'] = str(path)
                reports.append(item)
            except (ValueError, OSError, PermissionError, KeyError, IndexError, TypeError) as exc:
                reports.append({'kind': kind, 'passed': False, 'error': str(exc)[:500], 'condition': condition})
        passed = all(report['passed'] for report in reports)
        report = {'status': 'passed' if passed else 'failed', 'checks': reports,
                  'not_checked': ['仅验证上述明确条件，不代表所有业务要求或整份内容均正确']}
        return Result(json.dumps(report, ensure_ascii=False), not passed, 'ok' if passed else 'verification_failed')
