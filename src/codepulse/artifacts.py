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
IMPLICIT_ARTIFACT_TOOLS = frozenset({'generate_image', 'generate_video'})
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
    return {'unverified': '内容未校验', 'unsupported': '格式未校验', 'failed': '校验未通过'}.get(
        verification.get('status'), '')


def history_artifact_entries(history, root):
    """按出现顺序返回 ``(路径, 标注)``；同一路径只留最后一次。

    定时任务要把标注一起存下来（后台进程没有界面，重开时只能靠存下的数据
    还原卡片），工作台只要路径。
    """
    calls, entries = {}, {}
    for message in history:
        for call in message.tool_uses:
            calls[call.tool_use_id] = call
        for result in message.tool_results:
            call = calls.get(result.tool_use_id)
            if call is None or canonical_tool_name(call.name) not in ARTIFACT_TOOLS:
                continue
            content, failed = result.content, result.is_error
            try:
                envelope = json.loads(content)
                if isinstance(envelope, dict) and 'content' in envelope:
                    content = envelope['content']
                    failed = failed or envelope.get('is_error', False)
            except (TypeError, ValueError):
                pass
            path = artifact_path(call.name, call.input, content, failed, root)
            if path is not None:
                entries[path] = verification_note(content)
    return list(entries.items())


def history_artifacts(history, root):
    return [path for path, _note in history_artifact_entries(history, root)]
