"""InstallSkill 的核心逻辑：下载 zip、严格校验路径、解压到用户级 Skill 目录。

zip 内的条目名是第三方输入，解压前必须逐条校验（zip-slip 防护）：
拒绝 .. 上跳、绝对路径、盘符和符号链接，顶层目录名即 Skill 名且需满足命名规范。
"""
from __future__ import annotations

import asyncio
import zipfile
import shutil
import tempfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import httpx

from ..public_http import PinnedTransport, PublicAddressError, http_url, public_target
from .catalog import Catalog
from .types import NAME_PATTERN

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2_000
DOWNLOAD_TIMEOUT = 60.0
EXTRACT_CHUNK_BYTES = 64 * 1024
# POSIX 中 0o120000 是符号链接；external_attr 高 16 位存放权限与文件类型。
S_IFLNK = 0o120000


def default_skills_dir() -> Path:
    return Path.home() / ".codepulse" / "skills"


async def install_from_url(
    source: str,
    catalog: Catalog,
    work_dir: str | Path,
    *,
    user_dir: Path | None = None,
    on_reload=None,
) -> str:
    """下载并安装一个 zip 形态的 Skill，返回 Skill 名；任何一步失败都抛 ValueError。"""
    data = await asyncio.to_thread(_download, source, DOWNLOAD_TIMEOUT)
    # Accept a simple directory/index page containing a downloadable .zip link.
    try:
        zip_data = data
        archive = zipfile.ZipFile(BytesIO(zip_data))
    except zipfile.BadZipFile:
        links = _zip_links(data, source)
        if not links:
            raise ValueError("无效的 Skill zip，且索引页没有 .zip 链接") from None
        zip_data = await asyncio.to_thread(_download, links[0], DOWNLOAD_TIMEOUT)
        try:
            archive = zipfile.ZipFile(BytesIO(zip_data))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"无效的 Skill zip：{exc}") from exc
    with archive:
        skill_name = _validate_entries(archive.namelist())
        target_root = user_dir if user_dir is not None else default_skills_dir()
        target = target_root / skill_name
        await asyncio.to_thread(_extract, archive, target)
    catalog.reload(work_dir, user_dir=user_dir)
    if on_reload is not None:
        on_reload()
    return skill_name


def _download(source: str, timeout: float) -> bytes:
    if urlsplit(source.strip()).scheme.lower() not in {"http", "https"}:
        raise ValueError("Skill source 必须是 http(s) URL")
    url = http_url(source)
    for _ in range(5):
        try:
            host, address = public_target(url)
        except PublicAddressError as exc:
            raise ValueError(f"Skill 下载失败：{exc}") from exc
        with httpx.Client(transport=PinnedTransport(host, address), trust_env=False,
                          timeout=timeout, follow_redirects=False) as client:
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Skill 下载返回了无目标的重定向")
                    url = http_url(urljoin(url, location))
                    continue
                if not response.is_success:
                    raise ValueError(f"Skill 下载返回 HTTP {response.status_code}：{source}")
                return _bounded_read(response)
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
    return [urljoin(source, link) for link in parser.links]


def _validate_entries(names: list[str]) -> str:
    if not names:
        raise ValueError("zip 内没有文件")
    tops = {name.replace("\\", "/").split("/", 1)[0] for name in names if name.strip("/\\")}
    if len(tops) != 1:
        raise ValueError("zip 内必须只包含一个顶层 Skill 目录")
    top = next(iter(tops))
    if not NAME_PATTERN.fullmatch(top):
        raise ValueError(f"zip 顶层目录名不符合 Skill 命名规范：{top!r}")
    for name in names:
        normalized = name.replace("\\", "/")
        parts = PurePosixPath(normalized).parts
        if (not name.strip("/") or ".." in parts or PurePosixPath(normalized).is_absolute()
                or ":" in normalized or not normalized.startswith(top + "/")):
            raise ValueError(f"unsafe path in zip: {name}")
        if len(parts) == 1:
            continue
    return top


def _extract(archive: zipfile.ZipFile, target: Path) -> None:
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
        backup = temp / f".backup-{target.name}"
        moved_old = False
        if target.exists():
            target.replace(backup)
            moved_old = True
        try:
            extracted.replace(target)
        except Exception:
            if moved_old and backup.exists() and not target.exists():
                backup.replace(target)
            raise
    finally:
        shutil.rmtree(temp, ignore_errors=True)
