"""Secure plugin archive inspector and installer (local .zip, directory, or HTTP/HTTPS URL).

Protects against zip-slip path traversal, symlinks, archive bombs, and SSRF via
CodePulse's `public_http` transport.
"""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
from urllib.parse import urljoin, urlsplit
import zipfile


from codepulse.plugins.manifest import (
    PluginInspection,
    PluginManifestError,
    find_manifest_file,
    inspect_plugin_dir,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore
from codepulse.public_http import PublicAddressError, http_url, open_public_stream

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2_000
DOWNLOAD_TIMEOUT = 60.0
EXTRACT_CHUNK_BYTES = 64 * 1024
S_IFLNK = 0o120000


class PluginInstallError(ValueError):
    """Raised when downloading, validating, or extracting a plugin fails."""


def download_bytes(source: str, *, timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    """Download a remote plugin archive or marketplace index over SSRF-safe public HTTP(S)."""
    cleaned = source.strip()
    if urlsplit(cleaned).scheme.lower() not in {"http", "https"}:
        raise PluginInstallError("插件地址必须是 http(s) URL")
    url = http_url(cleaned)
    for _ in range(5):
        try:
            with open_public_stream(url, timeout=timeout) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise PluginInstallError("下载返回了无目标的重定向")
                    url = http_url(urljoin(url, location))
                    continue
                if not response.is_success:
                    raise PluginInstallError(f"下载返回 HTTP {response.status_code}：{source}")
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                    raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 下载上限")
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes(EXTRACT_CHUNK_BYTES):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 下载上限")
                    chunks.append(chunk)
                return b"".join(chunks)
        except PublicAddressError as exc:
            raise PluginInstallError(f"下载失败：{exc}") from exc
    raise PluginInstallError("下载重定向次数过多")


def _extract_zip_to_temp(archive: zipfile.ZipFile, parent: Path) -> Path:
    entries = archive.infolist()
    if not entries:
        raise PluginInstallError("插件压缩包为空")
    if len(entries) > MAX_ARCHIVE_ENTRIES:
        raise PluginInstallError(f"插件压缩包文件数超过上限：{MAX_ARCHIVE_ENTRIES}")
    if sum(info.file_size for info in entries) > MAX_EXTRACTED_BYTES:
        raise PluginInstallError(f"插件压缩包解压后超过 {MAX_EXTRACTED_BYTES // (1024 * 1024)}MB 上限")

    for info in entries:
        normalized = info.filename.replace("\\", "/")
        parts = PurePosixPath(normalized).parts
        if (
            not normalized.strip("/")
            or ".." in parts
            or PurePosixPath(normalized).is_absolute()
            or ":" in normalized
        ):
            raise PluginInstallError(f"插件压缩包包含不安全路径：{info.filename}")
        if (info.external_attr >> 16) & 0o170000 == S_IFLNK:
            raise PluginInstallError(f"插件压缩包不允许包含符号链接：{info.filename}")

    parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".plugin-stage-", dir=parent))
    try:
        extracted_bytes = 0
        for info in entries:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            output = temp.joinpath(*parts)
            if info.is_dir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, output.open("xb") as dst:
                while chunk := src.read(EXTRACT_CHUNK_BYTES):
                    extracted_bytes += len(chunk)
                    if extracted_bytes > MAX_EXTRACTED_BYTES:
                        raise PluginInstallError(
                            f"插件压缩包解压后超过 {MAX_EXTRACTED_BYTES // (1024 * 1024)}MB 上限"
                        )
                    dst.write(chunk)
        return temp
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def _locate_plugin_root(staged_dir: Path) -> Path:
    """Support both flat zips (`plugin.json` at root) and GitHub-style single-folder zips."""
    if find_manifest_file(staged_dir) is not None:
        return staged_dir
    children = [p for p in staged_dir.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir() and find_manifest_file(children[0]) is not None:
        return children[0]
    raise PluginInstallError("插件包中未找到有效的 plugin.json（支持根目录或单层文件夹打包）")


def inspect_archive_bytes(data: bytes) -> PluginInspection:
    """Safely inspect a plugin `.zip` in memory without installing it."""
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PluginInstallError(f"不是有效的 zip 压缩包：{exc}") from exc
    with tempfile.TemporaryDirectory(prefix="codepulse-inspect-") as tmp:
        with archive:
            staged = _extract_zip_to_temp(archive, Path(tmp))
        root = _locate_plugin_root(staged)
        try:
            return inspect_plugin_dir(root)
        except PluginManifestError as exc:
            raise PluginInstallError(str(exc)) from exc


def inspect_zip_file(zip_path: Path | str) -> PluginInspection:
    path = Path(zip_path)
    if not path.is_file():
        raise PluginInstallError(f"找不到插件文件：{path}")
    if path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 大小上限")
    return inspect_archive_bytes(path.read_bytes())


def _commit_staged_dir(
    plugin_root: Path,
    store: PluginStore,
    *,
    enable: bool = True,
    source: str = "",
) -> InstalledPlugin:
    try:
        inspection = inspect_plugin_dir(plugin_root)
    except PluginManifestError as exc:
        raise PluginInstallError(str(exc)) from exc
    plugin_id = inspection.manifest.id
    store.installed_dir.mkdir(parents=True, exist_ok=True)
    target = store.installed_dir / plugin_id
    staging_copy = Path(tempfile.mkdtemp(prefix=f".install-{plugin_id}-", dir=store.installed_dir))
    backup: Path | None = None
    try:
        shutil.rmtree(staging_copy)
        shutil.copytree(plugin_root, staging_copy, symlinks=False)
        if target.exists():
            backup = store.installed_dir / f".backup-{plugin_id}-{os.getpid()}"
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            target.replace(backup)
        staging_copy.replace(target)
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging_copy, ignore_errors=True)
        if backup is not None and backup.exists() and not target.exists():
            backup.replace(target)
        raise

    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.record_install(plugin_id, enabled=enable, source=source, installed_at=timestamp)
    installed = store.get(plugin_id)
    assert installed is not None
    return installed


