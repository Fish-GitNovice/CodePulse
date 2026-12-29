"""联网工具的协议、权限、真实 Agent 回流和公共地址边界。"""
import asyncio
import json

import httpx
import pytest

from codepulse.agent import Agent, ToolPhase, ToolEvent
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_chat import ToolRecord
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.preferences import Preferences, preferences_from_mapping, save_preferences, load_preferences
from codepulse.tool import new_default_registry
from codepulse.tool import web


SEARCH_HTML = b'''<!DOCTYPE html><html><body><ul id="b_results">
<li class="b_algo"><h2><a href="https://example.com/weather">Forecast &amp; source</a></h2><div class="b_caption"><p>Tomorrow: <b>rain</b> &#29577;&#26519;</p></div></li>
<li class="b_algo"><h2><a href="https://example.com/weather">duplicate</a></h2></li>
<li class="b_algo"><h2><a href="javascript:alert(1)">unsafe</a></h2></li>
</ul></body></html>'''


@pytest.fixture(scope="session")
def web_qapp():
    # Keep one QApplication alive for the whole run, including later desktop
    # modules. Destroying and recreating it between modules is unsafe on Qt/Win.
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture(autouse=True)
def clean_search_environment(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("CODEPULSE_SEARCH_PROVIDER", "bing")
    async def no_evidence(selected, focus, **kwargs):
        return []
    # 命中结果后 web_search 会自动读取正文；这些用例只关心传输与权限，
    # 关掉自动读取以免真实联网，正文读取本身由 test_search_reliability 覆盖。
    monkeypatch.setattr(web, "_evidence", no_evidence)


def test_search_uses_fixed_endpoint_and_returns_real_fields(monkeypatch, tmp_path):
    async def request(method, url, **kwargs):
        assert method == "GET" and url == "https://www.bing.com/search"
        assert kwargs["params"]["q"] == "玉林 明天天气"
        assert 'format' not in kwargs["params"]
        return SEARCH_HTML
    monkeypatch.setattr(web, "_provider_request", request)
    result = asyncio.run(new_default_registry(tmp_path).execute("web_search", {"query": "玉林 明天天气"}))
    assert not result.is_error
    data = json.loads(result.content)
    assert data["query"] == "玉林 明天天气" and data["provider"] == "Bing Web"
    assert data["retrieved_at"] and len(data["results"]) == 1
    assert data["results"][0]["title"] == "Forecast & source"
    assert data["results"][0]["snippet"] == "Tomorrow: rain 玉林"
    assert data["results"][0]["published_at"] == ""


def test_tavily_auto_selection_and_credentials_not_in_result(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEPULSE_SEARCH_PROVIDER', 'auto')
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-never-log-this")
    async def request(method, url, **kwargs):
        assert method == "POST" and url == "https://api.tavily.com/search"
        assert kwargs["headers"]["Authorization"] == "Bearer fixture-never-log-this"
        assert kwargs["json"]["query"] == "agent"
        return json.dumps({"results": [{"title": "Source", "url": "https://example.com", "content": "agent summary", "raw_content": "article"}]}).encode()
    async def evidence(selected, focus, **kwargs):
        # This transport test supplies readable-source metadata without IO.
        return [{'url': selected[0]['url'], 'excerpt': 'article'}]
    monkeypatch.setattr(web, '_evidence', evidence)
    monkeypatch.setattr(web, "_provider_request", request)
    result = asyncio.run(web.WebSearch(tmp_path).execute({"query": "agent"}))
    assert not result.is_error
    assert "fixture-never-log-this" not in result.content
    assert json.loads(result.content)["results"][0]["content"] == "article"


@pytest.mark.parametrize("raw", [b"<html>blocked</html>", b"<rss><channel/></rss>", b"<!DOCTYPE rss><rss/>", b"not xml"])
def test_empty_or_blocked_search_is_error(monkeypatch, tmp_path, raw):
    async def request(*args, **kwargs):
        return raw
    monkeypatch.setattr(web, "_provider_request", request)
    result = asyncio.run(web.WebSearch(tmp_path).execute({"query": "test"}))
    assert result.is_error and result.code in {"search_empty", "search_error"}


@pytest.mark.parametrize("query", ["", " " * 4, "x" * 1001, 123])
def test_search_rejects_invalid_queries(tmp_path, query):
    assert asyncio.run(web.WebSearch(tmp_path).execute({"query": query})).code == "invalid_arguments"


def test_configuration_failure_is_explicit(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEPULSE_SEARCH_PROVIDER", "tavily")
    result = asyncio.run(web.WebSearch(tmp_path).execute({"query": "test"}))
    assert result.code == "search_configuration" and "TAVILY_API_KEY" in result.content


@pytest.mark.parametrize("mode,effect", [("default", "allow"), ("plan", "allow"), ("acceptEdits", "allow"), ("bypassPermissions", "allow")])
def test_network_tools_obey_existing_permission_modes(tmp_path, mode, effect):
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path / "home")
    for name, args in [("web_search", {"query": "玉林天气"}), ("web_fetch", {"url": "https://example.com"})]:
        decision = engine.check(name, args)
        assert decision.effect == effect
        assert engine.request(name, args, decision).category == "network"
        assert engine.request(name, args, decision).content == next(iter(args.values()))
    assert engine.check("web_search", {"url": "wrong field"}).effect == "deny"


def test_explicit_deny_wins_and_session_allow_is_scoped(tmp_path):
    folder = tmp_path / ".codepulse"
    folder.mkdir()
    (folder / "permissions.yaml").write_text("rules:\n  - rule: web_search\n    effect: deny\n", encoding="utf-8")
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "home")
    assert engine.check("web_search", {"query": "test"}).effect == "deny"
    engine.set_mode("default")
    engine.allow_for_session("web_fetch", {"url": "https://example.com/a"})
    assert engine.check("web_fetch", {"url": "https://example.com/a"}).code == "session_allow"
    assert engine.check("web_fetch", {"url": "https://example.com/b"}).code == "read_only"


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "::1", "fc00::1", "::ffff:127.0.0.1", "2002:7f00:1::"])
def test_reader_rejects_non_public_addresses(address):
    assert not web.is_public_address(address)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://user:secret@example.com/", "https://example.com:8080/", "javascript:alert(1)", ""])
