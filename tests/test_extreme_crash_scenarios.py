"""Extreme stress, fault-injection, and adversarial input tests across CodePulse modules."""
from __future__ import annotations

import asyncio
import errno
import io
import json
import struct
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NullObject


# ---------------------------------------------------------------------------
# 1. 文档、图像与 OCR 解析炸弹 & 畸形输入
# ---------------------------------------------------------------------------

def _make_png_bomb(width: int, height: int) -> bytes:
    """Build a tiny valid PNG header claiming huge pixel dimensions (decompression bomb)."""
    def chunk(tag: bytes, payload: bytes) -> bytes:
        body = tag + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 1 scanline-ish minimal zlib payload (won't even be reached if dimensions checked first)
    idat = zlib.compress(b"\x00" * 16)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


@pytest.mark.asyncio
async def test_read_image_extreme_inputs(tmp_path: Path) -> None:
    from codepulse.tool.images import ReadImage

    tool = ReadImage(tmp_path)

    # 1a. Decompression bomb (small file, > 40M pixels)
    bomb = tmp_path / "bomb.png"
    bomb.write_bytes(_make_png_bomb(10_000, 10_000))
    res = await tool.execute({"path": str(bomb)})
    assert res.is_error and res.code == "size_limit"

    # 1b. Truncated / corrupt PNG & JPEG & WEBP headers
    for name, header in [
        ("corrupt.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00IHDRgarbage"),
        ("corrupt.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00corrupt"),
        ("corrupt.webp", b"RIFF\x10\x00\x00\x00WEBPbad"),
        ("empty.png", b""),
        ("text_as_png.png", b"not an image at all"),
    ]:
        p = tmp_path / name
        p.write_bytes(header)
        res = await tool.execute({"path": str(p)})
        assert res.is_error


def test_document_pdf_malformed_xobject_and_corrupt_files(tmp_path: Path, monkeypatch) -> None:
    from pypdf.generic import DecodedStreamObject
    from codepulse.documents import document_text
    from codepulse.documents.document_validation import validate_file

    # 1c. PDF with valid readable text AND malformed /XObject ([NullObject] or {/Im0: NullObject})
    # must still extract the readable text instead of crashing on /XObject traversal.
    def _add_text_page(writer: PdfWriter, xobj_val) -> None:
        page = writer.add_blank_page(width=200, height=200)
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 100 Td (Hello CodePulse PDF) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                })
            }),
            NameObject("/XObject"): xobj_val,
        })

    writer = PdfWriter()
    _add_text_page(writer, ArrayObject([NullObject()]))
    malformed_pdf = tmp_path / "malformed_xobject.pdf"
    with malformed_pdf.open("wb") as handle:
        writer.write(handle)

    monkeypatch.setattr("codepulse.documents.pdf_probe.probe_pdf", lambda p: {"status": "ok", "pages": 1, "encrypted": False})
    monkeypatch.setattr("codepulse.documents.document_images.render_pdf_page", lambda p, i, c=None: Image.new("RGB", (10, 10), "white"))
    monkeypatch.setattr("codepulse.documents.document_images.recognize_image", lambda img, c=None: "")

    doc1 = document_text.read_document(malformed_pdf)
    assert "Hello CodePulse PDF" in doc1.text

    writer2 = PdfWriter()
    _add_text_page(writer2, DictionaryObject({NameObject("/Im0"): NullObject()}))
    malformed_pdf2 = tmp_path / "malformed_xobject_dict.pdf"
    with malformed_pdf2.open("wb") as handle:
        writer2.write(handle)

    doc2 = document_text.read_document(malformed_pdf2)
    assert "Hello CodePulse PDF" in doc2.text

    # 1d. Zip bomb in DOCX (> 64 MB uncompressed claimed)
    zip_bomb_docx = tmp_path / "bomb.docx"
    with zipfile.ZipFile(zip_bomb_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * 65_000_000)

    with pytest.raises(ValueError, match="64 MB"):
        document_text.read_document(zip_bomb_docx)

    report = validate_file(zip_bomb_docx)
    assert report["status"] == "invalid"

    # 1e. Corrupt XLSX & 0-byte PDF & invalid JSON/CSV
    bad_xlsx = tmp_path / "bad.xlsx"
    bad_xlsx.write_bytes(b"PK\x03\x04corrupted_zip_payload")
    assert validate_file(bad_xlsx)["status"] == "invalid"
    with pytest.raises(ValueError):
        document_text.read_document(bad_xlsx)

    zero_pdf = tmp_path / "zero.pdf"
    zero_pdf.write_bytes(b"")
    assert validate_file(zero_pdf)["status"] == "invalid"


