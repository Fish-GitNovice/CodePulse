"""Keep summarized image evidence readable by read_image, without resending it."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re

from ..llm import ImageBlock, Message
from ..mutations import atomic_write, win_long_path
from .state import SessionRuntime


_SUFFIXES = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/webp': '.webp',
    'image/gif': '.gif',
}
_RECENT_IMAGES = 8
_FILENAME_HASH_LEN = 24


def _magic_suffix(data: bytes) -> str | None:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if len(data) >= 12 and data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return '.webp'
    return None


def _write_image_file(directory: Path, image: ImageBlock, *, require_magic: bool = False) -> tuple[str, Path] | None:
    media_type = image.media_type.lower().split(';', 1)[0].strip()
    suffix = _SUFFIXES.get(media_type)
    if suffix is None:
        if require_magic:
            return None
        raise ValueError('无法归档不支持的图片格式，已保留原始会话')
    try:
        raw = base64.b64decode(re.sub(r'\s+', '', image.data), validate=True)
    except (ValueError, TypeError):
        if require_magic:
            return None
        raise
    detected = _magic_suffix(raw)
    if require_magic:
        if detected is None:
            return None
        suffix = detected
    identity = hashlib.sha256(raw).hexdigest()
    # Keep filenames compact while recording the full 64-char SHA-256 in metadata.
    win_long_path(directory).mkdir(parents=True, exist_ok=True)
    path = directory / (identity[:_FILENAME_HASH_LEN] + suffix)
    target = win_long_path(path)
    try:
        with target.open('xb') as handle:
            handle.write(raw)
    except FileExistsError:
        if target.read_bytes() != raw:
            raise ValueError('已归档的图片内容不一致，已保留原始会话') from None
    return identity, path


def materialize_user_images(
    messages: list[Message],
    runtime: SessionRuntime,
    *,
    directory: Path | None = None,
) -> list[dict[str, str]]:
    """Persist user-attached images inside the session directory for tool reference.

    Content-addressed writes are idempotent across iterations; non-image test
    placeholders are skipped without failing the turn.
    """
    target_dir = directory if directory is not None else runtime.session_dir / 'attachments'
    records: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for message in messages:
        if message.role != 'user' or not message.images:
            continue
        for image in message.images:
            try:
                written = _write_image_file(target_dir, image, require_magic=True)
            except (OSError, ValueError):
                continue
            if written is None:
                continue
            _, path = written
            resolved = str(path.resolve())
            key = (image.name, resolved)
            if key in seen:
                continue
            seen.add(key)
            records.append({'name': image.name, 'path': resolved})
    return records[-_RECENT_IMAGES:]


def render_user_images_block(records: list[dict[str, str]]) -> str:
    """Format persisted user attachment paths so read_image/review_ui can cite them."""
    if not records:
        return ''
    lines = [
        '【本会话用户附件图片路径】',
        '以下为本会话中用户附带图片的本地落盘路径（只读参考，文件名只用于区分附件，不代表画面内容）。'
        '如需调用 review_ui(reference_path=...) 做同屏参考对比，或用 read_image 重读原图，可直接使用这些路径：',
    ]
    for index, item in enumerate(records, 1):
        lines.append(f'- [Image #{index}] {json.dumps(item["name"], ensure_ascii=False)}: {item["path"]}')
    return '\n'.join(lines)


def archive_images(messages: list[Message], runtime: SessionRuntime, history_path: Path) -> str:
    """Archive only summarized images; retain a cumulative, restart-safe index.

    The full JSON history still owns exact original records. These native files
    let the model actually reopen older pixels, rather than reading base64 as
    text. Names are metadata only; they never select a filesystem destination.
    Called under the session compaction lock, off the event-loop thread.
    """
    directory = runtime.session_dir / 'compactions' / 'images'
    index = directory / 'index.json'
    index_io = win_long_path(index)
    records = json.loads(index_io.read_text(encoding='utf-8')) if index_io.exists() else []
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise ValueError('图片恢复索引损坏，已保留原始会话')
    known = {(item['id'], item['name'], item['source']) for item in records}
    changed = False
    for number, message in enumerate(messages, 1):
        images = [(image, 'user_attachment', '') for image in message.images]
        images.extend((result.image, 'tool_result', result.tool_use_id)
                      for result in message.tool_results if result.image is not None)
        for image, source, call_id in images:
            written = _write_image_file(directory, image, require_magic=True)
            if written is None:
                continue
            identity, path = written
            key = identity, image.name, source
            if key in known:
                continue
            records.append({'id': identity, 'name': image.name, 'source': source,
                            'path': str(path.resolve()), 'history': str(history_path.resolve()),
                            'message': number, 'tool_use_id': call_id})
            known.add(key)
            changed = True
    if changed:
        atomic_write(index, json.dumps(records, ensure_ascii=False, indent=2))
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
