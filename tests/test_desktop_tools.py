"""内置工具名单的唯一来源（P2-16）。

以前 `desktop.py` / `desktop_panels.py` / `desktop_chat.py` 各维护一份名单，
加一个工具要改三处。tkinter 层删除后剩两个消费方，这里锁住"同源"这件事本身。
"""

from codepulse import desktop_tools


def test_builtin_tools_match_the_tool_registry():
    """名单必须和工具层真正注册的内置工具一致，否则设置里勾不上。"""
    from codepulse.tool import new_default_registry

    registry = new_default_registry(".")
    for name in desktop_tools.BUILTIN_TOOLS:
        assert registry.get(name) is not None, name


ENGLISH_DISPLAY_TOOLS = {"read", "write", "edit", "run", "find", "search"}


def test_builtin_labels_follow_the_naming_policy():
    """六个基础工具显示短英文名本身（与终端同口径）；其余工具给中文动作名。"""
    for name in desktop_tools.BUILTIN_TOOLS:
        label, kind = desktop_tools.tool_display(name)
        assert label and kind, name
        if name in ENGLISH_DISPLAY_TOOLS:
            assert label == name, name          # 显示的就是英文工具名
        else:
            assert label != name, name          # 有中文名，不是回落到原名


def test_unknown_tools_fall_back_to_their_own_name():
    assert desktop_tools.tool_display("mcp__weather__forecast") == (
        "mcp__weather__forecast", desktop_tools.UNKNOWN_TOOL,
    )
    assert desktop_tools.tool_label("nope") == "nope"


def test_every_ui_module_shares_one_source():
    """界面各层都从 desktop_tools 取名单，不再各留一份副本。"""
    from codepulse import desktop_chat, desktop_loop, desktop_panels

    assert desktop_loop.BUILTIN_TOOLS is desktop_tools.BUILTIN_TOOLS
    assert desktop_panels.BUILTIN_TOOLS is desktop_tools.BUILTIN_TOOLS
    assert desktop_panels.tool_label is desktop_tools.tool_label
    assert desktop_chat.tool_display is desktop_tools.tool_display