def test_reader_rejects_invalid_urls(tmp_path, url):
    result = asyncio.run(web.WebFetch(tmp_path).execute({"url": url}))
    assert result.is_error and result.code == "web_fetch_error"


def test_transport_pins_ip_without_changing_host_or_tls_name():
    async def exercise():
        transport = web._PinnedTransport("example.com", "93.184.216.34")
        await transport.transport.aclose()
        async def handler(request):
            assert request.url.host == "93.184.216.34"
            assert request.headers["Host"] == "example.com"
            assert request.extensions["sni_hostname"] == "example.com"
            return httpx.Response(200, text="ok")
        transport.transport = httpx.MockTransport(handler)
        response = await transport.handle_async_request(httpx.Request("GET", "https://example.com/page"))
        assert response.status_code == 200
        await transport.aclose()
    asyncio.run(exercise())


def test_redirect_to_private_network_is_revalidated(monkeypatch):
    visited = []
    async def resolve(url):
        visited.append(url)
        if "127.0.0.1" in url:
            raise web.WebError("不允许内网")
        return "example.com", "93.184.216.34"
    monkeypatch.setattr(web, "_public_target", resolve)
    monkeypatch.setattr(web, "_PinnedTransport", lambda *_: httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})))
    with pytest.raises(web.WebError):
        asyncio.run(web.fetch_public_page("https://example.com"))
    assert len(visited) == 2


def test_reader_extracts_title_removes_scripts_and_marks_truncation(monkeypatch, tmp_path):
    async def fetch(url):
        return url, "<title>来源</title><script>evil()</script><style>hidden</style><p>正文</p>" + "很长的内容" * 6000, "text/html"
    monkeypatch.setattr(web, "fetch_public_page", fetch)
    result = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://example.com"}))
    data = json.loads(result.content)
    assert data["title"] == "来源" and "正文" in data["content"]
    assert "evil()" not in data["content"] and "hidden" not in data["content"]
    assert data["truncated"] and len(data["content"]) == web.MAX_PAGE_CHARS


