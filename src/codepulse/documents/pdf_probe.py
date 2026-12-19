"""PDF 结构探测的父进程侧：子进程 + 硬超时。

与 `document_validation._calculate` 同构（公式核算也是这么隔离的）：worker
只回一行 JSON，父进程用 `subprocess.run(timeout=…)` 兜底。超时不是"提醒一下
继续等"——`run` 会直接 kill 子进程，因为 Python 线程没法从 pypdf 的解析循环
里被强行拉出来。

放在独立模块是为了让三条入口共用同一套超时口径：
`document_text`（附件取文本）、`document_validation`（交付校验）、
`desktop.workspace.desktop_document_preview`（文件预览）。
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

from codepulse.child_env import filtered_environment

# 与公式核算保持同一量级：正常 PDF（几十页、带图）远用不到这个数，而畸形文件
# 一旦越线就说明它不是在"慢"，是在构造出来的复杂度里打转。
PDF_PROBE_SECONDS = 20

# 按文件指纹缓存探测结果：探测要冷启动一个 Python 子进程（解释器 + pypdf 导入
# + 页树解析，约 0.5–2 s），而 read 分页读同一份 PDF 时每一页都会重跑一遍。
# 指纹是 (normcase 路径, mtime_ns, size)——文件被替换即失效；只缓存成功结果，
# 失败（损坏/加密）的处置要求调用方每次重新面对。
_PROBE_CACHE: OrderedDict[tuple[str, int, int, bool, int, int], dict] = OrderedDict()
_PROBE_CACHE_LOCK = Lock()
_PROBE_CACHE_LIMIT = 16


def _probe_key(path, *, extract_text: bool = False, max_pages: int = 500, text_limit: int = 96_000):
    target = Path(path)
    stat = target.stat()
    return (
        os.path.normcase(str(target)),
        stat.st_mtime_ns,
        stat.st_size,
        bool(extract_text),
        int(max_pages) if extract_text else 0,
        int(text_limit) if extract_text else 0,
    )


def _python_executable() -> Path:
    """pythonw.exe 没有控制台，也不适合承载 worker 的 stdio。"""
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe' and executable.with_name('python.exe').is_file():
        executable = executable.with_name('python.exe')
    return executable


def probe_pdf(
    path,
    *,
    timeout: float = PDF_PROBE_SECONDS,
    extract_text: bool = False,
    max_pages: int = 500,
    text_limit: int = 96_000,
) -> dict:
    """返回 ``{'status': 'ok', 'pages': int, 'encrypted': bool}``（按需附带 ``extracted``）。

    失败一律抛 `ValueError`，消息可以直接给用户看；调用方不需要区分"文件坏了"
    与"解析太慢"，两者的处置都是"不要在这个文件上继续"。
    """
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    try:
        key = _probe_key(path, extract_text=extract_text, max_pages=max_pages, text_limit=text_limit)
    except OSError:
        key = None
    if key is not None:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached is not None:
                _PROBE_CACHE.move_to_end(key)
                return copy.deepcopy(cached)
    req: dict = {'path': str(path)}
    if extract_text:
        req.update(extract_text=True, max_pages=int(max_pages), text_limit=int(text_limit))
    try:
        result = subprocess.run(
            [str(_python_executable()), '-m', 'codepulse.pdf_worker'],
            input=json.dumps(req),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout,
            # 解析不可信文件进程没必要读宿主凭据；pypdf 也不依赖任何环境变量。
            env=filtered_environment(), **options,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(
            f'PDF 结构解析超过 {int(timeout)} 秒，已终止；'
            '文件可能包含畸形的交叉引用表、页树或加密字典'
        ) from None
    except (OSError, UnicodeError) as exc:
        raise ValueError(f'PDF 探测进程无法启动：{exc}') from None

    if result.returncode:
        raise ValueError('PDF 结构无法解析，文件可能损坏或不是有效 PDF')
    try:
        payload = json.loads(result.stdout or '{}')
    except ValueError:
        raise ValueError('PDF 结构无法解析，文件可能损坏或不是有效 PDF') from None

    status = payload.get('status')
    if status == 'ok':
        pages = payload.get('pages')
        if not isinstance(pages, int) or pages < 0:
            raise ValueError('PDF 结构无法解析，文件可能损坏或不是有效 PDF')
        entry: dict = {'status': 'ok', 'pages': pages, 'encrypted': bool(payload.get('encrypted'))}
        if extract_text and isinstance(payload.get('extracted'), list):
            entry['extracted'] = payload['extracted']
        # 子进程跑完再取指纹：探测的正是这一刻的内容，期间文件被替换也不落脏缓存。
        try:
            key = _probe_key(path, extract_text=extract_text)
        except OSError:
            key = None
        if key is not None:
            with _PROBE_CACHE_LOCK:
                _PROBE_CACHE[key] = dict(entry)
                _PROBE_CACHE.move_to_end(key)
                while len(_PROBE_CACHE) > _PROBE_CACHE_LIMIT:
                    _PROBE_CACHE.popitem(last=False)
        return entry
    if status == 'encrypted':
        raise ValueError(payload.get('reason') or 'PDF 已加密，请解密后再添加')
    raise ValueError(payload.get('reason') or 'PDF 结构无法解析，文件可能损坏或不是有效 PDF')


__all__ = ['PDF_PROBE_SECONDS', 'probe_pdf']