@pytest.mark.asyncio
async def test_read_document_image_rgba_embedded_and_errors(tmp_path: Path) -> None:
    from codepulse.tool.documents import ReadDocumentImage

    # Embedded RGBA PNG inside a DOCX should convert cleanly to RGB JPEG without crashing
    docx_path = tmp_path / "with_rgba.docx"
    buf = io.BytesIO()
    Image.new("RGBA", (32, 32), (255, 0, 0, 128)).save(buf, format="PNG")
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body/></w:document>")
        zf.writestr("word/media/image1.png", buf.getvalue())

    tool = ReadDocumentImage(tmp_path)
    res = await tool.execute({"path": str(docx_path), "mode": "embedded", "index": 1})
    assert not res.is_error
    assert res.image is not None

    # Out-of-range index should return structured tool error, not unhandled exception
    res_oob = await tool.execute({"path": str(docx_path), "mode": "embedded", "index": 99})
    assert res_oob.is_error


def test_spreadsheet_extreme_dimensions_and_formulas(tmp_path: Path) -> None:
    from openpyxl import Workbook
    from codepulse.documents.document_validation import validate_file
    from codepulse.documents.document_text import read_document

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "=1/0"
    ws["A2"] = "=SUM(A1:A1000000)"
    ws["B1"] = "ok"
    xlsx_path = tmp_path / "formulas.xlsx"
    wb.save(xlsx_path)

    doc = read_document(xlsx_path)
    assert "工作表" in doc.text
    report = validate_file(xlsx_path)
    assert report["status"] in {"structure_valid", "issues_found"}


# ---------------------------------------------------------------------------
# 2. 流式事件适配与 Reducer 极端容错
# ---------------------------------------------------------------------------

def test_stream_adapt_extreme_malformed_notifications() -> None:
    from codepulse.stream.adapt import adapt
    from codepulse.stream.reduce import State, initialState, reduce

    # 2a. Unknown plan step status must NOT crash adapt() with KeyError
    events = adapt({
        "method": "turn/plan/updated",
        "params": {
            "plan": [
                {"step": "step 1", "status": "completed"},
                {"step": "step 2", "status": "failed"},
                {"step": "step 3", "status": "unknown_upstream_status"},
            ]
        },
    })
    assert events and events[0]["t"] == "plan.set"

    # 2b. process/exited with None stdout/stderr or missing fields
    events = adapt({
        "method": "process/exited",
        "params": {"processHandle": "p1", "exitCode": 1, "stdout": None, "stderr": None},
    })
    assert events and events[0]["status"] == "failed"

    # 2c. item/completed with changes=None or missing plan text
    events = adapt({
        "method": "item/completed",
        "params": {
            "item": {"id": "it1", "type": "fileChange", "changes": None, "status": "completed"}
        },
    })
    assert any(e["t"] == "tool.update" for e in events)

    events = adapt({
        "method": "item/completed",
        "params": {
            "item": {"id": "it2", "type": "plan", "text": None, "status": "completed"}
        },
    })
    assert any(e["t"] == "tool.update" for e in events)

    # 2d. error notification missing willRetry or non-dict error
    events = adapt({
        "method": "error",
        "params": {"error": {"message": "boom"}},
    })
    assert any(e["t"] == "turn.end" for e in events)

    events = adapt({
        "method": "error",
        "params": {"error": "raw string error", "willRetry": False},
    })
    assert any(e["t"] == "error" for e in events)

    # 2e. turn/completed with non-dict error or empty error dict
    events = adapt({
        "method": "turn/completed",
        "params": {"turn": {"status": "failed", "error": {}}},
    })
    assert any(e["t"] == "turn.end" for e in events)

    # 2f. thread/tokenUsage/updated with missing category keys
    events = adapt({
        "method": "thread/tokenUsage/updated",
        "params": {"tokenUsage": {"last": {"totalTokens": 123}}},
    })
    assert events and events[0]["t"] == "usage"

    # 2g. Reducer resilience against None diff/output/text
    s = initialState
    s = reduce(s, {"t": "tool.start", "id": "t1", "title": "run", "kind": "execute", "status": "in_progress"})
    s = reduce(s, {"t": "tool.update", "id": "t1", "output": None, "diff": None})
    s = reduce(s, {"t": "text.delta", "text": None, "itemId": "m1"})
    assert isinstance(s, State)


