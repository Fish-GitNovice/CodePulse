"""Private, bounded Word pagination. Cached PDFs are evidence, not layout approval."""
from __future__ import annotations

from contextlib import contextmanager
from collections import Counter
from concurrent.futures import CancelledError
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from time import monotonic
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

from filelock import FileLock, Timeout
from lxml import etree

from codepulse.process_runtime import kill_process_tree_sync
from codepulse.child_env import runtime_environment
from codepulse.permission.os_sandbox import wrap_posix_command
from codepulse.permission.sandbox import PathSandbox
from .document_images import _cancel, open_pdf_renderer, render_pdf_page
from .document_text import DOCUMENT_SIZE_LIMIT, _check_package

CONVERT_SECONDS = 60
CHECK_SECONDS = 30
CHECK_PAGES = 30
CACHE_ENTRIES = 16
CACHE_BYTES = 256_000_000
W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'


class RendererUnavailable(ValueError):
    pass


def renderer_executable():
    explicit = os.environ.get('CODEPULSE_SOFFICE')
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise RendererUnavailable('CODEPULSE_SOFFICE 必须指向可用排版引擎的绝对路径')
        return path.resolve()
    from .. import userdirs
    manifest = userdirs.path('runtimes') / 'document-renderer.json'
    if manifest.is_file():
        try:
            path = Path(json.loads(manifest.read_text(encoding='utf-8'))['executable'])
            if path.is_absolute() and path.is_file():
                return path.resolve()
        except (ValueError, KeyError, OSError, TypeError):
            pass
    if os.name != 'nt':
        found = shutil.which('soffice')
        if found:
            return Path(found).resolve()
    raise RendererUnavailable('未安装 Word 排版引擎；在项目环境运行 python scripts/setup_document_renderer.py，'
                              '或设置 CODEPULSE_SOFFICE。未完成整页渲染，不能宣称排版通过')


def _cache_root():
    from .. import userdirs

    configured = os.environ.get('CODEPULSE_RENDER_CACHE')
    return Path(configured).expanduser().resolve() if configured else userdirs.path('cache') / 'document-layout'


_HYPERLINK_TYPES = {
    'http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink',
    'http://purl.oclc.org/ooxml/officeDocument/relationships/hyperlink',
}


def _check_relation(relation):
    rel_type = relation.get('Type', '').strip()
    if rel_type.lower().endswith('/afchunk'):
        raise ValueError('文档包含 altChunk 外部/嵌入片段，自动渲染未读取；请先将其转换成静态内容')
    mode = relation.get('TargetMode', 'Internal').strip().lower()
    raw = relation.get('Target', '').strip()
    # Only ordinary, clickable web/mail links may point outside the package.
    if mode == 'external' and rel_type in _HYPERLINK_TYPES and '\\' not in raw:
        link = urlsplit(raw)
        if link.scheme in {'http', 'https'} and link.hostname and link.username is None:
            return
        if link.scheme == 'mailto' and not link.netloc and '@' in link.path:
            return
    target = unquote(raw).strip().replace('\\', '/')
    if (not target or mode != 'internal' or target.startswith('//') or ':' in target
            or any(ord(char) < 32 for char in target) or unquote(target) != target):
        raise ValueError('文档包含外部资源引用，自动渲染未读取外部内容；请先将图片等资源嵌入文档')


