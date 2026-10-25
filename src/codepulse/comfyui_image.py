"""Configured ComfyUI server: API workflows, isolated jobs and bounded downloads.

The server address is explicitly selected by the user and may be on a LAN.
Image references never supply an alternate host or a local output path.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import secrets
from urllib.parse import quote, urlsplit
import uuid

import httpx

from .config import ConfigError

MAX_WORKFLOW_BYTES = 4 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
POLL_INTERVAL = 1.0
OUTPUT_CLASSES = {"SaveImage", "PreviewImage"}


def validate_address(address):
    try:
        url = urlsplit(address)
        valid = (url.scheme in {"http", "https"} and url.hostname and not url.username
                 and not url.password and not url.query and not url.fragment
                 and (url.port is None or 1 <= url.port <= 65535)
                 and not any(c.isspace() or ord(c) < 32 for c in address))
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise ConfigError("ComfyUI 服务地址需要为 http(s) 地址，例如 http://192.168.1.50:8188；不能带凭据或查询参数。")


def validate_workflow(workflow):
    if not isinstance(workflow, dict) or not workflow or not all(
        isinstance(key, str) and key and "." not in key and isinstance(node, dict)
        and isinstance(node.get("class_type"), str) and node["class_type"]
        and isinstance(node.get("inputs"), dict)
        for key, node in workflow.items()
    ):
        raise ConfigError("请导入 ComfyUI 的 API 工作流 JSON（File → Export Workflow (API)），普通画布 JSON 不能提交。")
    try:
        length = len(json.dumps(workflow, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (ValueError, TypeError, RecursionError) as exc:
        raise ConfigError("工作流不是有效的 JSON。") from exc
    if length > MAX_WORKFLOW_BYTES:
        raise ConfigError("工作流超过 4 MiB，请移除内嵌图片后重新导出。")


def read_workflow(path):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_WORKFLOW_BYTES + 1)
        if len(raw) > MAX_WORKFLOW_BYTES:
            raise ConfigError("工作流超过 4 MiB。")
        workflow = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigError("无法读取工作流，请选择有效的 API JSON 文件。") from exc
    validate_workflow(workflow)
    return workflow


def binding_choices(workflow, kind):
    """Offer actual scalar inputs; do not replace connected inputs or infer by ID."""
    keys = {"prompt": {"text", "prompt", "positive_prompt", "caption", "description"},
            "width": {"width"}, "height": {"height"}, "seed": {"seed", "noise_seed"}}[kind]
    choices = []
    seed_sources = {value[0] for node in workflow.values() for key, value in node["inputs"].items()
                    if key in {"seed", "noise_seed"} and isinstance(value, list) and len(value) == 2
                    and isinstance(value[0], str) and type(value[1]) is int and value[1] == 0}
    for node_id, node in workflow.items():
        meta = node.get("_meta")
        title = str((meta.get("title") if isinstance(meta, dict) else None) or node["class_type"])
        for key, value in node["inputs"].items():
            seed_value = (kind == "seed" and node_id in seed_sources
                          and node["class_type"] == "PrimitiveInt" and key == "value")
            if (key in keys or seed_value) and ((kind == "prompt" and isinstance(value, str))
                                or (kind != "prompt" and type(value) is int)):
                choices.append((f"{node_id}.{key}", f"{title} · {node_id}.{key}"))
    return choices


def _input(workflow, binding, kind):
    if not isinstance(binding, str) or "." not in binding:
        raise ConfigError(f"请为 ComfyUI 选择{kind}输入。")
    node_id, key = binding.split(".", 1)
    try:
        inputs = workflow[node_id]["inputs"]
        value = inputs[key]
    except (KeyError, TypeError):
        raise ConfigError(f"ComfyUI 的{kind}输入不存在，请重新选择。") from None
    if (kind == "提示词" and not isinstance(value, str)) or (kind != "提示词" and type(value) is not int):
        raise ConfigError(f"ComfyUI 的{kind}必须绑定到直接填写的值，不能覆盖节点连线。")
    return inputs, key


def validate_settings(settings, *, require_ready=False, output_classes=None, max_timeout=600):
    if not isinstance(settings, dict):
        raise ConfigError("ComfyUI 配置需要为键值映射。")
    timeout = settings.get("timeout", 600)
    if type(timeout) is not int or not 10 <= timeout <= max_timeout:
        raise ConfigError(f"ComfyUI 等待时间需在 10–{max_timeout} 秒之间。")
    address = settings.get("base_url", "")
    if address or require_ready:
        validate_address(address)
    workflow = settings.get("workflow", {})
    if not workflow and not require_ready:
        return
    validate_workflow(workflow)
    from .comfyui_presets import validate_profile
    validate_profile(settings, "video" if output_classes is not None else "image")
    bindings = settings.get("bindings", {})
    if not isinstance(bindings, dict) or set(bindings) - {"prompt", "width", "height", "seed"}:
        raise ConfigError("ComfyUI 输入映射只支持提示词、宽度、高度和随机种子。")
    if require_ready and not bindings.get("prompt"):
        raise ConfigError("请选择工作流中的提示词输入。")
    for key, title in (("prompt", "提示词"), ("width", "宽度"), ("height", "高度"), ("seed", "随机种子")):
        if bindings.get(key):
            _input(workflow, bindings[key], title)
    if bool(bindings.get("width")) != bool(bindings.get("height")):
        raise ConfigError("宽度和高度需要同时选择，或同时保留工作流设置。")
    mapped = [value for value in bindings.values() if value]
    if len(set(mapped)) != len(mapped):
        raise ConfigError("不同参数不能绑定到同一个工作流输入。")
    output = settings.get("output_node", "")
    if output or require_ready:
        classes = OUTPUT_CLASSES if output_classes is None else output_classes
        if not isinstance(output, str) or workflow.get(output, {}).get("class_type") not in classes:
            raise ConfigError("请选择一个有效的输出节点：" + "、".join(sorted(classes)) + "。")


def prepare_workflow(settings, prompt, size, **validation):
    validate_settings(settings, require_ready=True, **validation)
    from .image_generation import validate_size
    validate_size(size)
    workflow = deepcopy(settings["workflow"])
    bindings = settings["bindings"]
    inputs, key = _input(workflow, bindings["prompt"], "提示词")
    inputs[key] = prompt
    if size != "auto":
        if not bindings.get("width") or not bindings.get("height"):
            raise ConfigError("这个工作流未映射宽高，请使用 auto 保留原尺寸，或在设置中选择宽高输入。")
        for name, value in zip(("width", "height"), map(int, size.split("x"))):
            inputs, key = _input(workflow, bindings[name], "宽度" if name == "width" else "高度")
            inputs[key] = value
    if bindings.get("seed"):
        inputs, key = _input(workflow, bindings["seed"], "随机种子")
        inputs[key] = secrets.randbelow(2**63)
    return workflow


async def _json(client, method, path, **kwargs):
    from .image_generation import ImageGenerationError, _bounded_image
    async with client.stream(method, path, **kwargs) as response:
        if not response.is_success:
            hint = "工作流校验失败，请检查节点和模型文件" if response.status_code == 400 else "请检查生图电脑的服务地址和运行状态"
            raise ImageGenerationError(f"ComfyUI 请求失败（HTTP {response.status_code}），{hint}。")
        raw = await _bounded_image(response, MAX_JSON_BYTES)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ImageGenerationError("ComfyUI 返回的不是有效 JSON，请检查服务地址。") from exc
    if not isinstance(value, dict):
        raise ImageGenerationError("ComfyUI 响应格式不正确。")
    return value


async def probe(address):
    """Read-only connection check; never submits a generation."""
    validate_address(address)
    from .image_generation import ImageGenerationError
    try:
        async with asyncio.timeout(10):
            async with httpx.AsyncClient(base_url=address.rstrip("/") + "/", timeout=10,
                                         trust_env=False, follow_redirects=False) as client:
                stats = await _json(client, "GET", "system_stats")
        if not isinstance(stats.get("system"), dict) or not isinstance(stats.get("devices"), list):
            raise ImageGenerationError("该地址没有返回 ComfyUI 系统信息，请确认端口。")
        return "已连接 ComfyUI；连接测试未生成图片。"
    except (TimeoutError, httpx.HTTPError) as exc:
        raise ImageGenerationError("无法连接 ComfyUI，请检查生图电脑是否开机、服务监听地址及防火墙。") from exc


def _dependencies(workflow, roots):
    pending, found = list(roots), set()
    while pending:
        node_id = pending.pop()
        if node_id in found or node_id not in workflow:
            continue
        found.add(node_id)
        for value in workflow[node_id]["inputs"].values():
            if (isinstance(value, list) and len(value) == 2
                    and isinstance(value[0], str) and type(value[1]) is int):
                pending.append(value[0])
    return found


def settings_from_history(address, history, *, media="image"):
    """Reuse the latest successful image graph, without copying queue metadata.

    Refuse ambiguous graphs rather than changing the wrong conditioning input
    or silently falling back to an older, unrelated model/workflow.
    """
    from .image_generation import ImageGenerationError
    if media == "video":
        from .comfyui_video import OUTPUT_CLASSES as classes, video_reference as reference, validate_settings as validate
        label, timeout = "视频", 3600
        def has_output(node):
            return any(isinstance(node.get(key), list) and any(
                isinstance(ref, dict) and Path(str(ref.get("filename", ""))).suffix.lower() in {".mp4", ".webm", ".mkv"}
                for ref in node[key]) for key in ("images", "gifs", "videos"))
    else:
        classes, reference, validate = OUTPUT_CLASSES, _image_reference, validate_settings
        label, timeout = "图片", 600
        def has_output(node):
            return isinstance(node.get("images"), list) and any(
                not isinstance(ref, dict) or Path(str(ref.get("filename", ""))).suffix.lower() not in {".mp4", ".webm", ".mkv"}
                for ref in node["images"])
    record = None
    for candidate in reversed(list(history.values())):
        if not isinstance(candidate, dict):
            continue
        status, outputs = candidate.get("status"), candidate.get("outputs")
        if (isinstance(status, dict) and status.get("completed") is True
                and status.get("status_str") == "success" and isinstance(outputs, dict)
                and any(isinstance(node, dict) and has_output(node) for node in outputs.values())):
            record = candidate
            break
    if record is None:
        raise ImageGenerationError(f"未找到最近成功生成{label}的记录。请先在 ComfyUI 生成{label}，再点击连接并保存。")
    prompt = record.get("prompt")
    if not isinstance(prompt, list) or len(prompt) < 3:
        raise ImageGenerationError("最近生成记录没有保留完整工作流，请先在 ComfyUI 重新生成，再连接。")
    workflow = prompt[2]
    validate_workflow(workflow)
    outputs = [node_id for node_id, node in workflow.items()
               if node["class_type"] in classes
               and isinstance(record["outputs"].get(node_id), dict)
               and has_output(record["outputs"][node_id])]
    if len(outputs) > 1:
        # A SaveImage + PreviewImage pair is unambiguous only when both read
        # exactly the same image socket.
        saved = [node_id for node_id in outputs if workflow[node_id]["class_type"] == "SaveImage"]
        sockets = [workflow[node_id]["inputs"].get("images") for node_id in outputs]
        if len(saved) == 1 and sockets[0] is not None and all(s == sockets[0] for s in sockets):
            outputs = saved
    if len(outputs) != 1:
        raise ImageGenerationError(f"最近工作流的{label}输出无法唯一确定，请在 ComfyUI 保留一个{label}输出并生成后重新连接。")
    output = outputs[0]
    reference(record, output)
    included = _dependencies(workflow, [output])
    workflow = {key: deepcopy(node) for key, node in workflow.items() if key in included}
    if media == "image" and any(node["class_type"] in {"LoadImage", "LoadImageMask", "LoadImageOutput"}
           for node in workflow.values()):
        raise ImageGenerationError("最近工作流依赖参考图片，自动配置需要文生图流程；请先在 ComfyUI 文生图后重新连接。")
    positive, negative = set(), set()
    for node in workflow.values():
        for key, value in node["inputs"].items():
            if (isinstance(value, list) and len(value) == 2
                    and isinstance(value[0], str) and type(value[1]) is int):
                if key in {"positive", "positive_prompt"} or (key == "conditioning" and node["class_type"] == "BasicGuider"):
                    positive.update(_dependencies(workflow, [value[0]]))
                elif key in {"negative", "negative_prompt"}:
                    negative.update(_dependencies(workflow, [value[0]]))
    choices = [binding for binding, _ in binding_choices(workflow, "prompt")
               if binding.split(".", 1)[0] not in negative]
    positive_choices = [binding for binding in choices
                        if binding.split(".", 1)[0] in positive or binding.endswith(".positive_prompt")]
    if positive or positive_choices:
        choices = positive_choices
    if len(choices) != 1:
        raise ImageGenerationError("最近工作流的正向提示词无法唯一确定，请在 ComfyUI 使用一个正向提示词输入并生成后重新连接。")
    bindings = {"prompt": choices[0]}
    for kind in ("width", "height", "seed"):
        candidates = binding_choices(workflow, kind)
        if len(candidates) == 1:
            bindings[kind] = candidates[0][0]
    if not (bindings.get("width") and bindings.get("height")):
        bindings.pop("width", None)
        bindings.pop("height", None)
    settings = {"base_url": address.rstrip("/"), "workflow": workflow,
                "bindings": bindings, "output_node": output, "timeout": timeout}
    validate(settings, require_ready=True)
    return settings


async def discover_settings(address, *, media="image"):
    """Read-only address-only setup; never enqueues or downloads an image."""
    validate_address(address)
    from .image_generation import ImageGenerationError
    try:
        async with asyncio.timeout(10):
            async with httpx.AsyncClient(base_url=address.rstrip("/") + "/", timeout=10,
                                         trust_env=False, follow_redirects=False) as client:
                stats = await _json(client, "GET", "system_stats")
                if not isinstance(stats.get("system"), dict) or not isinstance(stats.get("devices"), list):
                    raise ImageGenerationError("该地址没有返回 ComfyUI 系统信息，请确认端口。")
                history = await _json(client, "GET", "history", params={"max_items": 20 if media == "video" else 5})
                return settings_from_history(address, history, media=media)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise ImageGenerationError("无法自动配置 ComfyUI，请检查生图电脑的服务地址、监听状态及防火墙。") from exc


def _image_reference(record, output):
    from .image_generation import ImageGenerationError
    outputs = record.get("outputs", {})
    node = outputs.get(output, {}) if isinstance(outputs, dict) else {}
    images = node.get("images", []) if isinstance(node, dict) else []
    if not isinstance(images, list) or not images or not isinstance(images[0], dict):
        raise ImageGenerationError("任务已完成，但所选输出节点没有返回图片，请检查工作流。")
    return file_reference(images[0])


def file_reference(ref):
    """Accept only server-relative output references; never trust fullpath/URLs."""
    from .image_generation import ImageGenerationError
    filename, folder, kind = ref.get("filename"), ref.get("subfolder", ""), ref.get("type", "output")
    if (not isinstance(filename, str) or not filename or any(c in filename for c in "/\\")
            or filename in {".", ".."} or not isinstance(folder, str)
            or folder.startswith(("/", "\\")) or ":" in folder
            or ".." in folder.replace("\\", "/").split("/")
            or not isinstance(kind, str) or kind not in {"output", "temp"}
            or any(ord(c) < 32 for c in filename + folder)):
        raise ImageGenerationError("ComfyUI 返回了无效的文件引用。")
    return {"filename": filename, "subfolder": folder, "type": kind}


async def generate(config, prompt, *, size=None, preset=None, steps=None):
    from .image_generation import MAX_IMAGE_BYTES
    from .comfyui_presets import apply_preset, generation_parameters
    settings = apply_preset(config.comfyui, "image", preset=preset, steps=steps)
    if settings.get("profile"):
        size = generation_parameters(settings, "image", size=size).get("size", "auto")
    workflow = prepare_workflow(settings, prompt, size or "auto")
    data, _ = await submit_workflow(settings, workflow, _image_reference, MAX_IMAGE_BYTES)
    return data


async def submit_workflow(settings, workflow, output_reference, maximum, *, media="图片"):
    from .image_generation import ImageGenerationError
    prompt_id = ""
    try:
        timeout = settings.get("timeout", 600)
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(base_url=settings["base_url"].rstrip("/") + "/",
                                         timeout=min(30, timeout), trust_env=False,
                                         follow_redirects=False) as client:
                from .comfyui_presets import prepare_memory
                await prepare_memory(client, settings, media=media)
                # Never retry submission: the remote GPU may already be working.
                submitted = await _json(client, "POST", "prompt", json={
                    "prompt": workflow, "client_id": str(uuid.uuid4())})
                prompt_id = submitted.get("prompt_id", "")
                if (not isinstance(prompt_id, str) or not prompt_id or len(prompt_id) > 128
                        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in prompt_id)):
                    raise ImageGenerationError("ComfyUI 未返回有效任务编号；请检查服务记录后再试。")
                while True:
                    history = await _json(client, "GET", "history/" + quote(prompt_id, safe=""))
                    record = history.get(prompt_id)
                    if record is not None:
                        if not isinstance(record, dict) or not isinstance(record.get("status"), dict):
                            raise ImageGenerationError("ComfyUI 任务记录格式不正确。")
                        status = record["status"]
                        if status.get("status_str") == "error":
                            raise ImageGenerationError(f"ComfyUI {media}任务执行失败，请检查远程电脑的节点、模型和显存。")
                        if status.get("completed") is True:
                            reference = output_reference(record, settings["output_node"])
                            async with client.stream("GET", "view", params=reference) as response:
                                if not response.is_success:
                                    raise ImageGenerationError(f"取回 ComfyUI {media}失败（HTTP {response.status_code}）。")
                                data = bytearray()
                                async for chunk in response.aiter_bytes():
                                    if len(data) + len(chunk) > maximum:
                                        raise ImageGenerationError(f"生成的{media}超过 {maximum // (1024 * 1024)} MiB 下载上限。")
                                    data.extend(chunk)
                                return bytes(data), reference
                    await asyncio.sleep(POLL_INTERVAL)
    except (TimeoutError, httpx.TimeoutException) as exc:
        task = f"（任务 {prompt_id}）" if prompt_id else ""
        raise ImageGenerationError(f"等待 ComfyUI 超时{task}；远程电脑可能仍在执行，请先检查服务记录，避免重复提交。") from exc
    except httpx.HTTPError as exc:
        task = f"（任务 {prompt_id}）" if prompt_id else ""
        raise ImageGenerationError(f"ComfyUI 连接中断{task}，请检查远程电脑；任务可能已提交，请先检查记录再试。") from exc
    # Cancellation propagates immediately. Do not call the shared /interrupt
    # endpoint: it could stop somebody else's job on the same server.
