"""Small, non-secret user preferences stored separately from provider credentials."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading

import yaml
from .font_catalog import CHAT_FONT_BOUNDS, CHAT_FONT_CHOICES, LEGACY_FONT_FAMILY, UI_SIZE
from .runtime_policy import AUTO_EXPAND_ARTIFACTS, MAX_AGENT_ITERATIONS
# 老配置里存的是改名前（read_file / bash / glob…）的工具名，读回来先映射，
# 否则会被下面的"未知工具"过滤全部丢掉——用户看到的是一夜之间所有工具被关掉。
from .toolnames import LEGACY_TOOL_NAMES
from .tool_catalog import BUILTIN_TOOLS
from .git_specs import GIT_TOOL_NAMES


@dataclass
class Preferences:
    provider_index: int = 0
    # Desktop restores by identity; the index remains for older/TUI clients.
    provider_key: str = ""
    provider_source: str = ""
    show_usage: bool = True
    theme: str = "light"
    # Runtime compatibility fields; not user settings and never persisted.
    max_iterations: int = MAX_AGENT_ITERATIONS
    show_elapsed: bool = True
    show_thinking: bool = True
    # 流式动画：关掉后模型输出"收到即显示"，不做打字机逐字揭示。
    stream_animation: bool = True
    # 启动动画：关掉后启动时用极简启动卡，不播全屏品牌短片（desktop_boot_animation）。
    startup_animation: bool = True
    # Optional visual layer; never replaces the saved light/dark theme.
    wallpaper_effects_enabled: bool = False
    # Built-in optional provider-quota plugin (default off; migrated on for legacy data).
    provider_quota_enabled: bool = False
    # direct skips introductory branding and authorization screens.
    startup_animation_style: str = "direct"
    auto_expand_artifacts: bool = AUTO_EXPAND_ARTIFACTS
    enabled_tools: tuple[str, ...] = (
        "read", "read_image", "review_ui", "read_document_image", "validate_file", "generate_image", "generate_video", "write", "edit", "run", "find", "search",
        "web_search", "web_fetch", "get_weather",
        "browser", "browser_snapshot", "schedule", "schedule_list",
        "verify_task", "task_executions", "continue_task",
        "terminal_screenshot",
        *GIT_TOOL_NAMES,
    )
    network_tools_version: int = 2
    automation_tools_version: int = 1
    document_tools_version: int = 1
    reliability_tools_version: int = 1
    ui_tools_version: int = 1
    terminal_tools_version: int = 1
    git_tools_version: int = 1
    permission_mode: str = "default"
    capability_mode: str = "balanced"
    # 忙时发送方式（对齐 WorkBuddy「队列发送方式」）：immediate=立即引导当前回复
    # （steer，默认，保持既有行为）；queue=忙时入队，本轮结束后自动作为新一轮发送。
    queue_send_mode: str = "immediate"
    send_shortcut: str = "enter"
    expand_activity_details: bool = False
    auto_scroll_chat: bool = True
    notify_on_complete: bool = True
    confirm_full_access: bool = True
    smooth_scroll: bool = True
    prevent_sleep_during_turn: bool = False
    reply_review_enabled: bool = True
    os_sandbox_enabled: bool = True
    auto_compact_enabled: bool = True
    auto_checkpoints_enabled: bool = True
    custom_instructions: str = ""
    code_font_size: int = 14
    code_word_wrap: bool = True
    terminal_shell: str = "auto"
    terminal_scrollback: int = 2000
    auto_memory_enabled: bool = True
    default_reasoning_level: str = ""
    proxy_url: str = ""
    # Empty preserves the model's configured/default effort until explicitly chosen.
    reasoning_level: str = ""
    reasoning_levels: dict[str, str] = field(default_factory=dict)
    glass_opacity: int = 40
    # 已废弃：用户消息的底框（气泡）已经移除，这个值不再参与任何绘制。
    # 保留字段只为兼容旧配置文件——读进来会被忽略，写回时按默认值落盘。
    bubble_opacity: int = 50
    chat_font_size: int = 16
    ui_font_size: int = UI_SIZE  # 0 explicitly links the UI to the reading size.
    chat_font_family: str = CHAT_FONT_CHOICES[0]
    scrollbar_width: int = 10


# 外观类偏好描述"应用长什么样"，跟工作区无关——换项目不该换皮肤。
# 壁纸本来就存在 ~/.codepulse 下（应用级），主题 / 字体 / 透明度必须跟它同级，
# 否则切项目时"整个界面会变回之前的"（用户报过）。
APPEARANCE_BOUNDS = {
    "glass_opacity": (0, 80),
    "chat_font_size": CHAT_FONT_BOUNDS,
    "ui_font_size": (0, CHAT_FONT_BOUNDS[1]),
    "code_font_size": (11, 20),
    "scrollbar_width": (6, 16),
    # 气泡不透明度曾经游离在钳制表外：存得进、读不回（每次加载都静默回落默认值）。
    # 归位到外观口径后与其它透明度一样按 0–100 夹取并完整往返。
    "bubble_opacity": (0, 100),
}
APPEARANCE_FIELDS = ("theme", "chat_font_family", *APPEARANCE_BOUNDS)


def appearance_value(name: str, value: int) -> int:
    """The UI size can follow chat (0) or use an independent 13–18 px size."""
    low, high = APPEARANCE_BOUNDS[name]
    if name == "ui_font_size" and value > 0:
        low = CHAT_FONT_BOUNDS[0]
    return max(low, min(high, value))


# 用户可设置的字段（不含兼容运行字段）。桌面端把这些当**应用级**偏好存（换会话/换项目都不该动它们）：
# 它们是"用户怎么用这个应用"，不是"这个文件夹是什么"。项目目录里只留会话、记忆、
# hook、skill 这些真正的项目数据。
PREFERENCE_FIELDS = (
    "provider_index", "provider_key", "provider_source", "show_usage", "theme", "show_elapsed",
    "show_thinking", "stream_animation", "startup_animation", "startup_animation_style",
    "wallpaper_effects_enabled",
    "provider_quota_enabled",
    "enabled_tools", "permission_mode",
    "capability_mode", "queue_send_mode", "send_shortcut", "expand_activity_details",
    "auto_scroll_chat", "notify_on_complete", "confirm_full_access", "smooth_scroll",
    "prevent_sleep_during_turn", "reply_review_enabled", "os_sandbox_enabled",
    "auto_compact_enabled", "auto_checkpoints_enabled", "custom_instructions",
    "code_font_size", "code_word_wrap", "terminal_shell", "terminal_scrollback",
    "auto_memory_enabled", "default_reasoning_level", "proxy_url",
    "reasoning_level", "reasoning_levels", "glass_opacity", "bubble_opacity", "chat_font_size", "ui_font_size",
    "chat_font_family", "scrollbar_width", "network_tools_version", "automation_tools_version", "document_tools_version", "reliability_tools_version", "ui_tools_version", "terminal_tools_version", "git_tools_version",
)

_VALID_THEMES = {"system", "dark", "light"}
_VALID_BOOT_STYLES = {"direct", "video"}
_VALID_PERMISSIONS = {"default", "acceptEdits", "plan", "bypassPermissions"}
_VALID_CAPABILITIES = {"fast", "balanced", "thorough"}
_VALID_QUEUE_SEND_MODES = {"immediate", "queue"}
_VALID_SEND_SHORTCUTS = {"enter", "ctrl_enter"}
_VALID_TERMINAL_SHELLS = {"auto", "git_bash", "powershell", "cmd"}
TERMINAL_SCROLLBACK_CHOICES = (1000, 2000, 5000, 10000)

# 队列发送方式的选项口径（标题, 存储值, 说明）：设置页下拉与状态提示共用，
# 放在这里避免界面模块互相导入。
QUEUE_SEND_MODES = (
    ("立即发送", "immediate", "直接插入当前回复并引导处理"),
    ("本轮结束后发送", "queue", "等当前回复结束后自动发送"),
)

SEND_SHORTCUT_MODES = (
    ("Enter 发送", "enter", "Enter 发送消息，Shift+Enter 换行"),
    ("Ctrl+Enter 发送", "ctrl_enter", "Ctrl+Enter 发送消息，Enter 换行"),
)

TERMINAL_SHELL_MODES = (
    ("自动检测", "auto", "优先使用 Git Bash，不可用时回退系统默认 Shell"),
    ("Git Bash", "git_bash", "使用 Git 安装目录下的 bash.exe"),
    ("PowerShell", "powershell", "使用 Windows PowerShell / pwsh"),
    ("命令提示符 (CMD)", "cmd", "使用系统 cmd.exe"),
)


def load_preferences(path: str | Path, provider_count: int, *, default_permission_mode: str = "default",
                     allow_permission_mode: bool = True) -> Preferences:
    target = Path(path)
    if not target.exists():
        return Preferences(permission_mode=default_permission_mode)
    try:
        from . import bounded_yaml

        data = bounded_yaml.load(target) or {}
    except (OSError, ValueError, UnicodeError, yaml.YAMLError):
        return Preferences(permission_mode=default_permission_mode)
    if isinstance(data, dict):
        # 版本化之前的老文件没有 `version` 字段，按最早的版本 1 处理，
        # 让历史迁移规则对它们照旧生效。应用级存储（QSettings）不走这条路。
        data.setdefault("version", 1)
    return preferences_from_mapping(data, provider_count,
                                    default_permission_mode=default_permission_mode,
                                    allow_permission_mode=allow_permission_mode)


def preferences_from_mapping(
    data,
    provider_count: int,
    *,
    default_permission_mode: str = "default",
    fallback: Preferences | None = None,
    allow_permission_mode: bool = True,
) -> Preferences:
    """一份字段映射 → 校验后的 :class:`Preferences`。

    两个来源共用这一处口径，免得两套钳制规则各自漂移：
    ① `load_preferences` 读项目里的 `.codepulse/settings.yaml`（带版本号）；
    ② 桌面端读**应用级**存储（QSettings），此时传 ``fallback`` 让"字段缺失"沿用当前值，
       而不是回落到默认值。

    **迁移只在映射声明了版本号时才做**。应用级那份映射没有 `version` 键，不能把
    "没有版本" 当成 "版本 1"——否则每读一次都会给 `enabled_tools` 补一个
    `read_image`，把用户关掉的工具开关又打开。
    """
    if not isinstance(data, dict):
        return Preferences(permission_mode=default_permission_mode)
    base = fallback if fallback is not None else Preferences(permission_mode=default_permission_mode)

    def value(name):
        found = data.get(name)
        return getattr(base, name) if found is None else found

    def integer(raw, default):
        # One malformed numeric field must not discard a valid saved theme
        # (or reset every other preference to the defaults).
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return default

    try:
        raw_version = data.get("version")
        version = integer(raw_version, None) if raw_version is not None else None
        index = integer(value("provider_index"), base.provider_index)
        show_usage = value("show_usage")
        theme = str(value("theme"))
        show_elapsed = value("show_elapsed")
        show_thinking = value("show_thinking")
        stream_animation = value("stream_animation")
        startup_animation = value("startup_animation")
        wallpaper_effects_enabled = value("wallpaper_effects_enabled")
        provider_quota_enabled = value("provider_quota_enabled")
        startup_animation_style = value("startup_animation_style")
        raw_tools = data.get("enabled_tools")
        if isinstance(raw_tools, str):
            # QSettings 把单元素列表读回来就是字符串。
            raw_tools = [raw_tools]
        enabled_tools = (tuple(LEGACY_TOOL_NAMES.get(str(item), str(item)) for item in raw_tools)
                         if isinstance(raw_tools, list) else tuple(base.enabled_tools))
        if (isinstance(raw_tools, list) and version is not None and version < 2
                and "read_image" not in enabled_tools):
            enabled_tools += ("read_image",)
        # Upgrade the old all-tools default once. A custom restricted list is
        # deliberate; don't expand it. The marker preserves subsequent opt-outs.
        legacy_tools = {"read", "read_image", "write", "edit", "run", "find", "search"}
        if (isinstance(raw_tools, list) and set(enabled_tools) == legacy_tools
                and integer(data.get("network_tools_version"), 0) < 1):
            enabled_tools += ("web_search", "web_fetch")
        if (isinstance(raw_tools, list) and "web_search" in enabled_tools
                and "get_weather" not in enabled_tools
                and integer(data.get("network_tools_version"), 0) < 2):
            enabled_tools += ("get_weather",)
        permission_mode = (str(value("permission_mode")) if allow_permission_mode
                           else base.permission_mode)
        document_tools = {'read_document_image', 'validate_file'}
        reliability_tools = {'verify_task', 'task_executions', 'continue_task'}
        default_tools = set(Preferences.enabled_tools) - (({'review_ui', 'terminal_screenshot'} | set(GIT_TOOL_NAMES)) - set(enabled_tools))
        previous_default = default_tools - reliability_tools
        old_default = default_tools - {'browser', 'browser_snapshot', 'schedule', 'schedule_list'}
        if (isinstance(raw_tools, list) and set(enabled_tools) in (
                old_default, old_default - document_tools, old_default - reliability_tools,
                old_default - document_tools - reliability_tools)
                and integer(data.get('automation_tools_version'), 0) < 1):
            enabled_tools += ('browser', 'browser_snapshot', 'schedule', 'schedule_list')
        if (isinstance(raw_tools, list) and set(enabled_tools) in (
                previous_default - document_tools, default_tools - document_tools)
                and integer(data.get('document_tools_version'), 0) < 1):
            enabled_tools += ('read_document_image', 'validate_file')
        if (isinstance(raw_tools, list) and set(enabled_tools) == previous_default
                and integer(data.get('reliability_tools_version'), 0) < 1):
            enabled_tools += ('verify_task', 'task_executions', 'continue_task')
        if (isinstance(raw_tools, list) and set(enabled_tools) == default_tools and 'review_ui' not in enabled_tools
                and integer(data.get('ui_tools_version'), 0) < 1):
            enabled_tools += ('review_ui',)
        if (isinstance(raw_tools, list)
                and set(enabled_tools) == set(Preferences.enabled_tools) - {'terminal_screenshot'} - (set(GIT_TOOL_NAMES) - set(enabled_tools))
                and integer(data.get('terminal_tools_version'), 0) < 1):
            enabled_tools += ('terminal_screenshot',)
        if (isinstance(raw_tools, list) and set(enabled_tools) == set(Preferences.enabled_tools) - set(GIT_TOOL_NAMES)
                and integer(data.get('git_tools_version'), 0) < 1):
            enabled_tools += GIT_TOOL_NAMES
        capability_mode = str(value("capability_mode"))
        queue_send_mode = str(value("queue_send_mode"))
        send_shortcut = str(value("send_shortcut"))
        expand_activity_details = value("expand_activity_details")
        auto_scroll_chat = value("auto_scroll_chat")
        notify_on_complete = value("notify_on_complete")
        confirm_full_access = value("confirm_full_access")
        smooth_scroll = value("smooth_scroll")
        prevent_sleep_during_turn = value("prevent_sleep_during_turn")
        reply_review_enabled = value("reply_review_enabled")
        os_sandbox_enabled = value("os_sandbox_enabled")
        auto_compact_enabled = value("auto_compact_enabled")
        auto_checkpoints_enabled = value("auto_checkpoints_enabled")
        raw_custom_inst = value("custom_instructions")
        custom_instructions = str(raw_custom_inst)[:4000] if isinstance(raw_custom_inst, str) else base.custom_instructions
        code_word_wrap = value("code_word_wrap")
        terminal_shell = str(value("terminal_shell"))
        terminal_scrollback = integer(value("terminal_scrollback"), base.terminal_scrollback)
        auto_memory_enabled = value("auto_memory_enabled")
        raw_proxy = value("proxy_url")
        proxy_url = str(raw_proxy).strip()[:512] if isinstance(raw_proxy, str) else base.proxy_url
        default_reasoning_level = str(value("default_reasoning_level"))
        reasoning_level = str(value("reasoning_level"))
        raw_levels = value("reasoning_levels")
        if isinstance(raw_levels, str):
            try:
                raw_levels = json.loads(raw_levels)
            except ValueError:
                raw_levels = {}
        reasoning_levels = (
            {
                str(k): str(v)
                for k, v in raw_levels.items()
                if isinstance(k, str) and k and str(v) in {"low", "high", "max"}
            }
            if isinstance(raw_levels, dict)
            else dict(base.reasoning_levels)
        )
        appearance = {}
        for name in APPEARANCE_BOUNDS:
            appearance[name] = appearance_value(name, integer(value(name), getattr(base, name)))
        family = value("chat_font_family")
        # Move the previous default to the unified desktop face, including
        # unversioned application settings. Other explicit choices still round-trip.
        if family == LEGACY_FONT_FAMILY and (version is None or version < 5):
            family = CHAT_FONT_CHOICES[0]
        if version is not None and version < 3 and family == "PingFang SC Medium":
            family = CHAT_FONT_CHOICES[0]
        appearance["chat_font_family"] = family if family in CHAT_FONT_CHOICES else CHAT_FONT_CHOICES[0]
    except (TypeError, ValueError, OverflowError):
        return Preferences(permission_mode=default_permission_mode)

    if not isinstance(show_usage, bool):
        show_usage = True
    if provider_count < 1 or not 0 <= index < provider_count:
        index = 0
    if theme not in _VALID_THEMES:
        # 回退到数据类的默认值，而不是写死某一档：默认值改了这里也会跟着走，
        # 否则「非法值」会被规范化成一个谁也没配置过的档位。
        theme = base.theme
    if not isinstance(show_elapsed, bool):
        show_elapsed = True
    if not isinstance(show_thinking, bool):
        show_thinking = True
    if not isinstance(stream_animation, bool):
        stream_animation = True
    if not isinstance(startup_animation, bool):
        startup_animation = True
    if not isinstance(wallpaper_effects_enabled, bool):
        wallpaper_effects_enabled = False
    if not isinstance(provider_quota_enabled, bool):
        provider_quota_enabled = base.provider_quota_enabled
    if startup_animation_style not in _VALID_BOOT_STYLES:
        startup_animation_style = "direct"
    valid_tools = set(BUILTIN_TOOLS)
    enabled_tools = tuple(name for name in enabled_tools if name in valid_tools)
    if permission_mode not in _VALID_PERMISSIONS:
        permission_mode = "default"
    if capability_mode not in _VALID_CAPABILITIES:
        capability_mode = "balanced"
    if queue_send_mode not in _VALID_QUEUE_SEND_MODES:
        queue_send_mode = base.queue_send_mode
    if send_shortcut not in _VALID_SEND_SHORTCUTS:
        send_shortcut = base.send_shortcut
    if not isinstance(expand_activity_details, bool):
        expand_activity_details = base.expand_activity_details
    if not isinstance(auto_scroll_chat, bool):
        auto_scroll_chat = base.auto_scroll_chat
    if not isinstance(notify_on_complete, bool):
        notify_on_complete = base.notify_on_complete
    if not isinstance(confirm_full_access, bool):
        confirm_full_access = base.confirm_full_access
    if not isinstance(smooth_scroll, bool):
        smooth_scroll = base.smooth_scroll
    if not isinstance(prevent_sleep_during_turn, bool):
        prevent_sleep_during_turn = base.prevent_sleep_during_turn
    if not isinstance(reply_review_enabled, bool):
        reply_review_enabled = base.reply_review_enabled
    if not isinstance(os_sandbox_enabled, bool):
        os_sandbox_enabled = base.os_sandbox_enabled
    if not isinstance(auto_compact_enabled, bool):
        auto_compact_enabled = base.auto_compact_enabled
    if not isinstance(auto_checkpoints_enabled, bool):
        auto_checkpoints_enabled = base.auto_checkpoints_enabled
    if not isinstance(code_word_wrap, bool):
        code_word_wrap = base.code_word_wrap
    if terminal_shell not in _VALID_TERMINAL_SHELLS:
        terminal_shell = base.terminal_shell
    if terminal_scrollback not in TERMINAL_SCROLLBACK_CHOICES:
        terminal_scrollback = base.terminal_scrollback
    if not isinstance(auto_memory_enabled, bool):
        auto_memory_enabled = base.auto_memory_enabled
    return Preferences(
        provider_index=index,
        provider_key=value("provider_key") if isinstance(value("provider_key"), str) else "",
        provider_source=value("provider_source") if isinstance(value("provider_source"), str) else "",
        show_usage=show_usage,
        theme=theme,
        max_iterations=MAX_AGENT_ITERATIONS,
        show_elapsed=show_elapsed,
        show_thinking=show_thinking,
        stream_animation=stream_animation,
        startup_animation=startup_animation,
        wallpaper_effects_enabled=wallpaper_effects_enabled,
        provider_quota_enabled=provider_quota_enabled,
        startup_animation_style=startup_animation_style,
        auto_expand_artifacts=AUTO_EXPAND_ARTIFACTS,
        enabled_tools=enabled_tools,
        permission_mode=permission_mode,
        capability_mode=capability_mode,
        queue_send_mode=queue_send_mode,
        send_shortcut=send_shortcut,
        expand_activity_details=expand_activity_details,
        auto_scroll_chat=auto_scroll_chat,
        notify_on_complete=notify_on_complete,
        confirm_full_access=confirm_full_access,
        smooth_scroll=smooth_scroll,
        prevent_sleep_during_turn=prevent_sleep_during_turn,
        reply_review_enabled=reply_review_enabled,
        os_sandbox_enabled=os_sandbox_enabled,
        auto_compact_enabled=auto_compact_enabled,
        auto_checkpoints_enabled=auto_checkpoints_enabled,
        custom_instructions=custom_instructions,
        code_word_wrap=code_word_wrap,
        terminal_shell=terminal_shell,
        terminal_scrollback=terminal_scrollback,
        auto_memory_enabled=auto_memory_enabled,
        proxy_url=proxy_url,
        default_reasoning_level=(default_reasoning_level if default_reasoning_level in {"low", "high", "max"} else ""),
        reasoning_level=reasoning_level if reasoning_level in {"low", "high", "max"} else "",
        reasoning_levels=reasoning_levels,
        **appearance,
    )


def save_preferences(path: str | Path, preferences: Preferences, *,
                     include_permission_mode: bool = True, changed_fields: set[str] | None = None) -> None:
    from .mutations import file_lock
    with file_lock(Path(path)):
        _write_preferences(path, preferences, include_permission_mode, changed_fields)


def _write_preferences(path, preferences, include_permission_mode, changed_fields):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = {
        "version": 5,
        "provider_index": preferences.provider_index,
        "provider_key": preferences.provider_key,
        "provider_source": preferences.provider_source,
        "show_usage": preferences.show_usage,
        "theme": preferences.theme,
        "show_elapsed": preferences.show_elapsed,
        "show_thinking": preferences.show_thinking,
        "stream_animation": preferences.stream_animation,
        "startup_animation": preferences.startup_animation,
        "wallpaper_effects_enabled": preferences.wallpaper_effects_enabled,
        "provider_quota_enabled": preferences.provider_quota_enabled,
        "startup_animation_style": preferences.startup_animation_style,
        "enabled_tools": list(preferences.enabled_tools),
        "network_tools_version": preferences.network_tools_version,
        "automation_tools_version": preferences.automation_tools_version,
        "document_tools_version": preferences.document_tools_version,
        "reliability_tools_version": preferences.reliability_tools_version,
        "ui_tools_version": preferences.ui_tools_version,
        "terminal_tools_version": preferences.terminal_tools_version,
        "git_tools_version": preferences.git_tools_version,
        "capability_mode": preferences.capability_mode,
        "queue_send_mode": preferences.queue_send_mode,
        "send_shortcut": preferences.send_shortcut,
        "expand_activity_details": preferences.expand_activity_details,
        "auto_scroll_chat": preferences.auto_scroll_chat,
        "notify_on_complete": preferences.notify_on_complete,
        "confirm_full_access": preferences.confirm_full_access,
        "smooth_scroll": preferences.smooth_scroll,
        "prevent_sleep_during_turn": preferences.prevent_sleep_during_turn,
        "reply_review_enabled": preferences.reply_review_enabled,
        "os_sandbox_enabled": preferences.os_sandbox_enabled,
        "auto_compact_enabled": preferences.auto_compact_enabled,
        "auto_checkpoints_enabled": preferences.auto_checkpoints_enabled,
        "custom_instructions": preferences.custom_instructions,
        "code_font_size": preferences.code_font_size,
        "code_word_wrap": preferences.code_word_wrap,
        "terminal_shell": preferences.terminal_shell,
        "terminal_scrollback": preferences.terminal_scrollback,
        "auto_memory_enabled": preferences.auto_memory_enabled,
        "proxy_url": preferences.proxy_url,
        "default_reasoning_level": preferences.default_reasoning_level,
        "reasoning_level": preferences.reasoning_level,
        "reasoning_levels": dict(preferences.reasoning_levels),
        "glass_opacity": preferences.glass_opacity,
        "bubble_opacity": preferences.bubble_opacity,
        "chat_font_size": preferences.chat_font_size,
        "ui_font_size": preferences.ui_font_size,
        "chat_font_family": preferences.chat_font_family,
        "scrollbar_width": preferences.scrollbar_width,
    }
    if include_permission_mode:
        payload["permission_mode"] = preferences.permission_mode
    if changed_fields is not None and target.exists():
        from . import bounded_yaml
        try:
            existing = bounded_yaml.load(target)
        except (yaml.YAMLError, UnicodeError) as exc:
            raise OSError("偏好配置无法读取，已保留原文件") from exc
        if not isinstance(existing, dict):
            raise OSError("偏好格式无效，已保留原文件")
        existing.update({k: v for k, v in payload.items() if k in changed_fields})
        payload = existing
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(yaml.safe_dump(payload, sort_keys=False))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
