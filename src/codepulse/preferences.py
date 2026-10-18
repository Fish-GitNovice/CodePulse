"""Small, non-secret user preferences stored separately from provider credentials."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from .font_catalog import BODY_SIZE, CHAT_FONT_CHOICES


@dataclass
class Preferences:
    provider_index: int = 0
    show_usage: bool = True
    theme: str = "system"
    max_iterations: int = 25
    show_elapsed: bool = True
    show_thinking: bool = True
    # 流式动画：关掉后模型输出"收到即显示"，不做打字机逐字揭示。
    stream_animation: bool = True
    enabled_tools: tuple[str, ...] = (
        "read_file", "read_image", "write_file", "edit_file", "bash", "glob", "grep"
    )
    permission_mode: str = "default"
    capability_mode: str = "balanced"
    glass_opacity: int = 40
    bubble_opacity: int = 50
    chat_font_size: int = BODY_SIZE
    chat_font_family: str = CHAT_FONT_CHOICES[0]
    scrollbar_width: int = 10


# 外观类偏好描述"应用长什么样"，跟工作区无关——换项目不该换皮肤。
# 壁纸本来就存在 ~/.codepulse 下（应用级），主题 / 字体 / 透明度必须跟它同级，
# 否则切项目时"整个界面会变回之前的"（用户报过）。
APPEARANCE_BOUNDS = {
    "glass_opacity": (0, 80),
    "bubble_opacity": (0, 100),
    "chat_font_size": (12, 24),
    "scrollbar_width": (10, 32),
}
APPEARANCE_FIELDS = ("theme", "chat_font_family", *APPEARANCE_BOUNDS)

# Preferences 的全部字段。桌面端把这些当**应用级**偏好存（换会话/换项目都不该动它们）：
# 它们是"用户怎么用这个应用"，不是"这个文件夹是什么"。项目目录里只留会话、记忆、
# hook、skill 这些真正的项目数据。
PREFERENCE_FIELDS = (
    "provider_index", "show_usage", "theme", "max_iterations", "show_elapsed",
    "show_thinking", "stream_animation", "enabled_tools", "permission_mode",
    "capability_mode", "glass_opacity", "bubble_opacity", "chat_font_size",
    "chat_font_family", "scrollbar_width",
)

_VALID_THEMES = {"system", "dark", "light"}
_VALID_PERMISSIONS = {"default", "acceptEdits", "plan", "bypassPermissions"}
_VALID_CAPABILITIES = {"fast", "balanced", "thorough"}


def load_preferences(path: str | Path, provider_count: int, *, default_permission_mode: str = "default") -> Preferences:
    target = Path(path)
    if not target.exists():
        return Preferences(permission_mode=default_permission_mode)
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, UnicodeError, yaml.YAMLError):
        return Preferences(permission_mode=default_permission_mode)
    if isinstance(data, dict):
        # 版本化之前的老文件没有 `version` 字段，按最早的版本 1 处理，
        # 让历史迁移规则对它们照旧生效。应用级存储（QSettings）不走这条路。
        data.setdefault("version", 1)
    return preferences_from_mapping(data, provider_count, default_permission_mode=default_permission_mode)


def preferences_from_mapping(
    data,
    provider_count: int,
    *,
    default_permission_mode: str = "default",
    fallback: Preferences | None = None,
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
        max_iterations = integer(value("max_iterations"), base.max_iterations)
        show_elapsed = value("show_elapsed")
        show_thinking = value("show_thinking")
        stream_animation = value("stream_animation")
        raw_tools = data.get("enabled_tools")
        if isinstance(raw_tools, str):
            # QSettings 把单元素列表读回来就是字符串。
            raw_tools = [raw_tools]
        enabled_tools = (tuple(str(item) for item in raw_tools)
                         if isinstance(raw_tools, list) else tuple(base.enabled_tools))
        if (isinstance(raw_tools, list) and version is not None and version < 2
                and "read_image" not in enabled_tools):
            enabled_tools += ("read_image",)
        permission_mode = str(value("permission_mode"))
        capability_mode = str(value("capability_mode"))
        appearance = {}
        for name in APPEARANCE_BOUNDS:
            low, high = APPEARANCE_BOUNDS[name]
            appearance[name] = max(low, min(high, integer(value(name), getattr(base, name))))
        family = value("chat_font_family")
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
        theme = "system"
    max_iterations = max(1, min(max_iterations, 100))
    if not isinstance(show_elapsed, bool):
        show_elapsed = True
    if not isinstance(show_thinking, bool):
        show_thinking = True
    if not isinstance(stream_animation, bool):
        stream_animation = True
    valid_tools = set(Preferences.enabled_tools)
    enabled_tools = tuple(name for name in enabled_tools if name in valid_tools)
    if permission_mode not in _VALID_PERMISSIONS:
        permission_mode = "default"
    if capability_mode not in _VALID_CAPABILITIES:
        capability_mode = "balanced"
    return Preferences(
        provider_index=index,
        show_usage=show_usage,
        theme=theme,
        max_iterations=max_iterations,
        show_elapsed=show_elapsed,
        show_thinking=show_thinking,
        stream_animation=stream_animation,
        enabled_tools=enabled_tools,
        permission_mode=permission_mode,
        capability_mode=capability_mode,
        **appearance,
    )


def save_preferences(path: str | Path, preferences: Preferences) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        yaml.safe_dump(
            {
                "version": 3,
                "provider_index": preferences.provider_index,
                "show_usage": preferences.show_usage,
                "theme": preferences.theme,
                "max_iterations": preferences.max_iterations,
                "show_elapsed": preferences.show_elapsed,
                "show_thinking": preferences.show_thinking,
                "stream_animation": preferences.stream_animation,
                "enabled_tools": list(preferences.enabled_tools),
                "permission_mode": preferences.permission_mode,
                "capability_mode": preferences.capability_mode,
                "glass_opacity": preferences.glass_opacity,
                "bubble_opacity": preferences.bubble_opacity,
                "chat_font_size": preferences.chat_font_size,
                "chat_font_family": preferences.chat_font_family,
                "scrollbar_width": preferences.scrollbar_width,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    temporary.replace(target)
