"""The aggregate coverage gate must not hide a regression in one pipeline package."""
from __future__ import annotations

import json
import sys

import pytest

from scripts import check_coverage as gate


def baseline():
    return json.loads(gate.BASELINE.read_text(encoding="utf-8"))


def test_statements_are_weighted_and_windows_separators_are_normalized():
    files = {
        f"src/codepulse/{name}/a.py": {"summary": {"covered_lines": 9, "num_statements": 10}}
        for name in gate.SOURCES
    }
    files[r"src\codepulse\agent\b.py"] = {"summary": {"covered_lines": 1, "num_statements": 90}}
    files["src/codepulse/toolnames.py"] = {"summary": {"covered_lines": 0, "num_statements": 200}}
    assert gate.package_percentages(files) == {"agent": 10, "tool": 90, "permission": 90, "compact": 90}
    del files["src/codepulse/compact/a.py"]
    with pytest.raises(ValueError, match="compact"):
        gate.package_percentages(files)


def test_package_and_total_regressions_are_independent():
    record = baseline()
    percentages = dict(record["package_percent"])
    assert not gate.regressions(record, record["percent"], percentages)
    assert "total" in gate.regressions(record, record["percent"] - 1, percentages)[0]
    for package in gate.SOURCES:
        changed = {**percentages, package: percentages[package] - 1}
        issues = gate.regressions(record, 99, changed)
        assert len(issues) == 1 and package in issues[0]
    del record["package_percent"]["tool"]
    with pytest.raises(ValueError, match="核心包"):
        gate.regressions(record, 99, percentages)


@pytest.mark.parametrize("extra", [["--allow-test-failures"], ["--group", "desktop"], ["--group", "all"]])
def test_incomparable_runs_cannot_publish_a_baseline(extra, monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "BASELINE", tmp_path / "baseline.json")
    monkeypatch.setattr(sys, "argv", ["gate", "--update", *extra])
    with pytest.raises(SystemExit, match="2"):
        gate.main()
    assert not gate.BASELINE.exists()


def test_gate_rejects_one_package_drop_even_if_the_aggregate_rises(monkeypatch):
    record = baseline()
    percentages = {**record["package_percent"], "tool": 1}
    monkeypatch.setattr(sys, "argv", ["gate"])
    monkeypatch.setattr(gate, "target_modules", lambda group: ["one.py"])
    monkeypatch.setattr(gate, "run_coverage", lambda *args, **kwargs: (99, percentages, []))
    assert gate.main() == 1
