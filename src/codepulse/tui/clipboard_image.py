"""终端图片粘贴：把系统剪贴板里的图片落成文件，输入框里只插路径。

终端只能把剪贴板里的**文本**当粘贴事件送进来。截图（Win+Shift+S、网页里
"复制图片"）在剪贴板里只有位图，Windows Terminal / conhost 按下 Ctrl+V 什么都
不会送——不是 CodePulse 丢事件，是根本没有事件进来。所以图片粘贴走应用自己的
通道：**Ctrl+P** 或 **/paste** 读系统剪贴板；位图存成 PNG（长边 ≤ 2048，与桌面
端附件同一口径），**输入框里只插文件路径**，图片本体交给 `read_image` 工具按需
读取，不进输入框也不进对话正文。

落盘位置是项目的 `.codepulse/attachments/`（`.gitignore` 已忽略）。剪贴板里复制
的是图片**文件**时（资源管理器复制、拖拽进窗口）直接用原文件，不再复制一份。

剪贴板读取：Windows / macOS 走 Pillow 的 `ImageGrab`；Linux 没有它，退到
`wl-paste` / `xclip`（装了才试，没装就当剪贴板里没图）。"剪贴板里有没有图"的
探测走 ctypes 格式查询，不解码位图。
"""

from __future__ import annotations

import ctypes
import io
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ..child_env import runtime_environment

if TYPE_CHECKING:
    from PIL.Image import Image

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_EDGE = 2048
MAX_PIXELS = 40_000_000
MAX_BYTES = 5 * 1024 * 1024

# Windows 剪贴板格式号（winuser.h）。
_CF_TEXT = 1
_CF_DIB = 8
_CF_UNICODETEXT = 13
_CF_HDROP = 15
_CF_DIBV5 = 17


class ClipboardImageError(RuntimeError):
    """剪贴板里确实有图，但落盘失败（体积 / 格式）；消息直接给用户看。"""


def attachments_dir(cwd: str | os.PathLike[str]) -> Path:
    """项目内的粘贴落点：随 `.gitignore` 忽略，删项目目录时一起清掉。"""
    return Path(cwd) / ".codepulse" / "attachments"


def display_path(path: Path, cwd: str | os.PathLike[str]) -> str:
    """输入框里显示的路径：项目内用相对路径，项目外保留绝对路径。"""
    try:
        relative = os.path.relpath(path, cwd)
    except ValueError:  # Windows 上跨盘符取不了相对路径
        return str(path)
    return str(path) if relative.startswith("..") else relative


def clean_pasted_text(text: str, cwd: str | os.PathLike[str]) -> str | None:
    """粘贴文本正好是一个图片文件路径 → 返回收拾干净的展示路径，否则 None。

    终端把"复制的文件"当路径文本送进来（资源管理器、拖拽进窗口都走这条路），
    常见形态是带引号的绝对路径；输入框里只该留一行干净地址。不是单个图片路径
    就返回 None：调用方按普通文本粘贴处理，一个字符都不改写。
    """
    candidate = text.strip()
    if not candidate or "\n" in candidate:
        return None
    if len(candidate) > 1 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1].strip()
    if candidate.lower().startswith("file://"):
        from urllib.parse import urlsplit
        netloc = (urlsplit(candidate).hostname or "").lower()
        if netloc and netloc != "localhost":
            return None
        candidate = _file_url_to_path(candidate)
    if not candidate:
        return None
    # Reject UNC / network share paths before stat() to prevent automatic SMB NTLM handshakes on Windows.
    if candidate.replace("\\", "/").startswith("//"):
        return None
    path = Path(candidate)
    if not path.is_absolute():
        # 相对路径按应用工作目录解析：进程 cwd 与它不一定同源（worktree 隔离时不同）。
        path = Path(cwd) / path
    if path.suffix.lower() not in IMAGE_SUFFIXES or not _is_file(path):
        return None
    return display_path(path, cwd)


def clipboard_text_available() -> bool | None:
    """剪贴板里有没有文本。Windows 上能确定，其它平台返回 None（不知道）。"""
    if sys.platform != "win32":
        return None
    try:
        user32 = _user32()
        if not user32.OpenClipboard(None):
            return None
        try:
            return bool(
                user32.IsClipboardFormatAvailable(_CF_UNICODETEXT)
                or user32.IsClipboardFormatAvailable(_CF_TEXT)
            )
        finally:
            user32.CloseClipboard()
    except OSError:
        return None


def clipboard_image_files() -> list[Path]:
    """剪贴板里复制的是文件时，其中存在的图片路径。"""
    _, files = _windows_clipboard()
    return [path for path in files if _is_image_path(path)]


def store_pasted_image(directory: Path) -> Path | None:
    """剪贴板里的图片落成文件并返回路径；剪贴板里没有图片时返回 None。

    复制的**文件**优先：原文件已经在磁盘上，直接用，不再复制第二份。
    """
    for path in clipboard_image_files():
        return path
    image = _clipboard_bitmap()
    if image is None:
        return None
    return _save_image(image, Path(directory))


# ── 位图读取与落盘 ────────────────────────────────────────────


def _clipboard_bitmap() -> "Image | None":
    """剪贴板里的位图（PIL.Image）；没有位图 / 平台不支持时 None。"""
    if sys.platform in {"win32", "darwin"}:
        return _grabclipboard_image()
    return _linux_clipboard_image()


