"""在独立进程里探明 PDF 结构；超时由父进程直接 kill。

为什么需要这个进程：`pypdf` 的 xref / trailer / 页树 / 加密字典解析都在纯
Python（部分在 C 扩展）的循环里，**不检查任何取消标志**。一条几 KB 的构造
炸弹就能让调用线程在里面转几十秒、内存翻几十倍，而主进程那边的
`cancelled.is_set()` 检查点根本轮不到执行（CVE-2026-119203~119209 全是这一类）。

父进程的 `subprocess.run(timeout=…)` 是唯一能真正终止它的手段——Python 线程
无法被强制打断。因此这一步只做"结构探测"：打开文件、解密、构建页树、数页数，
把最危险的一段隔离出去；真正的取文本仍留在主进程，以复用已经加载的 OCR 模型。

只读、不写、不联网；输出走 stdout 的单个 JSON，其余一律丢弃。
"""
from __future__ import annotations

import contextlib
import json
import sys


def _page_has_image(page) -> bool:
    resources = page.get('/Resources', {})
    resources = resources.get_object() if hasattr(resources, 'get_object') else resources
    objects = resources.get('/XObject', {}) if isinstance(resources, dict) else {}
    objects = objects.get_object() if hasattr(objects, 'get_object') else objects
    if not isinstance(objects, dict):
        return False
    return any(
        isinstance(target := (obj.get_object() if hasattr(obj, 'get_object') else obj), dict)
        and target.get('/Subtype') == '/Image'
        for obj in objects.values()
    )


def probe(payload: dict) -> dict:
    from pypdf import PdfReader

    path = payload.get('path')
    if not isinstance(path, str) or not path:
        return {'status': 'error', 'reason': '缺少路径'}
    extract_text = bool(payload.get('extract_text', False))
    max_pages = max(1, int(payload.get('max_pages', 500)))
    text_limit = max(1024, int(payload.get('text_limit', 96_000)))
    with open(path, 'rb') as stream:
        reader = PdfReader(stream)
        encrypted = bool(reader.is_encrypted)
        if encrypted and not reader.decrypt(''):
            # 空口令解不开：结构可能仍可读，但后续提取一定会失败，提前报出来。
            return {'status': 'encrypted', 'reason': 'PDF 已加密，请解密后再添加'}
        pages = len(reader.pages)
        # 页树构建完成不代表页面对象都解析过；再摸一遍前若干页，把对象层的
        # 解析成本也放进这个受超时保护的进程里。
        for page in reader.pages[:min(pages, 200)]:
            _ = page.get('/Contents')
        result: dict = {'status': 'ok', 'pages': pages, 'encrypted': encrypted}
        if extract_text:
            extracted: list[dict] = []
            remaining = text_limit
            for page in reader.pages[:max_pages]:
                if remaining <= 0:
                    break
                original = page.extract_text() or ''
                content = original[:remaining] if len(original) > remaining else original
                remaining -= len(content)
                has_image = _page_has_image(page) if len(original.strip()) < 80 else False
                extracted.append({'text': content, 'has_image': has_image})
                if remaining <= 0:
                    break
            result['extracted'] = extracted
    return result


if __name__ == '__main__':
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = probe(json.load(sys.stdin))
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    except Exception:
        # 具体异常类型可能暴露 pypdf 内部状态，只给一句面向用户的说明。
        print(json.dumps({'status': 'error', 'reason': 'PDF 结构无法解析，文件可能损坏或不是有效 PDF'}, ensure_ascii=True))
