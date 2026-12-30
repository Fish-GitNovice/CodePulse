"""Keep summarized image evidence readable by read_image, without resending it."""
from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ..llm import ImageBlock, Message
from ..mutations import atomic_write, atomic_write_bytes, file_lock, win_long_path
from ..safe_paths import is_link, plain_child
from ..secret_guard import redact, redact_json_value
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
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_HISTORY_FILES = 256
MAX_IMAGE_FILES = 8192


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


def _write_image_file(
    directory: Path, image: ImageBlock, *, require_magic: bool = False, transaction: ImageArchive | None = None,
    canonical_only: bool = False,
) -> tuple[str, Path] | None:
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
    if canonical_only and base64.b64encode(raw).decode('ascii') != image.data:
        return None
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
            if transaction is not None:
                transaction.created.append(target)
                transaction.reserve(len(raw), image=True)
            handle.write(raw)
    except FileExistsError:
        if is_link(target) or target.stat().st_size != len(raw) or target.read_bytes() != raw:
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


@dataclass
class ImageArchive:
    index: Path
    original: bytes | None
    used: int = 0
    images: int = 0
    histories: int = 0
    created: list[Path] = field(default_factory=list)
    pending: str | None = None
    published: bool = False

    def reserve(self, size: int, *, image: bool = False) -> None:
        self.used += size
        self.images += int(image)
        if self.used > MAX_ARCHIVE_BYTES or self.images > MAX_IMAGE_FILES:
            raise ValueError('会话压缩归档已达容量上限，请新建会话，现有历史与归档已保留')

    def publish(self) -> None:
        if self.pending is not None:
            self.reserve(len(self.pending.encode('utf-8')) - len(self.original or b''))
            atomic_write(self.index, self.pending)
        self.published = True

    def serialize_history(self, messages: list[Message]) -> str:
        if self.histories >= MAX_HISTORY_FILES:
            raise ValueError('会话压缩归档已达数量上限，请新建会话，现有历史与归档已保留')
        rows = []
        for message in messages:
            row = asdict(message)
            for item in _image_fields(row):
                image = ImageBlock(**item)
                written = _write_image_file(self.index.parent, image, require_magic=True,
                                            transaction=self, canonical_only=True)
                if written is not None:
                    digest, path = written
                    item.update(data='', archive_image=path.name, sha256=digest)
            rows.append(_sanitize_history_row(row))
        data = json.dumps(rows, ensure_ascii=False, separators=(',', ':'))
        self.reserve(len(data.encode('utf-8')))
        return data


def _sanitize_history_row(row: dict[str, Any]) -> dict[str, Any]:
    """Redact credentials in archived message payloads while keeping IDs and image refs intact."""
    if 'content' in row:
        row['content'] = redact_json_value(row['content'])
    for tb in row.get('thinking_blocks') or []:
        if isinstance(tb, dict):
            if isinstance(tb.get('thinking'), str):
                tb['thinking'] = redact(tb['thinking'])[0]
            if isinstance(tb.get('text'), str):
                tb['text'] = redact(tb['text'])[0]
    for use in row.get('tool_uses') or []:
        if isinstance(use, dict) and 'input' in use:
            use['input'] = redact_json_value(use['input'])
    for result in row.get('tool_results') or []:
        if isinstance(result, dict) and isinstance(result.get('content'), str):
            result['content'] = redact(result['content'])[0]
    return row