def _grabclipboard_image() -> "Image | None":
    try:
        from PIL import Image, ImageGrab
    except ImportError:
        return None
    try:
        grabbed = ImageGrab.grabclipboard()
    except (OSError, NotImplementedError, ValueError):
        return None
    # 剪贴板里复制的是文件时 Pillow 返回路径列表；那条路由 clipboard_image_files 管。
    return grabbed if isinstance(grabbed, Image.Image) else None


def _linux_clipboard_image() -> "Image | None":
    """Linux 上没有 ImageGrab：借 wl-paste / xclip，缺依赖就当剪贴板里没图。"""
    for command, arguments in (
        ("wl-paste", ["--no-newline", "--type", "image/png"]),
        ("xclip", ["-selection", "clipboard", "-t", "image/png", "-o"]),
    ):
        if shutil.which(command) is None:
            continue
        try:
            completed = subprocess.run(
                [command, *arguments], capture_output=True, timeout=5, check=False,
                env=runtime_environment(),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if not completed.stdout:
            continue
        try:
            from PIL import Image

            return Image.open(io.BytesIO(completed.stdout))
        except (ImportError, OSError, ValueError):
            continue
    return None


def _save_image(image: "Image", directory: Path) -> Path:
    """位图落盘：长边 ≤ 2048 的 PNG；仍超 5 MiB 就退回 JPEG。"""
    from PIL import Image

    width, height = image.size
    if width * height > MAX_PIXELS:
        raise ClipboardImageError("剪贴板图片超过 4000 万像素，请缩小后再粘贴。")
    if max(width, height) > MAX_EDGE:
        scale = MAX_EDGE / max(width, height)
        image = image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS
        )
    if image.mode not in {"RGB", "RGBA"}:
        image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    directory.mkdir(parents=True, exist_ok=True)
    target = _unique_path(directory)
    image.save(target, "PNG")
    if target.stat().st_size <= MAX_BYTES:
        return target
    # 照片 / 大片渐变的 PNG 会很胖：退回 JPEG，保证 read_image 的 5 MiB 上限过得去。
    jpeg = target.with_suffix(".jpg")
    image.convert("RGB").save(jpeg, "JPEG", quality=88)
    target.unlink(missing_ok=True)
    if jpeg.stat().st_size > MAX_BYTES:
        jpeg.unlink(missing_ok=True)
        raise ClipboardImageError("图片转换后超过 5 MiB，请缩小截图区域后重试。")
    return jpeg


def _unique_path(directory: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = directory / f"pasted-{stamp}.png"
    counter = 2
    while target.exists():
        target = directory / f"pasted-{stamp}-{counter}.png"
        counter += 1
    return target


# ── 平台细节 ─────────────────────────────────────────────────


def _file_url_to_path(url: str) -> str:
    """`file:///C:/a.png` → `C:\\a.png`，`file://server/share/a.png` → `\\\\server\\share\\a.png`。"""
    from urllib.parse import unquote, urlparse

    parsed = urlparse(url)
    target = unquote(parsed.path)
    if os.name == "nt":
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return f"\\\\{unquote(parsed.netloc)}{target.replace('/', os.sep)}"
        target = target.lstrip("/").replace("/", os.sep)
    return target


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _is_image_path(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_SUFFIXES and _is_file(path)


def _user32():
    """user32 的函数原型。

    不写 argtypes / restype 时 HANDLE 会被 ctypes 截成 32 位（GetClipboardData
    返回 64 位句柄），剪贴板里文件多的时候指针会被截断成野指针。
    """
    user32 = ctypes.windll.user32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
    user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    return user32


def _shell32():
    shell32 = ctypes.windll.shell32
    shell32.DragQueryFileW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_wchar_p,
        ctypes.c_uint,
    ]
    shell32.DragQueryFileW.restype = ctypes.c_uint
    return shell32


def _windows_clipboard() -> tuple[bool, list[Path]]:
    """一次打开剪贴板，读出「有没有位图」与「复制的文件列表」。"""
    if sys.platform != "win32":
        return False, []
    try:
        user32 = _user32()
        if not user32.OpenClipboard(None):
            return False, []
        try:
            has_bitmap = bool(
                user32.IsClipboardFormatAvailable(_CF_DIB)
                or user32.IsClipboardFormatAvailable(_CF_DIBV5)
            )
            files = (
                _windows_dropped_files(user32)
                if user32.IsClipboardFormatAvailable(_CF_HDROP)
                else []
            )
        finally:
            user32.CloseClipboard()
    except OSError:  # 剪贴板被别的进程占着：当"没有"
        return False, []
    return has_bitmap, files


def _windows_dropped_files(user32) -> list[Path]:
    handle = user32.GetClipboardData(_CF_HDROP)
    if not handle:
        return []
    shell32 = _shell32()
    total = shell32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0)
    buffer = ctypes.create_unicode_buffer(32768)
    paths: list[Path] = []
    for index in range(min(total, 64)):  # 一次复制的文件数量封顶，够用且不会拖慢
        if shell32.DragQueryFileW(handle, index, buffer, len(buffer)):
            paths.append(Path(buffer.value))
    return paths