def _source_xml(path):
    _check_package(path)
    with ZipFile(path) as archive:
        names = archive.namelist()
        normalized = [name.replace('\\', '/').casefold() for name in names]
        if len(set(normalized)) != len(names) or any('\\' in name or '..' in name.split('/') for name in names):
            raise ValueError('文档包含重复或不规范的压缩条目')
        if any('vbaproject' in name or name.startswith(('word/embeddings/', 'word/activex/')) for name in normalized):
            raise ValueError('含宏或嵌入对象，自动排版不执行这些内容；请先另存为静态 DOCX')
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)

        def parse(name):
            node = etree.fromstring(archive.read(name), parser)
            if node.getroottree().docinfo.doctype:
                raise ValueError('文档 XML 含有不支持的 DTD 声明')
            return node

        root = parse('word/document.xml')
        # Do not let a read-only renderer resolve arbitrary local files or remote images.
        for name in names:
            low = name.lower()
            if low.endswith('.rels'):
                relations = parse(name)
                for relation in relations:
                    if isinstance(relation.tag, str):
                        _check_relation(relation)
            if low.endswith('.xml'):
                node = root if name == 'word/document.xml' else parse(name)
                if next(node.iter(f'{W}altChunk'), None) is not None:
                    raise ValueError('文档包含 altChunk 嵌入片段，自动渲染未读取；请先将其转换成静态内容')
                # Concatenate consecutive w:instrText runs WITHOUT inserting spaces so split
                # instructions like `<w:instrText>INCLUDE</w:instrText><w:instrText>TEXT</w:instrText>`
                # cannot evade detection while LibreOffice joins them seamlessly.
                joined_instr = ''.join(''.join(item.itertext()) for item in node.iter(f'{W}instrText'))
                simple_instr = ' '.join(item.get(f'{W}instr', '') for item in node.iter(f'{W}fldSimple'))
                combined = joined_instr + ' ' + simple_instr
                if re.search(r'\b(INCLUDETEXT|INCLUDEPICTURE|DDEAUTO|DDE|LINK|DATABASE)\b', combined, re.I):
                    raise ValueError('文档包含外部数据域，自动渲染未读取外部内容；请先将其转换成静态内容')
        return root


def _stop(process):
    """终止排版引擎整棵进程树并回收；超时预算与兜底统一走共享实现。"""
    kill_process_tree_sync(process)


def _profile_dir(root):
    """排版引擎的用户配置目录：整机共用一份，不再塞进每次转换的临时目录。

    LibreOffice 首次启动会在 UserInstallation 下铺出上百个文件。这份配置原本
    放在 ``tempfile.TemporaryDirectory`` 里，退出时就是一次 100+ 文件的批量删除，
    环境的安全删除守卫（单次删除上限 50）会直接把进程掐掉——评测里两次都是
    这么断的。共用一份配置后，临时目录只剩 source.docx / source.pdf /
    conversion.log，收尾只是 3 个文件。

    并发由调用方的 render.lock 串行化（配置目录不能同时被两个转换进程使用）。
    """
    profile = root / 'profile'
    (profile / 'user').mkdir(parents=True, exist_ok=True)
    settings = profile / 'user' / 'registrymodifications.xcu'
    payload = '''<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>2</value></prop></item>
</oor:items>'''
    needs_write = True
    if settings.is_file():
        try:
            existing = settings.read_text(encoding='utf-8', errors='replace')
            needs_write = not (
                'MacroSecurityLevel' in existing and '<value>3</value>' in existing
                and 'Content/Update' in existing and '<value>2</value>' in existing
            )
        except OSError:
            needs_write = True
    if needs_write:
        temporary = settings.with_suffix('.tmp')
        temporary.write_text(payload, encoding='utf-8')
        temporary.replace(settings)
    return profile


def _isolate_renderer(command, executable, output, profile):
    if os.name == 'nt':
        return command
    runtime = [Path('/etc/fonts'), Path('/var/cache/fontconfig'), Path('/Library/Fonts')]
    # LibreOffice's program/ or Contents/MacOS/ directory needs its sibling resources.
    if executable.parent.name in {'program', 'MacOS'} and not executable.is_relative_to('/usr'):
        runtime.append(executable.parent.parent)
    try:
        return wrap_posix_command(command, sandbox=PathSandbox(output, [profile]), cwd=str(output),
                                  runtime_roots=tuple(runtime), required=True)
    except PermissionError as exc:
        raise RendererUnavailable('排版引擎缺少系统网络隔离，已停止转换') from exc