# ---------------------------------------------------------------------------
# 3. 桌面端终端 PTY 生命周期与异常字符输出
# ---------------------------------------------------------------------------

def test_workspace_terminal_worker_finished_and_surrogate_cursor(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(WorkspaceTerminal, "focus_input", lambda self: None)
    owner = SimpleNamespace(host=SimpleNamespace(project=tmp_path))
    term = WorkspaceTerminal(owner)
    try:
        # 3a. Simulate active worker finishing/failing: must reset process, dot, and append notice
        class DummyWorker:
            size = (24, 80)

            def __init__(self):
                self.cleanup_done = SimpleNamespace(is_set=lambda: True)

            def stop_async(self):
                pass

        class DummyProcess:
            def __init__(self, alive: bool):
                self._alive = alive

            def isalive(self) -> bool:
                return self._alive

            def setwinsize(self, lines: int, cols: int) -> None:
                pass

        active_worker = DummyWorker()
        fake_process = DummyProcess(False)
        term.worker = active_worker
        term._ready(active_worker, fake_process)
        assert term.process is fake_process
        assert term._status_dot._alive is True

        term._finished(active_worker, "spawn failed")
        term._flush()
        assert term.process is None
        assert term._status_dot._alive is False
        assert "终端启动失败：spawn failed" in term.output.toPlainText()

        # Stale worker finishing must NOT clobber a newer active worker
        new_worker = DummyWorker()
        new_process = DummyProcess(True)
        term.worker = new_worker
        term._ready(new_worker, new_process)
        term._finished(active_worker, "old error")
        assert term.process is new_process
        assert term._status_dot._alive is True

        # 3b. Unpaired surrogate character in pyte screen before cursor must not crash _paint_cursor
        term.screen.reset()
        term.screen.buffer[0][0] = term.screen.default_char._replace(data="\ud800")
        term.screen.cursor.x = 1
        term.screen.cursor.y = 0
        term._render()

        # 3c. Massive ANSI burst & OSC 7 with NUL byte must not crash _flush
        term._receive("\x1b]7;file://localhost/C:/bad\x00path\x07" + ("\x1b[31mHELLO\x1b[0m\r\n" * 500))
        term._flush()
        assert "\x00" not in str(term.cwd)
    finally:
        term.shutdown(wait=True)
        term.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


# ---------------------------------------------------------------------------
# 4. MCP 客户端极端断流、畸形载荷与管道破裂
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_client_broken_pipe_and_malformed_result() -> None:
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient, _StdioTransport

    cfg = MCPServerConfig(name="fake", type="stdio", command="python")
    client = MCPClient(cfg)

    # 4a. BrokenPipeError during stdin write/drain must turn into MCPError / failed Result, not crash
    class DeadStdin:
        def is_closing(self) -> bool:
            return False

        def write(self, data: bytes) -> None:
            raise BrokenPipeError("pipe closed")

        async def drain(self) -> None:
            raise BrokenPipeError("pipe closed")

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    class DummyStdout:
        async def readline(self) -> bytes:
            return b""

        async def read(self, n: int) -> bytes:
            return b""

    transport = _StdioTransport(cfg)
    transport.process = SimpleNamespace(
        stdin=DeadStdin(),
        stdout=DummyStdout(),
        returncode=1,
        pid=999999,
    )
    client.transport = transport

    res = await client.call_tool("echo", {"x": 1})
    assert res.is_error and res.code == "mcp_error"
    assert client.healthy is False

    # 4b. Server returns non-dict "result" (e.g. string) -> must not crash with AttributeError
    class StringResultTransport:
        async def request(self, payload: dict) -> dict:
            return {"jsonrpc": "2.0", "id": payload["id"], "result": "unexpected-string"}

        async def close(self) -> None:
            pass

    client2 = MCPClient(cfg)
    client2.transport = StringResultTransport()
    res2 = await client2.call_tool("echo", {})
    assert res2.is_error and res2.code == "mcp_error"


# ---------------------------------------------------------------------------
# 5. 会话持久化、损坏恢复、并发写入与磁盘写满 (ENOSPC)
# ---------------------------------------------------------------------------

def test_sessions_corrupt_legacy_and_jsonl_and_enospc(tmp_path: Path, monkeypatch) -> None:
    from codepulse import sessions, session_cache
    from codepulse.conversation import Conversation

    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    project = tmp_path / "proj"
    project.mkdir()

    sid = "20261125-220000-deadbeef"
    conv = Conversation()
    conv.add_user("hello")
    conv.add_assistant("world")
    sessions.save_session(str(project), sid, conv, model="m", provider="p")

    # 5a. Corrupt legacy .json beside JSONL with updated_at=None / "bad" must NOT crash load_session or list_sessions
    legacy_path = sessions._session_json_path(project, sid)
    legacy_path.write_text(json.dumps({"id": sid, "updated_at": None, "messages": [{"role": "user", "content": "hi"}]}), encoding="utf-8")

    meta, loaded = sessions.load_session(str(project), sid)
    assert len(loaded.messages()) == 2
    listed = sessions.list_sessions(str(project))
    assert any(item.session_id == sid for item in listed)

    # Also test updated_at as string
    legacy_path.write_text(json.dumps({"id": sid, "updated_at": "not-a-float", "messages": []}), encoding="utf-8")
    sessions._listed_jsonl_meta.cache_clear()
    meta2, _ = sessions.load_session(str(project), sid)
    assert meta2.session_id == sid
    assert any(item.session_id == sid for item in sessions.list_sessions(str(project)))

    # 5b. Corrupt JSONL tail (invalid UTF-8 + half JSON + null fields + NaN ts)
    jsonl_path = sessions.get_session_file_path(project, sid)
    with jsonl_path.open("ab") as handle:
        handle.write(b'{"role":"user","content":"truncated\n')
        handle.write(b"\xff\xfe\xfd\n")
        handle.write(b'{"role":"user","content":"still alive","ts":null}\n')
        handle.write(b'{"role":"assistant","content":"ok","tool_uses":null,"ts":1e999}\n')

    # Clear cache so full replay parses the damaged file
    session_cache.forget(str(sessions.sessions_dir(project)), sid)
    sessions._listed_jsonl_meta.cache_clear()
    _, recovered = sessions.load_session(str(project), sid)
    assert len(recovered.messages()) >= 2

    # 5c. Corrupt on-disk cache files must transparently fall back to full replay
    cache_entry = session_cache.entry_dir(sessions.sessions_dir(project), sid)
    if cache_entry is not None:
        (cache_entry / "state.json").write_bytes(b"{corrupt-cache")
        (cache_entry / "meta.json").write_bytes(b"\x00\x01\x02")
    sessions._listed_jsonl_meta.cache_clear()
    _, recovered2 = sessions.load_session(str(project), sid)
    assert len(recovered2.messages()) >= 2


def test_checkpoint_store_corruption_and_cycle(tmp_path: Path) -> None:
    from codepulse.checkpoint_store import MessageStore

    store = MessageStore(tmp_path)
    tail = store.save([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    assert len(store.load(tail)) == 2

    # Tamper with stored node -> checksum error, not silent corruption
    node_path = store._path(tail)
    data = json.loads(node_path.read_text(encoding="utf-8"))
    data["parent"] = tail  # introduce self-cycle
    node_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        store.load(tail)


# ---------------------------------------------------------------------------
# 6. 上下文压缩 & 序列化极限边界 & Web SSRF/畸形编码
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_compaction_tiny_window_and_unserializable_inputs(tmp_path: Path) -> None:
    from codepulse.compact.manager import ContextCompactionError, ContextManager
    from codepulse.compact.state import new_session_runtime
    from codepulse.conversation import Conversation

    provider = SimpleNamespace(name="dummy", model="dummy-model", context_window=64)
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime, context_window=64)

    conv = Conversation()
    for i in range(40):
        conv.add_user(f"user message {i} " * 200)
        conv.add_assistant(f"assistant reply {i} " * 200)

    with pytest.raises(ContextCompactionError):
        await manager.acompact(conv, [], reason="manual")
    # Original conversation must remain intact
    assert len(conv.messages()) == 80


@pytest.mark.asyncio
async def test_openai_compat_null_delta_and_null_tool_index(monkeypatch) -> None:
    from codepulse.config import ProviderConfig
    from codepulse.conversation import Conversation
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    class FakeStream:
        def __init__(self, chunks):
            self._iter = iter(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration:
                raise StopAsyncIteration from None

    chunks = [
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", reasoning_content=None, tool_calls=[
                SimpleNamespace(index=None, id="call_1", function=SimpleNamespace(name="read", arguments='{"path":"a"}')),
                SimpleNamespace(index=1, id="call_2", function=SimpleNamespace(name="read", arguments='{"path":"b"}')),
            ]), finish_reason=None)],
        ),
        # Many relays emit delta=None on the final finish_reason chunk
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=None, finish_reason="stop")],
        ),
    ]

    cfg = ProviderConfig(name="compat", protocol="openai-compat", api_key="k", model="gpt-4o-mini")
    provider = OpenAICompatProvider(cfg)
    monkeypatch.setattr(
        provider._client.chat.completions,
        "create",
        lambda **kwargs: asyncio.sleep(0, result=FakeStream(chunks)),
    )

    conv = Conversation()
    conv.add_user("hello")
    collected = [ev async for ev in provider.stream(conv)]
    assert any(getattr(ev, "stop_reason", None) in ("stop", "tool_calls") for ev in collected)


