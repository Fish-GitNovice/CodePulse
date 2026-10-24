"""Windows clipping must track state even when the physical size is unchanged."""
import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codepulse.glass import surface


@pytest.mark.parametrize('dwm_available', [True, False])
def test_native_rounding_tracks_maximize_fullscreen_and_restore(monkeypatch, dwm_available):
    user, gdi, dwm = Mock(), Mock(), Mock()
    preferences, regions = [], []
    def bounds(_hwnd, pointer):
        pointer._obj.left = pointer._obj.top = 0
        pointer._obj.right, pointer._obj.bottom = 1600, 1000
        return True
    def corner(_hwnd, attribute, pointer, _size):
        if not dwm_available:
            raise OSError('DWM corner preference unavailable')
        assert attribute == 33
        preferences.append(pointer._obj.value)
        return 0
    user.GetWindowRect.side_effect = bounds
    user.SetWindowRgn.side_effect = lambda hwnd, region, redraw: regions.append(region) or 1
    gdi.CreateRoundRectRgn.return_value = 42
    dwm.DwmSetWindowAttribute.side_effect = corner
    fake_ctypes = SimpleNamespace(**{name: getattr(ctypes, name) for name in
                                     ('c_int', 'c_void_p', 'c_uint', 'byref', 'sizeof', 'POINTER')},
                                  windll=SimpleNamespace(user32=user, gdi32=gdi, dwmapi=dwm))
    monkeypatch.setattr(surface, 'ctypes', fake_ctypes)
    monkeypatch.setattr(surface, 'sys', SimpleNamespace(platform='win32'))
    state = {'maximized': False, 'fullscreen': False}
    widget = SimpleNamespace(winId=lambda: 123, devicePixelRatio=lambda: 2,
                             isMaximized=lambda: state['maximized'], isFullScreen=lambda: state['fullscreen'])
    for maximized, fullscreen in ((False, False), (True, False), (False, False), (False, True), (False, False)):
        state.update(maximized=maximized, fullscreen=fullscreen)
        surface.clip_native_glass(widget, 8)
        calls = user.SetWindowRgn.call_count
        surface.clip_native_glass(widget, 8)
        assert user.SetWindowRgn.call_count == calls
    assert regions == [42, None, 42, None, 42]
    assert preferences == ([2, 1, 2, 1, 2] if dwm_available else [])
    assert gdi.CreateRoundRectRgn.call_count == 3
    gdi.CreateRoundRectRgn.assert_called_with(0, 0, 1601, 1001, 32, 32)
    gdi.DeleteObject.assert_not_called()
