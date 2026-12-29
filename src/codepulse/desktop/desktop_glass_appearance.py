"""SilverDesktopApp 主题配色、外观偏好恢复与控件样式刷新 Mixin。"""
from __future__ import annotations

from dataclasses import replace
import os

from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from codepulse.desktop.chat.desktop_attachments import FileAttachmentCard
from codepulse.desktop.chat.desktop_model_selection import model_index
from codepulse.desktop.chat.desktop_permissions import desktop_permission_mode, legacy_permission_notice
from codepulse.desktop.settings.desktop_appearance import merge_appearance
from codepulse.desktop.theme import desktop_scaling
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, text_font
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.glass import LiquidButton, LiquidPanel, apply_acrylic
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS as MAX_ITERATIONS


class _GlassAppearanceMixin:
    """封装 SilverDesktopApp 主题切换、动态外观落盘与输入框表面样式同步。"""

    def _restore_preferences(self, changed_fields=None, *, refresh_appearance=True, refresh_ring: bool = True):
        """Apply runtime choices and the latest shared appearance to this window.

        `changed_fields` 是本次真正改动的字段：设置页改成"即改即存"之后，
        每动一下控件都会走到这里；不把字段透传给 `_apply_appearance`，调一次
        玻璃层不透明度也会把每条消息的富文本重排一遍（O(消息数 × 文档长度)）。
        """
        controller = self._appearance_controller
        if controller is not None:
            if refresh_appearance:
                controller.refresh()
            self.preferences = merge_appearance(self.preferences, controller.committed)
        preferences = self.preferences
        # 旧档位（acceptEdits）安全降级到「默认」，但只说一次实话——每次设置
        # 落账都重复一遍就成了噪音。
        stored_mode = preferences.permission_mode
        preferences.permission_mode = desktop_permission_mode(stored_mode)
        notice = legacy_permission_notice(stored_mode)
        if notice and not getattr(self, '_legacy_permission_notice_shown', False):
            self._legacy_permission_notice_shown = True
            # 启动期不往会话里塞消息（会把首页变成"已经开过一段对话"），
            # 走浮动提示 + 状态文本；文案里的「不可用」让它算一条真通知。
            self._set_status(notice, timeout_ms=8000)
        preferences.provider_index = model_index(self.providers, preferences)
        # Restoring selectors must not trigger autosave with a partly restored
        # snapshot, especially while a theme is being previewed.
        with QSignalBlocker(self.provider_menu), QSignalBlocker(self.permission_menu), QSignalBlocker(self.capability_menu):
            if 0 <= preferences.provider_index < self.provider_menu.count():
                self.provider_menu.setCurrentIndex(preferences.provider_index)
            for row in range(self.permission_menu.count()):
                if self.permission_menu.itemData(row) == preferences.permission_mode:
                    self.permission_menu.setCurrentIndex(row)
                    break
            for row in range(self.capability_menu.count()):
                if self.capability_menu.itemData(row) == preferences.capability_mode:
                    self.capability_menu.setCurrentIndex(row)
                    break
        self.provider_index = min(max(preferences.provider_index, 0), max(0, len(self.providers) - 1))
        if self.providers and not preferences.provider_key:
            # Upgrade old index-only profiles once, after controls exist so a
            # write failure can be reported without breaking window startup.
            self._persist_preferences(provider_index=self.provider_index)
        previous_mode = getattr(self, "permission_mode", None)
        self.permission_mode = preferences.permission_mode
        if self.busy and previous_mode != self.permission_mode and hasattr(self, "_sync_running_permission_mode"):
            self._sync_running_permission_mode(self.permission_mode)
        self.capability_mode = preferences.capability_mode
        self._sync_provider_runtime(refresh_ring=refresh_ring)
        self.enabled_tools = set(preferences.enabled_tools)
        self.max_iterations = MAX_ITERATIONS
        self.show_usage = preferences.show_usage
        self.show_elapsed = preferences.show_elapsed
        self.show_thinking = preferences.show_thinking
        self.stream_animation = preferences.stream_animation
        self.expand_activity_details = preferences.expand_activity_details
        self.notify_on_complete = preferences.notify_on_complete
        self.confirm_full_access = preferences.confirm_full_access
        self.prevent_sleep_during_turn = preferences.prevent_sleep_during_turn
        self.reply_review_enabled = preferences.reply_review_enabled
        self.auto_checkpoints_enabled = preferences.auto_checkpoints_enabled
        self.custom_instructions = preferences.custom_instructions
        self._sync_proxy_env(getattr(preferences, "proxy_url", ""))
        from codepulse.permission.os_sandbox import set_os_sandbox_enabled
        from codepulse.compact.manager import set_auto_compact_enabled
        set_os_sandbox_enabled(preferences.os_sandbox_enabled)
        set_auto_compact_enabled(preferences.auto_compact_enabled)
        if getattr(self, "session_controller", None) is not None:
            self.session_controller.auto_checkpoints_enabled = preferences.auto_checkpoints_enabled
        self._sync_sleep_guard()
        if getattr(self, "input", None) is not None:
            self.input.send_shortcut = preferences.send_shortcut
        if getattr(self, "send_button", None) is not None:
            if hasattr(self, "_sync_send_controls"):
                self._sync_send_controls()
            else:
                self.send_button.setToolTip(
                    "发送 · Ctrl+Enter" if preferences.send_shortcut == "ctrl_enter" else "发送 · Enter"
                )
        if getattr(self, "transcript", None) is not None:
            self.transcript.auto_scroll_enabled = preferences.auto_scroll_chat
        from codepulse.desktop.theme.desktop_smooth_scroll import set_smooth_scroll_enabled
        set_smooth_scroll_enabled(getattr(preferences, "smooth_scroll", True))
        appearance = controller.effective if controller is not None else preferences
        workspace = getattr(self, "file_workspace", None)
        if workspace is not None and hasattr(workspace, "sync_code_preferences"):
            workspace.sync_code_preferences(
                font_size=getattr(appearance, "code_font_size", 14),
                word_wrap=getattr(preferences, "code_word_wrap", True),
                terminal_shell=getattr(preferences, "terminal_shell", "auto"),
                terminal_scrollback=getattr(preferences, "terminal_scrollback", 2000),
            )
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell
        theme.set_animation_theme(
            False if visual_shell.is_lightweight_shell(host=self)
            else appearance.wallpaper_effects_enabled
        )
        if refresh_appearance or changed_fields is None or not set(changed_fields).issubset({'theme'}):
            self.apply_theme(appearance.theme)
            self._apply_appearance(appearance, fields=changed_fields)
        else:
            if self._rendered_theme is None:
                self._rendered_theme = theme.current()
                self._rendered_overlay_revision = theme.overlay_revision()
            transcript = self.transcript
            if (self._appearance_preferences is None
                    or (transcript is not None and getattr(transcript, "appearance", None) is None)):
                self._apply_appearance(appearance, fields=None)
        visual_shell.sync_visual_effects(self)
        from codepulse.quota_feature import set_enabled as set_provider_quota_flag
        set_provider_quota_flag(bool(getattr(preferences, "provider_quota_enabled", False)))

    def _sync_proxy_env(self, proxy_url: str):
        """将设置中的网络代理实时同步到进程环境，留空时恢复初始环境变量。"""
        keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        clean = str(proxy_url or "").strip()
        if not hasattr(self, "_initial_proxy_env"):
            if not clean:
                return
            self._initial_proxy_env = {k: os.environ.get(k) for k in keys}
        if not clean:
            for k, orig in self._initial_proxy_env.items():
                if orig is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = orig
            return
        for k in keys:
            os.environ[k] = clean

    def _sync_sleep_guard(self, *, force_release: bool = False):
        """在长任务运行期间按用户偏好阻止系统休眠，结束后立即恢复。"""
        session_runs = getattr(self, "session_runs", None)
        bg_running = bool(
            session_runs is not None
            and any(getattr(r, "running", False) for r in getattr(session_runs, "runs", {}).values())
        )
        active = (
            False
            if force_release
            else (bool(getattr(self, "busy", False)) or bg_running)
            and bool(getattr(self, "prevent_sleep_during_turn", False))
        )
        previous = bool(getattr(self, "_sleep_guard_active", False))
        if active == previous:
            return
        self._sleep_guard_active = active
        if os.name != "nt":
            return
        try:
            import ctypes
            flags = 0x80000000 | (0x00000001 if active else 0)
            ctypes.windll.kernel32.SetThreadExecutionState(flags)
        except (AttributeError, OSError):
            pass

    def _apply_input_palette(self):
        """Keep the placeholder readable in the current theme."""
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        palette = input_box.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("faint"))
        input_box.setPalette(palette)

    def _apply_input_surface_style(self, font_size=None):
        """Apply the user font and semantic colors together so theme refreshes preserve both."""
        input_box = getattr(self, "input", None)
        if input_box is None:
            return
        if font_size is None:
            prefs = self._appearance_preferences
            # 输入框跟随正文字号：主题刷新等无参调用必须回到用户设置的字号，
            # 不能回落固定 BODY_SIZE，否则调过字号后一刷主题就被打回默认。
            font_size = prefs.chat_font_size if prefs is not None else typography.BODY_SIZE
        prefs = self._appearance_preferences
        family = prefs.chat_font_family if prefs is not None else FONT_FAMILY
        theme.style_widget(
            input_box,
            "QPlainTextEdit { background: transparent; border: none; color: @ink;"
            " selection-background-color: @text_selection; selection-color: @text_selection_ink;"
            f" font-family: {typography.font_css(family)};"
            f" font-weight: {typography.font_weight(family)}; font-size: {font_size}px; }}")

    def _style_composer_surface(self):
        """Refresh composer controls and attachments in the current theme."""
        if getattr(self, "composer", None) is None:
            return
        def style(widget, sheet):
            if widget is not None:
                theme.style_widget(widget, sheet)

        if getattr(self, "edit_notice", None) is not None and hasattr(self.edit_notice, "sync_theme"):
            self.edit_notice.sync_theme()
        if getattr(self, "retry_notice", None) is not None and hasattr(self.retry_notice, "sync_theme"):
            self.retry_notice.sync_theme()
        self._apply_input_surface_style()
        style(self.plan_badge,
              "QLabel { color: @warning; background: @warning_soft;"
              " border: none; border-radius: 12px;"
              " padding: 2px 8px 5px 8px; font-size: 12px; }")
        for item in (self.add_button, self.send_button, self.stop_button,
                     self.cancel_edit_button):
            item.setProperty("lightIsland", False)
        self._style_attachment_surface()
        # 上面的 setStyleSheet 会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，
        # 所以占位符要在所有样式表落定之后重写一遍。
        self._apply_input_palette()

    def _style_attachment_surface(self):
        """Keep file and image attachment labels readable across theme changes."""
        if not hasattr(self, "file_chip_buttons"):
            return
        widgets = []
        for chip in self.file_chip_buttons:
            widgets.append(chip)
            widgets.extend(chip.findChildren(QWidget))
        for item in widgets:
            if isinstance(item, (LiquidButton, LiquidPanel)):
                item.setProperty("lightIsland", False)
            elif isinstance(item, QLabel):
                if item.objectName() == "fileAttachmentName":
                    theme.style_widget(
                        item,
                        'QLabel { color: @ink; background: transparent; border: none; padding: 0; margin: 0;'
                        f' font-family: {UI_FONT_STACK_CSS}; font-size: 12px; font-weight: 500; }}',
                    )
                else:
                    theme.style_widget(item, "QLabel { color: @ink; border: none; }")
            elif isinstance(item, FileAttachmentCard):
                item.update()
            elif isinstance(item, QPushButton):
                # 图片芯片的缩略图按钮（自绘图片 + 悬停叉号，底色只当透明图片的衬底）。
                theme.style_widget(item, "border:none; border-radius:9px; background:@field;")

    def _theme_smooth_requested(self):
        """整树重贴是否应切片：切换期标记，或本轮还有自己会动的画面。

        `toggle_theme` 在重贴期间置起 `_theme_smooth_restyle`；系统配色、设置页
        落账这些不经过按钮的路径没有标记，靠 `turn_animating` 兜底——对话进行中
        的流光圆环、顶部忙线同样不能被一次同步重贴堵住。
        """
        from codepulse.desktop.theme.desktop_theme_transition import turn_animating

        return bool(getattr(self, '_theme_smooth_restyle', False)) or turn_animating(self)

    def _begin_pending_theme_reveal(self, name):
        """消费 UI 主题切换标记并在任何重贴之前罩下旧帧遮罩。"""
        from PySide6.QtWidgets import QApplication

        from codepulse.desktop.theme import desktop_theme as theme
        from codepulse.desktop.theme.desktop_theme_transition import begin_theme_reveal

        chosen = theme.resolve(name, app=QApplication.instance())
        unchanged = (chosen == theme.current() and self._rendered_theme == chosen)
        # 只有设置页 UI 发起的换档才配扩散动画（见 commit() 里立的标记）；
        # 系统配色联动、跨窗同步、程序化落账保持安静，测试与自动化不受扰动。
        pending = getattr(self, "_ui_theme_switch_pending", False)
        self._ui_theme_switch_pending = False
        origin = getattr(self, "_ui_theme_switch_origin", None)
        self._ui_theme_switch_origin = None
        return begin_theme_reveal(self, origin=origin) if (pending and not unchanged) else None

    def _apply_theme_with_reveal(self, name):
        """主题变更统一走右上角扩散过渡（与顶栏切换按钮同一条视觉路线）。

        遮罩必须在**任何控件状态改变之前**罩下旧帧：选中态这类小重绘总是先于
        大重贴上屏，不先罩住，重贴卡住的那一秒里屏幕上就是"两张主题卡片同时
        选中"的中间态。`toggle_theme` 的路线已经装了遮罩（`_theme_reveal` 在
        场），这里再装会被 `begin_theme_reveal` 拒掉，两条路自然合流。
        """
        from codepulse.desktop.theme.desktop_theme_transition import complete_theme_reveal

        reveal = self._begin_pending_theme_reveal(name)
        try:
            chosen = self.apply_theme(name)
        except Exception:
            complete_theme_reveal(self, reveal, ok=False)
            raise
        complete_theme_reveal(self, reveal)
        return chosen

    def apply_theme(self, name, *, smooth=None):
        """切换浅色 / 深色：改调色板 → 重算样式表 → 重塞亚克力着色 → 整窗重绘。

        取色不是全局状态就万事大吉：绘制代码每次 paint 都会重新问
        ``theme.color()``，但样式表字符串是"一次性算好塞给 Qt"的，所以必须
        靠 ``style_widget()`` 存下的模板重算一遍，否则滚动条、列表、按钮
        会留在旧档位。返回真正生效的档位（"跟随系统"会被解析成 light / dark）。

        **本窗口档位没变就整体跳过**：主题改变时需要重设本窗口控件树的样式表。
        长会话下实测 **120 条消息 / 1701 个控件 ≈ 280ms**。而设置窗
        每次「保存」都会经 `_restore_preferences` 走到这里——白跑一趟就是一次明显卡顿。
        新控件在构造时就已经按当前档位取过色，跳过不会留下没上色的控件。

        `smooth` 只在屏幕上有东西自己动的时候为真（视频播放 / 网页预览由
        `_theme_smooth_restyle` 标记，见 `toggle_theme`；对话进行中的流光圆环、
        顶部忙线由 `turn_animating` 兜底，见 `turn_animating`）：整树重贴被切成
        ~8ms 的小片并还给事件循环，视频帧和动画定时器因此不会被整队堵在事件
        队列里。后者不依赖标记，是为了让系统配色变化、设置页落账这些不经过
        `toggle_theme` 的路径在同一轮进行中也拿到同样的待遇。
        """
        application = QApplication.instance()
        chosen = theme.resolve(name, app=application)
        if smooth is None:
            smooth = self._theme_smooth_requested()
        if (chosen == theme.current() and self._rendered_theme == chosen
                and getattr(self, '_rendered_overlay_revision', None) == theme.overlay_revision()):
            reference = self.reference_chrome
            if reference and reference.active != theme.is_dark():
                reference.apply()
            return chosen
        if getattr(self, '_applying_theme', False):
            return chosen
        self._applying_theme = True
        theme.set_theme(chosen, app=application)
        # 主题只换颜色、不换字号档：挂起逐控件的字号重算，把一次切换里上万条
        # Polish/StyleChange 的级联收成一次收尾扫描（见 `desktop_scaling.render_for`）。
        # 面板打开时实测 1947ms → 852ms，这是"切主题明显卡一下"的主因。
        scaling = desktop_scaling.controller(application)
        if scaling is not None:
            scaling.hold()
        # 切片阀贯穿整条重贴链：refresh_widgets、composer/图标/transcript 落账/
        # automation/亚克力/scaling 收尾之间的接缝也不许把事件循环堵死。
        slicer = theme.ThemeSlicer(4 if smooth else None)
        try:
            # 揭示圆从右上角（正是右侧面板那一角）张开，所以面板必须**第一个**
            # 换好：反过来时圆已经扫过面板，面板却还是旧色/旧白底，
            # 用户看到的就是"主题还没生效，右侧面板周边先变色了"。
            workspace = self.file_workspace
            if workspace is not None:
                workspace.sync_theme(
                    yield_ms=4 if smooth else None,
                    update_widgets=self._theme_reveal is None,
                )
            slicer.tick()
            theme.refresh_widgets(
                self,
                yield_ms=4 if smooth else None,
                update_widgets=self._theme_reveal is None,
            )
            slicer.tick()
            self._style_composer_surface()
            self._refresh_topbar_icons()
            slicer.tick()
            overview_ctrl = self.overview_controller
            if overview_ctrl is not None:
                # 图标与自绘组件按当前主题色渲染，换主题时整批重绘。
                overview_ctrl.refresh_theme()
            reference = self.reference_chrome
            if reference:
                reference.apply()
            slicer.tick()
            from codepulse.desktop.shell import desktop_visual_shell as visual_shell
            if visual_shell.should_apply_acrylic(self):
                # 亚克力 tint 是塞给 DWM 的一次性值，重绘不会重设它；档位换了要重新塞。
                # 只看"上次申请成功过"这个标志，免得对着本来就没开的窗口白调一次 DWM。
                apply_acrylic(self)
            # 揭示遮罩在场时整窗 update 是白跑：遮罩下的重绘被过滤器吃掉，窗口级
            # 的补画由揭示环逐帧驱动（`ThemeReveal._expose_delta`）。留着这条
            # 整窗 update，每次切片 yield 都会攒出一次全窗壁纸重刷。
            if self._theme_reveal is None:
                self.update()
            # 已渲染的富文本片段带着显式前景色，主题切换必须逐段重上色。
            # `apply_theme` 可能被独立调用（系统配色、外部窗口同步、测试），不能
            # 只依赖 `_on_appearance_changed` 之后那一次 `_apply_appearance`。
            preferences = self._appearance_preferences or self.preferences
            transcript = self.transcript
            # 空会话也要同步外观，首次初始化仍由 _restore_preferences 完整应用。
            if transcript is not None and (transcript.messages or transcript.appearance is not None):
                transcript.apply_appearance(preferences, {"theme"}, smooth=smooth, slicer=slicer)
            slicer.tick()
            automation = self._automation_page
            if automation is not None:
                if automation.isVisible():
                    automation.detail.apply_appearance(preferences, {'theme'}, smooth=smooth)
                else:
                    automation._appearance_pending = True
            palette = getattr(self, "_command_palette", None)
            if palette is not None:
                from shiboken6 import isValid
                if isValid(palette) and hasattr(palette, "apply_theme"):
                    palette.apply_theme()
            # 占位符必须**最后**写：上面任何 setStyleSheet（refresh_widgets、reference
            # 的重磨）都会让 Qt 把 QSS 的 color 顺带写进 PlaceholderText，先写会被冲掉。
            self._apply_input_palette()
        finally:
            self._applying_theme = False
            if scaling is not None:
                # 只补样式表：字号档没变，`_font()` 那 2000+ 次 QFont 复制是白跑。
                scaling.release(self, fonts=False, slicer=slicer)
            slicer.tick()
        self._rendered_theme = chosen
        self._rendered_overlay_revision = theme.overlay_revision()
        if self._theme_reveal is None:
            from codepulse.desktop.theme.desktop_theme_transition import (
                _schedule_pending_theme_drain,
                pending_theme_switch,
            )
            if pending_theme_switch(self) is not None:
                _schedule_pending_theme_drain(self, animate=True)
        return chosen

    def _on_system_scheme_changed(self, *_):
        """系统配色变了：只有「跟随系统」档位才跟着动。

        显式选了浅色 / 深色的用户，意图优先于系统——这正是两个档位存在的意义，
        不能因为系统换了深色就把人硬拽过去。档位没变时 `apply_theme` 自己会短路，
        所以这里不必再比一次解析结果。
        """
        self._appearance_controller.system_changed()

    def _sync_appearance(self, *, force=False):
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.refresh(force=force)

    def _on_appearance_changed(self, appearance):
        controller = self._appearance_controller
        self.preferences = merge_appearance(self.preferences, controller.committed)
        self._appearance_preview = controller.preview_preferences
        self._appearance_preferences = replace(
            appearance,
            show_elapsed=self.show_elapsed,
            show_usage=self.show_usage,
            show_thinking=self.show_thinking,
            stream_animation=getattr(self, 'stream_animation', True),
        )
        if getattr(controller, "_forcing", False):
            self._rendered_theme = None
        from codepulse.desktop.theme.desktop_theme_transition import complete_theme_reveal
        reveal = self._begin_pending_theme_reveal(appearance.theme)
        existing_reveal = getattr(self, "_theme_reveal", None)
        if (
            reveal is None
            and existing_reveal is not None
            and getattr(existing_reveal, "_started", False)
            and theme.resolve(appearance.theme, app=QApplication.instance()) != theme.current()
        ):
            # 外部同步或系统深浅色切换在旧扩散动画进行中改变实际明暗时，先收掉旧遮罩，
            # 避免旧遮罩继续展示过时的 target_snapshot 并在收尾瞬间硬跳。
            existing_reveal.finish(drain_pending=False)
        try:
            self.apply_theme(appearance.theme)
            fields = controller.preview_fields
            # apply_theme 已经用本次新建的外观快照更新过消息时，不再重复刷新
            # 消息、输入框、工作区和自动化页。同时改字号时仍走正常路径。
            if fields == {"theme"} and self.transcript.appearance is self._appearance_preferences:
                fields = frozenset()
            self._apply_appearance(appearance, fields=fields, live=controller.live_preview)
            # 拖动中的中间态不必再核一遍壁纸：它读 QSettings，还会对壁纸文件做一次
            # stat——外观调节期间壁纸不可能被别的窗口换掉，逐帧核纯属白读。
            if not controller.live_preview:
                from codepulse.desktop.theme.desktop_background_state import apply_saved_background
                apply_saved_background(self)
        except Exception:
            complete_theme_reveal(self, reveal, ok=False)
            raise
        # 等主窗样式、消息区与壁纸全部落定后再抓新帧并开启同步等待，再紧接着向 Web 设置页推送：
        # 避免 _apply_appearance 耗时白白吃掉主窗等待超时导致主窗抢跑。
        complete_theme_reveal(self, reveal)
        builder = self._settings_builder
        sync = getattr(builder, "sync_saved_appearance", None)
        if callable(sync):
            sync(controller.committed)

    def _preview_appearance(self, preferences, changed_fields=None, *, live=False):
        """Keep the settings draft separate from committed preferences.

        `live=True` 是"用户正按着滑动条 / 步进按钮"的中间态。窗口据此走轻量档：
        只做看得见的那部分（面板重绘、气泡、滚动条），把对话区那棵长文本树留到
        松手后的一次完整落账——拖动时设置页正盖在它上面，重排它纯属白烧帧。
        """
        self._appearance_controller.preview(self, preferences, changed_fields, live=live)

    def _apply_appearance(self, preferences, fields=None, *, live=False):
        """把一份外观落到窗口上。

        `fields` 是"本次真正改动的字段"（`None` = 整份重来，空集 = 这次没变）。以前不管
        改哪一项都走完整路径，于是**拖玻璃不透明度**也会把每条消息的富文本重排一遍
        ——这才是滑动卡顿的根。现在只有字体类改动才碰文本，其余各走各的便宜分支。
        """
        # 传进来的多半是 `controller.effective`——一份只由 `APPEARANCE_FIELDS` 拼出来
        # 的"外观快照"。`show_elapsed` / `show_usage` / `show_thinking` 属于"怎么显示"
        # 而非"长什么样"，不在 `APPEARANCE_FIELDS` 里，快照里带的是控制器**构造时**的
        # 旧值（`refresh()` 也从不刷新它们）。消息只在 `ChatMessage.apply_appearance`
        # 里读 `show_elapsed`，不把窗口自己的真实值盖回去，"关掉显示耗时"就永远落不到
        # 任何一条消息上——这正是 `test_ui_audit_fixes` 里那条用例在断的东西。
        preferences = replace(preferences, show_elapsed=self.show_elapsed,
                              show_usage=self.show_usage,
                              show_thinking=self.show_thinking,
                              # `stream_animation` 同样不在 APPEARANCE_FIELDS 里：
                              # 外观快照带的是控制器构造时的旧值，不盖回去的话
                              # "关掉流式动效"永远落不到流式渲染上。
                              stream_animation=getattr(self, 'stream_animation', True))
        self._appearance_preferences = replace(preferences)
        # 只有 `None` 才等于"整份外观重来"。空集是明确的"这次一个外观字段都没变"
        # ——`controller.preview_fields` 现在按上一次通知求差，落盘和关页都会走到
        # 这里；把空集当完整路径，等于每次关设置页都把所有消息重排一遍。
        if fields is not None and not fields:
            return
        full = fields is None or "theme" in fields
        fonts_changed = fields is None or bool(fields & {"chat_font_size", "chat_font_family"})
        if fonts_changed or "ui_font_size" in fields:
            from codepulse.desktop.theme.desktop_scaling import apply_font_size
            apply_font_size(self, preferences.ui_font_size or preferences.chat_font_size)
        if fonts_changed:
            self.file_workspace.sync_reading_preferences(preferences.chat_font_size, preferences.chat_font_family)
        # 容器部分（滚动条、边距）永远当场生效；逐条重排消息由 `live` 决定。
        # smooth 与 apply_theme 同一份判断：对话进行中时逐条重贴也切片，别把
        # 圆环/忙线堵在事件队列里。
        self.transcript.apply_appearance(
            self._appearance_preferences, None if full else fields,
            live=live, smooth=self._theme_smooth_requested())
        if full or 'scrollbar_width' in fields:
            self.file_workspace.sync_scrollbars(preferences.scrollbar_width)
            self._sync_transcript_right_chrome()
        if (full or 'code_font_size' in fields) and hasattr(self.file_workspace, "sync_code_preferences"):
            self.file_workspace.sync_code_preferences(font_size=getattr(preferences, "code_font_size", 14))
        automation = self._automation_page
        if automation is not None:
            if automation.isVisible():
                automation.detail.apply_appearance(
                    self._appearance_preferences, None if full else fields, live=live)
            else:
                automation._appearance_pending = True
        # 拖动中的中间态若输入框不可见（设置页嵌在 main_stack 里就是这种情况），
        # 就不必为它重贴一次样式表——setStyleSheet 会触发整棵子树的样式重抛光。
        if (fonts_changed or full) and not (live and not self.input.isVisible()):
            if fonts_changed:
                self.input.setProperty("codepulseAbsoluteTypography", True)
                font = text_font(preferences.chat_font_size, family=preferences.chat_font_family, scaled=False)
                self.input.setFont(font)
            # 字号和白卡墨色必须同一条 setStyleSheet 路径（见 _apply_input_surface_style）。
            self._apply_input_surface_style(preferences.chat_font_size)
            if fonts_changed:
                # 字号变了行高就变了，单行基准高度和最大行数都要重新折算。
                self.input.sync_height()
        if self._theme_reveal is None:
            self.main_panel.update()
            self.stage.update()
            self.file_workspace.update()

