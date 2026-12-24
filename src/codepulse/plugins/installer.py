"""Secure plugin archive inspector and installer (local .zip, directory, or HTTPS URL).

Protects against zip-slip path traversal, symlinks, archive bombs, and SSRF via
CodePulse's `public_http` transport.
"""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import hashlib
from pathlib import Path, PurePosixPath
import shutil
import tempfile
from urllib.parse import urljoin
import zipfile


from codepulse.safe_paths import is_link
from .integrity import MAX_ARCHIVE_ENTRIES, MAX_EXTRACTED_BYTES, fingerprint, require_https
from codepulse.plugins.manifest import (
    PluginInspection,
    PluginManifestError,
    find_manifest_file,
    inspect_plugin_dir,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore
from codepulse.public_http import http_url, open_public_stream

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT = 60.0
EXTRACT_CHUNK_BYTES = 64 * 1024
S_IFLNK = 0o120000


class PluginInstallError(ValueError):
    """Raised when downloading, validating, or extracting a plugin fails."""


def download_bytes(source: str, *, timeout: float = DOWNLOAD_TIMEOUT,
                   max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    """Download only over public HTTPS, including every redirect."""
    limit = min(max_bytes, MAX_DOWNLOAD_BYTES)
    try:
        url = http_url(require_https(source.strip()))
    except ValueError as exc:
        raise PluginInstallError(str(exc)) from exc
    for _ in range(5):
        try:
            with open_public_stream(url, timeout=timeout) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise PluginInstallError("下载返回了无目标的重定向")
                    url = http_url(require_https(urljoin(url, location)))
                    continue
                if not response.is_success:
                    raise PluginInstallError(f"下载返回 HTTP {response.status_code}：{source}")
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise PluginInstallError(f"下载内容超过 {limit:,} 字节上限")
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes(EXTRACT_CHUNK_BYTES):
                    total += len(chunk)
                    if total > limit:
                        raise PluginInstallError(f"下载内容超过 {limit:,} 字节上限")
                    chunks.append(chunk)
                return b"".join(chunks)
        except ValueError as exc:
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

    _RESERVED_WIN = frozenset({
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    })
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
        for segment in parts:
            if segment.endswith((".", " ")):
                raise PluginInstallError(f"插件压缩包路径包含非法尾部点号或空格：{info.filename}")
            stem = segment.lower().split(".", 1)[0].rstrip(" ")
            if stem in _RESERVED_WIN:
                raise PluginInstallError(f"插件压缩包路径包含 Windows 保留设备名：{info.filename}")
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


def _check_store(store: PluginStore) -> None:
    if is_link(store.root) or is_link(store.installed_dir):
        raise PluginInstallError("拒绝安装到链接目录")
    store.installed_dir.mkdir(parents=True, exist_ok=True)


def _commit_staged_dir(
    plugin_root: Path,
    store: PluginStore,
    *,
    enable: bool = False,
    source: str = "",
    archive_sha256: str = "",
) -> InstalledPlugin:
    _check_store(store)
    try:
        digest = fingerprint(plugin_root)
        if store.installed_dir.resolve().is_relative_to(plugin_root.resolve()):
            raise PluginManifestError("插件源目录不能包含安装目录")
        with tempfile.TemporaryDirectory(prefix=".install-", dir=store.installed_dir) as tmp:
            staged = Path(tmp) / "new"
            shutil.copytree(plugin_root, staged, symlinks=True)
            if fingerprint(staged) != digest:
                raise PluginManifestError("复制期间插件内容发生变化")
            inspection = inspect_plugin_dir(staged)
            plugin_id = inspection.manifest.id
            target = store.installed_dir / plugin_id
            backup = Path(tmp) / "old"
            with store._lock, store._file_lock():
                store._read_state(strict=True)
                if is_link(target):
                    raise PluginManifestError("拒绝覆盖链接目录")
                if target.exists():
                    target.replace(backup)
                try:
                    staged.replace(target)
                    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    store._record_install_locked(plugin_id, enabled=enable, source=source,
                                                 installed_at=timestamp, digest=digest, archive_sha256=archive_sha256)
                except Exception:
                    if not staged.exists() and target.exists():
                        target.replace(staged)
                    if backup.exists():
                        backup.replace(target)
                    raise
                installed = store.get(plugin_id)
                if installed is None or installed.fingerprint != digest:
                    raise PluginManifestError("安装后插件内容发生变化，请重新检查")
                return installed
    except (ValueError, OSError) as exc:
        raise PluginInstallError(str(exc)) from exc


def install_from_bytes(
    data: bytes,
    store: PluginStore,
    *,
    enable: bool = False,
    source: str = "",
) -> InstalledPlugin:
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PluginInstallError(f"不是有效的 zip 压缩包：{exc}") from exc
    _check_store(store)
    staged: Path | None = None
    try:
        with archive:
            staged = _extract_zip_to_temp(archive, store.installed_dir)
        plugin_root = _locate_plugin_root(staged)
        return _commit_staged_dir(plugin_root, store, enable=enable, source=source,
                                  archive_sha256=hashlib.sha256(data).hexdigest())
    finally:
        if staged is not None and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def install_from_zip(
    zip_path: Path | str,
    store: PluginStore,
    *,
    enable: bool = False,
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
    enable: bool = False,
    timeout: float = DOWNLOAD_TIMEOUT,
) -> InstalledPlugin:
    data = download_bytes(url, timeout=timeout)
    return install_from_bytes(data, store, enable=enable, source=url.strip())


def install_from_directory(
    src_dir: Path | str,
    store: PluginStore,
    *,
    enable: bool = False,
    source: str = "",
) -> InstalledPlugin:
    directory = Path(src_dir)
    if not directory.is_dir():
        raise PluginInstallError(f"插件目录不存在：{directory}")
    return _commit_staged_dir(directory, store, enable=enable, source=source or f"dir:{directory.name}")
