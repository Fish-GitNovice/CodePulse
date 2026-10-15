"""桌面端「界面功能是否真的接上了」的守卫测试。

背景：审计（`docs/ui-component-audit.md`）发现过一类缺陷——控件被建出来、也画在界面上，
但**没接任何处理器**（`nav_chat` 等五个按钮建好即 `hide()`，`send_hint` 永久不可见）。
静态读代码容易漏，所以这里改成**运行时**核对：造一个真实窗口，枚举所有可交互控件，
逐个数它挂了多少个信号处理器。

口径：
- 「可交互控件」= QAbstractButton / QComboBox / QLineEdit / QAbstractSlider / QAbstractSpinBox。
- 「有处理器」= 这些控件的任一交互信号上 `receivers()` > 0。
- **例外**：设置窗用的是「确定时统一收集」（`SettingsDialog._collect`）——里面的
  下拉/勾选/数字框不单独 connect，而是关闭时一次性读值。这是合法设计，白名单见
  `READ_ON_COLLECT`，并单独断言白名单本身没变质（`_collect` 真的读了它们）。
"""
import pytest
from PySide6.QtCore import QEvent, QSettings
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLineEdit,
    QWidget,
)

from codepulse import desktop_glass

# PySide6 的 receivers() 要的是 "2信号(参数类型)" 这种字符串签名。
SIGNALS = [
    (QAbstractButton, ["2clicked()", "2toggled(bool)", "2pressed()", "2released()"]),
    (QComboBox, ["2currentIndexChanged(int)", "2currentTextChanged(QString)",
                 "2activated(int)", "2textActivated(QString)"]),
    (QLineEdit, ["2textChanged(QString)", "2textEdited(QString)",
                 "2returnPressed()", "2editingFinished()"]),
    (QAbstractSlider, ["2valueChanged(int)", "2sliderMoved(int)", "2sliderReleased()"]),
    (QAbstractSpinBox, ["2valueChanged(int)", "2valueChanged(double)",
                        "2editingFinished()"]),
]
INTERACTIVE = tuple(cls for cls, _ in SIGNALS)

# 设置窗里「确定时统一收集」的控件：不单独 connect，由 _collect 读值。
# 注意 `settingsProvider` **不在这里**——「模型」页要拿它的选择实时更新列表里的
# 「使用中」标记，所以它是有处理器的（刻意的例外，见 desktop_models.ModelsPage.build）。
READ_ON_COLLECT = {
    "settingsPermission", "settingsMaxIterations",
    "settingsUsage", "settingsElapsed", "settingsThinking",
    "settingsTool_read_file", "settingsTool_read_image", "settingsTool_write_file",
    "settingsTool_edit_file", "settingsTool_bash", "settingsTool_glob",
    "settingsTool_grep",
}


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    from types import SimpleNamespace

    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def handler_count(widget):
    """这个控件挂了多少个交互信号处理器。"""
    total = 0
    for cls, signatures in SIGNALS:
        if isinstance(widget, cls):
            for signature in signatures:
                try:
                    total += widget.receivers(signature)
                except Exception:  # 某些子类没有该信号
                    pass
    return total


def interactive_widgets(root):
    return [w for w in root.findChildren(QWidget) if isinstance(w, INTERACTIVE)]


def unconnected(root, *, ignore_names=frozenset()):
    return [
        w for w in interactive_widgets(root)
        if handler_count(w) == 0 and w.objectName() not in ignore_names
    ]


def describe(widget):
    if isinstance(widget, QAbstractButton):
        return widget.text().strip() or widget.objectName()
    if isinstance(widget, QComboBox):
        return f"{widget.objectName()} ({widget.currentText()})"
    if isinstance(widget, QLineEdit):
        return widget.placeholderText()
    return widget.objectName() or type(widget).__name__


def test_every_interactive_widget_in_the_main_window_has_a_handler(window):
    """主窗口里不该有"画得出来、点了没反应"的控件。"""
    widgets = interactive_widgets(window)
    assert len(widgets) > 50, "窗口里的可交互控件太少了，说明枚举口径错了"
    orphans = unconnected(window)
    assert not orphans, "以下控件没有任何信号处理器（疑似死代码）：\n  " + "\n  ".join(
        f"{type(w).__name__} {describe(w)!r} ({w.objectName()!r})" for w in orphans
    )


def test_the_dock_pages_add_no_unconnected_widgets(window, qapp):
    """打开 dock（文件/任务/…）后依然不该冒出无处理器控件。"""
    window._toggle_files()
    qapp.processEvents()
    orphans = unconnected(window)
    assert not orphans, [f"{type(w).__name__} {describe(w)!r}" for w in orphans]


def test_the_message_area_widgets_are_all_wired(window, qapp):
    """消息区的悬停操作 / 代码复制 / 过程折叠 / 变更卡按钮都得接上。"""
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolUseBlock

    conv = Conversation()
    conv.add_user("帮我查资料并改文件")
    conv.add_assistant("先查询天气",
                       tool_uses=[ToolUseBlock("weather", "mcp__weather__get_weather", {"city": "玉林"})])
    conv.add_tool_result("weather", '{"天气":"晴"}')
    conv.add_assistant("这是最终答复。\n\n```python\nprint('hi')\n```")
    window.conversation = conv
    window._render_conversation()
    qapp.processEvents()

    message = window.transcript.messages[-1]
    message.add_change_summary([("a.py", 3, 1), ("b.py", 0, 4)])
    qapp.processEvents()

    before = len(interactive_widgets(window))
    orphans = unconnected(window)
    assert not orphans, [f"{type(w).__name__} {describe(w)!r}" for w in orphans]
    assert before > 50


def test_the_settings_dialog_unconnected_controls_are_exactly_read_on_collect(window, qapp):
    """设置窗允许"确定时统一收集"，但白名单必须是精确的——多一个都算漏接。"""
    window._open_settings_now()
    qapp.processEvents()

    orphans = unconnected(window)
    names = {w.objectName() for w in orphans}
    assert names == READ_ON_COLLECT, (
        f"设置窗里未接信号且不在白名单的控件：{names - READ_ON_COLLECT}；"
        f"白名单里已不存在（说明白名单过期）：{READ_ON_COLLECT - names}"
    )

    # 白名单不是免死金牌：确认 _collect 真的会读它们。
    collected = window._settings_builder._collect()
    assert collected is not None
    assert isinstance(collected.show_usage, bool)
    assert isinstance(collected.show_elapsed, bool)
    assert isinstance(collected.max_iterations, int)
    assert collected.permission_mode
