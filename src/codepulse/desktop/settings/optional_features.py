"""Report local optional dependencies without starting a browser or OCR engine."""
from importlib.util import find_spec
from pathlib import Path
import sys
import time


def dependency_status():
    def installed(module):
        try:
            return find_spec(module)
        except (ValueError, ImportError):
            return None

    frozen = getattr(sys, "frozen", False)
    browser = installed("playwright")
    engine = installed("rapidocr")
    ocr = None
    if engine and engine.origin and installed("onnxruntime"):
        from codepulse.documents.document_images import OCR_MODEL_FILES
        models = Path(engine.origin).parent / "models"
        ocr = all((models / file).is_file() for file in OCR_MODEL_FILES.values())
    prefix = "当前安装包缺少依赖，请使用源码版。" if frozen else ""
    return {
        "checked": time.strftime("%H:%M:%S"),
        "browser": ("已检测到 Playwright，启动时检查 Chromium。" if browser else
                    prefix + "需安装浏览器扩展。运行 uv sync --locked --extra browser --extra ocr。")
                   + " 如缺少 Chromium，运行 uv run --no-sync python -m playwright install chromium。",
        "ocr": ("已检测到 OCR 引擎与模型。" if ocr else
                prefix + "需安装 OCR 引擎与模型。运行 uv sync --locked --extra browser --extra ocr。"),
    }
