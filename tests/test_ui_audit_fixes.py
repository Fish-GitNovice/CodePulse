"""UI 组件审计（docs/ui-component-audit.md）里那批缺口的回归守卫。

每条用例对应审计报告里的一处缺陷或一组死代码，目的都是**把"修好了"钉住**：
- 悬空引用（点了抛 AttributeError）
- 设置项收了值却不生效
- 状态写进去但界面不反映
- 已删除的死代码别被悄悄加回来
"""
from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass, desktop_theme as theme
from codepulse.conversation import Conversation
from codepulse.llm import ToolUseBlock
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model"),
                 SimpleNamespace(name="other", model="other-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    QTest.qWait(80)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


# ── 缺陷 1：「此计算机」按钮绑的是不存在的方法 ────────────────────

def test_the_computer_button_reveals_a_folder_instead_of_raising(window, monkeypatch):
    """composer 上方的「此计算机」原来绑 `w.reveal`——全项目没有这个方法。

    按钮本身已被项目右键菜单的「在资源管理器中打开」（`desktop_project_menu`）
    取代，但它背后的 `_reveal_folder` 仍是同一个入口，继续在这里守行为：
    打开资源管理器 + 状态栏反馈；目录不存在时给一条状态而不是抛异常。
    """
    opened = []
    monkeypatch.setattr(desktop_glass.QDesktopServices, "openUrl",
                        staticmethod(lambda url: opened.append(url.toLocalFile())))
    assert hasattr(window, "_reveal_folder"), "「在资源管理器中打开」依赖的 _reveal_folder 不见了"
    assert not hasattr(window, "reveal"), "别再用不存在的 w.reveal"

    window._reveal_folder(window.selected_project or window._general_project.parent.parent)
    from pathlib import Path
    assert opened, "调用 _reveal_folder 什么都没打开"
    assert "已在文件管理器中打开" in window.status.text()

    # 目录不存在时给一条状态，而不是抛异常或静默。
    window._reveal_folder(window.project / "不存在的目录")
    assert "目录不存在" in window.status.text()


# ── 缺陷 2：深色档侧栏「更多」引用了已删除的 _copy_last_reply ──────

def test_the_dark_chrome_sidebar_blocks_are_gone(window):
    """`ReferenceChrome` 里那四块不可达的侧栏控件（连同只挂在它们上面的方法）已删除。

    它们被 `SidebarNavigation` 无条件隐藏，而后者覆盖了同样的需求。删除之后
    `_copy_last_reply` 那个悬空引用（构造菜单时立刻抛 AttributeError）也一并消失。
    """
    reference = window.reference_chrome
    for name in ("nav", "filters", "grouping", "pins", "need_count", "tabs",
                 "group_button", "delete_button", "by_project", "only_pinned", "filter"):
        assert not hasattr(reference, name), f"深色档的 {name} 又被加回来了"
    for name in ("more", "set_filter", "toggle_grouping", "toggle_pinned",
                 "delete_current", "project_menu", "accepts", "decorate",
                 "is_pinned", "toggle_pin",
                 # 2026-10-19：与顶栏状态胶囊重复的执行条整条删除。
                 "execution", "execution_text"):
        assert not hasattr(reference, name), f"{name} 只挂在已删除的控件上，不该留着"
    assert not hasattr(window, "_copy_last_reply")
    # 顶栏的「■ 停止」已按用户要求去掉（停止入口只剩输入栏那一枚）。
    assert not hasattr(reference, "stop"), "顶栏的停止按钮又被加回来了"
    # 顶栏右侧的「分享会话 / Spark / ⋯」与面包屑末尾的「●」同样删除：它们一直
    # 被无条件隐藏，动作在侧栏 ⋯ / 会话右键菜单 / 输入栏下拉里。项目面包屑本体
    # 也按用户要求删除（空间切换在侧栏空间树 / Ctrl+Alt+Shift+O）。
    for name in ("share_button", "spark_badge", "more_button", "crumb_dot", "crumb_project"):
        assert not hasattr(window, name), f"顶栏的 {name} 是死件，别再加回来"
    # 顶栏的状态胶囊（“就绪 / 运行中”）也按用户要求删除，只保留文件工作区入口。
    assert not hasattr(reference, "state"), "顶栏状态胶囊又被加回来了"


# ── 死代码：nav_* / send_hint / _show_chat_nav ──────────────────

def test_the_dead_sidebar_nav_buttons_and_send_hint_stay_deleted(window):
    """这排导航按钮建好即 `hide()`、之后永不显示；`send_hint` 同理。"""
    for name in ("nav_chat", "nav_files", "nav_goal", "nav_plan", "nav_feedback", "send_hint"):
        assert not hasattr(window, name), f"{name} 是死代码，别再加回来"
    assert not hasattr(window, "_show_chat_nav")

    # 计划模式入口仍然可达。
    window._toggle_plan_mode()
    assert window.plan_mode
    assert not window.permission_menu.isEnabled()
    # 计划模式要有可见的标识：徽标的显隐由 `_layout_stage` 按宽度决定，
    # 先把窗口摆到足够宽再断言。
    window.resize(1400, 900)
    QApplication.processEvents()
    window._layout_stage()
    assert window.plan_badge.isVisible(), "计划模式开着却没有可见的徽标"


def test_the_sidebar_menu_keeps_the_current_session_actions(window):
    """删掉深色档 `more()` 之后，会话级动作必须仍在侧栏 ⋯ 里。

    深色档顶栏的「分享会话 / ⋯」都被隐藏，侧栏 ⋯ 与会话右键菜单是重命名 / 导出 /
    删除唯一还看得见的入口。
    """
    window.sidebar_navigation.open_menu()
    rows = [row.text() for row in window._topbar_popup.rows]
    window._topbar_popup.close()
    for label in ("重命名会话", "导出会话", "删除会话", "设置"):
        assert label in rows, f"侧栏 ⋯ 里缺了「{label}」：{rows}"
    assert "项目文件" not in rows
    assert "任务记录" not in rows


# ── 缺陷 4：设置「显示用量」不生效 ─────────────────────────────

def test_the_context_bubble_respects_the_show_usage_setting(window):
    window.context_window = 200_000
    window.conversation.add_user("你好" * 60)
    ring = window.context_ring

    window.show_usage = True
    ring.show_popup()
    rich = ring.popup.usage.text()
    ring.hide_popup()
    assert "/ 200.0K 上下文已使用" in rich, f"开着「显示用量」却没有具体 token 数：{rich}"

    window.show_usage = False
    ring.show_popup()
    lean = ring.popup.usage.text()
    ring.hide_popup()
    assert lean.endswith("上下文已使用"), lean
    assert "200.0K" not in lean and "/" not in lean, f"关掉「显示用量」还剩着 token 数：{lean}"
    assert "\n" not in lean, "气泡必须还是一行"


# ── 缺陷 5：设置「显示耗时」不生效 ─────────────────────────────

def test_the_activity_summary_respects_the_show_elapsed_setting(window):
    window.conversation.add_user("检查这个文件")
    window.conversation.add_assistant("先读取", tool_uses=[ToolUseBlock("read", "read_file", {"path": "README.md"})])
    window.conversation.add_tool_result("read", "已读取")
    window.conversation.add_assistant("看完了。")
    window._render_conversation()
    window._set_chat_mode(True)
    QApplication.processEvents()

    activity = window.transcript.messages[-1].activity
    assert activity is not None
    # 摘要 = 结果词 + 用时；用时只有跑满 1 秒才显示，刚渲染完只有结果词。
    assert activity.summary_toggle.text().startswith("已完成"), activity.summary_toggle.text()
    assert "1次操作" in activity.summary_toggle.toolTip()

    # 给一个"跑了一会儿"的状态（tick 会用 elapsed 刷新摘要），确认开着开关时显示用时。
    activity.elapsed = 5
    activity.tick()
    QApplication.processEvents()
    assert "用时 5秒" in activity.summary_toggle.text(), activity.summary_toggle.text()

    window.preferences = replace(window.preferences, show_elapsed=False)
    window._restore_preferences()
    QApplication.processEvents()

    text = activity.summary_toggle.text()
    assert text == "已完成", f"关掉「显示耗时」还在显示用时：{text}"
    assert text.startswith("已完成") and text.strip(), "关掉耗时后结果词和展开入口不能一起丢"
    # 展开过程区的入口必须留着，否则这一轮的工具记录就点不开了。
    activity.summary_toggle.click()
    activity.activities_toggle.click()
    assert activity.process_content.isVisible()


# ── 缺陷 3：深色档置顶点了不生效 ──────────────────────────────

def test_pinning_a_session_moves_it_to_the_front(window):
    """置顶状态原来只写进 QSettings，没有任何地方读它——列表顺序纹丝不动。"""
    older, newer = Conversation(), Conversation()
    older.add_user("旧会话")
    newer.add_user("新会话")
    save_session(str(window.project), "pin-older", older)
    save_session(str(window.project), "pin-newer", newer)
    window.project_registry.visit_session(window.project, "pin-older")
    window.project_registry.visit_session(window.project, "pin-newer")
    window._refresh_sessions()

    def order():
        return [window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(window.sessions_box.count())]

    assert order()[:2] == ["pin-newer", "pin-older"], f"默认按最近打开排：{order()}"

    window.sidebar_navigation.toggle_pin("pin-older", window.project)
    assert order()[0] == "pin-older", f"置顶后应排到最前：{order()}"
    assert "已置顶" in window.status.text()

    window.sidebar_navigation.toggle_pin("pin-older", window.project)
    assert order()[:2] == ["pin-newer", "pin-older"], f"取消置顶后应回到原序：{order()}"


def test_the_session_menu_offers_pinning_in_both_themes(window, tmp_path):
    """置顶原来只在深色档注入。现在两种主题都能用。"""
    other = Conversation()
    other.add_user("问题")
    save_session(str(window.project), "pin-me", other)
    window._refresh_sessions()

    for scheme in (theme.LIGHT, theme.DARK):
        window.apply_theme(scheme)
        QApplication.processEvents()
        item = next(window.sessions_box.item(i) for i in range(window.sessions_box.count())
                    if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == "pin-me")
        window._show_session_menu(window.sessions_box.visualItemRect(item).center())
        labels = [row.text() for row in window._session_menu.rows]
        window._session_menu.close()
        assert labels[0] in {"置顶", "取消置顶"}, f"{scheme} 档的会话菜单没有置顶：{labels}"
    window.apply_theme(theme.LIGHT)
