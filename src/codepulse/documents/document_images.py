"""Bounded PDF rendering and local OCR shared by attachments and agent tools."""
from __future__ import annotations

from concurrent.futures import CancelledError
from collections import OrderedDict
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock
from time import monotonic

IMAGE_PIXELS = 40_000_000
RENDER_EDGE = 2200
_pdf_lock = Lock()  # PDFium is process-global and must never run concurrently.
OCR_MODEL_FILES = {'Det': 'PP-OCRv6_det_small.onnx', 'Rec': 'PP-OCRv6_rec_small.onnx',
                   'Cls': 'ch_ppocr_mobile_v2.0_cls_mobile.onnx'}
_ocr_lock = Lock()  # RapidOCR updates request parameters on the shared engine.
_engine = None
_ocr_cache = OrderedDict()


def _cancel(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()


def _acquire(lock, cancelled):
    deadline = monotonic() + 60
    while not lock.acquire(timeout=.1):
        _cancel(cancelled)
        if monotonic() >= deadline:
            raise ValueError('文档识别繁忙，请稍后重试')
    try:
        _cancel(cancelled)
    except BaseException:
        lock.release()
        raise


def _render_from_document(document, index: int):
    if not 1 <= index <= len(document):
        raise ValueError(f'PDF 页码超出范围，共 {len(document)} 页')
    page = document[index - 1]
    try:
        width, height = page.get_size()
        if min(width, height) <= 0:
            raise ValueError('PDF 页面尺寸无效')
        scale = min(2.5, RENDER_EDGE / max(width, height))
        bitmap = page.render(scale=scale)
        try:
            return bitmap.to_pil().convert('RGB').copy()
        finally:
            bitmap.close()
    finally:
        page.close()


def _pdfium():
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise ValueError('需要安装可选依赖 codepulse[documents]（pip install "codepulse[documents]"）以启用 PDF 页面渲染') from exc
    return pdfium


@contextmanager
def open_pdf_renderer(path, cancelled=None):
    """Hold `_pdf_lock` and a single `PdfDocument` handle for multi-page inspection."""
    _acquire(_pdf_lock, cancelled)
    try:
        pdfium = _pdfium()
        with pdfium.PdfDocument(str(path)) as document:
            yield lambda index: _render_from_document(document, index)
    finally:
        _pdf_lock.release()


def render_pdf_page(path, index=1, cancelled=None):
    """Return an owned PIL image; no native PDF objects leave the mutex."""
    with open_pdf_renderer(path, cancelled) as render:
        return render(index)


def pdf_page_sizes(path, cancelled=None):
    """每页的 (宽, 高) 设计尺寸；预览按它先占好版位，再逐页渲染。"""
    _acquire(_pdf_lock, cancelled)
    try:
        pdfium = _pdfium()
        with pdfium.PdfDocument(str(path)) as document:
            sizes = []
            for page in document:
                try:
                    sizes.append(tuple(page.get_size()))
                finally:
                    page.close()
            return sizes
    finally:
        _pdf_lock.release()


def render_pdf_width(path, index=1, width=RENDER_EDGE, cancelled=None):
    """Render one page scaled to a target pixel width (preview-sized output)."""
    _acquire(_pdf_lock, cancelled)
    try:
        pdfium = _pdfium()
        with pdfium.PdfDocument(str(path)) as document:
            if not 1 <= index <= len(document):
                raise ValueError(f'PDF 页码超出范围，共 {len(document)} 页')
            page = document[index - 1]
            try:
                page_width, page_height = page.get_size()
                if min(page_width, page_height) <= 0:
                    raise ValueError('PDF 页面尺寸无效')
                scale = max(.1, width / page_width)
                # Keep one hostile page from allocating an unbounded bitmap.
                scale = min(scale, RENDER_EDGE / max(page_width, page_height) * 2)
                bitmap = page.render(scale=scale)
                try:
                    return bitmap.to_pil().convert('RGB').copy()
                finally:
                    bitmap.close()
            finally:
                page.close()
    finally:
        _pdf_lock.release()


def load_image(source):
    from PIL import Image, ImageOps
    with Image.open(BytesIO(source) if isinstance(source, bytes) else source) as image:
        if image.width * image.height > IMAGE_PIXELS:
            raise ValueError('图片超过 4000 万像素')
        image.seek(0)
        result = ImageOps.exif_transpose(image).convert('RGB')
        result.thumbnail((RENDER_EDGE, RENDER_EDGE))
        return result.copy()


def recognize_image(image, cancelled=None):
    """CPU OCR with wheel-bundled models; never download models at read time."""
    global _engine
    _cancel(cancelled)
    if image.convert('L').getextrema()[0] >= 250:
        return ''
    key = (image.size, sha256(image.tobytes()).digest())
    _acquire(_ocr_lock, cancelled)
    try:
        if key in _ocr_cache:
            _ocr_cache.move_to_end(key)
            return _ocr_cache[key]
        if _engine is None:
            try:
                import rapidocr
            except ImportError as exc:
                raise ValueError('需要安装可选依赖 codepulse[ocr]（pip install "codepulse[ocr]"）以启用本地 OCR 识别') from exc
            models = Path(rapidocr.__file__).parent / 'models'
            files = OCR_MODEL_FILES
            if not all((models / file).is_file() for file in files.values()):
                raise ValueError('本地 OCR 模型缺失，请重新安装项目的 rapidocr 依赖')
            params = {f'{kind}.model_path': str(models / file) for kind, file in files.items()}
            params.update({'Global.log_level': 'error', 'EngineConfig.onnxruntime.intra_op_num_threads': 2,
                           'EngineConfig.onnxruntime.inter_op_num_threads': 1})
            _engine = rapidocr.RapidOCR(params=params)
        output = _engine(image)
        _cancel(cancelled)
        text = '\n'.join(str(text) for text in (output.txts or ()))[:96000]
        _ocr_cache[key] = text
        while len(_ocr_cache) > 16:
            _ocr_cache.popitem(last=False)
        return text
    except (CancelledError, ValueError):
        raise
    except Exception as exc:
        raise ValueError('本地 OCR 识别失败，请检查依赖或用文档图像工具查看原页') from exc
    finally:
        _ocr_lock.release()


def document_image(path, index=1, cancelled=None, mode='page'):
    """PDF/Word page, or explicitly numbered embedded Office media."""
    from .document_text import DOCUMENT_SIZE_LIMIT, _check_package
    from zipfile import ZipFile
    path = Path(path)
    if path.stat().st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('文档超过 32 MB')
    _cancel(cancelled)
    if mode not in {'page', 'embedded'}:
        raise ValueError('mode 必须是 page 或 embedded')
    if path.suffix.lower() == '.pdf':
        if mode != 'page':
            raise ValueError('PDF 只支持 page 模式')
        return render_pdf_page(path, index, cancelled), f'PDF 第 {index} 页'
    if path.suffix.lower() == '.docx' and mode == 'page':
        from .document_layout import document_page
        return document_page(path, index, cancelled)
    prefix = {'.docx': 'word/media/', '.xlsx': 'xl/media/', '.xlsm': 'xl/media/'}.get(path.suffix.lower())
    if prefix is None:
        raise ValueError('支持 PDF 页面和 DOCX/XLSX/XLSM 内嵌图片')
    if mode != 'embedded':
        raise ValueError('Excel 暂不提供整页渲染；查看内嵌图片请指定 mode=embedded，图表数据可用 read 读取')
    _check_package(path)
    with ZipFile(path) as archive:
        images = [name for name in archive.namelist() if name.startswith(prefix)
                  and Path(name).suffix.lower() in {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tiff', '.tif'}]
        if not 1 <= index <= len(images):
            raise ValueError(f'内嵌图片序号超出范围，共 {len(images)} 张；Word 序号不是页码，Excel 图表信息可用 read 读取')
        name = images[index - 1]
        return load_image(archive.read(name)), f'内嵌图片 {index}/{len(images)}：{Path(name).name}（不是文档页码）'
