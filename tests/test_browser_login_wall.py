"""登录墙识别与"交给用户"契约：页面停在登录界面时必须把回合停在等待态。"""
from codepulse.automation.browser import LOGIN_HANDOFF, BrowserWorker, login_wall
from codepulse.tool import new_default_registry


def test_password_field_always_counts_as_a_login_wall():
    # 登录成功后再访问同一路径就没有密码框了；密码框比 URL 更可靠。
    assert login_wall('https://school.example.com/course/42', '第一次作业', password_field=True)


def test_login_path_segments_are_detected_without_matching_words_that_contain_them():
    assert login_wall('https://x.example.com/user/login', '欢迎', False)
    assert login_wall('https://x.example.com/sso/redirect?to=%2Fhw', '', False)
    assert login_wall('https://x.example.com/passport', '', False)
    # /author/ 里含有 auth 子串，路径段匹配不能误判成登录页。
    assert not login_wall('https://x.example.com/author/notes', 'Notes', False)
    assert not login_wall('https://x.example.com/course/42/homework', '第一次作业', False)


def test_login_titles_cover_chinese_and_english_portals():
    assert login_wall('https://x.example.com/', '统一身份认证', False)
    assert login_wall('https://x.example.com/', 'Sign in to continue', False)
    assert not login_wall('https://x.example.com/', '作业详情 · 数据结构', False)


class _Field:
    def __init__(self, visible):
        self._visible = visible

    def is_visible(self):
        return self._visible


class _Page:
    def __init__(self, url, title, fields=()):
        self.url = url
        self._title = title
        self._fields = list(fields)

    def title(self):
        return self._title

    def query_selector_all(self, selector):
        assert selector == 'input[type=password]'
        return self._fields


def test_probe_reads_visible_password_field_from_the_live_page():
    worker = BrowserWorker.__new__(BrowserWorker)          # 只用静态探测，不启动 Playwright
    assert worker._login_state(_Page('https://x.example.com/hw', '作业', [_Field(True)]))
    assert not worker._login_state(_Page('https://x.example.com/hw', '作业', [_Field(False)]))
    assert worker._login_state(_Page('https://x.example.com/', '登录', []))


def test_probe_failure_never_blocks_normal_pages():
    class _Broken:
        url = 'https://x.example.com/hw'

        def title(self):
            raise RuntimeError('page closed')

        def query_selector_all(self, selector):
            raise RuntimeError('page closed')

    assert BrowserWorker.__new__(BrowserWorker)._login_state(_Broken()) is False


def test_snapshot_payload_and_tool_description_carry_the_handoff(tmp_path):
    """模型看到的两处依据：快照字段与工具说明都必须指向 ask_user，而不是结束回合。"""
    assert 'ask_user' in LOGIN_HANDOFF and '登录' in LOGIN_HANDOFF
    registry = new_default_registry(tmp_path)
    browser = registry.get('browser')
    assert 'login_required' in browser.description and 'ask_user' in browser.description
    ask = registry.get('ask_user')
    assert '登录' in ask.description and '等待态' in ask.description
    # ask_user 仍然不能替代权限审批，这条语义不能被交接说法冲掉。
    assert '操作审批' in ask.description


def test_browser_defaults_to_headless_and_headless_login_handoff_avoids_popup(tmp_path):
    from types import SimpleNamespace
    from codepulse.automation.browser import LOGIN_HANDOFF_HEADLESS
    from codepulse.prompt.capabilities import render_capabilities

    launched = []

    class FakeContext:
        browser = SimpleNamespace(is_connected=lambda: True)
        pages = []

        def route(self, pattern, cb):
            pass

        def route_web_socket(self, pattern, cb):
            pass

        def set_default_timeout(self, ms):
            pass

        def set_default_navigation_timeout(self, ms):
            pass

        def on(self, event, cb):
            pass

        def close(self):
            pass

    class FakeChromium:
        def __init__(self, exe):
            self.executable_path = str(exe)

        def launch_persistent_context(self, profile, *, headless, **kwargs):
            launched.append(headless)
            return FakeContext()

    exe = tmp_path / 'chrome.exe'
    exe.write_bytes(b'')
    worker = BrowserWorker(tmp_path / 'home')
    worker.playwright = SimpleNamespace(chromium=FakeChromium(exe), stop=lambda: None)
    try:
        worker._start(str(tmp_path), None)
        assert launched == [True]
        assert worker.headless[str(tmp_path)] is True
        worker._forget(str(tmp_path), worker.contexts[str(tmp_path)])
        worker._start(str(tmp_path), False)
        assert launched == [True, False]
        assert worker.headless[str(tmp_path)] is False
    finally:
        worker.close()

    assert '不要自行弹出桌面浏览器窗口' in LOGIN_HANDOFF_HEADLESS
    cap = render_capabilities({'web_search', 'web_fetch', 'browser'})
    assert 'headless=true' in cap and ('未经要求不弹窗' in cap or '禁止弹出桌面浏览器窗口' in cap)
