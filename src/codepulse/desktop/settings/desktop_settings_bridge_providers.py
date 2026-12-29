"""Provider discovery, probing, editing, and persistence slots for :class:`SettingsWebBridge`."""
from __future__ import annotations

from dataclasses import replace
import json
import os
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from codepulse.config import (
    ConfigError,
    ProviderConfig,
    _expand_api_key,
    _expand_env_refs,
    _valid_provider_base_url,
    config_version,
    provider_write_guard,
)
from codepulse.http_redirects import same_http_origin
from codepulse.media.image_generation import read_mapping
from codepulse.provider_catalog import (
    is_loopback_url,
    model_display_name,
    model_selector_labels,
    normalize_base_url,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
    suggested_models,
)
from codepulse.reasoning import REASONING_LEVELS, can_disable_thinking


def _dsw() -> Any:
    mod = sys.modules.get("codepulse.desktop.settings.desktop_settings_web")
    if mod is None:
        from codepulse.desktop.settings import desktop_settings_web as mod
    return mod


class ProvidersBridgeMixin:
    # ── Providers ───────────────────────────────────────────────────────

    @Slot(int, str)
    def testProvider(self, index: int, req_id: str) -> None:
        if not (0 <= index < len(self._provider_groups)):
            self.providerProbeDone.emit(req_id, False, 0, "未找到对应模型提供商")
            return
        group = self._provider_groups[index]
        if group.get("untrusted"):
            self.providerProbeDone.emit(req_id, False, 0, "请先检查并保存项目模型的连接设置。")
            return
        cfg = group["items"][0]
        group_id = group["id"]
        self._spawn_provider_probe(cfg, req_id, group_id=group_id)

    @Slot(str, str, str, result=str)
    def resolveModelMeta(self, provider_key: str, protocol: str, model_id: str) -> str:
        proto = protocol if protocol in {"openai-compat", "openai", "anthropic"} else "openai-compat"
        return json.dumps(_dsw()._model_meta_dict(str(provider_key or ""), proto, str(model_id or "")), ensure_ascii=False)

    def _resolve_draft_key(self, raw_key: str, idx: int, preset_key: str, endpoint: str, protocol: str) -> tuple[str, dict[str, str]]:
        """Resolve typed/masked/env api_key and preserved headers from an existing group."""
        key = _dsw()._clean_credential_text(raw_key)
        headers: dict[str, str] = {}
        preset = resolve_provider(preset_key) if preset_key else None
        target = endpoint or (preset.base_url if preset else "") or ""
        if idx < -1 or idx >= len(self._provider_groups):
            raise ConfigError("模型提供商已变更，请刷新后重试。")
        if idx >= 0:
            grp = self._provider_groups[idx]
            first = grp["items"][0]
            previous = first.base_url or ""
            same_route = (not grp.get("untrusted") and first.protocol == protocol
                          and ((not previous and not target and first.provider == preset_key)
                               or same_http_origin(previous, target)))
            masked_key = str(grp.get("masked_key") or "")
            reuse = not key or (bool(masked_key) and key == masked_key)
            if not reuse and "•" in key:
                raise ConfigError("API 密钥包含脱敏占位符（•），请清空输入框后重新粘贴完整的 API Key。")
            if same_route:
                headers = dict(first.headers or {})
                if reuse:
                    key = str(grp["raw_key"] or first.api_key or "")
            elif reuse:
                if (preset.api_key_required if preset else not is_loopback_url(target)):
                    raise ConfigError("连接地址或协议有变化，请重新填写 API Key。")
                key = "local"
        elif "•" in key:
            raise ConfigError("请填写完整的 API Key，不要包含脱敏占位符（•）。")
        if not key:
            if (preset is not None and preset.api_key_env and os.environ.get(preset.api_key_env, "").strip()
                    and (not endpoint or same_http_origin(preset.base_url or "", target))):
                key = "${" + preset.api_key_env + "}"
        return key, headers

    @staticmethod
    def _validate_url_text(url: str) -> None:
        if url and not _valid_provider_base_url(url):
            raise ConfigError("API 地址需要以 http:// 或 https:// 开头。")

    @staticmethod
    def _parse_token_limit(raw: Any, title: str) -> int | None:
        text = str(raw or "").strip()
        if not text:
            return None
        if not text.isdigit() or int(text) <= 0:
            raise ConfigError(f"{title}必须是正整数（留空表示按模型自动推断）。")
        val = int(text)
        if val > 10_000_000:
            raise ConfigError(f"{title}不能超过 10000000（留空表示按模型自动推断）。")
        return val

    @Slot(str, str)
    def fetchProviderModels(self, draft_json: str, req_id: str) -> None:
        try:
            data = json.loads(draft_json)
            idx = int(data.get("index", -1))
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or "openai-compat")
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                protocol = "openai-compat"
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _dsw()._clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("请先填写 API 地址。")
            api_key, headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key and key_required:
                raise ConfigError("请先填写 API 密钥。")
            if api_key and not api_key.startswith("${") and not _dsw()._KEY_CHARSET.fullmatch(api_key):
                raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")
            endpoint = raw_url or (preset.base_url if preset is not None else None) or None
            if endpoint and not use_custom_protocol:
                endpoint = normalize_base_url(endpoint, protocol=protocol) or None
            expanded_key = _expand_api_key(api_key or "local", 0)
            expanded_headers = {k: _expand_env_refs(v, "headers") for k, v in headers.items()}
            cfg = ProviderConfig(
                name="catalog",
                protocol=protocol,  # type: ignore[arg-type]
                api_key=expanded_key,
                model="",
                base_url=endpoint,
                headers=expanded_headers,
            )
        except (ConfigError, ValueError) as exc:
            self.providerModelsFetched.emit(req_id, False, "[]", str(exc) or "请先填写有效的 API 地址与密钥。")
            return

        def worker() -> None:
            try:
                models = _dsw().list_provider_models(cfg)
                if not models:
                    raise ConfigError("该接口未返回任何模型，请在下方手动输入模型 ID。")
                payload = [_dsw()._model_meta_dict(preset_key, protocol, m) for m in models]
            except Exception as exc:
                msg = str(exc) or f"{type(exc).__name__}"
                if cfg.api_key and cfg.api_key != "local":
                    msg = msg.replace(cfg.api_key, "••••")
                self._emit_if_alive(self.providerModelsFetched, req_id, False, "[]", msg[:400])
                return
            self._emit_if_alive(self.providerModelsFetched, req_id, True, json.dumps(payload, ensure_ascii=False), "")

        threading.Thread(target=worker, daemon=True, name="settings-provider-catalog").start()

    @Slot(str, str)
    def testProviderDraft(self, draft_json: str, req_id: str) -> None:
        try:
            data = json.loads(draft_json)
            idx = int(data.get("index", -1))
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            name = str(data.get("name") or (preset.label if preset else "test-provider")).strip() or "test-provider"
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or _dsw()._infer_protocol(str(data.get("url") or ""), name))
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                protocol = "openai-compat"
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _dsw()._clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("自定义接入需要填写接口地址")
            api_key, headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key and key_required:
                raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
            if api_key and not api_key.startswith("${") and not _dsw()._KEY_CHARSET.fullmatch(api_key):
                raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")
            endpoint = raw_url or (preset.base_url if preset is not None else None) or None
            if endpoint and not use_custom_protocol:
                endpoint = normalize_base_url(endpoint, protocol=protocol) or None
            model_id = str(data.get("model") or "").strip()
            if not model_id:
                models = [str(m).strip() for m in (data.get("customModels") or []) if str(m).strip()]
                if models:
                    model_id = models[0]
            if not model_id and preset is not None:
                sugg = suggested_models(preset.key)
                if sugg:
                    model_id = sugg[0]
            if not model_id:
                raise ConfigError("请先填写模型名称，再测试连接。")
            expanded_key = _expand_api_key(api_key or "local", 0)
            expanded_headers = {k: _expand_env_refs(v, "headers") for k, v in headers.items()}
            cfg = ProviderConfig(
                name=name,
                protocol=protocol,  # type: ignore[arg-type]
                api_key=expanded_key,
                model=model_id,
                base_url=endpoint,
                headers=expanded_headers,
                provider=preset_key,
                use_custom_protocol=use_custom_protocol,
            )
        except (ConfigError, ValueError) as exc:
            self.providerProbeDone.emit(req_id, False, 0, str(exc))
            return
        self._spawn_provider_probe(cfg, req_id, group_id=None)

    def _spawn_provider_probe(self, cfg: ProviderConfig, req_id: str, *, group_id: str | None) -> None:
        def worker() -> None:
            started = time.perf_counter()
            try:
                ok, msg = _dsw().probe_provider(cfg)
            except Exception as exc:
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            ms = max(1, int((time.perf_counter() - started) * 1000))
            clean_msg = str(msg or "")
            if cfg.api_key and cfg.api_key != "local":
                clean_msg = clean_msg.replace(cfg.api_key, "••••")
            title = model_display_name(cfg)
            if ok and group_id:
                with self._state_lock:
                    self._provider_latencies[group_id] = ms
            self._emit_if_alive(
                self.providerProbeDone,
                req_id,
                bool(ok),
                ms,
                f"{title} · {clean_msg[:360]}" if clean_msg else title,
            )

        threading.Thread(target=worker, daemon=True, name="settings-provider-probe").start()

    @Slot(str, result=str)
    def saveProviderFull(self, payload_json: str) -> str:
        """Full 1:1 provider validation & persistence matching ProviderEditor.collect_all()."""
        return self._save_provider(payload_json, legacy=False)

    def _save_provider(self, payload_json: str, *, legacy: bool) -> str:
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                raise ConfigError("配置格式无效")
            idx = data.get("index", -1)
            if type(idx) is not int or idx < -1 or idx >= len(self._provider_groups):
                raise ConfigError("模型提供商已变更，请刷新后重试。")
            if legacy:
                name = data.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise ConfigError("请填写提供商名称")
                name = name.strip()
                group = self._provider_groups[idx] if idx >= 0 else None
                first = group["items"][0] if group else None
                models = data.get("customModels", [])
                if not isinstance(models, list) or not all(isinstance(model, str) for model in models):
                    raise ConfigError("模型列表格式无效")
                data = {
                    "displayName": name, "origin": data.get("origin"), "url": data.get("url"),
                    "apiKey": data.get("apiKey"), "providerKey": first.provider if first else "",
                    "providerId": group["id"] if group else _dsw()._slugify_provider_id(
                        name, {g["id"] for g in self._provider_groups}),
                    "protocol": first.protocol if first else _dsw()._infer_protocol(str(data.get("url") or ""), name),
                    "models": models or ([item.model for item in group["items"]] if group else []),
                    "useCustomProtocol": first.use_custom_protocol if first else False,
                }
            preset_key = str(data.get("providerKey") or "").strip()
            preset = resolve_provider(preset_key) if preset_key else None
            protocol = preset.protocol if preset is not None else str(data.get("protocol") or "openai-compat")
            if protocol not in {"openai-compat", "openai", "anthropic"}:
                raise ConfigError("请确认模型协议。")
            use_custom_protocol = bool(data.get("useCustomProtocol", False))
            raw_url = _dsw()._clean_credential_text(str(data.get("url") or ""))
            self._validate_url_text(raw_url)
            if preset is None and not raw_url:
                raise ConfigError("自定义接入需要填写接口地址")
            base_url = raw_url or (preset.base_url if preset is not None else None) or None
            if base_url and not use_custom_protocol:
                base_url = normalize_base_url(base_url, protocol=protocol) or None

            api_key, existing_headers = self._resolve_draft_key(str(data.get("apiKey") or ""), idx, preset_key, raw_url, protocol)
            key_required = preset.api_key_required if preset is not None else not is_loopback_url(raw_url)
            if not api_key:
                if key_required:
                    raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
                api_key = "local"
            elif not api_key.startswith("${") and not _dsw()._KEY_CHARSET.fullmatch(api_key):
                raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")

            # Validate env-var expansion before writing anything to disk
            _expand_api_key(api_key, 0)
            for k, v in existing_headers.items():
                _expand_env_refs(v, f"headers.{k}")

            raw_models = data.get("models")
            if not isinstance(raw_models, list) or not raw_models:
                raise ConfigError("请至少添加一个模型。")

            groups = [dict(g, items=list(g["items"])) for g in self._provider_groups]
            is_edit = 0 <= idx < len(groups)
            if is_edit and str(groups[idx].get("origin") or "") == "magpie":
                raise ConfigError("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中修改或断开。")
            target_origin = (
                str(groups[idx].get("origin") or "user")
                if is_edit
                else ("project" if str(data.get("origin") or "") == "project" else "user")
            )
            existing_items: list[ProviderConfig] = groups[idx]["items"] if is_edit else []
            editing_first: ProviderConfig | None = existing_items[0] if existing_items else None
            others_flat = [cfg for i, g in enumerate(groups) if i != idx for cfg in g["items"]]
            other_conn_ids = {(item.connection_id or item.name) for item in others_flat}
            taken_names = {item.name for item in others_flat}

            raw_custom_id = str(data.get("providerId") or "").strip()
            display_name_in = str(data.get("displayName") or "").strip()
            if preset is not None:
                if editing_first is not None:
                    connection_id = editing_first.connection_id or editing_first.name
                else:
                    connection_id = _dsw()._slugify_provider_id(preset.key, set(other_conn_ids))
            elif raw_custom_id:
                connection_id = raw_custom_id
            else:
                host = urlsplit(base_url or "").hostname or ""
                connection_id = _dsw()._slugify_provider_id(host or display_name_in or "custom", set(other_conn_ids))

            legacy_id = editing_first is not None and connection_id == (editing_first.connection_id or editing_first.name)
            if not legacy_id and not re.fullmatch(r"[a-z][a-z0-9._-]*", connection_id):
                raise ConfigError("Provider ID 需以小写字母开头，只能包含字母、数字、点、连字符和下划线。")
            if connection_id in other_conn_ids:
                raise ConfigError("Provider ID 已存在，请更换一个。")

            label = display_name_in or (preset.label if preset is not None else connection_id)
            originals_by_model = {item.model: item for item in existing_items}
            conn_cap_overrides = data.get("capabilityOverrides")
            if not isinstance(conn_cap_overrides, dict):
                conn_cap_overrides = {}
            advanced_changed = bool(data.get("advancedChanged", False))
            raw_efforts = data.get("reasoningEfforts")
            efforts_tuple = (
                tuple(lv for lv in REASONING_LEVELS if lv in raw_efforts)
                if isinstance(raw_efforts, list)
                else None
            )

            seen_models: set[str] = set()
            result_items: list[ProviderConfig] = []
            for m_idx, m_obj in enumerate(raw_models):
                if isinstance(m_obj, str):
                    m_obj = {"id": m_obj}
                if not isinstance(m_obj, dict) or not isinstance(m_obj.get("id"), str):
                    raise ConfigError("模型 ID 必须是文字。")
                model_id = str(m_obj.get("id") or "").strip()
                if not model_id:
                    raise ConfigError("模型 ID 不能为空。")
                if model_id in seen_models:
                    raise ConfigError(f"模型 {model_id} 重复，请移除重复项。")
                seen_models.add(model_id)

                original = originals_by_model.get(model_id)
                base_cfg = original or (
                    editing_first.for_model(model_id)
                    if editing_first is not None
                    else ProviderConfig(
                        name=connection_id,
                        protocol=protocol,  # type: ignore[arg-type]
                        api_key=api_key,
                        model=model_id,
                        base_url=base_url,
                        provider=preset_key,
                        headers=dict(existing_headers),
                    )
                )
                entry_name = original.name if original is not None else (
                    connection_id if m_idx == 0 else f"{connection_id}-{m_idx + 1}"
                )
                if legacy and not is_edit:
                    entry_name = label if len(raw_models) == 1 else f"{label}-{model_id}"
                base_entry_name = entry_name
                suffix = 2
                while entry_name in taken_names:
                    entry_name = f"{base_entry_name}-{suffix}"
                    suffix += 1
                taken_names.add(entry_name)

                default_lbl = model_selector_labels(preset_key, model_id)[1]
                custom_lbl = str(m_obj.get("label") or "").strip()
                stored_lbl = custom_lbl if (custom_lbl and custom_lbl != default_lbl) else ""

                changes: dict[str, Any] = {
                    "name": entry_name,
                    "model": model_id,
                    "protocol": protocol,
                    "api_key": api_key,
                    "headers": dict(existing_headers),
                    "base_url": base_url,
                    "provider": preset_key,
                    "connection_id": connection_id,
                    "display_name": label,
                    "model_label": stored_lbl,
                    "use_custom_protocol": use_custom_protocol,
                    "origin": target_origin,
                    "untrusted": False,
                }
                if protocol != "openai-compat":
                    changes["prompt_cache"] = "auto"

                inferred_caps = resolve_capabilities(protocol, provider=preset_key, model=model_id)
                model_preset = resolve_model(preset_key, model_id)
                if original is None:
                    changes["context_window"] = model_preset.context_window if model_preset else None
                    changes["max_output_tokens"] = model_preset.max_output_tokens if model_preset else None
                    changes["capabilities"] = inferred_caps
                    changes["capabilities_explicit"] = False
                elif original.protocol != protocol or original.provider != preset_key:
                    changes["capabilities"] = inferred_caps

                # Connection-level capability overrides (custom mode)
                if conn_cap_overrides:
                    merged = set(changes.get("capabilities", base_cfg.capabilities))
                    for cap_k, cap_on in conn_cap_overrides.items():
                        if cap_on:
                            merged.add(str(cap_k))
                        else:
                            merged.discard(str(cap_k))
                    changes["capabilities"] = frozenset(merged)
                    changes["capabilities_explicit"] = True

                # Per-model capacity & capability overrides (only when explicitly modified)
                if m_obj.get("contextWindowModified"):
                    changes["context_window"] = self._parse_token_limit(m_obj.get("contextWindow"), "上下文窗口")
                if m_obj.get("maxOutputTokensModified"):
                    changes["max_output_tokens"] = self._parse_token_limit(m_obj.get("maxOutputTokens"), "输出上限")
                if m_obj.get("visionModified") or m_obj.get("thinkingModified"):
                    merged_m = set(changes.get("capabilities", base_cfg.capabilities))
                    if m_obj.get("visionModified"):
                        if m_obj.get("vision"):
                            merged_m.add("vision")
                        else:
                            merged_m.discard("vision")
                    if m_obj.get("thinkingModified"):
                        if m_obj.get("thinking"):
                            merged_m.add("thinking")
                        else:
                            merged_m.discard("thinking")
                    changes["capabilities"] = frozenset(merged_m)
                    changes["capabilities_explicit"] = True

                if advanced_changed and efforts_tuple is not None:
                    changes["reasoning_efforts"] = efforts_tuple
                if m_obj.get("reasoningDialectModified"):
                    raw_dialect = str(m_obj.get("reasoningDialect") or "").strip().lower()
                    if raw_dialect in ("", "auto"):
                        changes["reasoning_dialect"] = ""
                    elif raw_dialect == "effort":
                        changes["reasoning_dialect"] = "effort"
                    elif raw_dialect == "budget":
                        if protocol != "openai-compat":
                            raise ConfigError(f"模型 {model_id} 的 thinking_budget 方言仅适用于 openai-compat 协议。")
                        changes["reasoning_dialect"] = "budget"
                    else:
                        raise ConfigError(f"模型 {model_id} 的推理方言 {raw_dialect!r} 无效。")
                if m_obj.get("reasoningEffortsModified"):
                    raw_m_eff = m_obj.get("reasoningEfforts") or ()
                    changes["reasoning_efforts"] = tuple(
                        lv for lv in REASONING_LEVELS if lv in raw_m_eff
                    )
                if protocol != "openai-compat" and changes.get("reasoning_dialect", base_cfg.reasoning_dialect) == "budget":
                    changes["reasoning_dialect"] = ""

                updated = replace(base_cfg, **changes)
                if (
                    updated.context_window is not None
                    and updated.max_output_tokens is not None
                    and updated.max_output_tokens > updated.context_window
                ):
                    raise ConfigError(
                        f"模型 {model_id} 的输出上限（{updated.max_output_tokens}）"
                        f"不能大于上下文窗口（{updated.context_window}）。"
                    )
                if updated.thinking is False and not can_disable_thinking(updated):
                    raise ConfigError(f"模型 {model_id} 不支持关闭思考，请选择使用模型默认或开启。")
                result_items.append(updated)

            old_connection_id = str(groups[idx].get("id") or "") if is_edit else ""
            if is_edit:
                groups[idx] = {**groups[idx], "id": connection_id, "items": result_items, "raw_key": api_key, "origin": target_origin, "untrusted": False}
            else:
                groups.append({"id": connection_id, "items": result_items, "raw_key": api_key, "origin": target_origin, "untrusted": False})

            ok, err = self._persist_all_provider_groups(groups, origins=(target_origin,))
            if not ok:
                raise ConfigError(err)
        except (ConfigError, ValueError, TypeError, OverflowError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        self._invalidate_quota_if_loaded(connection_id)
        if old_connection_id and old_connection_id != connection_id:
            self._invalidate_quota_if_loaded(old_connection_id)
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)

    def _persist_all_provider_groups(
        self,
        groups: list[dict[str, Any]],
        *,
        origins: tuple[str, ...] | None = None,
    ) -> tuple[bool, str]:
        """Persist non-managed provider groups back to their own origin files.

        - Entries with ``origin="magpie"`` are never written into ``config.yaml``.
        - ``origins`` restricts disk writes to the layer(s) actually touched by an
          add / edit / delete action so editing a user provider never modifies or
          creates a project ``.codepulse/config.yaml`` (and vice versa).
        """
        w = self._window
        total_remaining = sum(len(grp.get("items") or ()) for grp in groups)
        if total_remaining == 0:
            return False, "请至少保留一个模型提供商"

        target_origins = list(dict.fromkeys(origins)) if origins else ["user", "project"]
        writes = {}
        versions = {}
        try:
            for origin in target_origins:
                if origin == "magpie":
                    continue
                if origin not in {"user", "project"}:
                    origin = "user"
                path = self._provider_file_for_origin(origin)
                flat = [cfg for grp in groups if (grp.get("origin") or "user") == origin
                        for cfg in grp["items"]]
                original = [cfg for grp in self._provider_groups if (grp.get("origin") or "user") == origin
                            for cfg in grp["items"]]
                if not flat and not original and not path.is_file():
                    continue
                if path not in self._provider_versions:
                    return False, "模型配置来源已改变，请重新打开设置后再保存。"
                versions[path] = config_version(path)
                writes[path] = (original, flat)

            with provider_write_guard(versions):
                for path in writes:
                    if self._provider_versions[path] is None or self._provider_version(path) != self._provider_versions[path]:
                        return False, "模型配置已被其他窗口或程序修改，请重新打开设置后再保存。"
                for path, (original, flat) in writes.items():
                    _dsw().save_providers(
                        w.project, flat,
                        user_config=getattr(w, "user_config_path", None),
                        expected_version=versions[path], config_path=path,
                        trust_path=getattr(w, "config_trust_path", None),
                        allow_empty=not flat, original_providers=original,
                    )
                    self._provider_versions[path] = self._provider_version(path)
            w._reload_model_config()
            if getattr(w, "_model_config_watch", None) is not None:
                w._model_config_watch.reset()
        except (OSError, ConfigError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    def _credential_for_entries(self, entries: list[ProviderConfig]) -> str | None:
        """Preserve `${ENV_VAR}` placeholder when opening an existing provider in ProviderEditor."""
        if not entries or any(c.untrusted for c in entries):
            return None
        try:
            origin = str(getattr(entries[0], "origin", "") or "user")
            if origin == "magpie":
                return None
            path = self._provider_file_for_origin(origin)
            if not path.is_file():
                return None
            data = read_mapping(path)
            for raw in data.get("providers") or ():
                if isinstance(raw, dict) and (raw.get("name") or raw.get("use")) == entries[0].name:
                    value = raw.get("api_key", "")
                    if isinstance(value, str) and "$" in value and os.path.expandvars(value) == entries[0].api_key:
                        return value
                    if value is None or not str(value).strip():
                        preset = resolve_provider(str(raw.get("use") or ""))
                        if (preset is not None and preset.api_key_required and preset.api_key_env
                                and os.environ.get(preset.api_key_env, "").strip() == entries[0].api_key):
                            return "${" + preset.api_key_env + "}"
        except Exception:
            pass
        return None

    @Slot(int)
    def openProviderEditor(self, index: int) -> None:
        """Open the full native ProviderEditorPanel (presets, protocols, /models picker, per-model caps)."""
        QTimer.singleShot(0, self, lambda idx=int(index): self._open_native_provider_editor(idx))

    def _open_native_provider_editor(self, index: int) -> None:
        if not self._alive or not _dsw().isValid(self._dialog):
            return
        existing_dlg = self._provider_dialog
        if existing_dlg is not None and _dsw().isValid(existing_dlg) and existing_dlg.isVisible():
            existing_dlg.raise_()
            existing_dlg.activateWindow()
            return

        from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
        from codepulse.desktop.settings.desktop_settings_style import (
            bind_crisp_surfaces,
            finish_surface,
            style_combo_popups,
        )
        from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, ui_px
        from codepulse.glass.dialog import GlassDialog

        self._build_provider_groups()
        is_edit = 0 <= index < len(self._provider_groups)
        editing_entries: list[ProviderConfig] = (
            list(self._provider_groups[index]["items"]) if is_edit else []
        )
        all_existing: list[ProviderConfig] = []
        for grp in self._provider_groups:
            all_existing.extend(grp["items"])
        credential = self._credential_for_entries(editing_entries)

        dlg = GlassDialog(self._dialog, acrylic=False)
        dlg.setObjectName("settingsProviderEditorDialog")
        dlg.corner_radius = 14
        dlg.setWindowTitle("编辑模型提供商" if is_edit else "添加模型提供商")
        dlg.setModal(True)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)

        header = QFrame(dlg)
        header.setObjectName("settingsTitleBar")
        set_ui_height(header, 44)
        hbox = QHBoxLayout(header)
        hbox.setContentsMargins(ui_px(20), 0, ui_px(12), 0)
        title_lbl = QLabel("编辑模型提供商" if is_edit else "添加模型提供商", header)
        title_lbl.setObjectName("settingsSectionLabel")
        hbox.addWidget(title_lbl, 1)
        close_btn = QPushButton("×", header)
        close_btn.setObjectName("settingsClose")
        set_ui_size(close_btn, 28)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip("关闭 · Esc")
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.clicked.connect(dlg.reject)
        hbox.addWidget(close_btn, 0)
        outer.addWidget(header)

        scroll = QScrollArea(dlg)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)

        host = QWidget()
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(ui_px(14), ui_px(10), ui_px(14), ui_px(14))
        host_layout.setSpacing(0)
        scroll.setWidget(host)

        saved_flag = [False]

        def _on_save(entries: list[ProviderConfig]) -> bool:
            groups = [dict(g, items=list(g["items"])) for g in self._provider_groups]
            if is_edit and str(groups[index].get("origin") or "") == "magpie":
                panel.editor._status.setText("Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中修改或断开。")
                return False
            target_origin = str(groups[index].get("origin") or "user") if is_edit else "user"
            tagged_entries = [replace(e, origin=target_origin, untrusted=False) for e in entries]
            if is_edit:
                if tagged_entries:
                    conn_id = tagged_entries[0].connection_id or tagged_entries[0].name
                    groups[index] = {**groups[index], "id": conn_id, "items": tagged_entries, "origin": target_origin, "untrusted": False}
                else:
                    if len(groups) <= 1:
                        panel.editor._status.setText("至少要保留一个模型提供商。")
                        return False
                    groups.pop(index)
            else:
                if not tagged_entries:
                    panel.editor._status.setText("请至少添加一个模型。")
                    return False
                conn_id = tagged_entries[0].connection_id or tagged_entries[0].name
                groups.append({"id": conn_id, "items": tagged_entries, "origin": target_origin, "untrusted": False})
            ok, err = self._persist_all_provider_groups(groups, origins=(target_origin,))
            if not ok:
                panel.editor._status.setText("尚未保存 · " + err)
                return False
            saved_flag[0] = True
            self.push_external_providers()
            self.stateToast.emit("已更新模型提供商" if is_edit else "已添加模型提供商", "ok")
            return True

        def _on_close():
            if _dsw().isValid(dlg) and dlg.isVisible():
                dlg.accept() if saved_flag[0] else dlg.reject()

        panel = ProviderEditorPanel(
            host,
            existing=all_existing,
            editing=editing_entries,
            credential=credential,
            on_save=_on_save,
            on_close=_on_close,
        )
        host_layout.addWidget(panel)

        finish_surface(dlg, sheet=True)
        style_combo_popups(dlg)
        bind_crisp_surfaces(dlg)
        dlg.set_responsive_size(640, 660, scale_ui_px=False, min_floor_w=420, min_floor_h=380)

        def _on_dlg_finished(_result):
            if self._provider_dialog is dlg:
                self._provider_dialog = None
            if _dsw().isValid(panel):
                panel.editor._autosave.stop()

        dlg.finished.connect(_on_dlg_finished)
        self._provider_dialog = dlg
        dlg.open()
        panel.open()

    @Slot(str, result=str)
    def saveProvider(self, payload_json: str) -> str:
        """Accept the original form fields through the same checks as the full editor."""
        return self._save_provider(payload_json, legacy=True)

    @Slot(int, bool, result=str)
    def toggleProvider(self, index: int, enabled: bool) -> str:
        if not (0 <= index < len(self._provider_groups)):
            return json.dumps({"ok": False, "error": "未找到对应的模型提供商"}, ensure_ascii=False)
        if enabled and self._provider_groups[index].get("untrusted"):
            return json.dumps({"ok": False, "error": "请先检查并保存项目模型的连接设置。"}, ensure_ascii=False)
        conn_id = str(self._provider_groups[index]["id"])
        disabled = self._load_disabled_providers()
        if enabled:
            disabled.discard(conn_id)
        else:
            disabled.add(conn_id)
        self._save_disabled_providers(disabled)
        self._invalidate_quota_if_loaded(conn_id)
        runtime = getattr(self._window, "_model_runtime", None)
        if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
            runtime.sync_disabled_providers()
        if not enabled:
            self._close_quota_login_dialog(conn_id)
        elif self._quota_enabled():
            from codepulse.desktop.plugins.builtin_quota import resume_scnet_sync

            resume_scnet_sync(self._window)
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)

    @Slot(int, result=str)
    def deleteProvider(self, index: int) -> str:
        if not (0 <= index < len(self._provider_groups)):
            return json.dumps({"ok": False, "error": "未找到要删除的提供商"}, ensure_ascii=False)
        removed_grp = self._provider_groups[index]
        removed_origin = str(removed_grp.get("origin") or "user")
        if removed_origin == "magpie":
            return json.dumps({"ok": False, "error": "Magpie 提供商由 ~/.codepulse/magpie.yaml 托管，请在 Magpie 中断开。"}, ensure_ascii=False)
        if len(self._provider_groups) <= 1:
            return json.dumps({"ok": False, "error": "请至少保留一个模型提供商"}, ensure_ascii=False)
        removed_id = str(removed_grp["id"])
        extra_rl_keys = [
            str(getattr(cfg, "name", "") or "")
            for cfg in (removed_grp.get("items") or ())
            if getattr(cfg, "name", "")
        ]
        groups = [dict(g, items=list(g["items"])) for i, g in enumerate(self._provider_groups) if i != index]
        ok, err = self._persist_all_provider_groups(groups, origins=(removed_origin,))
        if not ok:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        self._close_quota_login_dialog(removed_id, clear_profile=True)
        # Deletion semantics: always purge orphaned quota assets even when the plugin is off
        # so re-adding a provider with the same id/host can never inherit stale cookies or budgets.
        from codepulse.provider_quota import clear_provider_quota_settings
        from codepulse.provider_quota_cookie import clear_provider_browser_profile, clear_provider_cookies

        clear_provider_cookies(removed_id)
        clear_provider_browser_profile(removed_id)
        clear_provider_quota_settings(removed_id)
        self._invalidate_quota_if_loaded(removed_id, extra_rate_limit_keys=extra_rl_keys)
        disabled = self._load_disabled_providers()
        if removed_id in disabled:
            disabled.discard(removed_id)
            self._save_disabled_providers(disabled)
            runtime = getattr(self._window, "_model_runtime", None)
            if runtime is not None and hasattr(runtime, "sync_disabled_providers"):
                runtime.sync_disabled_providers()
        rows = self._build_provider_groups()
        overview = self._build_provider_quotas_state(rows)
        return json.dumps({"ok": True, "providers": rows, "providerQuotas": overview}, ensure_ascii=False)



__all__ = ['ProvidersBridgeMixin']
