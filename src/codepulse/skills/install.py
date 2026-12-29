"""InstallSkill 的核心逻辑：下载 zip、严格校验路径、解压到用户级 Skill 目录。

zip 内的条目名是第三方输入，解压前必须逐条校验（zip-slip 防护）：
拒绝 .. 上跳、绝对路径、盘符和符号链接，顶层目录名即 Skill 名且需满足命名规范。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
import zipfile
import shutil
import tempfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from ..public_http import PublicAddressError, http_url, open_public_stream
from .catalog import Catalog
from .parser import ORIGIN_MARKER
from .types import NAME_PATTERN

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2_000
DOWNLOAD_TIMEOUT = 60.0
EXTRACT_CHUNK_BYTES = 64 * 1024
# POSIX 中 0o120000 是符号链接；external_attr 高 16 位存放权限与文件类型。
S_IFLNK = 0o120000
_WINDOWS_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def _strip_source_query(source: str) -> str:
    parsed = urlsplit(source.strip())
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _diff_summary(existing: Path, incoming: Path) -> str:
    def _files(root: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in root.rglob("*"):
            if item.is_file():
                rel = item.relative_to(root).as_posix()
                if rel.lower() == ORIGIN_MARKER:
                    continue
                out[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
        return out

    old_files = _files(existing) if existing.is_dir() else {}
    new_files = _files(incoming)
    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    changed = sorted(k for k in set(old_files) & set(new_files) if old_files[k] != new_files[k])
    tool_note = ""
    if "tool.json" in new_files:
        if "tool.json" not in old_files:
            tool_note = "；新包包含可执行 tool.json"
        elif "tool.json" in changed:
            tool_note = "；新包将修改现有 tool.json"
    elif "tool.json" in old_files:
        tool_note = "；新包将移除现有 tool.json"
    return (
        f"同名 Skill {existing.name} 已存在，默认拒绝覆盖"
        f"（新增 {len(added)}、修改 {len(changed)}、删除 {len(removed)} 个文件{tool_note}）；"
        "确认后请显式传 overwrite=true 重试。"
    )


def default_skills_dir() -> Path:
    from .. import userdirs

    return userdirs.path("skills")


async def install_from_url(
    source: str,
    catalog: Catalog,
    work_dir: str | Path,
    *,
    user_dir: Path | None = None,
    on_reload: Callable[[], Any] | None = None,
    overwrite: bool = False,
) -> str:
    """下载并安装一个 zip 形态的 Skill，返回 Skill 名；任何一步失败都抛 ValueError。"""
    resolved_source = source
    data = await asyncio.to_thread(_download, source, DOWNLOAD_TIMEOUT)
    # Accept a simple directory/index page containing a downloadable .zip link.
    try:
        zip_data = data
        archive = zipfile.ZipFile(BytesIO(zip_data))
    except zipfile.BadZipFile:
        links = _zip_links(data, source)
        if not links:
            raise ValueError("无效的 Skill zip，且索引页没有同源安全的 .zip 链接") from None
        resolved_source = links[0]
        zip_data = await asyncio.to_thread(_download, resolved_source, DOWNLOAD_TIMEOUT)
        try:
            archive = zipfile.ZipFile(BytesIO(zip_data))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"无效的 Skill zip：{exc}") from exc
    origin_meta = {
        "kind": "remote",
        "source": _strip_source_query(resolved_source),
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "sha256": hashlib.sha256(zip_data).hexdigest(),
    }
    with archive:
        skill_name = _validate_entries(archive.namelist())
        target_root = user_dir if user_dir is not None else default_skills_dir()
        target = target_root / skill_name
        await asyncio.to_thread(_extract, archive, target, overwrite=overwrite, origin_meta=origin_meta)
    catalog.reload(work_dir, user_dir=user_dir)
    if on_reload is not None:
        on_reload()
    return skill_name


def _download(source: str, timeout: float) -> bytes:
    parsed_src = urlsplit(source.strip())
    if parsed_src.scheme.lower() != "https":
        raise ValueError("Skill source 必须是 https URL")
    url = http_url(source)
    for _ in range(5):
        try:
            with open_public_stream(url, timeout=timeout) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Skill 下载返回了无目标的重定向")
                    next_url = http_url(urljoin(url, location))
                    if urlsplit(next_url).scheme.lower() != "https":
                        raise ValueError("Skill 下载不允许降级为非 HTTPS 重定向")
                    url = next_url
                    continue
                if not response.is_success:
                    raise ValueError(f"Skill 下载返回 HTTP {response.status_code}：{source}")
                return _bounded_read(response)
        except PublicAddressError as exc:
            raise ValueError(f"Skill 下载失败：{exc}") from exc
    raise ValueError("Skill 下载重定向次数过多")


def _bounded_read(response: httpx.Response) -> bytes:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"zip 超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 下载上限")
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes(EXTRACT_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"zip 超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 下载上限")
        chunks.append(chunk)
    return b"".join(chunks)


class _ZipLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href")
        if href and urlsplit(href).path.lower().endswith(".zip"):
            self.links.append(href)


def _zip_links(data: bytes, source: str) -> list[str]:
    parser = _ZipLinkParser()
    try:
        parser.feed(data.decode("utf-8", errors="replace"))
    except Exception:
        return []
    src = urlsplit(source)
    src_origin = (src.scheme.lower(), src.netloc.lower())
    out: list[str] = []
    for link in parser.links:
        resolved = urljoin(source, link)
        parsed = urlsplit(resolved)
        if parsed.scheme.lower() != "https":
            continue
        if (parsed.scheme.lower(), parsed.netloc.lower()) != src_origin:
            continue
        out.append(resolved)
    return out


def _validate_entries(names: list[str]) -> str:
    if not names:
        raise ValueError("zip 内没有文件")
    tops = {name.replace("\\", "/").split("/", 1)[0] for name in names if name.strip("/\\")}
    if len(tops) != 1:
        raise ValueError("zip 内必须只包含一个顶层 Skill 目录")
    top = next(iter(tops))
    if not NAME_PATTERN.fullmatch(top):
        raise ValueError(f"zip 顶层目录名不符合 Skill 命名规范：{top!r}")
    if top.lower() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"unsafe path in zip: {top}（Windows 保留设备名）")
    for name in names:
        normalized = name.replace("\\", "/")
        parts = PurePosixPath(normalized).parts
        if (not name.strip("/") or ".." in parts or PurePosixPath(normalized).is_absolute()
                or ":" in normalized or not normalized.startswith(top + "/")):
            raise ValueError(f"unsafe path in zip: {name}")
        for segment in parts:
            if segment.endswith((".", " ")):
                raise ValueError(f"unsafe path in zip: {name}（不允许尾部点号或空格）")
            lowered = segment.lower()
            if lowered == ORIGIN_MARKER:
                raise ValueError(f"unsafe path in zip: {name}（保留来源标记文件）")
            stem = lowered.split(".", 1)[0].rstrip(" ")
            if stem in _WINDOWS_RESERVED_NAMES:
                raise ValueError(f"unsafe path in zip: {name}（Windows 保留设备名）")
        if len(parts) == 1:
            continue
    return top


def _extract(
    archive: zipfile.ZipFile,
    target: Path,
    *,
    overwrite: bool = False,
    origin_meta: dict[str, str] | None = None,
) -> None:
    entries = archive.infolist()
    if len(entries) > MAX_ARCHIVE_ENTRIES:
        raise ValueError(f"Skill zip 条目数超过上限：{MAX_ARCHIVE_ENTRIES}")
    if sum(info.file_size for info in entries) > MAX_EXTRACTED_BYTES:
        raise ValueError(f"Skill zip 解压后超过 {MAX_EXTRACTED_BYTES // (1024 * 1024)}MB 上限")
    _validate_entries([info.filename for info in entries])
    for info in entries:
        if info.external_attr >> 16 & 0o170000 == S_IFLNK:
            raise ValueError(f"unsafe path in zip: {info.filename}（符号链接）")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=f".{target.name}-", dir=target.parent))
    preserve = False
    try:
        extracted_bytes = 0
        for info in entries:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            output = temp.joinpath(*parts)
            if info.is_dir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, output.open("xb") as destination:
                while chunk := source.read(EXTRACT_CHUNK_BYTES):
                    extracted_bytes += len(chunk)
                    if extracted_bytes > MAX_EXTRACTED_BYTES:
                        raise ValueError(
                            f"Skill zip 解压后超过 {MAX_EXTRACTED_BYTES // (1024 * 1024)}MB 上限"
                        )
                    destination.write(chunk)
        extracted = temp / target.name
        if not (extracted / "SKILL.md").is_file():
            raise ValueError("zip 顶层目录缺少 SKILL.md")
        from .parser import parse_skill_dir
        from .types import SkillSource as _SkillSource
        parsed_skill = parse_skill_dir(extracted, _SkillSource.USER, use_cache=False)
        if parsed_skill.meta.name != target.name:
            raise ValueError(
                f"Skill 元数据名称 {parsed_skill.meta.name!r} 与 zip 顶层目录 {target.name!r} 不一致"
            )
        if target.exists() and not overwrite:
            raise ValueError(_diff_summary(target, extracted))
        if origin_meta is not None:
            marker_path = extracted / ORIGIN_MARKER
            marker_path.write_text(json.dumps(origin_meta, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(marker_path, 0o600)
            except OSError:
                pass
        backup = temp / f".backup-{target.name}"
        moved_old = False
        if target.exists():
            target.replace(backup)
            moved_old = True
        try:
            extracted.replace(target)
        except BaseException:
            if moved_old:
                # Never purge the last known good copy if rollback is blocked.
                preserve = True
                try:
                    if target.exists():
                        raise FileExistsError(str(target))
                    backup.replace(target)
                except OSError as exc:
                    raise type(exc)(f"恢复旧版技能失败，原版已保留在 {backup}，请关闭占用程序后恢复。") from exc
                preserve = False
            raise
    finally:
        if not preserve:
            shutil.rmtree(temp, ignore_errors=True)
