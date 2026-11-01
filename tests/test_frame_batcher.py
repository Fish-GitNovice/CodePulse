"""Streaming commits leave a bounded idle interval for native UI events."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication

from codepulse.render import batcher


@pytest.fixture
def clocked_batcher(monkeypatch):
    app = QApplication.instance() or QApplication([])
    clock = SimpleNamespace(now=100.)
    monkeypatch.setattr(batcher, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    renderer = batcher.FrameBatcher(None, Mock())
    start = Mock()
    monkeypatch.setattr(renderer.frame, 'start', start)
    yield renderer, clock, start
    renderer.stop()
    renderer.deleteLater()
    app.processEvents()


def test_cheap_frames_are_capped_at_thirty_per_second(clocked_batcher):
    renderer, clock, start = clocked_batcher
    renderer._commit()
    clock.now += .010
    renderer._request_frame()
    assert start.call_args.args[0] in (23, 24)
    renderer.commit.assert_called_once_with(animate=True)


def test_expensive_commit_reserves_input_time_then_recovers(clocked_batcher):
    renderer, clock, start = clocked_batcher

    def costly(**_):
        clock.now += .040

    renderer.commit = costly
    renderer._commit()
    renderer._request_frame()
    assert start.call_args.args[0] in (80, 81)
    clock.now += .080
    renderer.commit = Mock()
    renderer._commit()
    renderer._request_frame()
    assert start.call_args.args[0] in (33, 34)


def test_overdue_frames_run_without_an_extra_delay(clocked_batcher):
    renderer, clock, start = clocked_batcher
    renderer._commit()
    clock.now += .200
    renderer._request_frame()
    start.assert_called_once_with(0)
