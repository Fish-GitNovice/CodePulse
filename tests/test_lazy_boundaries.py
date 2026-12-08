"""Guardrails proving heavy optional subsystems stay lazy until invoked."""
from __future__ import annotations

import subprocess
import sys


def test_core_and_desktop_imports_defer_heavy_optional_dependencies():
    code = """
import sys
import codepulse.tool as reg
reg.new_default_registry()
import codepulse.desktop.desktop_glass
heavy = [
    name for name in (
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineCore",
        "playwright",
        "rapidocr",
        "onnxruntime",
        "pypdfium2",
        "formulas",
    )
    if name in sys.modules
]
assert not heavy, f"Heavy modules loaded eagerly: {heavy}"
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_edge_subpackages_load_without_legacy_root_shims():
    import importlib
    import pytest

    import codepulse.media.comfyui_image as pkg_comfy
    import codepulse.documents.document_text as pkg_doc

    assert hasattr(pkg_comfy, "generate")
    assert hasattr(pkg_doc, "read_document")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("codepulse.comfyui_image")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("codepulse.document_text")
