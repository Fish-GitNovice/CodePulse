"""The manual API smoke must not pollute real sessions or user memories."""
import asyncio
import importlib.util
from pathlib import Path

from codepulse.config import Config, ProviderConfig
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete


def test_smoke_uses_temporary_workspace_and_memory(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("manual_smoke", Path(__file__).resolve().parents[1] / "smoke_tui.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    project = tmp_path / "real-project"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "codepulse"\n', encoding="utf-8")
    (project / ".codepulse").mkdir()
    sentinel = project / ".codepulse" / "prompt_history.jsonl"
    sentinel.write_text('UNCHANGED', encoding="utf-8")
    monkeypatch.setattr(smoke, "__file__", str(project / "smoke_tui.py"))
    monkeypatch.setattr(smoke, "load", lambda path: Config([ProviderConfig("offline", "openai", "unused", "test")]))

    class OfflineProvider:
        name = "offline"
        model = "test"
        context_window = 100_000

        def __init__(self):
            self.calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 3:
                yield ToolCallComplete("read-config", "read_file", {"path": "pyproject.toml"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("42" if self.calls == 2 else "codepulse")
                yield StreamEnd()

    provider = OfflineProvider()
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda cfg: provider)
    captured = []
    app_class = smoke.CodePulseApp

    def make_app(*args, **kwargs):
        app = app_class(*args, **kwargs)
        captured.append(app)
        return app

    monkeypatch.setattr(smoke, "CodePulseApp", make_app)
    asyncio.run(smoke.main())
    app = captured[0]
    temporary = Path(app.cwd)
    assert temporary != project and not temporary.exists()
    assert app.memory_manager.project_dir.is_relative_to(temporary)
    assert app.memory_manager.user_dir.is_relative_to(temporary)
    assert sentinel.read_text(encoding="utf-8") == "UNCHANGED"
    assert not (project / ".codepulse" / "sessions").exists()
    assert not (project / ".codepulse" / "memory").exists()
    assert provider.calls == 4
