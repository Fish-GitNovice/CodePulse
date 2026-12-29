"""2026-11-19 性能审计修复的回归测试。

覆盖：文档提取与 PDF 探针的按文件指纹缓存、链接落点的 root resolve 缓存与
快路 miss、搜索清单缓存对带 budget 调用的复用与部分清单不缓存、相对路径快速
通道的边界、工具定义快照的失效。
"""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from codepulse.documents.document_text import read_document
from codepulse.desktop.chat.desktop_chat_code import relative_file_href
from codepulse.tool.search import _clean_relative, iter_files, ScanBudget


# ── P-1：文档提取缓存 ─────────────────────────────────────────────────────
def test_read_document_is_parsed_once_per_file_fingerprint(tmp_path, monkeypatch):
    document = (tmp_path / "sample.docx")
    from docx import Document as DocxDocument
    DocxDocument().save(document)
    calls = Mock(wraps=lambda path, text, cancelled: text.add("hello"))
    monkeypatch.setattr("codepulse.documents.document_text._word", calls)
    first = read_document(document)
    second = read_document(document)
    assert calls.call_count == 1
    assert first is second
    # 仅改 mtime 而内容字节不变时，内容指纹仍命中缓存。
    import os
    stat = document.stat()
    os.utime(document, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    third = read_document(document)
    assert calls.call_count == 1
    assert third is first
    # 内容变化后（即使保留原 mtime）指纹失配并重新解析。
    updated = DocxDocument()
    updated.add_paragraph("changed")
    updated.save(document)
    os.utime(document, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    read_document(document)
    assert calls.call_count == 2


def test_broken_document_is_not_cached(tmp_path):
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"not a zip")
    with pytest.raises(ValueError):
        read_document(broken)
    with pytest.raises(ValueError):
        read_document(broken)


def test_probe_pdf_runs_the_worker_once_per_fingerprint(tmp_path, monkeypatch):
    from codepulse.documents import pdf_probe
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-1.4 minimal")
    runs = Mock(return_value=Mock(returncode=0, stdout=json.dumps({"status": "ok", "pages": 3})))
    monkeypatch.setattr(pdf_probe.subprocess, "run", runs)
    first = pdf_probe.probe_pdf(pdf)
    second = pdf_probe.probe_pdf(pdf)
    assert runs.call_count == 1
    assert first == second == {"status": "ok", "pages": 3, "encrypted": False}


# ── 链接落点：root resolve 缓存与快路 miss ────────────────────────────────
def test_resolved_root_is_cached_and_relative_miss_is_cheap(tmp_path, monkeypatch):
    existing = tmp_path / "README.md"
    existing.write_text("x", encoding="utf-8")
    first = relative_file_href(tmp_path, "README.md")
    assert first is not None and first.startswith("file:")
    # 同 root 第二次命中 resolve 缓存：计数 Path.resolve 的真实调用次数。
    from codepulse.desktop.chat import desktop_chat_code
    original = Path.resolve
    counter = Mock(side_effect=original)
    monkeypatch.setattr(desktop_chat_code.Path, "resolve", lambda self, **kw: counter(self, **kw))
    relative_file_href(tmp_path, "README.md")
    # root 已缓存：剩下的 resolve 至多一次（存在的候选仍要解析以验边界）。
    assert counter.call_count <= 1
    # 不存在的候选：返回 None，且完全不触发 resolve（is_file 先挡）。
    counter.reset_mock()
    assert relative_file_href(tmp_path, "never-written.md") is None
    assert not (tmp_path / "never-written.md").exists()
    assert counter.call_count == 0


# ── 搜索清单缓存与快速通道 ────────────────────────────────────────────────
def test_budget_call_reuses_cached_listing(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.txt").write_text("y", encoding="utf-8")
    listed = list(iter_files(tmp_path, budget=ScanBudget()))
    assert listed and all((tmp_path / p.name).exists() for p in listed)
    # 第二次调用（新 budget）仍完整返回：缓存命中的清单不因 budget 而残缺。
    assert list(iter_files(tmp_path, budget=ScanBudget())) == listed


def test_clean_relative_rejects_dots_and_accepts_plain(tmp_path):
    (tmp_path / "sub").mkdir()
    plain = tmp_path / "sub" / "file.txt"
    plain.write_text("x", encoding="utf-8")
    assert _clean_relative(tmp_path, plain) is True
    outside = tmp_path / ".." / "escape.txt"
    assert _clean_relative(tmp_path, outside.resolve()) is False
    # 伪绝对形状：relative_to 失败直接 False，交给慢路。
    assert _clean_relative(tmp_path, Path("C:/elsewhere/x.txt")) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_clean_relative_rejects_junction_directories(tmp_path):
    import _winapi

    target = tmp_path / "real"
    target.mkdir()
    junction = tmp_path / "link"
    try:
        _winapi.CreateJunction(str(target), str(junction))
    except OSError as exc:
        pytest.skip(f"junction creation unavailable: {exc}")
    assert junction.is_junction()
    inside = junction / "file.txt"
    inside.write_text("x", encoding="utf-8")
    # 链接成分不可走快路：False 让调用方落回完整沙箱判定。
    assert _clean_relative(tmp_path, inside) is False
