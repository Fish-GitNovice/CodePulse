"""Video settings, artifacts and local playback in the actual desktop widgets."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import threading
import time

from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
import yaml
import pytest

from codepulse.media.comfyui_video import load_video_config
from codepulse.desktop.workspace.desktop_artifacts import artifact_path, history_artifacts
from codepulse.desktop.workspace.desktop_workspace_data import read_preview
from codepulse.media.image_generation import read_mapping
from codepulse.llm import Message, ToolUseBlock, ToolResultBlock
from codepulse.tool.base import Result
from test_comfyui_video import video_settings, mp4  # noqa: F401
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


def wait_for(predicate, timeout=5):
    end = time.monotonic() + timeout
    while not predicate() and time.monotonic() < end:
        QTest.qWait(15)
    assert predicate()


def prepare_video(page, video_settings):
    card = page.video_settings
    card.set_configuration({"backend": "comfyui", "comfyui": video_settings})
    return card


def test_video_settings_save_enable_tool_reopen_without_changing_image(window, tmp_path, video_settings, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw
    from codepulse.config import project_config_path

    window._apply_settings(replace(window.preferences, enabled_tools=("read", "write")))
    path = project_config_path(window.project)
    before = read_mapping(path)
    wf_file = tmp_path / "video_wf.json"
    wf_file.write_text(json.dumps(video_settings["workflow"]), encoding="utf-8")
    monkeypatch.setattr(dsw.QFileDialog, "getOpenFileName", staticmethod(lambda *_a, **_kw: (str(wf_file), "")))

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    imp = json.loads(bridge.importComfyuiWorkflow("video", video_settings["base_url"]))
    assert imp["ok"] is True, imp
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "video",
        "videoUrl": video_settings["base_url"],
        "videoEnabled": True,
        "videoMode": "custom",
    })))
    assert res["ok"] is True, res

    saved = load_video_config(path)
    assert saved["workflow"] == video_settings["workflow"]
    assert saved["bindings"]["prompt"] == "6.text"
    assert "generate_video" in window.preferences.enabled_tools
    after = read_mapping(path)
    assert after["providers"] == before["providers"] and after["mcp_servers"] == before["mcp_servers"]
    assert after.get("image_generation") == before.get("image_generation")

    # Saving another model later retains the independently saved video settings.
    first = bridge._build_provider_groups()[0]
    mod_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-reasoner"}],
    })))
    assert mod_res["ok"] is True, mod_res
    assert load_video_config(path) == saved
    dialog.reject()

    window._open_settings_now()
    reopened = window._settings_dialog
    comfy_state = reopened.web_bridge._build_comfyui_state()
    assert comfy_state["hasVideoWorkflow"] is True
    assert comfy_state["videoUrl"] == video_settings["base_url"]
    reopened.reject()


@pytest.mark.parametrize("media", ["image", "video"])
def test_desktop_media_save_does_not_authorize_unedited_routes(window, video_settings, media, tmp_path, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw
    from codepulse import config_trust
    from codepulse.config import apply_config_trust, project_config_path

    path = project_config_path(window.project)
    raw = read_mapping(path)
    raw["providers"][0].update(base_url="https://unreviewed.invalid/v1", headers={"X-Route": "unreviewed"})
    raw["video_generation"] = {"base_url": "https://unreviewed-video.invalid"}
    raw["image_generation"] = {"backend": "comfyui", "comfyui": {"base_url": "https://unreviewed-image.invalid"}}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    window._reload_model_config()

    wf = deepcopy(video_settings["workflow"])
    if media == "image":
        wf["9"] = {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}}
    wf_file = tmp_path / f"{media}_wf.json"
    wf_file.write_text(json.dumps(wf), encoding="utf-8")
    monkeypatch.setattr(dsw.QFileDialog, "getOpenFileName", staticmethod(lambda *_a, **_kw: (str(wf_file), "")))

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    imp = json.loads(bridge.importComfyuiWorkflow(media, video_settings["base_url"]))
    assert imp["ok"] is True, imp
    saved = read_mapping(path)
    approved = config_trust.trusted_sections(config_trust.load_trust(window.config_trust_path), window.project, saved)
    assert approved == {media + "_generation"}
    loaded = apply_config_trust(saved, path=path, project_root=window.project, trust_path=window.config_trust_path)
    assert "headers" not in loaded["providers"][0]
    if media == "image":
        assert loaded["image_generation"]["comfyui"]["base_url"] == video_settings["base_url"]
        assert "base_url" not in loaded["video_generation"]
    else:
        assert loaded["video_generation"]["base_url"] == video_settings["base_url"]
        assert "base_url" not in loaded["image_generation"]["comfyui"]
    dialog.reject()


def test_video_inherits_image_address_in_initial_state(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://192.168.1.50:8188",
        "imageEnabled": True,
        "imageMode": "preset",
        "imagePreset": "best",
    })))
    assert res["ok"] is True, res
    state = bridge._build_comfyui_state()
    assert state["imageUrl"] == "http://192.168.1.50:8188"
    assert state["videoUrl"] == "http://192.168.1.50:8188"
    dialog.reject()


def test_video_artifacts_use_actual_saved_path_and_restore_history(tmp_path):
    content = json.dumps({"status": "ok", "path": str(tmp_path / "movie.mp4")})
    assert artifact_path("generate_video", {"path": "requested.webm"}, content, False, tmp_path) == tmp_path / "movie.mp4"
    assert artifact_path("generate_video", {}, "failed", True, tmp_path) is None
    history = [Message("assistant", "", tool_uses=[ToolUseBlock("video", "generate_video", {"path": "requested.webm"})]),
               Message("user", "", tool_results=[ToolResultBlock("video", Result(content).to_content())])]
    assert history_artifacts(history, tmp_path) == [tmp_path / "movie.mp4"]


def test_preview_metadata_does_not_read_video_as_text(tmp_path, mp4, monkeypatch):
    path = tmp_path / "movie.mp4"
    path.write_bytes(mp4)
    def forbidden(*args, **kwargs):
        raise AssertionError("Video preview must not load whole file into Python")
    monkeypatch.setattr(Path, "open", forbidden)
    assert read_preview(path, threading.Event()) == {"kind": "video", "path": path, "size": len(mp4)}


def test_real_mp4_opens_plays_and_pauses_when_leaving_preview(window, mp4, qapp):
    path = window.project / "movie.mp4"
    path.write_bytes(mp4)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_for(lambda: workspace._preview_kind == "video")
    player = workspace.video_preview.player
    assert player.source().toLocalFile() == str(path).replace("\\", "/")
    wait_for(lambda: player.hasVideo() or player.error() != QMediaPlayer.Error.NoError)
    assert player.error() == QMediaPlayer.Error.NoError, player.errorString()
    assert player.hasVideo() and player.duration() > 0
    assert workspace.pages.currentWidget() is workspace.video_preview
    assert not workspace.attach_button.isVisible()
    workspace.video_preview.play_button.click()
    wait_for(lambda: player.position() > 0)
    workspace.video_preview.play_button.click()
    assert player.playbackState() == QMediaPlayer.PlaybackState.PausedState
    workspace.video_preview.play_button.click()
    workspace.pages.setCurrentWidget(workspace.empty)
    assert player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
    player.setSource(QUrl())  # Release the local file before teardown.


def test_inline_player_has_poster_and_keeps_picture_at_end(window, mp4):
    from PySide6.QtMultimedia import QVideoFrame
    from PySide6.QtCore import QPoint

    path = window.project / 'poster.mp4'
    path.write_bytes(mp4)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_for(lambda: workspace._preview_kind == 'video')
    preview = workspace.video_preview
    wait_for(lambda: not preview.video.image.isNull() and not preview._priming)
    assert preview.player.playbackState() == QMediaPlayer.PlaybackState.PausedState
    assert preview.player.position() < 100
    assert preview.controls.parentWidget() is preview.video
    assert preview.video.rect().contains(preview.position.mapTo(preview.video, QPoint()))
    # 视频不占查看栏的左侧：标题只在页签上，文件夹入口在 ⋯ 菜单里。
    assert not workspace.viewer_name.isVisible()
    assert not workspace.save_button.isVisible()
    assert workspace.more_button.isVisible()
    assert not workspace.metadata.isVisible()
    menu = workspace.build_file_menu()
    assert [row.text() for row in menu.rows] == ['打开文件夹', '另存为…']
    assert all(not row.icon().isNull() for row in menu.rows)
    menu.deleteLater()
    preview.mute_button.click()
    assert preview.audio.isMuted()
    preview.volume.setValue(35)
    assert not preview.audio.isMuted() and abs(preview.audio.volume()-.35) < .001
    preview.play_button.click()
    wait_for(lambda: preview.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia)
    assert not preview.video.image.isNull()
    before = preview.video.image.cacheKey()
    preview.video._frame(QVideoFrame())
    assert preview.video.image.cacheKey() == before
    preview.play_button.click()
    wait_for(lambda: preview.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState)
    for width in (300, 520, 900):
        preview.resize(width, 700)
        QTest.qWait(10)
        assert preview.controls.width() == preview.video.width()
        assert preview.video.rect().contains(preview.controls.geometry())
    preview.player.stop()
    preview.player.setSource(QUrl())


def test_video_save_as_and_folder_actions_use_real_file(window, mp4, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QFileDialog
    from codepulse.desktop.workspace import desktop_artifacts

    path = window.project / 'export.mp4'
    path.write_bytes(mp4)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_for(lambda: workspace._preview_kind == 'video')
    target = tmp_path / 'exported.mp4'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(target), ''))
    opened = []
    monkeypatch.setattr(desktop_artifacts, 'open_artifact_folder', lambda owner, file: opened.append(file))
    # 每点一次弹层就收起并销毁，所以两个动作各建一次菜单。
    workspace.build_file_menu().rows[0].click()
    workspace.build_file_menu().rows[1].click()
    assert opened == [path]
    assert target.read_bytes() == mp4
    assert path.read_bytes() == mp4
    workspace.video_preview.player.setSource(QUrl())


def test_video_surface_paints_rounded_corners(qapp):
    """画面四角是圆角：角上露出预览面板底色，底部控制条不得把底角盖成方的。"""
    from PySide6.QtGui import QColor, QImage

    from codepulse.desktop.workspace.desktop_video import VideoPreview

    preview = VideoPreview()
    preview.resize(400, 300)
    poster = QImage(320, 180, QImage.Format.Format_RGB32)
    poster.fill(QColor(255, 0, 0))
    preview.video.image = poster
    preview._layout_video()
    preview.show()
    qapp.processEvents()
    try:
        image = preview.grab().toImage()
        scale = image.devicePixelRatio()

        def pixel(x, y):
            # 角落采样落在 geo 边界外半个像素上，四舍五入会踩到 width/height 上；
            # 钳回最后一个有效像素才是想看的那个圆角点。
            ix = min(max(round(x * scale), 0), image.width() - 1)
            iy = min(max(round(y * scale), 0), image.height() - 1)
            return image.pixelColor(ix, iy)

        def matches(color, reference):
            return (abs(color.red() - reference.red()) <= 40
                    and abs(color.green() - reference.green()) <= 40
                    and abs(color.blue() - reference.blue()) <= 40)

        geo = preview.video.geometry()
        canvas = pixel(2, 2)          # 预览面板自己的底色
        assert pixel(geo.x() + geo.width() / 2, geo.y() + geo.height() / 2).name() == '#ff0000'
        corners = ((geo.x() + .5, geo.y() + .5),
                   (geo.x() + geo.width() - .5, geo.y() + .5),
                   (geo.x() + .5, geo.y() + geo.height() - .5),
                   (geo.x() + geo.width() - .5, geo.y() + geo.height() - .5))
        for x, y in corners:
            assert matches(pixel(x, y), canvas), ((x, y), pixel(x, y).name())
    finally:
        preview.close()
        preview.deleteLater()


def _open_preview(window, mp4, name):
    path = window.project / name
    path.write_bytes(mp4)
    workspace = window.file_workspace
    workspace.open_file(path)
    wait_for(lambda: workspace._preview_kind == "video")
    preview = workspace.video_preview
    wait_for(lambda: not preview._priming and preview.player.duration() > 0)
    wait_for(lambda: preview.position.isEnabled() and preview.position.maximum() > 0)
    return preview


@pytest.mark.parametrize('fps', [24, 30, 60])
def test_video_drag_preserves_frame_cadence_without_decoding_every_60hz_frame(qapp, monkeypatch, fps):
    from types import SimpleNamespace
    from PySide6.QtGui import QImage
    from codepulse.desktop.workspace import desktop_video

    surface = desktop_video.VideoSurface(None)
    frame = SimpleNamespace(isValid=lambda: True, toImage=lambda: QImage(8, 8, QImage.Format.Format_RGB32))
    times = []
    surface.frameReady.connect(lambda: times.append(now))
    monkeypatch.setattr(desktop_video, 'time', SimpleNamespace(monotonic=lambda: now))
    try:
        surface.set_live_resize(True)
        for index in range(fps):
            now = 1.0 + index / fps + (index % 2) * 0.001
            surface._frame(frame)
        assert len(times) == min(fps, 30)
        surface.set_live_resize(False)
        surface._frame(frame)
        assert len(times) == min(fps, 30) + 1
    finally:
        surface.deleteLater()


def test_splitter_drag_keeps_mp4_playing_and_fits_last_width(window, mp4):
    from PySide6.QtCore import QPoint, Qt
    from test_workspace_drag_frames import pointer_move

    window.resize(1600, 960)
    preview = _open_preview(window, mp4, 'drag.mp4')
    splitter = window.workspace_splitter
    edge = window.file_workspace.divider
    start = edge.mapToGlobal(edge.rect().center())
    initial = splitter.sizes()[0]
    frames = []
    preview.video.frameReady.connect(lambda: frames.append(preview.video._live_resize))
    try:
        QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        try:
            pointer_move(edge, start + QPoint(-60, 0))
            wait_for(lambda: preview.video._live_resize)
            preview.play_button.click()
            for delta in (-80, -110, -40, 40, 80):
                pointer_move(edge, start + QPoint(delta, 0))
                QTest.qWait(25)
            wait_for(lambda: any(frames))
            assert (preview.player.position() > 0
                    or preview.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState)
            pointer_move(edge, start + QPoint(30, 0))
        finally:
            QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
        assert not preview.video._live_resize
        assert splitter.sizes()[0] == initial + 30
        assert preview._layout_signature[:2] == (preview.width(), preview.height())
        assert preview.rect().contains(preview.video.geometry())
    finally:
        preview.player.setSource(QUrl())


def test_timeline_click_jumps_and_drag_scrubs(window, mp4):
    """点轨道中点直接跳到该时刻；按住拖动是连续刮擦，松手后播放器停在落点。"""
    from PySide6.QtCore import QPoint, Qt

    preview = _open_preview(window, mp4, "scrub.mp4")
    try:
        slider = preview.position
        duration = preview.player.duration()
        y = slider.height() // 2
        QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(slider.width() // 2, y))
        assert abs(slider.value() - duration * .5) <= duration * .1
        wait_for(lambda: abs(preview.player.position() - duration * .5) <= max(200, duration * .2))
        QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=QPoint(round(slider.width() * .2), y))
        assert slider.isSliderDown()
        QTest.mouseMove(slider, QPoint(round(slider.width() * .8), y))
        QTest.qWait(30)
        QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=QPoint(round(slider.width() * .8), y))
        assert not slider.isSliderDown()
        assert abs(slider.value() - duration * .8) <= duration * .1
        wait_for(lambda: abs(preview.player.position() - duration * .8) <= max(200, duration * .2))
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_timeline_hover_bubble_and_keyboard_steps(window, mp4):
    """悬停时间气泡跟随取值；方向键按 5 秒步进并驱动播放器定位。"""
    from PySide6.QtCore import Qt

    from codepulse.desktop.workspace.desktop_video import _time

    preview = _open_preview(window, mp4, "keys.mp4")
    try:
        slider = preview.position
        slider._set_hover(True)
        slider._update_bubble(slider.width() // 2)
        assert slider._bubble.isVisible()
        assert slider._bubble.text() == _time(slider.value())
        slider._set_hover(False)
        QTest.keyClick(slider, Qt.Key.Key_Right)
        assert slider.value() == min(5000, slider.maximum())
        wait_for(lambda: abs(preview.player.position() - slider.value()) <= 150)
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_volume_slider_jumps_to_click(window, mp4):
    from PySide6.QtCore import QPoint, Qt

    preview = _open_preview(window, mp4, "volume.mp4")
    try:
        volume = preview.volume
        QTest.mouseClick(volume, Qt.MouseButton.LeftButton, pos=QPoint(round(volume.width() * .85), 10))
        assert abs(preview.audio.volume() - .9) < .1
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_controls_autohide_while_playing_and_stay_when_paused(window, mp4):
    """播放中鼠标静止才隐藏控制条，一动就恢复；暂停时永远可见。"""
    preview = _open_preview(window, mp4, "autohide.mp4")
    try:
        assert preview.controls.isVisible()
        preview.play_button.click()
        wait_for(lambda: preview._playing())
        preview.idle_timer.start(1)   # 模拟 2.5 秒鼠标无操作到期
        wait_for(lambda: not preview.controls.isVisible())
        preview._wake_controls()
        assert preview.controls.isVisible()
        preview.play_button.click()
        wait_for(lambda: preview.player.playbackState() == QMediaPlayer.PlaybackState.PausedState)
        preview.idle_timer.start(1)
        QTest.qWait(350)
        assert preview.controls.isVisible()
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_controls_never_fade_mid_scrub(window, mp4):
    """拖动进度条时按住不动，空闲到期也绝不能淡出——隐藏会吞掉释放事件。"""
    from PySide6.QtCore import QPoint, Qt

    preview = _open_preview(window, mp4, "hold.mp4")
    try:
        preview.play_button.click()
        wait_for(lambda: preview._playing())
        slider = preview.position
        QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=QPoint(slider.width() // 2, slider.height() // 2))
        preview.idle_timer.start(1)   # 拖住不动，模拟空闲到期
        QTest.qWait(350)
        assert preview.controls.isVisible()
        assert preview.controls.graphicsEffect() is None
        QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=QPoint(slider.width() // 2, slider.height() // 2))
        assert not slider.isSliderDown()
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_scrub_state_recovers_from_lost_release(window, mp4, monkeypatch):
    """释放事件被吞后 sliderDown 卡死会让圆点永远不动；靠全局按键状态自愈。"""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QGuiApplication

    preview = _open_preview(window, mp4, "lost.mp4")
    try:
        slider = preview.position
        QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=QPoint(slider.width() // 2, slider.height() // 2))
        assert slider.isSliderDown()
        monkeypatch.setattr(QGuiApplication, "mouseButtons", lambda *a, **k: Qt.MouseButtons())
        preview._position(int(slider.maximum() * .5))
        assert not slider.isSliderDown()
        assert slider.value() == int(slider.maximum() * .5)
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_only_a_playing_video_declares_itself_a_live_surface(window, mp4):
    """播放中的视频要自报"我在动"，主题切换的旧帧遮罩才会给它让开。"""
    from PySide6.QtCore import QPoint, QRect

    from codepulse.desktop.theme.desktop_theme_transition import live_media_rects

    preview = _open_preview(window, mp4, "theme-live.mp4")
    try:
        assert not preview.theme_live_surface(), "暂停的画面不需要挖洞"
        preview.toggle()
        wait_for(lambda: preview.theme_live_surface())
        expected = QRect(preview.mapTo(window, QPoint(0, 0)), preview.size()).intersected(window.rect())
        assert expected in live_media_rects(window)
        preview.toggle()
        wait_for(lambda: not preview.theme_live_surface())
        assert expected not in live_media_rects(window)
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())



def test_video_card_sits_inside_the_same_stage_margin_as_images(window, mp4):
    """视频卡片不再贴住面板边缘：四周留白与图片页（各 24）同一档。

    2026-11-18 用户反馈"紧贴着不是很好看"：旧版把画面宽度钉成整页宽，
    左右直接压到面板边缘，切到图片页（左右各 24）时整块画面会横向跳一下。
    """
    from codepulse.desktop.workspace.desktop_video import STAGE_MARGIN

    preview = _open_preview(window, mp4, "stage-margin.mp4")
    try:
        geo = preview.video.geometry()
        assert geo.left() == STAGE_MARGIN, geo
        assert preview.width() - geo.right() - 1 == STAGE_MARGIN, (preview.width(), geo)
        assert geo.top() >= STAGE_MARGIN and preview.height() - geo.bottom() - 1 >= STAGE_MARGIN
        # 画面等比：宽高比忠实于解码出来的那一帧，不被拉伸。
        image = preview.video.image
        assert abs(geo.width() / geo.height() - image.width() / image.height()) < .01
        # 控制条贴住画面底部、宽度与画面同宽，不会伸到卡片外面。
        assert preview.controls.width() == geo.width()
        assert preview.controls.geometry().bottom() == geo.height() - 1
    finally:
        preview.player.stop()
        preview.player.setSource(QUrl())


def test_video_card_fits_landscape_and_portrait_inside_the_margin(qapp):
    """横屏、竖屏都留在留白之内：竖屏靠高度收窄，不会顶到面板上下边缘。"""
    from PySide6.QtGui import QColor, QImage

    from codepulse.desktop.workspace.desktop_video import STAGE_MARGIN, VideoPreview

    preview = VideoPreview()
    preview.resize(600, 400)
    try:
        for width, height in ((1600, 900), (900, 1600)):
            poster = QImage(width, height, QImage.Format.Format_RGB32)
            poster.fill(QColor(255, 0, 0))
            preview.video.image = poster
            preview._layout_video()
            geo = preview.video.geometry()
            assert geo.left() >= STAGE_MARGIN, (width, height, geo)
            assert preview.width() - geo.right() - 1 >= STAGE_MARGIN, (width, height, geo)
            assert geo.top() >= STAGE_MARGIN, (width, height, geo)
            assert preview.height() - geo.bottom() - 1 >= STAGE_MARGIN, (width, height, geo)
            assert abs(geo.width() / geo.height() - width / height) < .02, (width, height, geo)
    finally:
        preview.close()
        preview.deleteLater()


def test_video_tab_keeps_the_viewer_bar_title_free_and_gives_it_back(window, mp4):
    """视频页不占查看栏左侧；切回文本页要把文件名还回来，而不是留一个「…」。

    标题曾经靠自身宽度算省略：某次量到 0 宽就写成「…」，sizeHint 跟着变窄，
    布局再也不给它空间——文件名从此只剩省略号。
    """
    workspace = window.file_workspace
    video = window.project / 'clip.mp4'
    video.write_bytes(mp4)
    workspace.open_file(video)
    wait_for(lambda: workspace._preview_kind == 'video')
    assert not workspace.viewer_name.isVisible()
    assert workspace.viewer_bar.isVisible()
    assert workspace.more_button.isVisible()
    assert not workspace.metadata.isVisible()

    text = window.project / 'viewer_header_title_check.txt'
    text.write_text('标题', encoding='utf-8')
    workspace.open_file(text)
    wait_for(lambda: workspace._preview_kind == 'text')
    wait_for(lambda: workspace.viewer_name.isVisible())
    name = workspace.viewer_name
    assert name.text() == text.name
    assert name.width() > 40, name.width()
