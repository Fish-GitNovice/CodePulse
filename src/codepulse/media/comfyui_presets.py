"""Bundled MOSS-Image / MiniMax-H3 profiles imported from comfy_best_kit.

Only JSON data is shipped. The external kit's executable is never imported.
Custom workflows remain independent of these opt-in profiles.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from importlib.resources import files
import json
import math

from codepulse.config import ConfigError
from codepulse.runtime_policy import TURN_HARD_DEADLINE

PROFILE = "comfy_best"
DEFAULT_SERVER = "http://127.0.0.1:8188"
MAX_STEPS = 200
MAX_COMFY_TIMEOUT = TURN_HARD_DEADLINE
VIDEO_DEFAULT_TIMEOUT = min(2400, MAX_COMFY_TIMEOUT)
IMAGE_PRESETS = {
    "draft": ("草稿 · 768 × 768 · 10 步", 768, 768, 10),
    "fast": ("快速 · 1024 × 1024 · 15 步", 1024, 1024, 15),
    "best": ("推荐 · 1024 × 1024 · 20 步", 1024, 1024, 20),
    "ultra": ("精细 · 1024 × 1024 · 30 步", 1024, 1024, 30),
    "wide": ("横图 · 1536 × 1024 · 20 步", 1536, 1024, 20),
    "portrait": ("竖图 · 1024 × 1536 · 20 步", 1024, 1536, 20),
}
VIDEO_PRESETS = {
    "draft": ("草稿 · 2 秒 · 含音频", 2, .2, 10, True),
    "fast": ("快速 · 5 秒 · 无音频", 5, .3, 15, False),
    "best": ("推荐 · 5 秒 · 无音频", 5, .4, 15, False),
    "cinema": ("精细 · 5 秒 · 含音频", 5, .4, 20, True),
}


def presets(media):
    if media not in {"image", "video"}:
        raise ConfigError("未知的 ComfyUI 媒体类型。")
    return VIDEO_PRESETS if media == "video" else IMAGE_PRESETS


def validate_profile(settings, media):
    profile = settings.get("profile")
    if not profile:
        return
    selected = settings.get("preset", "best")
    if profile != PROFILE or not isinstance(selected, str) or selected not in presets(media):
        raise ConfigError("ComfyUI 预设配置无效，请重新选择 MOSS / MiniMax 预设。")
    workflow = settings.get("workflow", {})
    expected = {"1": "MOSSImageHFLoader", "6": "EmptyFlux2LatentImage", "16": "KSampler"} if media == "image" else {
        "104": "MiniMaxH3ImageToVideo", "115": "ResolutionSelector", "9": "BasicScheduler", "91": "CreateVideo"}
    if any(workflow.get(node, {}).get("class_type") != kind for node, kind in expected.items()):
        raise ConfigError("工作流与 MOSS / MiniMax 预设不匹配，请重新应用预设或使用手动工作流。")
    generation_parameters(settings, media)


def generation_parameters(settings, media, **overrides):
    """Explicit request > saved custom defaults > the selected preset.

    Keep this separate from the workflow: switching preset cannot silently
    erase user defaults, and per-request changes never leak into later calls.
    """
    saved = settings.get("parameters", {})
    allowed = {"size", "steps"} | ({"duration_seconds", "audio"} if media == "video" else set())
    if not isinstance(saved, dict) or set(saved) - allowed:
        raise ConfigError("自定义生成参数不正确，请检查尺寸、步数、时长和音频设置。")
    values = {**saved, **{key: value for key, value in overrides.items() if value is not None}}
    if set(values) - allowed:
        raise ConfigError("不支持的自定义生成参数。")
    if "size" in values:
        from .image_generation import validate_size
        size = values["size"]
        if not isinstance(size, str):
            raise ConfigError("自定义尺寸需要填写宽x高，例如 1536x1024。")
        validate_size(size)
        multiple = 32 if media == "video" else 16
        if size != "auto" and any(int(value) % multiple for value in size.split("x")):
            raise ConfigError(f"{('MiniMax 视频' if media == 'video' else 'MOSS 图片')}宽高需要为 {multiple} 的倍数。")
    for key, title, maximum in (("steps", "采样步数", MAX_STEPS), ("duration_seconds", "视频时长", 60)):
        if key in values and (type(values[key]) is not int or not 1 <= values[key] <= maximum):
            raise ConfigError(f"{title}需要为 1–{maximum} 的整数。")
    if "audio" in values and values["audio"] not in ("auto", "on", "off"):
        raise ConfigError("audio 需要为 auto、on 或 off。")
    return values


def profile_settings(media, *, address=DEFAULT_SERVER, preset="best"):
    presets(media)
    workflow = json.loads(files("codepulse").joinpath(f"assets/comfy_best/{media}.json").read_text(encoding="utf-8"))
    bindings = {"prompt": "104.prompt", "seed": "119.value"} if media == "video" else {
        "prompt": "4.text", "width": "6.width", "height": "6.height", "seed": "16.seed"}
    settings = {"profile": PROFILE, "preset": preset, "base_url": address.rstrip("/"),
                "workflow": workflow, "bindings": bindings,
                "output_node": "92" if media == "video" else "18", "timeout": VIDEO_DEFAULT_TIMEOUT if media == "video" else 600}
    return apply_preset(settings, media)


def apply_preset(settings, media, *, preset=None, audio=None, steps=None):
    """Project a preset on a copy; preserve server model paths and saved drafts."""
    if not settings.get("profile"):
        if preset is not None or audio is not None or steps is not None:
            raise ConfigError("preset / audio / steps 参数需要先在设置中启用 MOSS / MiniMax 工作流。")
        return settings
    validate_profile(settings, media)
    selected = preset if preset is not None else settings.get("preset", "best")
    if not isinstance(selected, str) or selected not in presets(media):
        raise ConfigError(f"不支持的{media}预设：{selected}。")
    result = deepcopy(settings)
    result["preset"] = selected
    graph = result["workflow"]
    parameters = generation_parameters(settings, media, steps=steps, **({"audio": audio} if media == "video" else {}))
    if media == "image":
        _, width, height, default_steps = IMAGE_PRESETS[selected]
        graph["6"]["inputs"].update(width=width, height=height, batch_size=1)
        graph["16"]["inputs"].update(steps=parameters.get("steps", default_steps), sampler_name="dpmpp_2m", scheduler="sgm_uniform")
    else:
        _, seconds, megapixels, default_steps, sound = VIDEO_PRESETS[selected]
        seconds = parameters.get("duration_seconds", seconds)
        audio = parameters.get("audio", "auto")
        if audio and audio != "auto":
            sound = audio == "on"
        graph["115"]["inputs"]["megapixels"] = megapixels
        graph["9"]["inputs"]["steps"] = parameters.get("steps", default_steps)
        graph["104"]["inputs"]["length"] = padded_frames(seconds * 24)
        graph["91"]["inputs"]["fps"] = 24
        if sound:
            graph["24"] = {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}}
            graph["23"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["14", 0], "vae": ["24", 0]}}
            graph["91"]["inputs"]["audio"] = ["23", 0]
        else:
            graph.pop("23", None)
            graph.pop("24", None)
            graph["91"]["inputs"].pop("audio", None)
    return result


def padded_frames(frames):
    frames = max(5, math.ceil(frames))
    return frames + (5 - frames % 17) % 17


async def prepare_memory(client, settings, *, media):
    """Unload only for opted-in profiles, low RAM and an explicitly idle queue.

    /free is asynchronous and has an empty response. A failed or malformed
    queue check must never be interpreted as permission to unload models.
    """
    if settings.get("profile") != PROFILE:
        return
    from .comfyui_image import _json
    from .image_generation import ImageGenerationError
    required = (52 if media in ("视频", "video") else 26) * 2**30
    stats = await _json(client, "GET", "system_stats")
    system = stats.get("system")
    available = system.get("ram_free") if isinstance(system, dict) else None
    if type(available) not in {int, float} or not math.isfinite(available) or available < 0 or available >= required:
        return
    queue = await _json(client, "GET", "queue")
    if queue.get("queue_running") != [] or queue.get("queue_pending") != []:
        return
    async with client.stream("POST", "free", json={"unload_models": True, "free_memory": True}) as response:
        if not response.is_success:
            raise ImageGenerationError(f"ComfyUI 内存释放失败（HTTP {response.status_code}），尚未提交生成任务。")
        await response.aread()
    await asyncio.sleep(2)
