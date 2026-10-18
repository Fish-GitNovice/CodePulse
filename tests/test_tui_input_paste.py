"""终端输入框的粘贴能力：Ctrl+A 全选，Ctrl+P / /paste 粘贴图片（只插路径）。

背景：终端把 Ctrl+V 留给自己，而且只送**文本**——剪贴板里只有位图时按下去没有
任何事件进到应用里（不是 CodePulse 丢事件）。图片粘贴因此走应用自己的通道
（Ctrl+P / `/paste`），输入框里只留图片文件路径，图片本体交给 `read_image` 工具。
本文件把这几个入口都钉住：全选、图片落盘、命令入口、粘贴事件里的路径归一化。
"""

import asyncio
from pathlib import Path

from textual import events

from codepulse.config import ProviderConfig
from codepulse.tool import new_default_registry
from codepulse.tui import app as app_module
from codepulse.tui import clipboard_image
from codepulse.tui.app import CodePulseApp, InputArea

from tui_wait import settle

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00"
    b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakeProvider:
    def __init__(self, config):
        self.name = config.name
        self.model = config.model
        self.context_window = 10_000


def _providers():
    return [ProviderConfig("one", "openai", "unused", "model-a")]


def make_app(monkeypatch, tmp_path):
    monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
    # 剪贴板属于真实系统状态：测试里一律换成固定值，机器上刚截的图不能影响断言。
    monkeypatch.setattr(app_module, "clipboard_text_available", lambda: None)
    app = CodePulseApp(
        _providers(),
        registry=new_default_registry(tmp_path),
        preferences_path=str(tmp_path / "settings.yaml"),
    )
    app.cwd = str(tmp_path)
    return app


def _stored_image(tmp_path) -> Path:
    target = clipboard_image.attachments_dir(tmp_path) / "pasted-20261017-120000.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(PNG)
    return target


def test_ctrl_a_selects_the_whole_draft(monkeypatch, tmp_path):
    """Ctrl+A 是文本框语义的「全选」，不是 TextArea 默认的「光标到行首」。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        long_text = "粘贴进来的一长段文本，假装它很长。" * 200
        async with app.run_test(size=(100, 30)) as pilot:
            area = app.query_one("#input", InputArea)
            area.load_text(long_text)
            await pilot.pause()
            await pilot.press("ctrl+a")
            await pilot.pause()
            assert area.selected_text == long_text
            # 全选后直接打字：整段被替换——长文本"推倒重来"的真实用法。
            await pilot.press("x")
            await pilot.pause()
            assert area.text == "x"

    asyncio.run(check())


def test_ctrl_p_stores_the_clipboard_image_and_inserts_its_path(monkeypatch, tmp_path):
    """Ctrl+P：图片落进 .codepulse/attachments，输入框里只多一行路径。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        stored = _stored_image(tmp_path)
        directories: list[Path] = []
        monkeypatch.setattr(
            app_module, "store_pasted_image", lambda directory: directories.append(directory) or stored
        )
        async with app.run_test(size=(100, 30)) as pilot:
            area = app.query_one("#input", InputArea)
            await pilot.press("ctrl+p")
            await pilot.pause()
            expected = str(Path(".codepulse") / "attachments" / stored.name)
            assert area.text == expected + " "
            assert directories == [clipboard_image.attachments_dir(tmp_path)]
            # 不能再掀开 Textual 自带的命令面板：它曾是 Ctrl+P 的 priority 绑定，
            # 抢在输入框前面把图片粘贴整个吃掉（见 CodePulseApp.ENABLE_COMMAND_PALETTE）。
            assert len(app.screen_stack) == 1
            assert await settle(pilot, lambda: "read_image" in app.export_screenshot())
            # 图片本体不进转录，也不进对话历史：粘贴只是把一个路径放进草稿。
            assert not app.conversation.history

    asyncio.run(check())


