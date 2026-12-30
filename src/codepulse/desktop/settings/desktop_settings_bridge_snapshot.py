"""Clipboard, snapshot import/export, reset, and account slots for :class:`SettingsWebBridge`."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from PySide6.QtCore import QUrl, Slot
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication

from codepulse.child_env import filtered_environment
from codepulse.config import (
    ConfigError,
    ProviderConfig,
    _read_mcp_layer,
    set_mcp_disabled_tools,
    set_mcp_server_enabled,
    upsert_mcp_server,
    user_config_path,
)
from codepulse.desktop.settings.desktop_mcp import (
    mcp_config_layer,
    mcp_definition_from_form,
    refresh_window_mcp,
)
from codepulse.desktop.shell.desktop_shortcuts import (
    apply_window_shortcuts,
    save_custom_shortcuts,
)
from codepulse.preferences import Preferences
from codepulse.provider_catalog import (
    is_loopback_url,
    normalize_base_url,
    resolve_capabilities,
    resolve_provider,
)
from codepulse.reasoning import REASONING_LEVELS
from codepulse.safe_paths import is_link


def _dsw() -> Any:
    mod = sys.modules.get("codepulse.desktop.settings.desktop_settings_web")
    if mod is None:
        from codepulse.desktop.settings import desktop_settings_web as mod
    return mod


class SnapshotAccountBridgeMixin:
    # ── System & Clipboard & Reset ──────────────────────────────────────

    @Slot(str)
    def copyToClipboard(self, text: str) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(text or ""))

    @Slot(str)
    def showCopyMenu(self, text: str) -> None:
        chosen = str(text or "")
        if not chosen or not _dsw().isValid(self._dialog):
            return
        from codepulse.desktop.theme.desktop_menu import rounded_menu

        menu = rounded_menu(self._dialog)
        act_copy = menu.addAction("复制")
        act_copy.triggered.connect(lambda: self.copyToClipboard(chosen))
        menu.exec(QCursor.pos())

    def _allowed_settings_path(self, raw: str) -> Path:
        # Match the two actual settings actions before probing the requested path.
        target = Path(raw).expanduser()
        if (not target.is_absolute() or '..' in target.parts or '\0' in raw
                or str(target).replace('\\', '/').startswith('//')):
            raise ValueError("只能打开设置中的本地配置路径或已登记目录")
        config = Path(self._window._model_config_path()).expanduser()
        if target != config and target not in {Path(item) for item in self._build_trust_dirs()}:
            raise ValueError("路径未在设置中登记")
        for component in (*reversed(target.parents), target):
            if is_link(component):
                raise ValueError("设置路径含符号链接或重解析点")
        resolved = target.resolve(strict=False)
        if str(resolved).replace('\\', '/').startswith('//') or resolved != target:
            raise ValueError("设置路径已改变，请刷新后重试")
        if target != config and not target.is_dir():
            raise ValueError("登记目录已不存在")
        return resolved

    @Slot(str)
    def openPath(self, path_str: str) -> None:
        raw = str(path_str or "").strip()
        if not raw:
            return
        try:
            target = self._allowed_settings_path(raw)
            if os.name == "nt" and target.is_file():
                subprocess.Popen(
                    ["explorer", "/select,", str(target)],
                    env=filtered_environment(),
                )
                return
            open_dir = target if target.is_dir() else target.parent
            if open_dir.exists():
                _dsw().QDesktopServices.openUrl(QUrl.fromLocalFile(str(open_dir)))
            else:
                self.stateToast.emit(f"路径尚不存在：{raw}", "warn")
        except Exception as exc:
            self.stateError.emit(f"无法打开路径：{exc}")

    @Slot(str, result=str)
    def exportConfigSnapshot(self, json_text: str) -> str:
        try:
            sanitized_text = _dsw().sanitize_snapshot_json(json_text)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": f"导出格式无效：{exc}"}, ensure_ascii=False)
        default_file = str(Path.home() / "codepulse-settings-snapshot.json")
        target, _ = _dsw().QFileDialog.getSaveFileName(
            self._dialog,
            "导出配置快照",
            default_file,
            "JSON 文件 (*.json)",
        )
        if not target:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)
        try:
            Path(target).write_text(sanitized_text, encoding="utf-8")
        except OSError as exc:
            return json.dumps({"ok": False, "error": f"导出失败：{exc}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "path": target}, ensure_ascii=False)

    def _mcp_definition_for_save(self, old_name, layer, kind, endpoint, kv, *, importing=False):
        """Resolve placeholders only in the original file, for the exact same transport."""
        w = self._window
        path = (user_config_path(getattr(w, "user_config_path", None)) if layer == "user"
                else Path(w.project).resolve() / ".codepulse.yaml")
        old = _read_mcp_layer(path).get(old_name) if old_name else None
        same = False
        if isinstance(old, dict) and old.get("type") == kind:
            command = (old.get("url") if kind == "http" else
                       subprocess.list2cmdline([old.get("command", ""), *old.get("args", [])]))
            if command and endpoint in (command, _dsw()._mcp_display_command(kind, command)):
                same = True
                endpoint = command
        if "••••" in endpoint and not same:
            raise ConfigError("MCP 服务地址已变化，请重新填写完整地址或命令。")
        definition = mcp_definition_from_form(kind, endpoint, kv)
        if same and kind == "stdio":
            definition["command"] = old["command"]
            definition["args"] = list(old.get("args", []))
        section = "headers" if kind == "http" else "env"
        previous = old.get(section, {}) if same else {}
        values = definition.get(section, {})
        for key, value in list(values.items()):
            if "••••" not in value:
                continue
            if key in previous:
                # Read the raw YAML value, preserving literal ${ENV_VAR} references.
                values[key] = previous[key]
            elif importing:
                del values[key]
            else:
                raise ConfigError("MCP 连接或字段已变更，请重新填写被遮盖的值。")
        return definition, same

    @Slot(str, result=str)
    def importConfigSnapshot(self, snapshot_json: str) -> str:
        from codepulse.desktop.settings.settings_import import apply_plan, import_plan

        try:
            data, plan = import_plan(snapshot_json)
            if data.get("mcp") or data.get("trustDirs"):
                changes = [f"MCP 服务 · {row.get('name', '')}" for row in data.get("mcp", [])]
                changes.extend(f"受信任目录 · {path}" for path in data.get("trustDirs", []))
                if any(path.replace("\\", "/").startswith("//") for path in data.get("trustDirs", [])):
                    raise ValueError("无法从快照导入网络共享目录")
                if not _dsw()._confirm_settings_access(self._dialog, "确认导入连接和访问权限",
                                                "这些设置可能启动程序、访问网络或扩大文件访问范围。\n" + "\n".join(changes)):
                    raise ValueError("未确认导入，所有设置均已保留")
            handlers = {
                "preferences": self._import_preferences,
                "shortcuts": self._import_shortcuts,
                "providers": self._import_providers,
                "comfyui": self._import_comfyui,
                "mcp": self._import_mcp,
                "trustDirs": self._import_trust_dirs,
                "policyRules": self._import_rules,
            }
            warnings, results = apply_plan(data, plan, handlers)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True, "state": self.build_initial_state(),
            "warnings": warnings, "sections": results,
        }, ensure_ascii=False)

    def _import_preferences(self, data, warnings):
        # Scalar & tool preferences (including noProxy) — block silent security downgrades
        pref_data = dict(data)
        # The exported URL intentionally drops local credentials. Restore
        # them only for an identical endpoint, never across endpoints.
        if "proxy" in data:
            current = self._preferences.proxy_url
            incoming = str(data["proxy"])
            if incoming and incoming == _dsw()._mask_secret_url(current):
                pref_data["proxy"] = current
            elif "••••" in incoming or (incoming and data.get("proxyRedacted")):
                pref_data.pop("proxy", None)
                warnings.append("代理地址已脱敏，请在本机重新填写，原设置已保留")
        if pref_data.get("perm") == "bypassPermissions" and self._preferences.permission_mode != "bypassPermissions":
            pref_data["perm"] = self._preferences.permission_mode
            warnings.append("安全保护：已忽略快照中的完全访问模式（bypassPermissions），请如需开启则在设置页手动切换")
        if pref_data.get("sandbox") is False and self._preferences.os_sandbox_enabled:
            pref_data["sandbox"] = True
            warnings.append("安全保护：已忽略快照中关闭沙箱的选项，请如需关闭则在设置页手动切换")
        ok_prefs, err_prefs = self._apply_preferences_dict(pref_data)
        if not ok_prefs:
            raise ValueError(err_prefs)
        if "quotaEnabled" in data and data["quotaEnabled"] != self._preferences.provider_quota_enabled:
            from codepulse.desktop.plugins.builtin_quota import set_provider_quota_enabled
            if not set_provider_quota_enabled(self._window, data["quotaEnabled"]):
                warnings.append("额度功能开关未能恢复，请手动重试")

    def _import_shortcuts(self, data, warnings):
        w = self._window
        # Shortcuts
        if isinstance(data.get("shortcuts"), list):
            try:
                settings = getattr(w, "_settings", None)
                save_custom_shortcuts(settings, data["shortcuts"])
                apply_window_shortcuts(w)
            except Exception as exc:
                warnings.append(f"快捷键未应用：{exc}")

    def _import_providers(self, data, warnings):
        w = self._window
        # Providers (preserve real keys ONLY when endpoint/protocol match existing local entry)
        if isinstance(data.get("providers"), list) and data["providers"]:
            existing_rows = self._build_provider_groups()
            existing_groups = list(self._provider_groups)
            by_id = {g["id"]: g for g in existing_groups}
            by_name_url = {
                (str(r.get("name") or ""), str(r.get("url") or "")): existing_groups[i]
                for i, r in enumerate(existing_rows)
            }
            new_groups: list[dict[str, Any]] = []
            disabled_ids: set[str] = set()
            taken_ids: set[str] = set()
            taken_names: set[str] = set()

            for raw_p in data["providers"]:
                if not isinstance(raw_p, dict):
                    continue
                pname = str(raw_p.get("name") or "").strip()
                purl = str(raw_p.get("url") or "").strip() or None
                pid = str(raw_p.get("id") or "").strip()
                matched = by_id.get(pid) or by_name_url.get((pname, purl or ""))
                preset_key = str(raw_p.get("providerKey") or "").strip()
                preset = resolve_provider(preset_key) if preset_key else None
                protocol = str(raw_p.get("protocol") or (preset.protocol if preset else _dsw()._infer_protocol(purl or "", pname)))
                if protocol not in {"openai-compat", "openai", "anthropic"}:
                    protocol = "openai-compat"
                matched_same_endpoint = False
                if matched is not None and matched.get("items"):
                    prev_first = matched["items"][0]
                    prev_url = normalize_base_url(str(getattr(prev_first, "base_url", "") or ""))
                    curr_url = normalize_base_url(str(purl or ""))
                    prev_proto = str(getattr(prev_first, "protocol", "") or "")
                    matched_same_endpoint = (prev_url == curr_url and prev_proto == protocol)
                raw_key = str(raw_p.get("apiKey") or "").strip()
                matched_masked = str(matched.get("masked_key") or "") if matched is not None else ""
                is_masked_placeholder = (
                    not raw_key
                    or (bool(matched_masked) and raw_key == matched_masked)
                    or "••••" in raw_key
                )
                if is_masked_placeholder and matched is not None:
                    if matched_same_endpoint:
                        use_key = str(matched.get("raw_key") or "")
                    else:
                        warnings.append(
                            f"安全保护：模型提供商「{pname or pid}」地址或协议已变更，未复用本机原 API Key，已跳过"
                        )
                        continue
                elif "••••" in raw_key:
                    warnings.append(f"跳过模型提供商「{pname or pid}」：快照中 API Key 已脱敏且本机无原密钥")
                    continue
                elif "•" in raw_key:
                    warnings.append(f"跳过模型提供商「{pname or pid}」：快照中 API Key 含有无效脱敏符号，请填写真实密钥")
                    continue
                else:
                    use_key = raw_key
                key_required = preset.api_key_required if preset is not None else not is_loopback_url(purl or "")
                if not use_key and key_required:
                    warnings.append(f"跳过模型提供商「{pname or pid}」：缺少 API Key")
                    continue
                if not use_key:
                    use_key = "local"
                conn_id = pid if (pid and pid not in taken_ids) else _dsw()._slugify_provider_id(pname or preset_key or "custom", set(taken_ids))
                taken_ids.add(conn_id)
                if raw_p.get("enabled") is False:
                    disabled_ids.add(conn_id)

                raw_models = [str(m).strip() for m in (raw_p.get("customModels") or raw_p.get("models") or []) if str(m).strip() and str(m).strip() != "auto-fetched"]
                if not raw_models and matched is not None:
                    raw_models = [str(getattr(c, "model", "")) for c in matched["items"] if getattr(c, "model", "")]
                if not raw_models:
                    warnings.append(f"跳过模型提供商「{pname or conn_id}」：缺少模型列表")
                    continue

                matched_headers = dict(getattr(matched["items"][0], "headers", None) or {}) if (matched and matched_same_endpoint) else {}
                matched_by_model = {str(getattr(c, "model", "")): c for c in (matched["items"] if matched else ())}
                details_by_id = {
                    str(d.get("id") or ""): d
                    for d in (raw_p.get("modelDetails") or [])
                    if isinstance(d, dict) and d.get("id")
                }
                items: list[ProviderConfig] = []
                for m_idx, model_id in enumerate(raw_models):
                    prev_cfg = matched_by_model.get(model_id)
                    entry_name = prev_cfg.name if (prev_cfg is not None and prev_cfg.name not in taken_names) else (
                        conn_id if m_idx == 0 else f"{conn_id}-{m_idx + 1}"
                    )
                    suffix = 2
                    base_entry = entry_name
                    while entry_name in taken_names:
                        entry_name = f"{base_entry}-{suffix}"
                        suffix += 1
                    taken_names.add(entry_name)
                    md = details_by_id.get(model_id, {})
                    cw = None
                    if str(md.get("contextWindow") or "").strip().isdigit():
                        cw = int(str(md["contextWindow"]).strip())
                    elif prev_cfg is not None:
                        cw = getattr(prev_cfg, "context_window", None)
                    mo = None
                    if str(md.get("maxOutputTokens") or "").strip().isdigit():
                        mo = int(str(md["maxOutputTokens"]).strip())
                    elif prev_cfg is not None:
                        mo = getattr(prev_cfg, "max_output_tokens", None)
                    caps = (
                        frozenset(str(c) for c in md["capabilities"])
                        if isinstance(md.get("capabilities"), list) and md["capabilities"]
                        else resolve_capabilities(protocol, provider=preset_key, model=model_id)
                    )
                    items.append(ProviderConfig(
                        name=entry_name,
                        protocol=protocol,  # type: ignore[arg-type]
                        api_key=use_key,
                        model=model_id,
                        base_url=purl,
                        provider=preset_key,
                        headers=dict(matched_headers),
                        connection_id=conn_id,
                        display_name=pname or conn_id,
                        model_label=str(md.get("label") or ""),
                        context_window=cw,
                        max_output_tokens=mo,
                        capabilities=caps,
                        use_custom_protocol=bool(raw_p.get("useCustomProtocol", False)),
                        reasoning_efforts=tuple(
                            lv for lv in REASONING_LEVELS
                            if lv in (raw_p.get("reasoningEfforts") or ())
                        ),
                    ))
                imp_origin = str(raw_p.get("origin") or (matched.get("origin") if matched else "") or "user")
                if imp_origin == "magpie":
                    continue
                if imp_origin not in {"user", "project"}:
                    imp_origin = "user"
                new_groups.append({"id": conn_id, "items": items, "raw_key": use_key, "origin": imp_origin})

            if warnings:
                warnings.append("模型分区未写入，已保留本机全部连接。请补全后重试。")
                return
            if new_groups:
                imp_origins = tuple(dict.fromkeys(str(g.get("origin") or "user") for g in new_groups))
                ok_p, err_p = self._persist_all_provider_groups(new_groups, origins=imp_origins)
                if not ok_p:
                    warnings.append(f"模型提供商保存失败：{err_p}")
                else:
                    self._save_disabled_providers(disabled_ids)
                    runtime = getattr(w, "_model_runtime", None)
                    if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
                        runtime.sync_disabled_providers()

    def _import_comfyui(self, data, warnings):
        # ComfyUI
        if isinstance(data.get("comfyui"), dict):
            ok_c, err_c = self._apply_comfyui_dict({**data["comfyui"], "section": "both"})
            if not ok_c:
                warnings.append(f"ComfyUI 配置未完全导入：{err_c}")

    def _import_mcp(self, data, warnings):
        w = self._window
        # MCP servers + per-tool disabled state
        if isinstance(data.get("mcp"), list):
            for item in data["mcp"]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                origin = str(item.get("origin") or "user").strip()
                layer = mcp_config_layer(origin)
                try:
                    force_disabled = False
                    if origin != "bundled":
                        kind = "http" if str(item.get("type") or "") == "http" else "stdio"
                        cmd = str(item.get("cmd") or "").strip()
                        raw_kv = str(item.get("kv") or "")
                        if cmd:
                            definition, same_mcp_target = self._mcp_definition_for_save(
                                name, layer, kind, cmd, raw_kv, importing=True)
                            if not same_mcp_target:
                                force_disabled = True
                                definition["enabled"] = False
                                warnings.append(
                                    f"导入的新建或变更的 MCP 服务「{name}」默认停用，请核对后手动启用"
                                )
                            upsert_mcp_server(
                                w.project,
                                name,
                                definition,
                                user_config=getattr(w, "user_config_path", None),
                                layer=layer,
                            )
                    set_mcp_server_enabled(
                        w.project,
                        name,
                        False if force_disabled else bool(item.get("enabled", True)),
                        user_config=getattr(w, "user_config_path", None),
                        layer=layer,
                    )
                    if isinstance(item.get("tools"), list):
                        disabled_tools = [
                            str(t.get("name") or "").strip()
                            for t in item["tools"]
                            if isinstance(t, dict) and t.get("enabled") is False and str(t.get("name") or "").strip()
                        ]
                        set_mcp_disabled_tools(
                            w.project,
                            name,
                            disabled_tools,
                            user_config=getattr(w, "user_config_path", None),
                            layer=layer,
                        )
                    refresh_window_mcp(w, (name,))
                except Exception as exc:
                    warnings.append(f"MCP 服务「{name}」导入失败：{exc}")

    def _import_trust_dirs(self, data, warnings):
        from codepulse.permission.persist import replace_local_directories

        replace_local_directories(self._window.project, data["trustDirs"])
        self._reload_live_permission()

    def _import_rules(self, data, warnings):
        from codepulse.permission.persist import import_user_rules

        skipped = import_user_rules(self._user_data_dir(), data["policyRules"])
        if skipped:
            warnings.append("权限规则未写入，已保留原规则。请手动确认新增的允许规则 " + "、".join(skipped))
            return
        self._reload_live_permission()

    @Slot(result=str)
    def resetPreferences(self) -> str:
        defaults = Preferences()
        cur = self._preferences
        theme_changed = defaults.theme != cur.theme
        updated = replace(
            cur,
            capability_mode=defaults.capability_mode,
            queue_send_mode=defaults.queue_send_mode,
            send_shortcut=defaults.send_shortcut,
            notify_on_complete=defaults.notify_on_complete,
            prevent_sleep_during_turn=defaults.prevent_sleep_during_turn,
            reply_review_enabled=defaults.reply_review_enabled,
            auto_checkpoints_enabled=defaults.auto_checkpoints_enabled,
            theme=defaults.theme,
            chat_font_family=defaults.chat_font_family,
            chat_font_size=defaults.chat_font_size,
            ui_font_size=defaults.ui_font_size,
            code_font_size=defaults.code_font_size,
            code_word_wrap=defaults.code_word_wrap,
            glass_opacity=defaults.glass_opacity,
            wallpaper_effects_enabled=defaults.wallpaper_effects_enabled,
            startup_animation=defaults.startup_animation,
            stream_animation=defaults.stream_animation,
            auto_scroll_chat=defaults.auto_scroll_chat,
            smooth_scroll=defaults.smooth_scroll,
            scrollbar_width=defaults.scrollbar_width,
            show_usage=defaults.show_usage,
            show_thinking=defaults.show_thinking,
            expand_activity_details=defaults.expand_activity_details,
            custom_instructions=defaults.custom_instructions,
            auto_memory_enabled=defaults.auto_memory_enabled,
            default_reasoning_level=defaults.default_reasoning_level,
            auto_compact_enabled=defaults.auto_compact_enabled,
            enabled_tools=defaults.enabled_tools,
            permission_mode=defaults.permission_mode,
            confirm_full_access=defaults.confirm_full_access,
            os_sandbox_enabled=defaults.os_sandbox_enabled,
            terminal_shell=defaults.terminal_shell,
            terminal_scrollback=defaults.terminal_scrollback,
            proxy_url=defaults.proxy_url,
        )
        if not self._commit_preferences(updated, theme_changed=theme_changed):
            return json.dumps({"ok": False, "error": "恢复默认偏好失败"}, ensure_ascii=False)
        settings = getattr(self._window, "_settings", None)
        if settings is not None:
            try:
                settings.remove("shortcuts/custom_json")
                settings.remove("network/no_proxy")
                settings.sync()
            except Exception:
                pass
        self._reset_no_proxy_env()
        apply_window_shortcuts(self._window)
        return json.dumps({"ok": True, "state": self.build_initial_state()}, ensure_ascii=False)

    # ── Account & SSO Profile ───────────────────────────────────────────

    def _account_controller(self):
        getter = getattr(self._window, "account_controller", None)
        return getter() if callable(getter) else None

    def _build_account_state(self) -> dict[str, Any]:
        controller = self._account_controller()
        if controller is None:
            return {
                "signedIn": False,
                "account": None,
                "displayName": "未登录",
                "loggingIn": False,
                "loginState": "idle",
                "statusText": "",
                "lastError": "",
                "serverUrl": "http://127.0.0.1:8765",
                "isLocalServer": True,
                "encryption": "DPAPI + AES-256-GCM",
            }
        return controller.snapshot()

    def push_account_state(self) -> None:
        if not _dsw().isValid(self):
            return
        try:
            self.accountStateChanged.emit(
                json.dumps(self._build_account_state(), ensure_ascii=False)
            )
        except RuntimeError:
            pass

    def _account_command(self, action, **params):
        from codepulse.desktop.settings.settings_services import account_command
        return json.dumps(account_command(self._account_controller(), action, **params), ensure_ascii=False)

    @Slot(bool, result=str)
    def accountStartLogin(self, switch_account: bool) -> str:
        return self._account_command("login", switch=switch_account)

    @Slot(result=str)
    def accountCancelLogin(self) -> str:
        return self._account_command("cancel")

    @Slot(result=str)
    def accountSignOut(self) -> str:
        return self._account_command("logout")

    @Slot(str, result=str)
    def accountSaveNickname(self, nickname: str) -> str:
        return self._account_command("profile", nickname=str(nickname or "").strip())

    @Slot(result=str)
    def accountPickAvatar(self) -> str:
        controller = self._account_controller()
        if controller is None:
            return json.dumps({"ok": False, "error": "当前窗口未启用账号系统"}, ensure_ascii=False)
        if controller.current_account() is None:
            return json.dumps({"ok": False, "error": "请先登录后再设置头像"}, ensure_ascii=False)
        parent = self._dialog if _dsw().isValid(self._dialog) else self._window
        path, _ = _dsw().QFileDialog.getOpenFileName(
            parent,
            "选择头像图片",
            "",
            "图片文件 (*.png *.jpg *.jpeg *.webp)",
        )
        if not path:
            return json.dumps({"ok": False, "canceled": True}, ensure_ascii=False)
        try:
            from codepulse.desktop.settings.desktop_login import avatar_file_to_data_url
            data_url = avatar_file_to_data_url(path)
            return self._account_command("profile", avatar_url=data_url)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    @Slot(result=str)
    def accountClearAvatar(self) -> str:
        return self._account_command("profile", avatar_url="")

    @Slot(str, result=str)
    def accountSetServerUrl(self, server_url: str) -> str:
        return self._account_command("server", url=server_url)



__all__ = ['SnapshotAccountBridgeMixin']