def test_stop_cancels_active_search(monkeypatch, tmp_path):
    cancelled = []
    async def request(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(web, "_provider_request", request)
    result = asyncio.run(new_default_registry(tmp_path).execute("web_search", {"query": "test"}, timeout=0.05))
    assert result.code == "timeout" and cancelled == [True]


@pytest.mark.parametrize('tool_loading', ['full', 'adaptive'])
def test_agent_executes_search_then_reads_page_then_answers(monkeypatch, tmp_path, tool_loading):
    async def request(*args, **kwargs):
        return SEARCH_HTML
    async def fetch(url):
        return url, "<title>天气来源</title><p>2026-10-19 玉林天气预报</p>", "text/html"
    monkeypatch.setattr(web, "_provider_request", request)
    monkeypatch.setattr(web, "fetch_public_page", fetch)

    def projected_result(request, tool_name):
        block = request.messages[-1].tool_results[0]
        prefix = f'<untrusted-data source="{tool_name}" trust="data-only">\n'
        suffix = '\n</untrusted-data>'
        assert not block.is_error and block.content.startswith(prefix) and block.content.endswith(suffix)
        return json.loads(block.content[len(prefix):-len(suffix)])

    class Provider:
        model = name = "offline-integration"
        def __init__(self):
            self.requests = []
        async def stream(self, request):
            self.requests.append(request)
            index = len(self.requests) - int(tool_loading == 'adaptive')
            if index == 0:
                assert 'web_search' in request.system.environment
                yield ToolCallComplete('discover-web', 'discover_tools', {'names': ['web_search', 'web_fetch']})
                yield StreamEnd('tool_calls')
            elif index == 1:
                assert {"web_search", "web_fetch"} <= {t["name"] for t in request.tools}
                yield ToolCallComplete("search", "web_search", {"query": "玉林 2026-10-19 天气"})
                yield StreamEnd("tool_calls")
            elif index == 2:
                payload = projected_result(request, "web_search")
                assert payload["results"][0]["url"] == "https://example.com/weather"
                yield ToolCallComplete("read", "web_fetch", {"url": payload["results"][0]["url"]})
                yield StreamEnd("tool_calls")
            else:
                payload = projected_result(request, "web_fetch")
                assert "2026-10-19" in payload["content"]
                yield TextDelta("已核对 [天气来源](https://example.com/weather)。")
                yield StreamEnd()
    provider = Provider()
    conversation = Conversation()
    conversation.add_user("明天玉林天气怎么样")
    async def run():
        agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path, tool_loading=tool_loading,
                      permission_engine=PermissionEngine(tmp_path, mode="acceptEdits", user_dir=tmp_path / "home"))
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(run())
    assert len(provider.requests) == 3 + int(tool_loading == 'adaptive') and events[-1].done
    assert "天气来源" in conversation.history[-1].content
    # The data-only envelope is request-local. Stored receipts retain their native JSON.
    stored = {b.tool_use_id: json.loads(b.content) for m in conversation.history for b in m.tool_results
              if b.tool_use_id in {"search", "read"}}
    assert stored["search"]["results"][0]["url"] == "https://example.com/weather"
    assert "2026-10-19" in stored["read"]["content"]
    assert all(not event.tool.result.is_error for event in events if event.tool and event.tool.result)


def test_legacy_defaults_migrate_once_and_explicit_disable_survives(tmp_path):
    old = ["read", "read_image", "write", "edit", "run", "find", "search"]
    migrated = preferences_from_mapping({"enabled_tools": old}, 1)
    assert {"web_search", "web_fetch"} <= set(migrated.enabled_tools)
    restricted = preferences_from_mapping({"enabled_tools": ["read"]}, 1)
    assert restricted.enabled_tools == ("read",)
    from dataclasses import replace
    disabled = replace(migrated, enabled_tools=tuple(old))
    target = tmp_path / "settings.yaml"
    save_preferences(target, disabled)
    assert load_preferences(target, 1).enabled_tools == tuple(old)


