"""ComfyUI media config, MCP server management, and project policy slots for :class:`SettingsWebBridge`."""
from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request

from PySide6.QtCore import QTimer, Slot

from codepulse.config import (
    ConfigError,
    remove_mcp_server,
    set_mcp_server_enabled,
    set_mcp_tool_enabled,
    upsert_mcp_server,
    user_config_path,
)
from codepulse.desktop.settings.desktop_mcp import (
    mcp_config_layer,
    mcp_server_rows,
    refresh_window_mcp,
)
from codepulse.http_redirects import same_http_origin
from codepulse.mcp import trust as mcp_trust
from codepulse.mcp.catalog_cache import load_cached_tools, resolve_catalog_path
from codepulse.mcp.trust import remember_trust
from codepulse.media import comfyui_image as comfy_img_mod
from codepulse.media import comfyui_presets
from codepulse.media.image_generation import ImageGenerationConfig


def _dsw() -> Any:
    mod = sys.modules.get("codepulse.desktop.settings.desktop_settings_web")
    if mod is None:
        from codepulse.desktop.settings import desktop_settings_web as mod
    return mod


class ComfyUIMcpPolicyBridgeMixin:
    # ── ComfyUI ─────────────────────────────────────────────────────────

    def _saved_comfy_auth(self, target: str, media: str = "image") -> tuple[str, str] | None:
        _ip, _vp, img_raw, vid_raw = self._comfyui_paths_and_sections()
        comfy_img = img_raw.get("comfyui") if isinstance(img_raw.get("comfyui"), dict) else {}
        primary = vid_raw if media == "video" else comfy_img
        secondary = comfy_img if media == "video" else vid_raw
        for sec in (primary, secondary):
            if not isinstance(sec, dict) or not same_http_origin(str(sec.get("base_url") or ""), target):
                continue
            auth = comfy_img_mod.connection_auth(sec)
            if auth:
                return auth
        return None

    def _prepare_comfyui_probe(self, raw_url: str) -> tuple[str, dict[str, str]]:
        normalized = _dsw()._normalize_comfy_url(raw_url)
        clean_base, embedded_auth = comfy_img_mod.split_credentials(normalized)
        clean_base = str(clean_base or "").strip().rstrip("/")
        comfy_img_mod.validate_address(clean_base)
        headers = {"User-Agent": "CodePulse/1.0"}
        auth = embedded_auth or self._saved_comfy_auth(clean_base, "image")
        if auth and auth[0] and auth[1]:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return clean_base, headers

    @staticmethod
    def _run_comfyui_probe(clean_base: str, headers: dict[str, str]) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            req = Request(f"{clean_base}/system_stats", headers=headers)
            with _dsw().urlopen(req, timeout=5.0) as resp:
                status = getattr(resp, "status", 200)
                if status >= 400:
                    return {"ok": False, "error": f"ComfyUI 返回状态码 {status}"}
        except (URLError, OSError, ValueError, Exception) as exc:
            return {"ok": False, "error": f"无法连接 ComfyUI：{exc}"}
        ms = max(1, int((time.perf_counter() - started) * 1000))
        return {"ok": True, "ms": ms, "normalizedUrl": clean_base}

    @Slot(str, result=str)
    def testComfyui(self, raw_url: str) -> str:
        try:
            clean_base, headers = self._prepare_comfyui_probe(raw_url)
        except (ConfigError, ValueError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps(self._run_comfyui_probe(clean_base, headers), ensure_ascii=False)

    @Slot(str, str)
    def testComfyuiAsync(self, raw_url: str, req_id: str) -> None:
        try:
            clean_base, headers = self._prepare_comfyui_probe(raw_url)
        except (ConfigError, ValueError) as exc:
            self._emit_if_alive(self.comfyuiProbeDone, req_id, False, 0, "", str(exc))
            return

        def worker() -> None:
            res = self._run_comfyui_probe(clean_base, headers)
            self._emit_if_alive(
                self.comfyuiProbeDone,
                req_id,
                bool(res.get("ok")),
                int(res.get("ms") or 0),
                str(res.get("normalizedUrl") or ""),
                str(res.get("error") or ""),
            )

        threading.Thread(target=worker, daemon=True, name="settings-comfyui-probe").start()

    @staticmethod
    def _build_comfy_image_config(existing_img: Any, comfy_sec: dict[str, Any]) -> ImageGenerationConfig:
        raw = existing_img if isinstance(existing_img, dict) else {}
        base = ImageGenerationConfig()
        raw_timeout = raw.get("timeout", base.timeout)
        timeout = raw_timeout if type(raw_timeout) is int else base.timeout
        return ImageGenerationConfig(
            base_url=str(raw.get("base_url") or base.base_url),
            api_key=str(raw.get("api_key") or ""),
            model=str(raw.get("model") or ""),
            size=str(raw.get("size") or base.size),
            quality=str(raw.get("quality") or ""),
            timeout=timeout,
            backend="comfyui",
            comfyui=comfy_sec,
        )

    def _apply_comfyui_dict(self, data: dict[str, Any]) -> tuple[bool, str]:
        section = str(data.get("section") or "both").strip()
        toggle_only = bool(data.get("toggleOnly", False))
        image_enabled = bool(data.get("imageEnabled", True))
        video_enabled = bool(data.get("videoEnabled", True))

        # 1. Update generate_image / generate_video tool enablement in Preferences
        tools = list(self._preferences.enabled_tools)
        for tool_name, flag in (("generate_image", image_enabled), ("generate_video", video_enabled)):
            if flag and tool_name not in tools:
                tools.append(tool_name)
            elif not flag and tool_name in tools:
                tools.remove(tool_name)
        if not tools:
            return False, "至少保留一项启用的内置工具"
        updated = replace(self._preferences, enabled_tools=tuple(tools))
        if not self._commit_preferences(updated, theme_changed=False):
            return False, "保存工具启用状态失败"
        if toggle_only:
            return True, ""

        # 2. Persist real ComfyUI endpoint / preset / workflow into config.yaml
        w = self._window
        img_path, vid_path, existing_img, existing_vid = self._comfyui_paths_and_sections()
        try:
            if section in {"image", "both"}:
                raw_img_in = str(data.get("imageUrl") or data.get("rawUrl") or "").strip()
                if raw_img_in:
                    norm_img = _dsw()._normalize_comfy_url(raw_img_in)
                    clean_img, embedded_auth = comfy_img_mod.split_credentials(norm_img)
                    clean_img = str(clean_img or "").strip().rstrip("/")
                    comfy_img_mod.validate_address(clean_img)

                    img_defaults = deepcopy(existing_img) if isinstance(existing_img, dict) else {}
                    comfy_sec = deepcopy(img_defaults.get("comfyui")) if isinstance(img_defaults.get("comfyui"), dict) else {}
                    if not same_http_origin(str(comfy_sec.get("base_url") or ""), clean_img):
                        comfy_sec.pop("auth_user", None)
                        comfy_sec.pop("auth_password", None)
                    image_mode = str(data.get("imageMode") or "").strip()
                    current_img_preset = str(comfy_sec.get("preset") or "best").strip()
                    image_preset = str(data.get("imagePreset") or current_img_preset or "best").strip()
                    if image_preset not in comfyui_presets.IMAGE_PRESETS:
                        image_preset = "best"

                    if image_mode == "preset" or (not image_mode and comfy_sec.get("profile") == comfyui_presets.PROFILE) or (not image_mode and not comfy_sec.get("workflow")):
                        if comfy_sec.get("profile") == comfyui_presets.PROFILE and comfy_sec.get("workflow"):
                            comfy_sec["base_url"] = clean_img
                            if image_preset != current_img_preset:
                                comfy_sec = comfyui_presets.apply_preset(comfy_sec, "image", preset=image_preset)
                        else:
                            preserved_auth = {
                                k: comfy_sec[k]
                                for k in ("auth_user", "auth_password")
                                if comfy_sec.get(k)
                            }
                            comfy_sec = comfyui_presets.profile_settings("image", address=clean_img, preset=image_preset)
                            comfy_sec.update(preserved_auth)
                    else:
                        comfy_sec["base_url"] = clean_img
                    if embedded_auth:
                        comfy_sec.update(comfy_img_mod.auth_fields(embedded_auth))
                    comfy_img_mod.validate_settings(comfy_sec, require_ready=bool(comfy_sec.get("workflow")))
                    _dsw().save_image_config(
                        img_path,
                        self._build_comfy_image_config(existing_img, comfy_sec),
                        expected=existing_img if isinstance(existing_img, dict) else {},
                        trust_path=getattr(w, "config_trust_path", None),
                    )
                    w._reload_model_config()
                    if getattr(w, "_model_config_watch", None) is not None:
                        w._model_config_watch.reset()

            if section in {"video", "both"}:
                raw_vid_in = str(data.get("videoUrl") or data.get("rawUrl") or "").strip()
                if raw_vid_in:
                    norm_vid = _dsw()._normalize_comfy_url(raw_vid_in)
                    clean_vid, embedded_auth = comfy_img_mod.split_credentials(norm_vid)
                    clean_vid = str(clean_vid or "").strip().rstrip("/")
                    comfy_img_mod.validate_address(clean_vid)

                    vid_cfg = deepcopy(existing_vid) if isinstance(existing_vid, dict) else {}
                    vid_cfg.pop("workflow_name", None)
                    if not same_http_origin(str(vid_cfg.get("base_url") or ""), clean_vid):
                        vid_cfg.pop("auth_user", None)
                        vid_cfg.pop("auth_password", None)
                    video_mode = str(data.get("videoMode") or "").strip()
                    current_vid_preset = str(vid_cfg.get("preset") or "best").strip()
                    video_preset = str(data.get("videoPreset") or current_vid_preset or "best").strip()
                    if video_preset not in comfyui_presets.VIDEO_PRESETS:
                        video_preset = "best"

                    if video_mode == "preset" or (not video_mode and vid_cfg.get("profile") == comfyui_presets.PROFILE) or (not video_mode and not vid_cfg.get("workflow")):
                        if vid_cfg.get("profile") == comfyui_presets.PROFILE and vid_cfg.get("workflow"):
                            vid_cfg["base_url"] = clean_vid
                            if video_preset != current_vid_preset:
                                vid_cfg = comfyui_presets.apply_preset(vid_cfg, "video", preset=video_preset)
                        else:
                            preserved_auth = {
                                k: vid_cfg[k]
                                for k in ("auth_user", "auth_password")
                                if vid_cfg.get(k)
                            }
                            vid_cfg = comfyui_presets.profile_settings("video", address=clean_vid, preset=video_preset)
                            vid_cfg.update(preserved_auth)
                    else:
                        if not vid_cfg.get("workflow"):
                            return False, "当前选择自定义工作流模式，请先导入 ComfyUI API 工作流 JSON，或改用 MiniMax-H3 内置预设。"
                        vid_cfg["base_url"] = clean_vid
                    if embedded_auth:
                        vid_cfg.update(comfy_img_mod.auth_fields(embedded_auth))
                    _dsw().save_video_config(
                        vid_path,
                        vid_cfg,
                        expected=existing_vid if isinstance(existing_vid, dict) else {},
                        trust_path=getattr(w, "config_trust_path", None),
                    )
                    if getattr(w, "_model_config_watch", None) is not None:
                        w._model_config_watch.reset()
        except (ConfigError, OSError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    @Slot(str, result=str)
    def saveComfyui(self, payload_json: str) -> str:
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                return json.dumps({"ok": False, "error": "多模态配置格式无效"}, ensure_ascii=False)
        except ValueError:
            return json.dumps({"ok": False, "error": "多模态配置格式无效"}, ensure_ascii=False)
        ok, err = self._apply_comfyui_dict(data)
        if not ok:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "comfyui": self._build_comfyui_state(),
            "enabledTools": list(self._preferences.enabled_tools),
        }, ensure_ascii=False)

    @Slot(str, str, result=str)
    def importComfyuiWorkflow(self, media: str, raw_url: str) -> str:
        """Import a real ComfyUI API workflow JSON file for image or video generation."""
        kind = "video" if str(media) == "video" else "image"
        normalized = _dsw()._normalize_comfy_url(raw_url)
        clean_url, embedded_auth = comfy_img_mod.split_credentials(normalized)
        clean_url = str(clean_url or "").strip().rstrip("/")
        if not clean_url:
            return json.dumps({"ok": False, "error": "请先填写 ComfyUI 服务地址，再导入工作流。"}, ensure_ascii=False)
        try:
            comfy_img_mod.validate_address(clean_url)
        except ConfigError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        chosen, _ = _dsw().QFileDialog.getOpenFileName(
            self._dialog,
            "选择 ComfyUI API 工作流",
            "",
            "ComfyUI API 工作流 (*.json);;所有文件 (*)",
        )
        if not chosen:
            return json.dumps({"ok": False, "error": ""}, ensure_ascii=False)

        w = self._window
        img_path, vid_path, existing_img, existing_vid = self._comfyui_paths_and_sections()
        auth = embedded_auth or self._saved_comfy_auth(clean_url, kind)
        try:
            workflow = comfy_img_mod.read_workflow(chosen)
            settings = comfy_img_mod.settings_from_workflow(clean_url, workflow, media=kind, auth=auth)
            if kind == "video":
                _dsw().save_video_config(
                    vid_path,
                    settings,
                    expected=existing_vid if isinstance(existing_vid, dict) else {},
                    trust_path=getattr(w, "config_trust_path", None),
                )
            else:
                _dsw().save_image_config(
                    img_path,
                    self._build_comfy_image_config(existing_img, settings),
                    expected=existing_img if isinstance(existing_img, dict) else {},
                    trust_path=getattr(w, "config_trust_path", None),
                )
                w._reload_model_config()
            if getattr(w, "_model_config_watch", None) is not None:
                w._model_config_watch.reset()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "comfyui": self._build_comfyui_state(),
            "message": f"已导入并保存{'视频' if kind == 'video' else '图片'}工作流（{len(workflow)} 个节点）",
        }, ensure_ascii=False)

    # ── MCP ─────────────────────────────────────────────────────────────

    def _confirm_mcp_access(self, action: str, name: str, layer: str, kind: str, endpoint: str) -> bool:
        scope = "用户全局" if layer == "user" else "当前项目"
        effect = "此服务可启动本地程序。" if kind == "stdio" else "此服务可向远程地址发送工具请求。"
        shown = _dsw()._mcp_display_command(kind, endpoint)
        return _dsw()._confirm_settings_access(self._dialog, f"确认{action} MCP 服务",
                                        f"{scope} · {name}\n{shown}\n\n{effect}请核对来源及配置。")

    @Slot(str, str, bool, result=str)
    def toggleMcp(self, name: str, origin: str, enabled: bool) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            expected_file = None
            if enabled:
                path = (user_config_path(getattr(w, "user_config_path", None)) if layer == "user"
                        else Path(w.project) / ".codepulse.yaml")
                expected_file = path.read_bytes()
                item = next((row for row in self._build_mcp_state()
                             if row["name"] == name and row["origin"] == origin), None)
                if item is None or not self._confirm_mcp_access("启用", name, layer, item["type"], item["cmd"]):
                    return json.dumps({"ok": False, "error": "未确认启用 MCP 服务"}, ensure_ascii=False)
            changed = set_mcp_server_enabled(
                w.project,
                name,
                bool(enabled),
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
                expected_file=expected_file,
            )
            if not changed:
                return json.dumps({"ok": False, "error": "配置文件中未找到该服务，可能已被外部修改"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, str, str, bool, result=str)
    def toggleMcpTool(self, name: str, origin: str, tool_name: str, enabled: bool) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            changed = set_mcp_tool_enabled(
                w.project,
                name,
                tool_name,
                bool(enabled),
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if not changed:
                return json.dumps({"ok": False, "error": "配置文件中未找到该 MCP 服务，无法保存工具开关"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, result=str)
    def trustMcp(self, name: str) -> str:
        w = self._window
        project_root = Path(w.project).resolve()
        trust_path = getattr(w, "mcp_trust_path", None) or mcp_trust.DEFAULT_TRUST_PATH
        rows = mcp_server_rows(project_root, user_config=getattr(w, "user_config_path", None), trust_path=trust_path)
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            return json.dumps({"ok": False, "error": f"未找到 MCP 服务：{name}"}, ensure_ascii=False)
        try:
            cfg = row["config"]
            endpoint = cfg.url if cfg.type == "http" else subprocess.list2cmdline([cfg.command, *cfg.args])
            if not self._confirm_mcp_access("信任", name, "project", cfg.type, endpoint):
                return json.dumps({"ok": False, "error": "未确认信任 MCP 服务"}, ensure_ascii=False)
            remember_trust(trust_path, str(project_root), name, row["fingerprint"])
            refresh_window_mcp(w, (name,))
        except OSError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, result=str)
    def upsertMcp(self, payload_json: str) -> str:
        w = self._window
        try:
            data = json.loads(payload_json)
            if not isinstance(data, dict):
                raise ConfigError("MCP 配置格式无效")
            old_name = str(data.get("oldName") or "").strip()
            old_origin = str(data.get("oldOrigin") or "user").strip()
            name = str(data.get("name") or "").strip()
            kind = str(data.get("kind") or "stdio").strip()
            endpoint = str(data.get("endpoint") or "").strip()
            kv = str(data.get("kv") or "")
            layer = mcp_config_layer(old_origin) if old_name else "user"
            if kind not in {"stdio", "http"} or (old_name and old_origin not in {"user", "project"}):
                raise ConfigError("请检查 MCP 服务类型与配置来源")
            definition, _ = self._mcp_definition_for_save(old_name, layer, kind, endpoint, kv)
            if not self._confirm_mcp_access("保存", name, layer, kind, endpoint):
                return json.dumps({"ok": False, "error": "未确认保存 MCP 服务"}, ensure_ascii=False)
            upsert_mcp_server(
                w.project,
                name,
                definition,
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if old_name and old_name != name:
                remove_mcp_server(
                    w.project,
                    old_name,
                    user_config=getattr(w, "user_config_path", None),
                    layer=layer,
                )
                refresh_window_mcp(w, (old_name, name))
            else:
                refresh_window_mcp(w, (name,))
            # Project changes require the separate trust action. An unchanged
            # definition keeps its existing fingerprint and approval.
        except (OSError, ValueError, ConfigError, TypeError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str, str, result=str)
    def removeMcp(self, name: str, origin: str) -> str:
        w = self._window
        layer = mcp_config_layer(origin)
        try:
            removed = remove_mcp_server(
                w.project,
                name,
                user_config=getattr(w, "user_config_path", None),
                layer=layer,
            )
            if not removed:
                return json.dumps({"ok": False, "error": "未能在配置中移除该服务"}, ensure_ascii=False)
            refresh_window_mcp(w, (name,))
        except (OSError, ValueError, ConfigError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "mcp": self._build_mcp_state()}, ensure_ascii=False)

    @Slot(str)
    def probeMcp(self, name: str) -> None:
        w = self._window
        project_root = Path(w.project).resolve()
        trust_path = getattr(w, "mcp_trust_path", None) or mcp_trust.DEFAULT_TRUST_PATH
        rows = mcp_server_rows(project_root, user_config=getattr(w, "user_config_path", None), trust_path=trust_path)
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            self.mcpProbeDone.emit(name, False, 0, 0, f"未找到 MCP 服务：{name}")
            return
        cfg = row["config"]
        fingerprint = str(row["fingerprint"] or "")
        disabled_tools = set(getattr(cfg, "disabled_tools", ()) or ())
        catalog_path = resolve_catalog_path(trust_path)

        async def probe() -> tuple[bool, str, str]:
            task = asyncio.current_task()
            with self._state_lock:
                if not self._alive:
                    raise asyncio.CancelledError
                self._active_probes.add(task)
            try:
                return await _dsw().probe_mcp_server(cfg, project_root, trust_path=trust_path)
            finally:
                with self._state_lock:
                    self._active_probes.discard(task)

        def worker() -> None:
            started = time.perf_counter()
            try:
                ok, badge_summary, detail = asyncio.run(probe())
            except asyncio.CancelledError:
                return
            except Exception as exc:
                ok, badge_summary, detail = False, "连接失败", f"{type(exc).__name__}: {exc}"
            ms = max(1, int((time.perf_counter() - started) * 1000))
            tool_count = _dsw()._parse_tool_count(badge_summary) if ok else 0
            refreshed_tools: list[dict[str, Any]] | None = None
            if ok:
                try:
                    cached = load_cached_tools(project_root, cfg, fingerprint, path=catalog_path)
                    if cached is not None:
                        refreshed_tools = [
                            {
                                "name": str(t.name),
                                "desc": str(getattr(t, "description", "") or ""),
                                "enabled": str(t.name) not in disabled_tools,
                            }
                            for t in cached
                        ]
                        tool_count = len(refreshed_tools)
                except Exception:
                    pass
            with self._state_lock:
                if not self._alive or not _dsw().isValid(self):
                    return
                try:
                    if refreshed_tools is not None:
                        self.mcpToolsRefreshed.emit(name, json.dumps(refreshed_tools, ensure_ascii=False))
                    self.mcpProbeDone.emit(name, bool(ok), ms, tool_count, str(detail or badge_summary))
                except RuntimeError:
                    pass

        with self._state_lock:
            if self._alive:
                self._mcp_probes.submit(worker)

    # ── Permissions & Trust ─────────────────────────────────────────────

    @Slot(result=str)
    def getProjectPolicy(self) -> str:
        return json.dumps({
            **self._build_project_policy(),
            "policyRules": self._build_permission_rules(),
            "configTrusted": self._build_config_trust(),
        }, ensure_ascii=False)

    @Slot(str, str, str, result=str)
    def addPolicyRule(self, effect: str, tool: str, pattern: str) -> str:
        try:
            from codepulse.permission.persist import persist_user_rule

            persist_user_rule(self._user_data_dir(), effect, tool, pattern or "*")
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(str, str, result=str)
    def removePolicyRule(self, rule_expr: str, effect: str) -> str:
        try:
            from codepulse.permission.persist import remove_user_rule

            removed = remove_user_rule(self._user_data_dir(), rule_expr, effect)
            if not removed:
                return json.dumps({"ok": False, "error": "未找到对应的权限规则"}, ensure_ascii=False)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(str, str, str, result=str)
    def removeBroadPolicyRule(self, scope: str, rule_expr: str, effect: str) -> str:
        try:
            from codepulse.permission.persist import remove_scoped_rule
            from codepulse.permission.trust import PolicyTrust

            trust = PolicyTrust(self._window.project, self._user_data_dir()) if scope == "local" else None
            removed = remove_scoped_rule(
                self._window.project,
                scope,
                rule_expr,
                effect,
                user_dir=self._user_data_dir(),
                trust=trust,
            )
            if not removed:
                return json.dumps({"ok": False, "error": "未找到对应的宽授权规则"}, ensure_ascii=False)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({
            "ok": True,
            "policyRules": self._build_permission_rules(),
            "projectPolicy": self._build_project_policy(),
        }, ensure_ascii=False)

    @Slot(result=str)
    def revokeConfigTrust(self) -> str:
        try:
            from codepulse import config_trust

            config_trust.forget_project(getattr(self._window, "config_trust_path", None), self._window.project)
            reload_fn = getattr(self._window, "_reload_model_config", None)
            if callable(reload_fn):
                reload_fn()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "configTrusted": self._build_config_trust()}, ensure_ascii=False)

    @Slot()
    def openNativePolicyReview(self) -> None:
        menu = getattr(self._window, "permission_menu", None)
        if menu is not None and hasattr(menu, "request_policy_review"):
            QTimer.singleShot(0, menu, menu.request_policy_review)

    @Slot(result=str)
    def pickTrustDir(self) -> str:
        chosen = _dsw().QFileDialog.getExistingDirectory(self._dialog, "选择受信任附加目录", str(self._window.project))
        return json.dumps({"path": chosen or ""}, ensure_ascii=False)

    @Slot(str, result=str)
    def addTrustDir(self, path: str) -> str:
        clean = str(path or "").strip()
        if not clean:
            return json.dumps({"ok": False, "error": "请填写目录路径"}, ensure_ascii=False)
        try:
            from codepulse.permission.persist import persist_local_directory

            if clean.replace("\\", "/").startswith("//") or not _dsw()._confirm_settings_access(
                    self._dialog, "确认添加受信任目录", f"允许当前项目访问以下本地目录及其内容？\n{clean}"):
                return json.dumps({"ok": False, "error": "未确认添加本地目录"}, ensure_ascii=False)
            persist_local_directory(self._window.project, clean)
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "trustDirs": self._build_trust_dirs()}, ensure_ascii=False)

    @Slot(str, result=str)
    def removeTrustDir(self, path: str) -> str:
        try:
            from codepulse.permission.persist import forget_local_directory

            forget_local_directory(self._window.project, str(path or ""))
            self._reload_live_permission()
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "trustDirs": self._build_trust_dirs()}, ensure_ascii=False)



__all__ = ['ComfyUIMcpPolicyBridgeMixin']
