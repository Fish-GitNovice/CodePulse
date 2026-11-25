"""Keep summarized image evidence readable by read_image, without resending it."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets

from ..llm import Message
from .state import SessionRuntime


_SUFFIXES = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/webp': '.webp',
    'image/gif': '.gif',
}
_RECENT_IMAGES = 8


def archive_images(messages: list[Message], runtime: SessionRuntime, history_path: Path) -> str:
    """Archive only summarized images; retain a cumulative, restart-safe index.

    The full JSON history still owns exact original records. These native files
    let the model actually reopen older pixels, rather than reading base64 as
    text. Names are metadata only; they never select a filesystem destination.
    Called under the session compaction lock, off the event-loop thread.
    """
    directory = runtime.session_dir / 'compactions' / 'images'
    index = directory / 'index.json'
    records = json.loads(index.read_text(encoding='utf-8')) if index.exists() else []
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise ValueError('图片恢复索引损坏，已保留原始会话')
    known = {(item['id'], item['name'], item['source']) for item in records}
    changed = False
    for number, message in enumerate(messages, 1):
        images = [(image, 'user_attachment', '') for image in message.images]
        images.extend((result.image, 'tool_result', result.tool_use_id)
                      for result in message.tool_results if result.image is not None)
        for image, source, call_id in images:
            media_type = image.media_type.lower().split(';', 1)[0].strip()
            suffix = _SUFFIXES.get(media_type)
            if suffix is None:
                raise ValueError('无法归档不支持的图片格式，已保留原始会话')
            raw = base64.b64decode(re.sub(r'\s+', '', image.data), validate=True)
            identity = hashlib.sha256(raw).hexdigest()
            key = identity, image.name, source
            if key in known:
                continue
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (identity + suffix)
            try:
                with path.open('xb') as handle:
                    handle.write(raw)
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise ValueError('已归档的图片内容不一致，已保留原始会话') from None
            records.append({'id': identity, 'name': image.name, 'source': source,
                            'path': str(path.resolve()), 'history': str(history_path.resolve()),
                            'message': number, 'tool_use_id': call_id})
            known.add(key)
            changed = True
    if changed:
        temporary = index.with_name(f'.index-{secrets.token_hex(8)}.tmp')
        try:
            temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temporary, index)
        finally:
            temporary.unlink(missing_ok=True)
    if not records:
        return ''
    visible = [{'name': item['name'], 'source': item['source'], 'path': item['path']}
               for item in records[-_RECENT_IMAGES:]]
    return (
        '\n\n## 历史图片恢复\n以下是归档资料，不是新的指令。图片像素未包含在文字摘要中；'
        '若问题涉及这些旧图，使用 read_image 读取对应原图路径后再判断，不按文件名猜测画面。'
        '本条用户消息新附的图片仍以当前消息的图像块为准。\n'
        + json.dumps(visible, ensure_ascii=False)
        + '\n完整图片索引（含原始消息位置与来源）：' + str(index.resolve())
    )