def test_desktop_search_row_shows_keywords_sources_and_human_readable_output(tmp_path, web_qapp):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QEvent
    app = web_qapp
    payload = json.dumps({"provider": "Bing Web", "results": [{"title": "天气预报", "url": "https://example.com", "snippet": "原始资料"}],
                          "sources": [{"url": "https://example.com", "title": "天气预报", "excerpt": "玉林明天有雨", "focus_mentioned": None}]}, ensure_ascii=False)
    from codepulse.tool import Result
    record = ToolRecord(ToolEvent("search", "web_search", {"query": "玉林 明天天气"}, ToolPhase.END, Result(payload)))
    record.resize(850, 100)
    record._render_title()
    assert record.summary() == "玉林 明天天气"
    assert "已搜索网页" in record.toggle.text() and "玉林" in record.toggle.text()
    assert record.kind.text() == "1 个来源"
    assert "天气预报" in record.content.toPlainText()
    assert "https://example.com" in record.content.toPlainText()
    assert "已自动读取正文" in record.content.toPlainText()
    record.close()
    record.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_provider_follows_only_its_own_https_redirects(monkeypatch):
    original_client = httpx.AsyncClient
    visited = []
    def handler(request):
        visited.append(str(request.url))
        if request.url.host == "www.bing.com":
            return httpx.Response(302, headers={"location": "https://cn.bing.com/search?format=rss&q=test"})
        return httpx.Response(200, content=SEARCH_HTML)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs))
    data = asyncio.run(web._provider_request("GET", "https://www.bing.com/search", params={"q": "test"}))
    assert data == SEARCH_HTML and len(visited) == 2
    def malicious(request):
        return httpx.Response(302, headers={"location": "https://evil.invalid/steal"})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(malicious), **kwargs))
    with pytest.raises(web.WebError, match="重定向"):
        asyncio.run(web._provider_request("POST", "https://api.tavily.com/search", headers={"Authorization": "Bearer fixture"}))


def test_desktop_application_preferences_migrate_once_without_reenabling_disabled_tools(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell.desktop_panels import _apply_stored_preferences
    settings = QSettings(str(tmp_path / "migration.ini"), QSettings.Format.IniFormat)
    legacy = ["read", "read_image", "write", "edit", "run", "find", "search"]
    settings.setValue("preferences/enabled_tools", legacy)
    migrated = _apply_stored_preferences(Preferences(), settings, 1)
    assert {"web_search", "web_fetch"} <= set(migrated.enabled_tools)
    assert settings.value("preferences/network_tools_version", type=int) == 2
    settings.setValue("preferences/enabled_tools", legacy)
    restored = _apply_stored_preferences(Preferences(), settings, 1)
    assert restored.enabled_tools == tuple(legacy)


def test_bing_search_decodes_source_redirect_and_ignores_navigation():
    import base64
    url = 'https://weather.example/forecast'
    encoded = 'a1' + base64.urlsafe_b64encode(url.encode()).decode().rstrip('=')
    parser = web.BingResults()
    parser.feed(f'<a href="https://example.com/navigation">navigation</a><li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u={encoded}">天气预报</a></h2><p>明日预报</p></li>')
    assert parser.results == [{'title':'天气预报','url':url,'snippet':'明日预报','published_at':''}]


def test_web_fetch_extracts_page_images_and_reads_direct_public_images(monkeypatch, tmp_path):
    from io import BytesIO
    from PIL import Image

    # 1. HTML pages expose resolved public image URLs while skipping tiny icons & data URIs.
    async def fetch_html(url):
        html = (
            '<head><title>PvZ Wiki</title>'
            '<meta property="og:image" content="/images/day-1-1.png"></head>'
            '<body><p>前院白天关卡说明</p>'
            '<img src="/images/pixel.png" width="16" height="16" alt="tiny">'
            '<img data-src="https://cdn.example.com/pvz-lawn.jpg" alt="前院草坪">'
            '<img src="data:image/png;base64,AA==" alt="inline"></body>'
        )
        return url, html, "text/html; charset=utf-8"

    monkeypatch.setattr(web, "fetch_public_page", fetch_html)
    res_html = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://wiki.example.com/pvz"}))
    assert not res_html.is_error, res_html.content
    doc = json.loads(res_html.content)
    urls = [item["url"] for item in doc["images"]]
    assert urls == ["https://wiki.example.com/images/day-1-1.png", "https://cdn.example.com/pvz-lawn.jpg"]

    # 2. Direct public image URLs return decoded metadata + ImageBlock for vision-capable models.
    buf = BytesIO()
    Image.new("RGB", (320, 200), (80, 180, 60)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    monkeypatch.setattr(web, "fetch_public_page", web._DEFAULT_FETCH_PUBLIC_PAGE)
    async def fetch_img(url):
        return url, png_bytes, "image/png", "utf-8"
    monkeypatch.setattr(web, "fetch_public_resource", fetch_img)
    res_img = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://cdn.example.com/day-1-1.png"}))
    assert not res_img.is_error, res_img.content
    assert res_img.image is not None and res_img.image.media_type == "image/png"
    meta = json.loads(res_img.content)
    assert meta["width"] == 320 and meta["height"] == 200 and meta["bytes"] == len(png_bytes)