def test_paste_command_inserts_path_and_reports_an_empty_clipboard(monkeypatch, tmp_path):
    """/paste 与 Ctrl+P 同一实现；剪贴板里没有图片时明说，不静默。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        stored = _stored_image(tmp_path)
        answer = {"value": stored}
        monkeypatch.setattr(app_module, "store_pasted_image", lambda directory: answer["value"])
        async with app.run_test(size=(100, 30)) as pilot:
            area = app.query_one("#input", InputArea)
            area.load_text("/paste")
            await pilot.pause()
            await pilot.press("enter")
            assert await settle(pilot, lambda: area.text.strip() == str(Path(".codepulse") / "attachments" / stored.name))

            area.load_text("/paste")
            await pilot.pause()
            answer["value"] = None
            await pilot.press("enter")
            assert await settle(pilot, lambda: "剪贴板里没有图片" in app.export_screenshot())
            assert area.text == ""

    asyncio.run(check())


def test_pasted_image_path_is_cleaned_and_other_text_untouched(monkeypatch, tmp_path):
    """粘贴事件里正好是图片文件路径时收敛成干净地址；普通文本一个字符都不改。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        image = tmp_path / "截图 1.png"
        image.write_bytes(PNG)
        async with app.run_test(size=(100, 30)) as pilot:
            area = app.query_one("#input", InputArea)
            # Windows Terminal 把"复制的文件"当带引号的绝对路径送进来（拖拽同路）。
            app.post_message(events.Paste(f'"{image}"'))
            await pilot.pause()
            assert area.text == "截图 1.png"

            area.clear()
            await pilot.pause()
            app.post_message(events.Paste("第一行\n第二行，多行文本保持原样"))
            await pilot.pause()
            assert area.text == "第一行\n第二行，多行文本保持原样"

    asyncio.run(check())


def test_ctrl_v_keeps_text_paste_when_the_clipboard_has_text(monkeypatch, tmp_path):
    """剪贴板里同时有文本和图片时以文本为准：Ctrl+V 不能把整段文字换成路径。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "clipboard_text_available", lambda: True)

        def unexpected(directory):
            raise AssertionError("剪贴板里有文本时不该走图片粘贴")

        monkeypatch.setattr(app_module, "store_pasted_image", unexpected)
        async with app.run_test(size=(100, 30)) as pilot:
            area = app.query_one("#input", InputArea)
            await pilot.press("ctrl+v")
            await pilot.pause()
            assert area.text == ""

    asyncio.run(check())


def test_the_input_bar_border_stays_plain(monkeypatch, tmp_path):
    """输入框描边不挂任何提示（剪贴板有没有图片都一样）：长驻的 Ctrl+P 提示已移除。"""

    async def check():
        app = make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            bar = app.query_one("#inputbar")
            assert not str(bar.border_title or "")

    asyncio.run(check())


def test_store_pasted_image_prefers_copied_files_and_encodes_bitmaps(monkeypatch, tmp_path):
    """复制的文件直接用原文件；位图压到长边 2048 再存 PNG。"""
    from PIL import Image

    original = tmp_path / "screen.png"
    original.write_bytes(PNG)
    monkeypatch.setattr(clipboard_image, "clipboard_image_files", lambda: [original])
    assert clipboard_image.store_pasted_image(tmp_path / "attachments") == original

    monkeypatch.setattr(clipboard_image, "clipboard_image_files", lambda: [])
    monkeypatch.setattr(
        clipboard_image, "_clipboard_bitmap", lambda: Image.new("RGB", (4000, 3000), "red")
    )
    directory = tmp_path / "attachments"
    saved = clipboard_image.store_pasted_image(directory)
    assert saved.parent == directory and saved.suffix == ".png"
    with Image.open(saved) as picture:
        assert max(picture.size) == clipboard_image.MAX_EDGE

    # 4000 万像素上限之外的位图直接拒绝，不落半个文件。
    oversized = Image.new("RGB", (7000, 7000), "blue")
    monkeypatch.setattr(clipboard_image, "_clipboard_bitmap", lambda: oversized)
    try:
        clipboard_image.store_pasted_image(directory)
    except clipboard_image.ClipboardImageError:
        pass
    else:
        raise AssertionError("超大位图应该报 ClipboardImageError")
