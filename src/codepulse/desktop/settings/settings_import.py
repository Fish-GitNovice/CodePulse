"""Check the entire snapshot before writing and report each independent section."""
from __future__ import annotations

import json


SECTIONS = {
    "preferences": "偏好设置", "shortcuts": "快捷键", "providers": "模型提供商",
    "comfyui": "ComfyUI", "mcp": "MCP 服务", "trustDirs": "受信任目录", "policyRules": "权限规则",
}
_SWITCHES = {
    "quotaEnabled", "notify", "nosleep", "replyReview", "autoCheckpoints", "codeWordWrap", "wallpaperEffects",
    "startupAnimation", "streamAnimation", "autoScroll", "smoothScroll", "usage", "thinking",
    "expand", "autoMemory", "autoCompact", "confirmFull", "sandbox",
}
_NUMBERS = {"fontSize", "uiFontSize", "codeSize", "glassOpacity", "scrollbarWidth", "terminalScrollback"}
_OPTIONS = {
    "theme": ("light", "dark", "system"), "capabilityMode": ("fast", "balanced", "thorough"),
    "queue": ("immediate", "queue"), "sendKey": ("enter", "ctrl_enter"),
    "perm": ("default", "bypassPermissions"), "shell": ("auto", "git_bash", "powershell", "cmd"),
}
_TEXT = {"font", "customInstructions", "defaultReasoningLevel", "proxy", "noProxy"}


def _check_fields(data, keys, expected):
    for key in keys:
        if key in data and type(data[key]) is not expected:
            raise ValueError(f"配置字段 {key} 格式无效")


def _has_preferences(data):
    _check_fields(data, _SWITCHES, bool)
    _check_fields(data, _NUMBERS, int)
    _check_fields(data, _TEXT, str)
    for key, choices in _OPTIONS.items():
        if key in data and data[key] not in choices:
            raise ValueError(f"配置字段 {key} 选项无效")
    _rows(data, "enabledTools", str)
    _check_fields(data, ("wallpaper",), dict)
    wallpaper = data.get("wallpaper", {})
    _check_fields(wallpaper, ("effectsEnabled",), bool)
    return ("effectsEnabled" in wallpaper or "enabledTools" in data
            or bool(data.keys() & (_SWITCHES | _NUMBERS | _TEXT | _OPTIONS.keys())))


def _rows(data, key, item_type=dict):
    items = data.get(key, [])
    if not isinstance(items, list) or any(not isinstance(row, item_type) for row in items):
        raise ValueError(f"{SECTIONS.get(key, key)} 列表格式无效")
    return items


def import_plan(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or not data:
        raise ValueError("无效的配置快照对象")
    if "preferences" in data:
        raise ValueError("偏好设置应使用导出快照的顶层字段")
    preferences = _has_preferences(data)
    for row in _rows(data, "shortcuts"):
        _check_fields(row, ("id",), str)
        if not row.get("id", "").strip() or not _rows(row, "keys", str):
            raise ValueError("快捷键缺少标识或按键")
    for provider in _rows(data, "providers"):
        _check_fields(provider, ("name", "id", "protocol", "providerKey", "origin"), str)
        _check_fields(provider, ("enabled", "useCustomProtocol"), bool)
        for key in ("url", "apiKey"):
            if provider.get(key) is not None:
                _check_fields(provider, (key,), str)
        for key in ("models", "customModels", "reasoningEfforts"):
            _rows(provider, key, str)
        for detail in _rows(provider, "modelDetails"):
            _rows(detail, "capabilities", str)
    if not isinstance(data.get("comfyui", {}), dict):
        raise ValueError("ComfyUI 配置格式无效")
    for row in _rows(data, "mcp"):
        _check_fields(row, ("name", "cmd", "type", "origin", "kv"), str)
        _check_fields(row, ("enabled",), bool)
        if not row.get("name", "").strip():
            raise ValueError("MCP 服务缺少名称")
        for tool in _rows(row, "tools"):
            _check_fields(tool, ("name",), str)
            _check_fields(tool, ("enabled",), bool)
            if not tool.get("name", "").strip():
                raise ValueError("MCP 工具缺少名称")
    if any(not path.strip() for path in _rows(data, "trustDirs", str)):
        raise ValueError("受信任目录不能为空")
    for rule in _rows(data, "policyRules"):
        from codepulse.permission.persist import snapshot_rule
        _check_fields(rule, ("tool", "rule", "effect", "pattern"), str)
        snapshot_rule(rule)
    plan = [key for key in SECTIONS if key in data or (key == "preferences" and preferences)]
    if not plan:
        raise ValueError("快照中没有可导入的设置")
    return data, plan


def apply_plan(data, plan, handlers):
    warnings, results = [], []
    for key in plan:
        notes = []
        try:
            handlers[key](data, notes)
        except Exception as exc:
            notes.append(f"{SECTIONS[key]}导入失败：{exc}")
            if key == "preferences":
                raise ValueError(notes[-1]) from exc
        warnings.extend(notes)
        results.append({"section": SECTIONS[key], "warnings": notes})
    return warnings, results