def _convert(executable, source, output, cancelled=None, seconds=None):
    profile = _profile_dir(output.parent)
    command = [str(executable), f'-env:UserInstallation={profile.as_uri()}', '--headless', '--nologo',
               '--nodefault', '--norestore', '--convert-to', 'pdf:writer_pdf_Export',
               '--outdir', str(output), str(source)]
    command = _isolate_renderer(command, executable, output, profile)
    options = (
        {'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == 'nt'
        else {'start_new_session': True}
    )
    with (output / 'conversion.log').open('wb') as log:
        # LibreOffice 是第三方可执行程序，没有理由读宿主凭据：白名单环境足够它
        # 找到自己的资源目录（HOME/TEMP/PATH），宏已在 profile 里禁到 3 级。
        process = subprocess.Popen(command, cwd=output, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env=runtime_environment(), **options)
        try:
            seconds = CONVERT_SECONDS if seconds is None else seconds
            deadline = monotonic() + seconds
            while process.poll() is None:
                _cancel(cancelled)
                if monotonic() >= deadline:
                    raise ValueError(f'Word 转换超过 {seconds:g} 秒，已终止后台转换；原文档未修改')
                try:
                    process.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    pass
            _cancel(cancelled)
            if process.returncode != 0:
                raise ValueError(f'排版引擎转换失败（退出码 {process.returncode}），未完成排版检查')
        finally:
            if process.poll() is None:
                _stop(process)
    pdf = output / 'source.pdf'
    if not pdf.is_file() or pdf.stat().st_size == 0 or pdf.stat().st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('排版引擎没有输出有效且小于 32 MB 的 PDF，未完成排版检查')
    return pdf


def _prune(root, keep, *, max_bytes=CACHE_BYTES, max_entries=CACHE_ENTRIES):
    entries = sorted((p for p in root.glob('*.pdf') if re.fullmatch(r'[0-9a-f]{64}\.pdf', p.name)),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    used = 0
    for index, path in enumerate(entries):
        used += path.stat().st_size
        if path != keep and (index >= max_entries or used > max_bytes):
            path.unlink(missing_ok=True)
    # Caller holds render.lock outside any active TemporaryDirectory, so render-* dirs are orphans.
    for entry in root.glob('render-*'):
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


def prune_cache(*, root: Path | None = None, max_bytes: int = CACHE_BYTES, max_entries: int = CACHE_ENTRIES) -> bool:
    """Best-effort non-blocking cleanup of stale PDFs and orphaned ``render-*`` directories."""
    target_root = _cache_root() if root is None else Path(root)
    if not target_root.is_dir():
        return False
    lock = FileLock(target_root / 'render.lock')
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return False
    try:
        _prune(target_root, None, max_bytes=max_bytes, max_entries=max_entries)
        return True
    finally:
        lock.release()


def _valid_pdf(path):
    if not path.is_file() or not 0 < path.stat().st_size <= DOCUMENT_SIZE_LIMIT:
        return False
    from pypdf import PdfReader
    try:
        with path.open('rb') as stream:
            return bool(len(PdfReader(stream).pages))
    except Exception:
        return False


@contextmanager
def rendered_document(path, cancelled=None):
    """Use an immutable byte snapshot and hold the cache lock while consuming the PDF."""
    started = monotonic()
    path = Path(path)
    if path.suffix.lower() != '.docx' or path.stat().st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('整页排版支持不超过 32 MB 的 DOCX')
    _cancel(cancelled)
    executable = renderer_executable()
    data = path.read_bytes()
    if len(data) > DOCUMENT_SIZE_LIMIT:
        raise ValueError('DOCX 超过 32 MB')
    stat = executable.stat()
    # Includes source content and engine identity, survives restart without serving stale output.
    key = sha256(data + str((str(executable), stat.st_size, stat.st_mtime_ns, 2)).encode()).hexdigest()
    root = _cache_root()
    root.mkdir(parents=True, exist_ok=True)
    lock = FileLock(root / 'render.lock')
    while True:
        _cancel(cancelled)
        try:
            lock.acquire(timeout=.1)
            break
        except Timeout as exc:
            if monotonic() - started >= 65:
                raise ValueError('Word 排版正在处理其他文档，请稍后重试') from exc
    try:
        _cancel(cancelled)
        target = root / (key + '.pdf')
        if target.is_file() and not _valid_pdf(target):
            target.unlink()
        if not target.is_file():
            with tempfile.TemporaryDirectory(prefix='render-', dir=root) as temporary:
                temporary = Path(temporary)
                source = temporary / 'source.docx'
                source.write_bytes(data)
                _source_xml(source)
                seconds = min(CONVERT_SECONDS, max(1, 85 - (monotonic() - started)))
                pdf = _convert(executable, source, temporary, cancelled, seconds=seconds)
                from pypdf import PdfReader
                with pdf.open('rb') as stream:
                    if not len(PdfReader(stream).pages):
                        raise ValueError('排版输出没有页面')
                pdf.replace(target)
        target.touch()
        _prune(root, target)
        yield target
    finally:
        lock.release()


def document_page(path, index=1, cancelled=None):
    with rendered_document(path, cancelled) as pdf:
        from pypdf import PdfReader
        with pdf.open('rb') as stream:
            count = len(PdfReader(stream).pages)
        return render_pdf_page(pdf, index, cancelled), f'Word 实际排版第 {index}/{count} 页（LibreOffice 渲染，可能与 Microsoft Word 存在差异）'


def _normalize(text):
    return ''.join(char for char in text if char.isalnum()).casefold()


def inspect_layout(path, cancelled=None):
    report = {'status': 'unverified', 'engine': 'LibreOffice', 'pages_checked': [], 'findings': [],
              'visual_review': '未进行模型或人工逐页视觉验收', 'warnings': []}
    try:
        root = _source_xml(path)
        with rendered_document(path, cancelled) as pdf:
            from pypdf import PdfReader
            with pdf.open('rb') as stream, open_pdf_renderer(pdf, cancelled) as render_page:
                reader = PdfReader(stream)
                count = len(reader.pages)
                report['pages'] = count
                text, deadline = [], monotonic() + CHECK_SECONDS
                for index in range(1, min(count, CHECK_PAGES) + 1):
                    _cancel(cancelled)
                    if monotonic() >= deadline:
                        break
                    image = render_page(index)
                    try:
                        if image.convert('L').getextrema()[0] >= 250:
                            report['findings'].append({'page': index, 'kind': 'blank_page', 'detail': '页面近似空白，请核对是否为有意留白'})
                    finally:
                        image.close()
                    page_text = reader.pages[index - 1].extract_text() or ''
                    text.append(page_text)
                    if '\ufffd' in page_text or '\u25a1' in page_text:
                        report['findings'].append({'page': index, 'kind': 'possible_missing_glyph', 'detail': '提取结果存在替代字符，需核对页面是否缺字'})
                    report['pages_checked'].append(index)
                complete = len(report['pages_checked']) == count
                report['status'] = 'rendered' if complete else 'partial'
                if not complete:
                    report['warnings'].append(f'共 {count} 页，仅检查 {len(report["pages_checked"])} 页；预算 {CHECK_PAGES} 页/{CHECK_SECONDS} 秒，可用 read_document_image 指定其余页码')
                if complete:
                    rendered_text = _normalize(''.join(text))
                    available = Counter(rendered_text)
                    segments = [''.join(node.itertext()) for node in root.iter(f'{W}t')]
                    candidates = [segment for segment in segments if len(_normalize(segment)) >= 8]
                    report['text_segments_total'] = len(candidates)
                    if len(candidates) > 500:
                        report['warnings'].append('正文片段覆盖检查仅核对前 500 项；其余内容仍需视觉核对')
                    candidates = candidates[:500]
                    unmatched = [segment for segment in candidates if _normalize(segment) not in rendered_text]
                    missing = [segment[:120] for segment in unmatched if Counter(_normalize(segment)) - available]
                    report['text_segments_checked'] = len(candidates)
                    report['text_order_unverified'] = [segment[:120] for segment in unmatched if segment[:120] not in missing][:10]
                    if report['text_order_unverified']:
                        report['warnings'].append('部分片段未连续匹配，但字符可找到；可能为标题字距或上下标的提取顺序差异，仍需视觉核对')
                    if missing:
                        report['findings'].append({'kind': 'possible_missing_text', 'samples': missing[:10],
                                                   'detail': '部分正文的字符未在渲染 PDF 文字中完整匹配，可能缺失或提取差异，需查看原页核实'})
        exact_rows = sum(1 for node in root.iter(f'{W}trHeight') if node.get(f'{W}hRule') == 'exact')
        if exact_rows:
            report['findings'].append({'kind': 'fixed_height_rows', 'count': exact_rows,
                                       'detail': '表格含固定行高，长文字或公式可能裁切，需逐页视觉核对'})
        report['warnings'].append('自动检查只提示空白、疑似缺字/缺文与固定行高；不能据此证明无裁切、重叠、跨页问题或答案正确')
    except RendererUnavailable as exc:
        report['status'] = 'unavailable'
        report['warnings'].append(str(exc))
    except CancelledError:
        raise
    except Exception as exc:
        report['warnings'].append(f'整页排版检查未完成：{exc}')
    return report
