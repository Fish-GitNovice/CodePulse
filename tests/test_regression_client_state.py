import asyncio
import time
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "case", ["switch_chat", "same_chat", "reorder", "same_order", "two_windows", "temporary_catalogue"]
)
def test_terminal(tmp_path, case, monkeypatch):
    from dataclasses import replace

    from codepulse.agent import Agent
    from codepulse.config import ProviderConfig
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.preferences import Preferences, load_preferences, save_preferences
    from codepulse.task.manager import Manager
    from codepulse.tool import new_default_registry
    from codepulse.tui.app import CodePulseApp

    class FakeProvider:
        def __init__(self, config):
            self.name = config.name
            self.model = config.model
            self.context_window = 200000
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            yield TextDelta("完成")
            yield StreamEnd()

        async def close(self):
            pass

    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    monkeypatch.setattr("codepulse.tui.app.summary_provider_for", lambda cfg: None)
    monkeypatch.chdir(tmp_path)
    providers = [
        ProviderConfig("one", "openai", "unused", "model-a"),
        ProviderConfig("two", "openai", "unused", "model-b"),
    ]
    path = tmp_path / ".codepulse" / "settings.yaml"
    save_preferences(path, Preferences())
    mgr = Manager()

    def window(items):
        return CodePulseApp(
            items,
            registry=new_default_registry(tmp_path),
            preferences_path=str(path),
            task_mgr=mgr,
            user_dir=str(tmp_path / "rules"),
        )

    async def run():
        if case == "temporary_catalogue":
            from codepulse.model_identity import model_key

            save_preferences(path, Preferences(provider_key=model_key(providers[1]), provider_index=1))
        app = window(providers[:1] if case == "temporary_catalogue" else providers)
        async with app.run_test(size=(95, 26)) as pilot:
            await pilot.pause()
            if case == "temporary_catalogue":
                from codepulse.tui.settings import SettingsResult

                prefs = app.preferences
                assert app.current_provider_index == 0
                app._apply_settings_now(
                    SettingsResult(
                        0,
                        not prefs.show_usage,
                        prefs.theme,
                        prefs.max_iterations,
                        prefs.show_elapsed,
                        prefs.enabled_tools,
                    )
                )
                saved = load_preferences(path, 2)
                assert saved.show_usage != prefs.show_usage
                assert saved.provider_key == model_key(providers[1])
                return
            if case in ("same_chat", "switch_chat"):
                app._ensure_writer()
                original = app.context_runtime.session_id
                start = asyncio.Event()
                release = asyncio.Event()

                class Worker:
                    async def run_to_completion(self, conv, task, events):
                        start.set()
                        await release.wait()
                        return "JOB_RESULT_FROM_A"

                await mgr.launch(Worker(), Conversation(), "report", "A 里面的日报", session_id=original)
                await asyncio.wait_for(start.wait(), 4)
                if case == "switch_chat":
                    app._clear_and_new_session()
                sid = app.context_runtime.session_id
                assert (original == sid) == (case == "same_chat")
                release.set()
                await mgr.wait_all()
                await pilot.pause()
                conv = Conversation()
                conv.add_user("当前有什么安排")
                a = Agent(app.provider, app.registry, context_runtime=app.context_runtime)
                events = [ev async for ev in a.run(conv)]
                assert app.provider.requests and not any(ev.err for ev in events)
                included = "JOB_RESULT_FROM_A" in app.provider.requests[-1].reminder
                assert included == (case == "same_chat")
                return
            if case == "two_windows":
                current = load_preferences(path, 2)
                second = replace(current, custom_instructions="请保留最新写作习惯", chat_font_size=18)
                save_preferences(path, second, include_permission_mode=False)
                assert load_preferences(path, 2).custom_instructions == second.custom_instructions
            app._apply_model_switch(1)
            assert app.provider.model == "model-b"
            saved = load_preferences(path, 2)
            if case == "two_windows":
                assert saved.custom_instructions == second.custom_instructions and saved.chat_font_size == 18
                return
        later = window(list(reversed(providers)) if case == "reorder" else providers)
        async with later.run_test(size=(95, 26)) as pilot:
            await pilot.pause()
            assert later.provider.model == "model-b"

    asyncio.run(run())


@pytest.mark.parametrize("case", ["profile_while_refresh", "ordinary", "accounts_read_error"])
def test_profile(tmp_path, case, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    from codepulse.account.manager import AuthManager
    from codepulse.account.session import AuthAccount, AuthSession, AuthTokens
    from codepulse.account.storage import FileSessionStorage

    s = FileSessionStorage(tmp_path / "profiles")
    current = AuthSession(
        AuthAccount("demo1", "userone", "original"), AuthTokens("sample-1", "fake1", time.time() + 10000)
    )
    s.save(current)
    assert s.load() == current
    if case == "accounts_read_error":
        original_read = Path.read_text

        def read(p, *args, **kwargs):
            if p == s.accounts_path:
                raise PermissionError("account book temporarily busy")
            return original_read(p, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", read)
            other = AuthSession(
                AuthAccount("demo2", "usertwo", "user 2"), AuthTokens("sample-2", "fake2", time.time() + 10000)
            )
            try:
                s.save(other)
            except OSError:
                pass
        names = [entry.account.uid for entry in s.load_accounts()]
        assert "demo1" in names
        return
    started, release = Event(), Event()

    class Demo:
        def refresh(self, *args):
            return current.with_tokens(AuthTokens("new-sample", "fake3", time.time() + 20000))

        def update_profile(self, token, nickname=None, avatar_url=None):
            started.set()
            assert release.wait(8)
            return replace(current.account, nickname=nickname)

    m = AuthManager(s, Demo(), auto_refresh=False)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            change = pool.submit(m.update_profile, nickname="new name")
            assert started.wait(4)
            if case == "profile_while_refresh":
                m.refresh_now()
            release.set()
            reported = change.result(timeout=5)
        assert reported.nickname == s.load().account.nickname == "new name"
    finally:
        m.close()


@pytest.mark.parametrize("case", ["active_bg", "active_foreground", "idle"])
def test_resource_retirement(tmp_path, case):
    from codepulse.session.resources import ConnectionPool

    class Conn:
        closed = False

        async def close(self):
            self.closed = True

    async def run():
        pool = ConnectionPool()
        c = Conn()

        async def factory():
            return c

        lease = await pool.acquire("mcp", "local", factory)
        if case != "active_foreground":
            await pool.release([lease], background_active=(case == "active_bg"))
        await pool.evict("mcp")
        closed = c.closed
        await pool.release([lease] if case == "active_foreground" else [])
        await pool.close()
        assert c.closed
        assert closed == (case == "idle")

    asyncio.run(run())