@pytest.mark.asyncio
async def test_openai_compat_tool_call_starts_without_streaming_id(monkeypatch) -> None:
    from codepulse.config import ProviderConfig
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolCallComplete, ToolCallDelta, ToolCallStart
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    class FakeStream:
        def __init__(self, chunks):
            self._iter = iter(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration:
                raise StopAsyncIteration from None

    chunks = [
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=[
                SimpleNamespace(index=0, id=None, function=SimpleNamespace(name="write", arguments='{"path":"a.html"')),
            ]), finish_reason=None)],
        ),
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=[
                SimpleNamespace(index=0, id="late_id_1", function=SimpleNamespace(name=None, arguments=',"content":"ok"}')),
            ]), finish_reason=None)],
        ),
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=None, finish_reason="tool_calls")],
        ),
    ]

    cfg = ProviderConfig(name="compat", protocol="openai-compat", api_key="k", model="glm-5.3-flash")
    provider = OpenAICompatProvider(cfg)
    monkeypatch.setattr(
        provider._client.chat.completions,
        "create",
        lambda **kwargs: asyncio.sleep(0, result=FakeStream(chunks)),
    )

    conv = Conversation()
    conv.add_user("write file")
    collected = [ev async for ev in provider.stream(conv)]
    starts = [ev for ev in collected if isinstance(ev, ToolCallStart)]
    deltas = [ev for ev in collected if isinstance(ev, ToolCallDelta)]
    completes = [ev for ev in collected if isinstance(ev, ToolCallComplete)]
    assert len(starts) == 1
    assert starts[0].tool_name == "write"
    assert len(deltas) == 2
    assert len(completes) == 1
    # Emitted before stream completion AND keeps a single consistent ID across start/delta/complete.
    assert collected.index(starts[0]) < collected.index(deltas[1]) < collected.index(completes[0])
    assert starts[0].tool_id == deltas[0].tool_id == deltas[1].tool_id == completes[0].tool_id
    assert completes[0].arguments == {"path": "a.html", "content": "ok"}


