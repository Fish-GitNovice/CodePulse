"""产物判定：谁是用户要的成品，与界面无关。

这一层刻意不碰 Qt——后台定时任务进程（``automation``）要在无人值守的执行里
登记产物，而它是「没有聊天界面」的独立服务；判定逻辑一旦依赖 PySide6，
后台就得为了认一个路径把整套界面依赖拉起来。

界面部分（卡片、面板、图标）在 :mod:`desktop_artifacts`，它从这里取判定。
"""
from __future__ import annotations

from pathlib import Path
import json

from .toolnames import canonical_tool_name

# 媒体生成工具的输出就是用户要的东西，不需要再显式声明。
IMPLICIT_ARTIFACT_TOOLS = frozenset({
    'generate_image',
    'generate_video',
    'mcp__comfyui__generate_image',
    'mcp__comfyui__generate_video',
})
ARTIFACT_TOOLS = frozenset({'deliver'}) | IMPLICIT_ARTIFACT_TOOLS


def artifact_path(name, arguments, content, is_error, root):
    name = canonical_tool_name(name)
    if name not in ARTIFACT_TOOLS:
        return None
    arguments = arguments if isinstance(arguments, dict) else {}
    raw = arguments.get('path')
    if name in IMPLICIT_ARTIFACT_TOOLS:
        if is_error:
            return None
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or data.get('status') != 'ok':
            return None
        raw = data.get('path')
    elif is_error:
        # 校验没通过的成品仍然是用户要的那个文件：卡片保留并标注「校验未通过」，
        # 否则入口连同文件名一起消失，用户只看到一句「部分完成」。
        # 文件不存在、交付的是目录这类错误没有可交付的东西，照旧不出卡片。
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return None
        verification = data.get('verification') if isinstance(data, dict) else None
        if not isinstance(verification, dict) or verification.get('status') != 'failed':
            return None
        raw = data.get('path') or raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        path = Path(raw).expanduser()
        return (path if path.is_absolute() else Path(root) / path).resolve()
    except (OSError, ValueError):
        return None


def verification_note(content):
    """交付声明的补充说明：读不到内容或结构没过时，卡片上要写清楚是哪一种。"""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return ''
    verification = data.get('verification') if isinstance(data, dict) else None
    if not isinstance(verification, dict):
        return ''
    # Only show a positive file-check label when it has real validator evidence;
    # a model's bare "passed" declaration does not establish that a file was read.
    checks = verification.get('checks')
    if verification.get('status') == 'passed' and isinstance(checks, list):
        for check in checks:
            if (isinstance(check, dict) and check.get('kind') == 'file' and check.get('passed')
                    and isinstance(check.get('evidence'), dict)
                    and check['evidence'].get('status') == 'structure_valid'):
                from .verification import file_verification
                if file_verification(check['evidence'])['status'] == 'partial':
                    return '部分检查完成'
                return '文件检查通过'
    return {'unverified': '内容未校验', 'unsupported': '格式未校验', 'failed': '校验未通过',
            'partial': '部分检查完成'}.get(
        verification.get('status'), '')


def validation_update(name, arguments, content, root):
    """An explicit later check may update an existing artifact, never create one."""
    if canonical_tool_name(name) != 'validate_file':
        return None
    try:
        report = json.loads(content)
        if not isinstance(report, dict) or 'status' not in report:
            return None
        raw = arguments.get('path')
        if not isinstance(raw, str) or not raw.strip():
            return None
        path = (Path(root) / Path(raw).expanduser()).resolve()
        if report.get('path') and (Path(root) / report['path']).resolve() != path:
            return None
        from .verification import file_verification
        note = verification_note(json.dumps({'verification': file_verification(report)}))
        return path, note
    except (TypeError, ValueError, OSError):
        return None


def validation_updates(name, arguments, content, root):
    """File acceptance and standalone validation update the same saved cards."""
    if canonical_tool_name(name) != 'verify_task':
        update = validation_update(name, arguments, content, root)
        return [update] if update is not None else []
    try:
        report = json.loads(content)
        requested = {(Path(root) / Path(check['path']).expanduser()).resolve()
                     for check in arguments.get('checks', [])
                     if check.get('kind') == 'file' and check.get('path')}
        updates = []
        for check in report.get('checks', []):
            evidence = check.get('evidence', {})
            if check.get('kind') != 'file' or not evidence.get('path'):
                continue
            path = (Path(root) / evidence['path']).resolve()
            if path in requested:
                update = validation_update('validate_file', {'path': str(path)}, json.dumps(evidence), root)
                if update is not None:
                    if not check.get('passed') and update[1] == '文件检查通过':
                        # Bounded tool output may omit layout/calculation detail.
                        # The acceptance check's failure must still be retained.
                        update = path, '部分检查完成'
                    updates.append(update)
        return updates
    except (TypeError, ValueError, OSError, AttributeError):
        return []


def history_artifact_entries(history, root):
    """按出现顺序返回 ``(路径, 标注)``；同一路径只留最后一次。

    定时任务要把标注一起存下来（后台进程没有界面，重开时只能靠存下的数据
    还原卡片），工作台只要路径。
    """
    calls, entries = {}, {}
    artifact_names = ARTIFACT_TOOLS | {'validate_file', 'verify_task'}
    resolved_root = None
    for message in history:
        for call in message.tool_uses:
            if canonical_tool_name(call.name) in artifact_names:
                calls[call.tool_use_id] = call
        if not calls:
            continue
        for result in message.tool_results:
            call = calls.get(result.tool_use_id)
            if call is None:
                continue
            if resolved_root is None:
                resolved_root = Path(root).resolve()
            content, failed = result.content, result.is_error
            if isinstance(content, str) and content.lstrip().startswith('{'):
                try:
                    envelope = json.loads(content)
                    if isinstance(envelope, dict) and 'content' in envelope:
                        content = envelope['content']
                        failed = failed or envelope.get('is_error', False)
                except (TypeError, ValueError):
                    pass
            updates = validation_updates(call.name, call.input, content, resolved_root)
            for path, note in updates:
                if path in entries:
                    entries[path] = note
            if updates:
                continue
            path = artifact_path(call.name, call.input, content, failed, resolved_root)
            if path is not None:
                entries[path] = verification_note(content)
    return list(entries.items())


def history_artifacts(history, root):
    return [path for path, _note in history_artifact_entries(history, root)]
