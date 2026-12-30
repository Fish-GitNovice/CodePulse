from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from codepulse.config import MCPServerConfig
from codepulse.desktop.settings import desktop_mcp
from codepulse.mcp import catalog_cache, client as mcp_client_mod
from codepulse.mcp.client import (
    DEFAULT_MCP_CONNECT_TIMEOUT,
    MCPClient,
    MCPError,
    MCPTool,
    MCPToolInfo,
    _HTTPTransport,
    _UNSAFE_TOOL_TEXT,
    _safe_json_loads,
)
from codepulse.mcp.manager import LazyMCPTool, MCPManager


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # 未命中进程时中文系统会输出本地化提示（GBK），按字节匹配即可避免解码失败。
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True, check=False,
        ).stdout
        return f'"{pid}"'.encode("ascii") in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _png_b64(w: int = 128, h: int = 128) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 40, 80)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_mcp_timeout_kills_process_and_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    slow_srv = tmp_path / "slow_srv.py"
    slow_srv.write_text(
        "import json, subprocess, sys, time\n"
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':'2025-11-25','capabilities':{}}})+'\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif m == 'tools/list':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'tools':[{'name':'hang','description':'h','inputSchema':{'type':'object'}}]}})+'\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif m == 'tools/call':\n"
        "        time.sleep(30)\n",
        encoding="utf-8",
    )

    async def _run() -> None:
        cfg = MCPServerConfig(name="slow", type="stdio", command=sys.executable, args=[str(slow_srv)], call_timeout=0.3)
        mgr = MCPManager([cfg], cwd=tmp_path, catalog_path=tmp_path / "cat.json")
        try:
            await mgr.connect_all()
            client = mgr.clients["slow"]
            proc_pid = client.transport.process.pid
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            tool = next(t for t in mgr.tools if isinstance(t, MCPTool) and t.info.name == "hang")
            res = await tool.execute({})
            assert res.is_error
            assert "超时" in res.content
            assert not client.healthy
            assert "slow" not in mgr.clients
            await asyncio.sleep(0.3)
            assert not _pid_alive(proc_pid)
            assert not _pid_alive(gc_pid)
        finally:
            await mgr.close()

    asyncio.run(_run())


def test_mcp_direct_connect_has_default_timeout(tmp_path: Path) -> None:
    hung_init = tmp_path / "hung_init.py"
    hung_init.write_text("import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n", encoding="utf-8")

    async def _run() -> None:
        cfg = MCPServerConfig(name="hung", type="stdio", command=sys.executable, args=[str(hung_init)], call_timeout=0.3)
        client = MCPClient(cfg, connect_timeout=0.4)
        assert DEFAULT_MCP_CONNECT_TIMEOUT == 30.0
        seen: list[tuple[str, float | None]] = []
        orig = client._request

        async def spy(method, params, *, timeout=None):
            seen.append((method, timeout))
            return await orig(method, params, timeout=timeout)

        client._request = spy  # type: ignore[method-assign]
        try:
            try:
                await client.connect()
                raise AssertionError("expected timeout")
            except (TimeoutError, asyncio.TimeoutError):
                pass
        finally:
            await client.close()
        assert seen == [("initialize", 0.4)]

    asyncio.run(_run())


