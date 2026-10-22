"""Small, non-secret user preferences stored separately from provider credentials."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from .font_catalog import BODY_SIZE, CHAT_FONT_CHOICES


@dataclass
class Preferences:
    provider_index: int = 0
    # Desktop restores by identity; the index remains for older/TUI clients.
    provider_key: str = ""
    provider_source: str = ""
    show_usage: bool = True
    theme: str = "light"
    # 单轮对话里模型最多自动跑多少个工具轮次。默认 200：写项目这类长任务动辄
    # 几十上百轮（每次读写文件都算一轮），25 轮会在任务中途被截断。
    max_iterations: int = 200
    show_elapsed: bool = True
    show_thinking: bool = True
    # 流式动画：关掉后模型输出"收到即显示"，不做打字机逐字揭示。
    stream_animation: bool = True
    auto_expand_artifacts: bool = True
    enabled_tools: tuple[str, ...] = (
        "read_file", "read_image", "generate_image", "write_file", "edit_file", "bash", "glob", "grep",
        "web_search", "web_fetch", "get_weather",
    )
    network_tools_version: int = 2
    permission_mode: str = "default"
    capability_mode: str = "balanced"
    # Empty preserves the model's configured/default effort until explicitly chosen.
    reasoning_level: str = ""
    glass_opacity: int = 40
    # 已废弃：用户消息的底框（气泡）已经移除，这个值不再参与任何绘制。
    # 保留字段只为兼容旧配置文件——读进来会被忽略，写回时按默认值落盘。
    bubble_opacity: int = 50
    chat_font_size: int = BODY_SIZE
    chat_font_family: str = CHAT_FONT_CHOICES[0]
    scrollbar_width: int = 10


# 外观类偏好描述"应用长什么样"，跟工作区无关——换项目不该换皮肤。
# 壁纸本来就存在 ~/.codepulse 下（应用级），主题 / 字体 / 透明度必须跟它同级，
# 否则切项目时"整个界面会变回之前的"（用户报过）。
APPEARANCE_BOUNDS = {
    "glass_opacity": (0, 80),
    "chat_font_size": (12, 24),
    "scrollbar_width": (10, 32),
    # 气泡不透明度曾经游离在钳制表外：存得进、读不回（每次加载都静默回落默认值）。
    # 归位到外观口径后与其它透明度一样按 0–100 夹取并完整往返。
    "bubble_opacity": (0, 100),
}
APPEARANCE_FIELDS = ("theme", "chat_font_family", *APPEARANCE_BOUNDS)

# Preferences 的全部字段。桌面端把这些当**应用级**偏好存（换会话/换项目都不该动它们）：
# 它们是"用户怎么用这个应用"，不是"这个文件夹是什么"。项目目录里只留会话、记忆、
# hook、skill 这些真正的项目数据。
PREFERENCE_FIELDS = (
    "provider_index", "provider_key", "provider_source", "show_usage", "theme", "max_iterations", "show_elapsed",
    "show_thinking", "stream_animation", "enabled_tools", "permission_mode",
    "capability_mode", "reasoning_level", "glass_opacity", "bubble_opacity", "chat_font_size",
    "chat_font_family", "scrollbar_width", "network_tools_version", "auto_expand_artifacts",
)

_VALID_THEMES = {"system", "dark", "light"}
_VALID_PERMISSIONS = {"default", "acceptEdits", "plan", "bypassPermissions"}
_VALID_CAPABILITIES = {"fast", "balanced", "thorough"}
# 轮次上限的钳制口径。上限放宽到 1000：它只是防"模型原地打转"的护栏，
# 不该比一个真实项目的工具轮数还小（原来 100 的上限用户很容易顶到）。
MAX_ITERATIONS_CEILING = 1000
# 旧版本的默认轮次上限。25 轮写不完一个项目（用户报过"写项目都写不了"），
# 读到"还是 25"的旧配置时按"从没改过"处理、抬到新默认值；迁移只做一次，
# 之后用户自己调回 25 也照样生效（标记位见 desktop_panels）。
LEGACY_DEFAULT_ITERATIONS = 25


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
        # Upgrade the old all-tools default once. A custom restricted list is
        # deliberate; don't expand it. The marker preserves subsequent opt-outs.
        legacy_tools = {"read_file", "read_image", "write_file", "edit_file", "bash", "glob", "grep"}
        if (isinstance(raw_tools, list) and set(enabled_tools) == legacy_tools
                and integer(data.get("network_tools_version"), 0) < 1):
            enabled_tools += ("web_search", "web_fetch")
        if (isinstance(raw_tools, list) and "web_search" in enabled_tools
                and "get_weather" not in enabled_tools
                and integer(data.get("network_tools_version"), 0) < 2):
            enabled_tools += ("get_weather",)
        permission_mode = str(value("permission_mode"))
        capability_mode = str(value("capability_mode"))
        reasoning_level = str(value("reasoning_level"))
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
        # 回退到数据类的默认值，而不是写死某一档：默认值改了这里也会跟着走，
        # 否则「非法值」会被规范化成一个谁也没配置过的档位。
        theme = base.theme
    max_iterations = max(1, min(max_iterations, MAX_ITERATIONS_CEILING))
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
        provider_key=value("provider_key") if isinstance(value("provider_key"), str) else "",
        provider_source=value("provider_source") if isinstance(value("provider_source"), str) else "",
        show_usage=show_usage,
        theme=theme,
        max_iterations=max_iterations,
        show_elapsed=show_elapsed,
        show_thinking=show_thinking,
        stream_animation=stream_animation,
        auto_expand_artifacts=value("auto_expand_artifacts") if isinstance(value("auto_expand_artifacts"), bool) else True,
        enabled_tools=enabled_tools,
        permission_mode=permission_mode,
        capability_mode=capability_mode,
        reasoning_level=reasoning_level if reasoning_level in {"low", "high", "max"} else "",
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
                "provider_key": preferences.provider_key,
                "provider_source": preferences.provider_source,
                "show_usage": preferences.show_usage,
                "theme": preferences.theme,
                "max_iterations": preferences.max_iterations,
                "show_elapsed": preferences.show_elapsed,
                "show_thinking": preferences.show_thinking,
                "stream_animation": preferences.stream_animation,
                "auto_expand_artifacts": preferences.auto_expand_artifacts,
                "enabled_tools": list(preferences.enabled_tools),
                "network_tools_version": preferences.network_tools_version,
                "permission_mode": preferences.permission_mode,
                "capability_mode": preferences.capability_mode,
                "reasoning_level": preferences.reasoning_level,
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