def test_layer1_elide_with_none_tool_input(tmp_path: Path) -> None:
    from codepulse.compact.layer1 import offload_and_snip
    from codepulse.compact.state import new_session_runtime
    from codepulse.llm import Message, ToolResultBlock, ToolUseBlock

    runtime = new_session_runtime(tmp_path)
    msgs = [
        Message(role="assistant", content="", tool_uses=[ToolUseBlock("id1", "write", None)]),  # type: ignore[arg-type]
        Message(role="user", content="", tool_results=[ToolResultBlock("id1", "ok")]),
    ]
    projected, _ = offload_and_snip(msgs, runtime)
    assert len(projected) == 2


@pytest.mark.asyncio
async def test_files_tool_enospc_and_huge_single_line(tmp_path: Path, monkeypatch) -> None:
    from codepulse.tool.files import ReadFile, WriteFile

    # Huge single line (> 256 KiB without any newline)
    huge = tmp_path / "huge_line.txt"
    huge.write_bytes(b"A" * (300 * 1024))
    rtool = ReadFile(tmp_path)
    res = await rtool.execute({"path": str(huge)})
    assert not res.is_error
    assert "[长行已截断]" in res.content

    # Simulated ENOSPC during WriteFile must return structured error Result, not crash
    wtool = WriteFile(tmp_path)
    target = tmp_path / "diskfull.txt"

    def fail_publish(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    import codepulse.tool.files as tool_files
    monkeypatch.setattr(tool_files, "run_mutation", lambda cwd, path, fn: asyncio.sleep(0, result=fail_publish()))
    res_w = await wtool.execute({"path": str(target), "content": "hello"})
    assert res_w.is_error and res_w.code == "write_error"


@pytest.mark.asyncio
async def test_web_fetch_ssrf_and_encoding_edge_cases(tmp_path: Path) -> None:
    from codepulse.tool.web import WebFetch

    tool = WebFetch(tmp_path)
    for bad_url in [
        "http://127.0.0.1:8080/secret",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "http://user:pass@example.com/",
        "not-a-url",
    ]:
        res = await tool.execute({"url": bad_url})
        assert res.is_error


# ---------------------------------------------------------------------------
# 7. 深度审计：Desktop StreamRenderer、Automation、GitTool、TeamRuntime
# ---------------------------------------------------------------------------

def test_desktop_stream_malformed_tool_json_and_notifications(tmp_path: Path) -> None:
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.stream_contract import Block

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "", created_at=1)
    try:
        # 7a. Legacy tool_result block whose JSON parses to non-dict (int / list / null) or incomplete dict
        for bad_json in ["42", "[1, 2]", "null", "{}"]:
            row.stream.reset()
            row.stream._tool(Block(id="tool:k1:result", kind="tool_result", name="read", buf=bad_json, done=True), None)

        # 7b. notification() with missing willRetry, invalid base64, missing stream
        row.stream.reset()
        row.stream.notification({"method": "error", "params": {"error": {"message": "oops"}}})
        row.stream.notification({
            "method": "process/outputDelta",
            "params": {"processHandle": "p1", "deltaBase64": "!!!not-base64!!!"},
        })

        # 7c. StreamAdapter.tool unknown approval_status and stop() unknown reason / string error
        row.stream.reset()
        ev = ToolEvent("id1", "read", {}, ToolPhase.REQUESTED, approval_status="unexpected_state")
        row.stream.adapter.tool(ev)
        row.stream.adapter.stop(reason="unexpected_reason", error="plain string error")
    finally:
        row.close()
        row.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_automation_corrupt_spec_naive_end_at_and_missing_run(tmp_path: Path, monkeypatch) -> None:
    from codepulse.automation import runner
    from codepulse.automation.store import Store

    home = tmp_path / "auto"
    store = Store(home)
    project = tmp_path / "proj"
    project.mkdir()

    # 7d. One corrupted task spec in SQLite must NOT break Store.tasks() / Store.all_tasks()
    store.put("good1", project, {"name": "valid", "kind": "reminder", "prompt": "hi", "trigger": "date"})
    with store.connect() as db:
        db.execute(
            "INSERT INTO tasks (id, project, spec, state, created, updated) VALUES (?, ?, ?, ?, ?, ?)",
            ("corrupt1", str(project), "{bad-json", "active", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    assert len(store.tasks(project)) == 1
    assert len(store.all_tasks()) == 1

    # 7e. Naive ISO datetime in end_at must NOT raise TypeError when compared to UTC now
    store.put(
        "naive1",
        project,
        {
            "name": "naive",
            "kind": "reminder",
            "prompt": "hi",
            "trigger": "date",
            "end_at": "2020-01-01T00:00:00",
        },
    )
    runner.run_task(str(home), "naive1", scheduled=True)

    # 7f. Missing run row after finish() must NOT crash run_task with TypeError: None['status']
    store.put("rem1", project, {"name": "rem", "kind": "reminder", "prompt": "ok", "trigger": "date"})
    orig_finish = Store.finish

    def delete_run_on_finish(self, run_id, status, result, artifacts=()):
        orig_finish(self, run_id, status, result, artifacts)
        with self.connect() as db:
            db.execute("DELETE FROM runs WHERE id=?", (run_id,))

    monkeypatch.setattr(Store, "finish", delete_run_on_finish)
    runner.run_task(str(home), "rem1", scheduled=False)


@pytest.mark.asyncio
async def test_git_tool_oversized_with_none_stderr(tmp_path: Path, monkeypatch) -> None:
    from codepulse.tool.git import GitTool

    tool = GitTool(tmp_path, name="git_diff")
    huge_payload = {"exit_code": 0, "stdout": "x" * 300_000, "stderr": None}

    async def fake_execute_git(name, args, cwd, sandbox):
        return dict(huge_payload)

    import codepulse.git_runtime as git_runtime
    monkeypatch.setattr(git_runtime, "execute_git", fake_execute_git)

    res = await tool.execute({})
    assert not res.is_error
    parsed = json.loads(res.content)
    assert parsed["output_truncated"] is True


@pytest.mark.asyncio
async def test_team_runtime_corrupt_member_session_and_watcher_resilience(tmp_path: Path) -> None:
    from codepulse import sessions
    from codepulse.agent.agent_tool import AgentTool
    from codepulse.subagent import load_catalog
    from codepulse.task import Manager as TaskManager, Status
    from codepulse.team.manager import Member, TeamManager
    from codepulse.team.runtime import TeamRuntime

    team_mgr = TeamManager(tmp_path)
    task_mgr = TaskManager(storage_dir=tmp_path / "tasks")
    agent_tool = AgentTool(load_catalog(tmp_path), task_mgr, lambda: None)
    runtime = TeamRuntime(team_mgr, agent_tool)

    # 7g. Corrupt legacy session JSON for teammate must fall back to fresh Conversation, not crash
    sid = "20261125-230000-cafebabe"
    legacy_path = sessions._session_json_path(tmp_path, sid)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("{corrupt-json", encoding="utf-8")
    member = Member("alice", session_id=sid)
    conv = runtime._conversation(member)
    assert conv.messages() == []
    for writer in runtime.writers.values():
        writer.close()
    runtime.writers.clear()

    # 7h. _watch must handle a failing task handle without leaking unhandled task exception
    team = team_mgr.create("alpha")
    m = Member("bob", task_id="t1")
    team.members["bob"] = m
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    fut.set_exception(RuntimeError("boom in teammate"))
    bt = SimpleNamespace(
        handle=fut,
        status=Status.FAILED,
        result="",
        err="boom in teammate",
        tool_count=0,
        usage=SimpleNamespace(input=0, output=0),
        last_activity=0.0,
    )
    task_mgr._tasks["t1"] = bt  # type: ignore[assignment]
    runtime._watch(team, m)
    await asyncio.gather(*runtime.watchers)
    assert m.status != "running"