def test_mcp_safe_json_loads_all_transports(tmp_path: Path) -> None:
    nested = ('{"jsonrpc":"2.0","id":1,"result":' + ("[" * 5000) + ("]" * 5000) + "}")
    ok, value = _safe_json_loads(nested)
    assert ok is False and value is None
    ok_bad, value_bad = _safe_json_loads(b"\xff\xfe")
    assert ok_bad is False and value_bad is None

    nest_srv = tmp_path / "nest_srv.py"
    nest_srv.write_text(
        "import json, sys, time\n"
        "req = json.loads(sys.stdin.readline())\n"
        "sys.stdout.write('{\"jsonrpc\":\"2.0\",\"id\":' + str(req['id']) + ',\"result\":' + ('[' * 5000) + (']' * 5000) + '}\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )

    async def _run() -> None:
        cfg = MCPServerConfig(name="nest", type="stdio", command=sys.executable, args=[str(nest_srv)], call_timeout=0.5)
        client = MCPClient(cfg, connect_timeout=0.5)
        try:
            try:
                await client.connect()
                raise AssertionError("expected TimeoutError after skipping deeply nested JSON")
            except (TimeoutError, asyncio.TimeoutError):
                pass
        finally:
            await client.close()

        # HTTP JSON non-SSE path
        http_cfg = MCPServerConfig(name="h", type="http", url="http://127.0.0.1:9999/mcp")
        tr = _HTTPTransport(http_cfg)

        class _FakeResp:
            headers = {"Content-Type": "application/json"}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, _n=-1): return nested.encode("utf-8")

        with patch.object(mcp_client_mod, "urlopen", return_value=_FakeResp()):
            try:
                await tr.request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                raise AssertionError("expected MCPError")
            except MCPError as exc:
                assert "nesting" in str(exc) or "JSON" in str(exc)

        # HTTP SSE path
        class _FakeSSEResp:
            headers = {"Content-Type": "text/event-stream"}
            def __init__(self):
                self._lines = [f"data: {nested}\n".encode("utf-8"), b"\n", b""]
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def readline(self, _n=-1): return self._lines.pop(0)

        with patch.object(mcp_client_mod, "urlopen", return_value=_FakeSSEResp()):
            try:
                await tr.request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                raise AssertionError("expected MCPError")
            except MCPError as exc:
                assert "no matching" in str(exc)

    asyncio.run(_run())


def test_mcp_multi_image_short_circuit_and_off_loop() -> None:
    img_b64 = _png_b64()
    cfg = MCPServerConfig(name="img", type="stdio", command="x", args=[])
    client = MCPClient(cfg)
    decode_threads: list[int] = []
    loop_thread_id: list[int] = []
    orig_decode = mcp_client_mod._decode_mcp_image

    def spy_decode(item, name):
        decode_threads.append(threading.get_ident())
        return orig_decode(item, name)

    async def _run() -> None:
        loop_thread_id.append(threading.get_ident())
        from codepulse.tool.base import limit_result
        with patch.object(mcp_client_mod, "_decode_mcp_image", side_effect=spy_decode):
            res = await client._parse_tool_result_async(
                "multi",
                {
                    "result": {
                        "content": [
                            {"type": "text", "text": "A" * 1_500_000},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                        ]
                    }
                },
            )
            res_short = await client._parse_tool_result_async(
                "multi_short",
                {
                    "result": {
                        "content": [
                            {"type": "text", "text": "hi"},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                            {"type": "image", "data": img_b64, "mimeType": "image/png"},
                        ]
                    }
                },
            )
        limited = await limit_result(res)
        assert limited.truncated is True
        assert len(limited.content) < 300_000
        assert res.image is not None
        assert len(decode_threads) == 2  # 1 decode per response (short-circuited remaining 2 each)
        assert all(tid != loop_thread_id[0] for tid in decode_threads)
        assert "额外返回了 2 张图片" in res_short.content

    asyncio.run(_run())


