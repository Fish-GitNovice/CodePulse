"""Pure-core tests covering search/glob/rg/grep_sync, web/proxy/fetch, and GenerateVideo."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from io import BytesIO
import json
import socket
import struct

import httpx
from PIL import Image
import pytest

from codepulse.config import project_config_path
from codepulse.media import comfyui_presets, comfyui_video
from codepulse.tool import search, web
from codepulse.tool.generate_video import GenerateVideo


def _tiny_mp4(seconds: int = 4) -> bytes:
    def box(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", len(payload) + 8, kind) + payload

    def header(value: int) -> bytes:
        return bytes(12) + struct.pack(">I", 1000) + int(value * 1000).to_bytes(4, "big")

    track = box(b"trak", box(b"mdia", box(b"mdhd", header(seconds)) + box(b"hdlr", bytes(8) + b"vide" + bytes(16))))
    return box(b"ftyp", b"isom") + box(b"mdat", b"frame") + box(b"moov", box(b"mvhd", header(seconds)) + track)


# ── tool/search.py coverage ──────────────────────────────────────────────────


def test_clean_relative_str_edge_cases_and_scan_budget(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sub = root / "pkg"
    sub.mkdir(parents=True)
    target = sub / "mod.py"
    target.write_text("def hello():\n    pass\n", encoding="utf-8")

    root_str, root_prefix = search._root_prefix_pair(root)
    assert search._clean_relative_str(root_str, root_prefix, str(tmp_path / "outside.py"), require_file=True) is None
    assert search._clean_relative_str(root_str, root_prefix, root_str + "/../escape.py", require_file=False) is None
    assert search._clean_relative_str(root_str, root_prefix, root_str + "/bad:name.py", require_file=False) is None
    assert search._clean_relative_str(root_str, root_prefix, str(sub), require_file=True) is None
    assert search._clean_relative_str(root_str, root_prefix, str(target), require_file=True) is not None

    # A repeated lookup must check every intermediate directory again.
    assert search._clean_relative(root, target) is True
    original = search.os.lstat

    def changed(path, *args, **kwargs):
        if str(path) == str(sub):
            raise FileNotFoundError(path)
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(search.os, "lstat", changed)
        assert search._clean_relative(root, target) is False

    expired = search.ScanBudget(deadline=0.0)
    assert expired.available() is False
    expired.skipped = 2
    res = expired.annotate(search.Result("未找到匹配文件"))
    assert res.truncated and "扫描时间预算" in res.content and "无法访问的目录或文件" in res.content


def test_iter_files_bfs_fallback_glob_repo_map_and_grep_sync_modes(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    (repo / "src").mkdir(parents=True)
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "skip.py").write_text("class Ignored: pass\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=secret_value\n", encoding="utf-8")
    (repo / "src" / "alpha.py").write_text(
        "class TargetWidget:\n    pass\ndef helper():\n    return TargetWidget()\n",
        encoding="utf-8",
    )
    (repo / "src" / "beta.py").write_text("from .alpha import TargetWidget\nx = TargetWidget()\n", encoding="utf-8")
    (repo / "src" / "binary.dat").write_bytes(b"\x00\x01\x02TargetWidget")
    (repo / "src" / "badutf8.txt").write_bytes(b"\xff\xfeTargetWidget")

    # Force _iter_files_uncached down the BFS budget path (git missing)
    orig_run = search.subprocess.run
    monkeypatch.setattr(search.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    budget = search.ScanBudget()
    found = list(search.iter_files(repo, budget=budget))
    assert (repo / "src" / "alpha.py") in found
    assert (repo / ".env") not in found
    assert (repo / "node_modules" / "skip.py") not in found
    monkeypatch.setattr(search.subprocess, "run", orig_run)

    # Glob repo_map=True & missing root
    glob_tool = search.Glob(repo)
    rm_res = asyncio.run(glob_tool.execute({"pattern": "**/*.py", "repo_map": True, "focus": "TargetWidget"}))
    assert not rm_res.is_error and "TargetWidget" in rm_res.content
    miss_res = asyncio.run(glob_tool.execute({"pattern": "*.py", "path": "nonexistent"}))
    assert "不存在" in miss_res.content

    # grep_sync symbols=True, references=True, bad regex, size limit, explicit files with bad/secret filtering
    sym_res = search.grep_sync({"path": str(repo), "pattern": "TargetWidget", "symbols": True})
    assert "class TargetWidget" in sym_res.content and "helper" not in sym_res.content

    ref_res = search.grep_sync({"path": str(repo), "base": str(repo), "pattern": "TargetWidget", "references": True})
    assert "[def]" in ref_res.content and "[import]" in ref_res.content and "[ref]" in ref_res.content
    assert ref_res.content.index("[def]") < ref_res.content.index("[import]") < ref_res.content.index("[ref]")

    assert search.grep_sync({"path": str(repo), "pattern": "[invalid"}).code == "invalid_regex"
    assert search.grep_sync({"path": str(repo), "pattern": "x" * 1001}).code == "size_limit"

    explicit = search.grep_sync(
        {"path": str(repo), "base": str(repo), "pattern": "TargetWidget"},
        files=[
            str(repo / ".env"),
            str(tmp_path / "outside.py"),
            str(repo / "src" / "badutf8.txt"),
            str(repo / "src" / "binary.dat"),
            str(repo / "src" / "alpha.py"),
        ],
    )
    assert "src/alpha.py" in explicit.content or "src\\alpha.py" in explicit.content
    assert "badutf8.txt" in explicit.content and "decode_error" in explicit.content
    assert "secret_value" not in explicit.content


def test_grep_with_rg_fast_path_mocked_process(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    target = tmp_path / "a" / "f.py"
    target.write_text("needle\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=needle\n", encoding="utf-8")

    monkeypatch.setattr(search, "_rg_executable", lambda: "rg")
    assert search._grep_with_rg({"pattern": "x" * 1001}, tmp_path, tmp_path, search.ScanBudget()).code == "size_limit"
    assert search._grep_with_rg({"pattern": "("}, tmp_path, tmp_path, search.ScanBudget()).code == "invalid_regex"

    class _FakeProc:
        def __init__(self, lines: list[bytes], rc: int = 0):
            self.stdout = BytesIO(b"\n".join(lines) + (b"\n" if lines else b""))
            self.returncode = rc
            self._terminated = False

        def poll(self):
            return self.returncode if self._terminated else None

        def terminate(self):
            self._terminated = True

        def kill(self):
            self._terminated = True

        def wait(self, timeout=None):
            return self.returncode

    def _ev(rel: str, lineno: int, text: str) -> bytes:
        return json.dumps({
            "type": "match",
            "data": {"path": {"text": rel}, "line_number": lineno, "lines": {"text": text}},
        }).encode("utf-8")

    # Test valid match, .env filter, .git ignored dir filter, bad utf-8 line, and >100 early_stop
    many_events = [
        _ev(".env", 1, "needle"),
        _ev(".git/config", 1, "needle"),
        json.dumps({"type": "match", "data": {"path": {"text": "a/f.py"},
                       "lines": {"bytes": "/w=="}, "line_number": 1}}).encode(),
    ] + [_ev("a/f.py", i + 2, f"needle {i}") for i in range(105)]

    orig_popen = search.subprocess.Popen

    def _selective_popen(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "rg":
            return _FakeProc(many_events, 0)
        return orig_popen(cmd, *a, **kw)

    monkeypatch.setattr(search.subprocess, "Popen", _selective_popen)
    res = search._grep_with_rg(
        {"pattern": "needle", "glob": "**/*.py"},
        tmp_path,
        tmp_path,
        search.ScanBudget(),
    )
    assert res is not None and res.truncated is True
    assert "SECRET" not in res.content and ".git" not in res.content
    assert "decode_error" in res.content and "分布提示" in res.content

    # Non-0/1 exit without early stop returns None to fall back to Python regex
    monkeypatch.setattr(
        search.subprocess,
        "Popen",
        lambda cmd, *a, **kw: _FakeProc([], 2) if (isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "rg") else orig_popen(cmd, *a, **kw),
    )
    assert search._grep_with_rg({"pattern": "needle"}, tmp_path, tmp_path, search.ScanBudget()) is None

    # Exercise Grep._execute hitting _can_use_rg -> _grep_with_rg path
    monkeypatch.setattr(search, "_RG_FILE_THRESHOLD", 1)
    monkeypatch.setattr(search, "_grep_with_rg", lambda *a, **kw: search.Result("a/f.py:1:needle"))
    grep_res = asyncio.run(search.Grep(tmp_path).execute({"pattern": "needle"}))
    assert "a/f.py:1:needle" in grep_res.content


# ── tool/web.py coverage ─────────────────────────────────────────────────────


def test_web_parsers_provider_requests_and_proxy_fallbacks(tmp_path, monkeypatch):
    # _bing_source_url base64 redirect decode + BingResults + SoResults
    import base64

    encoded = "a1" + base64.urlsafe_b64encode(b"https://docs.python.org/3/").decode().rstrip("=")
    assert web._bing_source_url(f"https://www.bing.com/ck/a?u={encoded}") == "https://docs.python.org/3/"
    assert web._bing_source_url("https://www.bing.com/ck/a?u=a1!!!") == ""

    bing_html = (
        '<ul><li class="b_algo"><h2><a href="https://example.org/x">Title</a></h2>'
        '<ul><li>nested</li></ul><p>Snippet text</p></li></ul>'
    )
    bp = web.BingResults()
    bp.feed(bing_html)
    assert bp.results and bp.results[0]["title"] == "Title" and "Snippet" in bp.results[0]["snippet"]

    so_html = (
        '<ul><li class="res-list"><h3 class="res-title"><a href="https://www.so.com/link?m=1" '
        'data-mdurl="https://ext.example/a">So Title</a></h3>'
        '<div class="res-list-summary">So snippet<br><img src="x"></div></li></ul>'
    )
    sp = web.SoResults()
    sp.feed(so_html)
    assert sp.results == [{"title": "So Title", "url": "https://ext.example/a", "snippet": "So snippet", "published_at": ""}]

    # _provider_request_once errors & redirect handling + _provider_request retry
    with pytest.raises(web.WebError, match="不支持的搜索服务地址"):
        asyncio.run(web._provider_request_once("GET", "https://evil.invalid/"))

    attempts: list[bool] = []

    class _FakeHttpClient:
        def __init__(self, *, trust_env: bool = False, **_kw):
            self.trust_env = trust_env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        def stream(self, _method: str, url: str, **_kw):
            attempts.append(self.trust_env)
            if not self.trust_env:
                raise httpx.ConnectTimeout("timeout")
            if url.startswith("https://www.bing.com/search"):
                return nullcontext(httpx.Response(302, headers={"location": "https://cn.bing.com/search?q=x"}, request=httpx.Request("GET", url)))
            return nullcontext(httpx.Response(200, content=b"ok", request=httpx.Request("GET", url)))

    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttpClient)
    body = asyncio.run(web._provider_request("GET", "https://www.bing.com/search", params={"q": "x"}))
    assert body == b"ok" and attempts == [False, True, True]

    # Status 401/429 & oversized _bounded_body -> WebError
    class _ErrClient(_FakeHttpClient):
        def __init__(self, status: int, **_kw):
            self.status = status

        def stream(self, _m, url, **_kw):
            return nullcontext(httpx.Response(self.status, request=httpx.Request("GET", url)))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _ErrClient(429))
    with pytest.raises(web.WebError, match="限流"):
        asyncio.run(web._provider_request_once("GET", "https://www.bing.com/search"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _ErrClient(401))
    with pytest.raises(web.WebError, match="拒绝访问"):
        asyncio.run(web._provider_request_once("GET", "https://www.bing.com/search"))


def test_web_fetch_image_decoding_dark_warning_and_no_dns_fallback(tmp_path, monkeypatch):
    from codepulse import public_http

    # Real image decode + >65% dark thumbnail warning + _PageText metadata/og:image
    dark_buf = BytesIO()
    Image.new("RGB", (64, 64), (2, 2, 2)).save(dark_buf, format="PNG")
    dark_png = dark_buf.getvalue()

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(OSError("no local dns")))
    monkeypatch.setattr(public_http, "proxy_url_for", lambda _url: "http://127.0.0.1:7897")

    class _ProxyImgClient:
        def __init__(self, **kw):
            self.proxy = kw.get("proxy")

        def stream(self, _m, url):
            return nullcontext(
                httpx.Response(200, headers={"content-type": "image/png"}, content=dark_png, request=httpx.Request("GET", url))
            )

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncClient", _ProxyImgClient)
    assert asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com/pic.png"})).is_error
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    res_img = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com/pic.png"}))
    assert not res_img.is_error and res_img.image is not None
    meta = json.loads(res_img.content)
    assert meta["width"] == 64 and "warning" in meta

    # HTML extraction via _PageText: og:description, og:image, filtering tiny icons & script tags
    html = (
        '<html><head><title>Doc Title</title>'
        '<meta name="description" content="Summary line">'
        '<meta property="og:image" content="/hero.png"></head>'
        '<body><script>secret()</script>'
        '<img src="/tiny.png" width="16" height="16">'
        '<img data-src="/chart.jpg" alt="Chart" width="200" height="200">'
        '<p>Body line</p></body></html>'
    )

    class _ProxyHtmlClient:
        def __init__(self, **_kw):
            pass

        def stream(self, _m, url):
            return nullcontext(
                httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=html.encode(), request=httpx.Request("GET", url))
            )

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncClient", _ProxyHtmlClient)
    res_html = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com/article"}))
    page = json.loads(res_html.content)
    assert page["title"] == "Doc Title"
    assert "Summary line" in page["content"] and "Body line" in page["content"] and "secret()" not in page["content"]
    assert [i["url"] for i in page["images"]] == ["https://example.com/hero.png", "https://example.com/chart.jpg"]


# ── tool/generate_video.py coverage ──────────────────────────────────────────


def test_generate_video_tool_validation_execution_and_errors(tmp_path, monkeypatch):
    tool = GenerateVideo(tmp_path)
    assert asyncio.run(tool.execute({"prompt": "   ", "path": "out.mp4"})).code == "invalid_arguments"
    assert asyncio.run(tool.execute({"prompt": "waves", "path": "out.gif"})).code == "invalid_arguments"

    existing = tmp_path / "taken.mp4"
    existing.write_bytes(b"already")
    assert asyncio.run(tool.execute({"prompt": "waves", "path": "taken.mp4"})).code == "file_exists"

    # Unconfigured video section returns actionable message; malformed video section returns config error
    assert asyncio.run(tool.execute({"prompt": "waves", "path": "fresh.mp4"})).code == "video_generation_not_configured"
    cfg_path = project_config_path(tmp_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("video_generation: invalid-scalar\n", encoding="utf-8")
    assert asyncio.run(tool.execute({"prompt": "waves", "path": "fresh.mp4"})).code == "video_generation_config_error"
    cfg_path.unlink()

    # Configured video section without workflow returns video_generation_not_configured
    settings = comfyui_presets.profile_settings("video", address="http://127.0.0.1:8188")
    cfg_path.write_text("video_generation:\n  base_url: http://127.0.0.1:8188\n", encoding="utf-8")
    res_no_wf = asyncio.run(tool.execute({"prompt": "waves", "path": "fresh.mp4"}))
    assert res_no_wf.code == "video_generation_not_configured"

    from codepulse.media import comfyui_image

    # End-to-end mocked ComfyUI video generation -> publishes .mp4 with verified duration
    tool.trust_path = tmp_path / "trust.yaml"
    comfyui_video.save_video_config(cfg_path, settings, trust_path=tool.trust_path)
    mp4_bytes = _tiny_mp4(4)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": 64 * 2**30}})
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "vid-1"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={
                "vid-1": {
                    "status": {"completed": True, "status_str": "success"},
                    "outputs": {settings["output_node"]: {"images": [{"filename": "clip.mp4"}]}},
                }
            })
        return httpx.Response(200, content=mp4_bytes)

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(comfyui_image, "POLL_INTERVAL", 0)
    monkeypatch.setattr(
        "codepulse.media.comfyui_image.httpx.AsyncClient",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(_handler), **kwargs),
    )
    ok_res = asyncio.run(tool.execute({"prompt": "ocean 4s", "path": "clip.mp4", "duration_seconds": 4}))
    assert not ok_res.is_error, ok_res.content
    out = json.loads(ok_res.content)
    assert out["status"] == "ok" and out["duration_seconds"] == pytest.approx(4.0, abs=0.1)
    assert (tmp_path / "clip.mp4").read_bytes() == mp4_bytes
