"""Auto concurrency must make progress even if the machine is paging."""
import importlib.util
from pathlib import Path


def test_auto_concurrency_responds_to_memory_pressure(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_regressions.py"
    spec = importlib.util.spec_from_file_location("run_regressions", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "_available_mib", lambda: 320)
    assert runner._launch_slots(0, 4, 0) == 1
    assert runner._launch_slots(0, 4, 2) == 0
    assert runner._launch_slots(5, 5, 1) == 4
    monkeypatch.setattr(runner, "_available_mib", lambda: 2048)
    assert runner._launch_slots(0, 4, 1) == 2
    assert runner._launch_slots(0, 4, 3) == 1
    monkeypatch.setattr(runner, "_available_mib", lambda: None)
    assert runner._launch_slots(0, 4, 1) == 3
