"""Native document visuals and explicit verification of generated files."""
from __future__ import annotations

import base64
import json
from io import BytesIO
from threading import Event
from typing import Any

from ..llm import ImageBlock
from .background import _background
from .base import BaseTool, Result, schema


class ReadDocumentImage(BaseTool):
    name = 'read_document_image'
    read_only = True
    timeout = 120
    description = ('查看 PDF/DOCX 某页的实际排版图像，核对公式、表格、分页、裁切和扫描题目。'
                   'mode 默认 page，DOCX 通过本地引擎渲染并缓存；缺少引擎会明确报错，不用内嵌图片冒充页面。'
                   'mode=embedded 可单独查看 DOCX/XLSX/XLSM 的内嵌图片，此时 index 是图片序号。'
                   'index 从 1 开始；最多 32 MB，不修改原文件；仅支持视觉模型。')
    parameters = schema(['path'], path='PDF 或 Office 文件路径')
    parameters['properties']['index'] = {'type': 'integer', 'minimum': 1, 'maximum': 10000,
                                         'description': '页码或内嵌图片序号，默认 1'}
    parameters['properties']['mode'] = {'type': 'string', 'enum': ['page', 'embedded'],
                                        'description': '默认 page：PDF/Word 页面；embedded：Office 内嵌图片'}

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..safe_paths import open_verified_read
        path = self.path(args['path'])
        def read(cancelled: Event) -> Result:
            with open_verified_read(path, self.sandbox, tool=self.name, check_secret=True):
                pass
            from ..documents.document_images import document_image
            try:
                image, label = document_image(path, args.get('index', 1), cancelled, args.get('mode', 'page'))
            except ValueError as exc:
                return Result(str(exc), True, 'document_error')
            try:
                output = BytesIO()
                image.save(output, format='JPEG', quality=88)
            finally:
                image.close()
            return Result(f'{path.name}：{label}；请依据真实图像解读，不把 OCR 当作完整画面。',
                          image=ImageBlock('image/jpeg', base64.b64encode(output.getvalue()).decode('ascii'), path.name))
        return await _background(read)


class ValidateFile(BaseTool):
    name = 'validate_file'
    read_only = True
    timeout = 120
    description = ('交付文件前重新打开验证 DOCX、PPTX、PDF、XLSX/XLSM、图片、JSON/CSV/文本，检查文件真实格式、结构和错误。'
                   'DOCX 会实际分页渲染并检查空白、疑似缺字/缺文和固定行高，返回 layout 页码及未验证项；'
                   '仍需视觉模型用 read_document_image 逐页核对排版。表格可独立核算常见公式并与缓存比较，'
                   '不能替代 Excel 全部函数；不修改原文件。结构通过不代表题目答案或排版完全正确。')
    parameters = schema(['path'], path='待校验成果文件路径')

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..documents.document_validation import validate_file
        from ..safe_paths import open_verified_read
        path = self.path(args['path'])
        def _validate(cancelled: Event) -> Any:
            with open_verified_read(path, self.sandbox, tool=self.name, check_secret=True):
                pass
            return validate_file(path, cancelled)
        try:
            report = await _background(_validate)
        except ValueError as exc:
            return Result(str(exc), True, 'validation_error')
        from ..verification import file_verification
        verification = file_verification(report)
        failed = verification['status'] == 'failed'
        return Result(json.dumps(report, ensure_ascii=False), failed,
                      'file_invalid' if failed else 'ok', verification=verification)
