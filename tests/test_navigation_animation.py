"""Sidebar transitions retain Qt's clock when layout or direction changes."""
import pytest
from PySide6.QtCore import QAbstractAnimation
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.shell.desktop_navigation_animation import HeightDisclosure
from codepulse.desktop.theme.desktop_ui import ChevronAnimator


@pytest.fixture(params=[False, True])
def reveal(request):
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    parent.resize(300, 400)
    body = QWidget(parent)
    body.resize(200, 300)
    parent.show()
    body.show()
    app.processEvents()
    transition = HeightDisclosure(body, fit_height=request.param)
    transition.set_expanded(True, 300)
    yield transition
    parent.close()


def test_layout_changes_do_not_restart_a_running_collapse(reveal):
    reveal.set_expanded(False, 300, animate=True)
    reveal.animation.setCurrentTime(160)
    clock = reveal.animation.currentTime()
    height = reveal.widget.maximumHeight()
    states = QSignalSpy(reveal.animation.stateChanged)
    for extent in (290, 270, 250, 210):
        reveal.set_expanded(False, extent)
        assert reveal.animation.currentTime() == clock
        assert reveal.widget.maximumHeight() <= height
        height = reveal.widget.maximumHeight()
        assert reveal.animation.endValue() == 0
    assert states.count() == 0
    reveal.animation.setCurrentTime(reveal.DURATION)
    assert reveal.widget.isHidden()


def test_reverse_after_a_content_height_change_keeps_the_same_progress(reveal):
    reveal.set_expanded(False, 300, animate=True)
    reveal.animation.setCurrentTime(160)
    reveal.set_expanded(False, 220)
    height = reveal.widget.maximumHeight()
    states = QSignalSpy(reveal.animation.stateChanged)
    reveal.set_expanded(True, 220, animate=True)
    assert reveal.animation.currentTime() == 160
    assert reveal.widget.maximumHeight() == height
    assert states.count() == 0
    reveal.animation.setCurrentTime(0)
    assert reveal.widget.isVisible() and reveal.widget.maximumHeight() == 220


def test_layout_changes_during_opening_retain_the_clock(reveal):
    reveal.set_expanded(False, 300)
    reveal.set_expanded(True, 300, animate=True)
    reveal.animation.setCurrentTime(120)
    states = QSignalSpy(reveal.animation.stateChanged)
    for extent in (310, 330, 350):
        reveal.set_expanded(True, extent)
        assert reveal.animation.currentTime() == 120
        assert reveal.animation.endValue() == extent
    assert states.count() == 0
    reveal.animation.setCurrentTime(reveal.DURATION)
    assert reveal.widget.maximumHeight() == 350


def test_reversing_a_transition_preserves_time_and_height(reveal):
    reveal.set_expanded(False, 300, animate=True)
    reveal.animation.setCurrentTime(180)
    height = reveal.widget.maximumHeight()
    states = QSignalSpy(reveal.animation.stateChanged)
    for expanded in (True, False, True):
        reveal.set_expanded(expanded, 300, animate=True)
        assert reveal.animation.currentTime() == 180
        assert reveal.widget.maximumHeight() == height
    assert states.count() == 0
    assert reveal.animation.direction() == QAbstractAnimation.Direction.Backward
    reveal.animation.setCurrentTime(0)
    assert reveal.widget.isVisible() and reveal.widget.maximumHeight() == 300


def test_chevron_reverses_at_the_same_time_as_its_disclosure(reveal):
    chevron = ChevronAnimator(reveal.widget, duration=reveal.DURATION, easing=reveal.EASING)
    chevron.set_open(True, animate=False)
    reveal.set_expanded(False, 300, animate=True)
    chevron.set_open(False)
    reveal.animation.setCurrentTime(160)
    chevron._animation.setCurrentTime(160)
    assert chevron.angle / 180 == pytest.approx(reveal.widget.maximumHeight() / 300, abs=.01)
    angle = chevron.angle
    reveal.set_expanded(True, 300, animate=True)
    chevron.set_open(True)
    assert chevron._animation.currentTime() == reveal.animation.currentTime() == 160
    assert chevron.angle == angle
    assert chevron._animation.direction() == reveal.animation.direction()


@pytest.mark.parametrize('expanded', [False, True])
def test_disclosure_visibly_responds_on_the_first_frame(reveal, expanded):
    reveal.set_expanded(not expanded, 300)
    start = reveal.widget.maximumHeight()
    reveal.set_expanded(expanded, 300, animate=True)
    reveal.animation.setCurrentTime(16)
    # A short list must move visibly on the first frame, instead of sitting
    # almost still during a long ease-in that feels like a delayed click.
    assert abs(reveal.widget.maximumHeight() - start) >= 300 * .15
    assert reveal.DURATION <= 200