def test_mcp_lazy_and_tool_respect_cooldown(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = MCPServerConfig(name="bad", type="stdio", command="nonexistent_cmd_audit_xyz", args=[], call_timeout=0.2)
        mgr = MCPManager([cfg], cwd=tmp_path, catalog_path=tmp_path / "cat.json", cooldown_seconds=120.0)
        try:
            mgr._record_failure(cfg, "previous failure")
            seen_force: list[bool] = []
            orig = mgr.ensure_connected

            async def spy(name, *, force=False):
                seen_force.append(force)
                return await orig(name, force=force)

            mgr.ensure_connected = spy  # type: ignore[method-assign]
            lazy = LazyMCPTool(mgr, cfg, MCPToolInfo("ping", "d", {"type": "object"}, True))
            res = await lazy.execute({})
            assert res.is_error
            assert seen_force == [False]
            assert "previous failure" in res.content

            dead_client = MCPClient(cfg)
            dead_client.healthy = False
            tool = MCPTool(dead_client, MCPToolInfo("ping", "d", {"type": "object"}, True), manager=mgr)
            seen_force.clear()
            res2 = await tool.execute({})
            assert res2.is_error
            assert seen_force == [False]
        finally:
            await mgr.close()

    asyncio.run(_run())


def test_mcp_unsafe_text_and_catalog_bytes_cap(tmp_path: Path) -> None:
    sample = "ok\u200b\u200c\u200d\u2060\ufeff\u202e\U000e0001\U000e007fend"
    assert _UNSAFE_TOOL_TEXT.sub("", sample) == "okend"

    cfg = MCPServerConfig(name="big", type="stdio", command="x", args=[])
    cat_path = tmp_path / "cat.json"
    huge_tools = tuple(
        MCPToolInfo(f"t{i}", "D" * 2048, {"type": "object", "properties": {"x": {"description": "S" * 25000}}}, False)
        for i in range(100)
    )
    catalog_cache.save_cached_tools(tmp_path, cfg, "fp_huge", huge_tools, path=cat_path)
    assert not cat_path.exists()

    small_tools = (MCPToolInfo("t0", "D" * 200, {"type": "object"}, False),)
    with patch.object(catalog_cache, "_MAX_CATALOG_BYTES", 700):
        catalog_cache.save_cached_tools(tmp_path, cfg, "fp1", small_tools, path=cat_path)
        time.sleep(0.01)
        catalog_cache.save_cached_tools(tmp_path, cfg, "fp2", small_tools, path=cat_path)
    data = json.loads(cat_path.read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1
    assert any("fp2" in k for k in data["entries"])


def test_refresh_window_mcp_evicts_pool() -> None:
    from codepulse.session.resources import ConnectionPool

    async def _make_res(obj):
        return obj

    async def _run() -> None:
        pool = ConnectionPool()
        closed: list[str] = []

        class _Res:
            def __init__(self, label: str):
                self.label = label
            async def close(self):
                closed.append(self.label)

        lease = await pool.acquire("mcp", "k1", lambda: _make_res(_Res("idle")))
        await pool.release((lease,))
        active_lease = await pool.acquire("mcp", "k2", lambda: _make_res(_Res("active")))
        loop = asyncio.get_running_loop()
        host = SimpleNamespace(
            mcp_summary=[("demo", "已连接")],
            project_backend=SimpleNamespace(connections=pool),
            worker_loop=SimpleNamespace(loop=loop),
        )
        desktop_mcp.refresh_window_mcp(host, ("demo",))
        await asyncio.sleep(0.05)
        assert host.mcp_summary == []
        assert closed == ["idle"]
        await pool.release((active_lease,))
        assert closed == ["idle", "active"]

    asyncio.run(_run())


def test_mcp_probe_all_bounded_and_cancel(tmp_path, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication, QWidget
    from codepulse.desktop.settings import desktop_settings_bridge_comfyui_mcp as mcp_bridge
    from codepulse.desktop.settings import desktop_settings_web as web
    from codepulse.preferences import Preferences

    _app = QApplication.instance() or QApplication([])
    parent = QWidget()
    parent.preferences = Preferences()
    parent.project = str(tmp_path)
    bridge = web.SettingsWebBridge(SimpleNamespace(app_window=parent), parent, None)
    rows = [
        {"name": f"s{i}", "config": MCPServerConfig(name=f"s{i}", type="stdio", command="x", args=[]),
         "fingerprint": str(i)}
        for i in range(10)
    ]
    monkeypatch.setattr(mcp_bridge, "mcp_server_rows", lambda *_a, **_k: rows)
    started, cancelled = [], []
    full, stopped = threading.Event(), threading.Event()
    lock = threading.Lock()

    async def fake_probe(config, project, trust_path=None):
        with lock:
            started.append(config.name)
            if len(started) == 4:
                full.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            with lock:
                cancelled.append(config.name)
                if len(cancelled) == 4:
                    stopped.set()
            raise

    monkeypatch.setattr(web, "probe_mcp_server", fake_probe)
    try:
        for row in rows:
            bridge.probeMcp(row["name"])
        assert full.wait(3)
        assert len(started) == 4
    finally:
        bridge.shutdown()
        parent.deleteLater()
    assert stopped.wait(3)
    assert sorted(cancelled) == sorted(started) == ["s0", "s1", "s2", "s3"]
