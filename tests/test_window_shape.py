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
    # 尺寸取自 Qt 的几何（不用 GetWindowRect：缩放时它慢一帧，圆角会落到可见区
    # 之外）。800×500 逻辑 × dpr 2 = 1600×1000 物理，与窗口矩形一致。
    widget = SimpleNamespace(winId=lambda: 123, devicePixelRatio=lambda: 2,
                             width=lambda: 800, height=lambda: 500,
                             isMaximized=lambda: state['maximized'], isFullScreen=lambda: state['fullscreen'])
    for maximized, fullscreen in ((False, False), (True, False), (False, False), (False, True), (False, False)):
        state.update(maximized=maximized, fullscreen=fullscreen)
        surface.clip_native_glass(widget, 8)
        calls = user.SetWindowRgn.call_count
        surface.clip_native_glass(widget, 8)
        assert user.SetWindowRgn.call_count == calls
    assert regions == [42, None, 42, None, 42]
    # 圆角一律由窗口自己画，系统那边永远 DONOTROUND——让 Windows 自己圆角会按它的
    # 8px 半径重切，比我们画的半径小一圈。
    assert preferences == ([1, 1, 1, 1, 1] if dwm_available else [])
    assert gdi.CreateRoundRectRgn.call_count == 3
    # 区域半径只取绘制半径的六成，永远落在画出来的曲线外面，不碰抗锯齿边。
    expected_diameter = round(8*2*2*surface.REGION_CORNER_SCALE)
    gdi.CreateRoundRectRgn.assert_called_with(0, 0, 1601, 1001, expected_diameter, expected_diameter)
    gdi.DeleteObject.assert_not_called()