def install_from_bytes(
    data: bytes,
    store: PluginStore,
    *,
    enable: bool = True,
    source: str = "",
) -> InstalledPlugin:
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PluginInstallError(f"不是有效的 zip 压缩包：{exc}") from exc
    store.installed_dir.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        with archive:
            staged = _extract_zip_to_temp(archive, store.installed_dir)
        plugin_root = _locate_plugin_root(staged)
        return _commit_staged_dir(plugin_root, store, enable=enable, source=source)
    finally:
        if staged is not None and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def install_from_zip(
    zip_path: Path | str,
    store: PluginStore,
    *,
    enable: bool = True,
) -> InstalledPlugin:
    path = Path(zip_path)
    if not path.is_file():
        raise PluginInstallError(f"找不到插件文件：{path}")
    if path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise PluginInstallError(f"插件包超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 大小上限")
    return install_from_bytes(path.read_bytes(), store, enable=enable, source=f"local:{path.name}")


def install_from_url(
    url: str,
    store: PluginStore,
    *,
    enable: bool = True,
    timeout: float = DOWNLOAD_TIMEOUT,
) -> InstalledPlugin:
    data = download_bytes(url, timeout=timeout)
    return install_from_bytes(data, store, enable=enable, source=url.strip())


def _reject_symlinks(root: Path) -> None:
    if root.is_symlink():
        raise PluginInstallError(f"插件目录不允许包含符号链接：{root}")
    for current, dirs, files in os.walk(root, followlinks=False):
        cur = Path(current)
        for name in (*dirs, *files):
            candidate = cur / name
            if candidate.is_symlink():
                raise PluginInstallError(f"插件目录不允许包含符号链接：{candidate.relative_to(root)}")


def install_from_directory(
    src_dir: Path | str,
    store: PluginStore,
    *,
    enable: bool = True,
    source: str = "",
) -> InstalledPlugin:
    directory = Path(src_dir)
    if not directory.is_dir():
        raise PluginInstallError(f"插件目录不存在：{directory}")
    _reject_symlinks(directory)
    return _commit_staged_dir(directory, store, enable=enable, source=source or f"dir:{directory.name}")
