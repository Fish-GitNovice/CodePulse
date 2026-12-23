"""Tests for friendly missing-extra errors when optional dependencies are absent."""
from __future__ import annotations

import builtins
import importlib.util

import pytest

from codepulse.documents import document_images
from codepulse import formula_worker, ui_test
from codepulse.automation import __main__ as automation_cli
from codepulse.automation.browser import BrowserWorker
from codepulse.automation.errors import AutomationPreconditionError


def _block_imports(monkeypatch, blocked: set[str]):
    real_import = builtins.__import__

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        top = name.split(".", 1)[0]
        if top in blocked:
            raise ImportError(f"blocked optional dependency: {top}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)


def test_missing_browser_extra_gives_clear_hints(monkeypatch, tmp_path):
    _block_imports(monkeypatch, {"playwright"})
    worker = BrowserWorker(tmp_path)
    with pytest.raises(AutomationPreconditionError, match=r"codepulse\[browser\]"):
        worker._start(str(tmp_path), headless=True)

    with pytest.raises(RuntimeError, match=r"codepulse\[browser\]"):
        ui_test.run_plan("http://127.0.0.1:8000", {"steps": []}, tmp_path)

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "playwright" else object())
    with pytest.raises(SystemExit) as exc:
        automation_cli.main(["install-browser"])
    assert exc.value.code == 1


def test_missing_ocr_and_documents_extras_give_clear_hints(monkeypatch, tmp_path):
    from collections import OrderedDict
    from PIL import Image

    # Exercise a cold import even if a preceding document test already ran OCR.
    monkeypatch.setattr(document_images, "_engine", None)
    monkeypatch.setattr(document_images, "_ocr_cache", OrderedDict())
    _block_imports(monkeypatch, {"rapidocr"})
    img = Image.new("RGB", (8, 8), (0, 0, 0))
    with pytest.raises(ValueError, match=r"codepulse\[ocr\]"):
        document_images.recognize_image(img)

    _block_imports(monkeypatch, {"pypdfium2"})
    with pytest.raises(ValueError, match=r"codepulse\[documents\]"):
        document_images.pdf_page_sizes(tmp_path / "missing.pdf")

    _block_imports(monkeypatch, {"formulas"})
    result = formula_worker.calculate({"cells": {"A1": "=1+1"}, "targets": ["A1"]})
    assert result["status"] == "unverified"
    assert "codepulse[documents]" in result["reason"]