def _image_fields(row: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield from row.get('images', [])
    for result in row.get('tool_results', []):
        if result.get('image') is not None:
            yield result['image']


def prune_unreferenced_images(directory: Path, histories: list[Path], protected: str = "") -> None:
    """Only retire generated blobs whose owning history was rotated away.

    Run under the compaction transaction lock after a successful commit. A
    malformed index or unreadable retained history must leave all blobs intact.
    """
    folder = directory / "images"
    index = folder / "index.json"
    if not index.is_file() or is_link(folder) or is_link(index):
        return
    records = json.loads(index.read_bytes())
    if not isinstance(records, list) or not records:
        return
    filenames = re.compile(r'[0-9a-f]{24}\.(?:png|jpe?g|gif|webp)')
    live = set(filenames.findall(protected))
    for history in histories:
        if is_link(history) or history.stat().st_size > MAX_ARCHIVE_BYTES:
            return
        # History contains both archive_image fields and recovery paths in text.
        data = history.read_text(encoding="utf-8")
        if not isinstance(json.loads(data), list):
            return
        live.update(filenames.findall(data))
    retained = {history.name for history in histories}
    candidates = set()
    for record in records:
        name = Path(record["path"]).name
        owner = Path(record["history"])
        if (not filenames.fullmatch(name) or not re.fullmatch(r'[0-9a-f]{64}', record["id"])
                or not name.startswith(record["id"][:_FILENAME_HASH_LEN]) or owner.name in retained
                or owner.suffix != '.json' or owner.parent.name != directory.name
                or Path(record["path"]).parent.name != folder.name):
            live.add(name)
        else:
            candidates.add(name)
    stale = candidates - live
    if not stale:
        return
    remaining = [r for r in records if Path(r["path"]).name not in stale]
    atomic_write(index, json.dumps(remaining, ensure_ascii=False, indent=2))
    for name in stale:
        path = folder / name
        if not is_link(path):
            path.unlink(missing_ok=True)


def load_compaction_history(path: Path) -> list[dict[str, Any]]:
    """Reconstruct image payloads in new histories and accept legacy inline images."""
    target = win_long_path(path)
    if is_link(target) or target.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError('历史归档不可用或超过上限')
    rows = json.loads(target.read_bytes())
    if not isinstance(rows, list):
        raise ValueError('历史归档不是消息列表')
    restored: dict[tuple[str, str], str] = {}
    remaining = MAX_ARCHIVE_BYTES
    for row in rows:
        for item in _image_fields(row):
            if 'archive_image' not in item:
                continue
            name, digest = item.pop('archive_image'), item.pop('sha256')
            if (not re.fullmatch(r'[0-9a-f]{64}', digest) or item.get('data') != ''
                    or name not in {digest[:_FILENAME_HASH_LEN] + suffix for suffix in _SUFFIXES.values()}):
                raise ValueError('历史归档图片引用无效')
            key = (name, digest)
            if key not in restored:
                source = plain_child(target.parent, Path('images') / name)
                remaining -= source.stat().st_size
                if remaining < 0:
                    raise ValueError('历史归档图片超出容量上限')
                raw = source.read_bytes()
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError('历史归档图片校验失败')
                restored[key] = base64.b64encode(raw).decode('ascii')
            item['data'] = restored[key]
    return rows


@contextmanager
def image_archive_transaction(runtime: SessionRuntime) -> Iterator[ImageArchive]:
    """Serialize writers through history replacement. Undo only our own writes."""
    index = runtime.session_dir / "compactions" / "images" / "index.json"
    with file_lock(index):
        target = plain_child(win_long_path(runtime.session_dir, force=True), Path('compactions/images/index.json'))
        archive = ImageArchive(index, None)
        for directory in (target.parent.parent, target.parent):
            if not directory.exists():
                continue
            for path in directory.iterdir():
                if path == target.parent:
                    continue
                if is_link(path) or not path.is_file():
                    raise ValueError('压缩归档中含有不安全的路径，已保留原始会话')
                if directory == target.parent.parent:
                    archive.histories += 1
                    if archive.histories > MAX_HISTORY_FILES:
                        raise ValueError('会话压缩归档已达数量上限，请新建会话，现有历史与归档已保留')
                archive.reserve(path.stat().st_size, image=directory == target.parent and path != target)
        archive.original = target.read_bytes() if target.exists() else None
        try:
            yield archive
        except BaseException:
            if archive.published and archive.pending is not None:
                if archive.original is None:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(index, archive.original)
            archive.published = False
            raise
        finally:
            if not archive.published:
                for path in archive.created:
                    path.unlink(missing_ok=True)


def archive_images(
    messages: list[Message], runtime: SessionRuntime, history_path: Path,
    transaction: ImageArchive | None = None, numbers: list[int] | None = None,
) -> str:
    """Archive only summarized images; retain a cumulative, restart-safe index.

    The JSON history and the recovery index share content-addressed images.
    Names are metadata only; they never select a filesystem destination.
    Called under the session compaction lock, off the event-loop thread.
    """
    if transaction is None:
        with image_archive_transaction(runtime) as archive:
            recovery = archive_images(messages, runtime, history_path, archive, numbers)
            archive.publish()
            return recovery
    index = transaction.index
    directory = index.parent
    records = json.loads(transaction.original) if transaction.original is not None else []
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise ValueError('图片恢复索引损坏，已保留原始会话')
    known = {(item['id'], item['name'], item['source']) for item in records}
    changed = False
    positions = numbers if numbers is not None else list(range(1, len(messages) + 1))
    for number, message in zip(positions, messages, strict=True):
        images = [(image, 'user_attachment', '') for image in message.images]
        images.extend((result.image, 'tool_result', result.tool_use_id)
                      for result in message.tool_results if result.image is not None)
        for image, source, call_id in images:
            written = _write_image_file(directory, image, require_magic=True, transaction=transaction)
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
        transaction.pending = json.dumps(records, ensure_ascii=False, indent=2)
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
