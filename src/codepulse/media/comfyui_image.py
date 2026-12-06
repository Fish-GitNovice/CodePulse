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
import time
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit, urlunsplit
import uuid

from codepulse.config import ConfigError, _expand_env_refs
from .image_generation import ImageGenerationError

if TYPE_CHECKING:
    import httpx


def __getattr__(name: str):
    if name == "httpx":
        import httpx as mod
        globals()["httpx"] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

MAX_WORKFLOW_BYTES = 4 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
POLL_INTERVAL = 1.0
# 隧道/跨公网链路会周期性把连接掐掉（实测 SSL: UNEXPECTED_EOF_WHILE_READING）。
# 任务 id 已经拿到之后再失败一次就整单放弃，等于白等一次 GPU；这里给一个
# 有界退避窗口：连续抖动不超过这个时长就继续等，绝不重新提交。
POLL_TRANSIENT_BUDGET = 180.0
POLL_BACKOFF_MAX = 8.0
DOWNLOAD_ATTEMPTS = 3
# 一次取最近多少条历史来判断"最近的图片/视频工作流"。图片只看 5 条时，
# 同一台 ComfyUI 上跑过几个视频任务就会把图片记录挤出去，误报"没有生成记录"。
HISTORY_ITEMS = 20
# 跨公网/隧道时单次建连就要 2–3 秒，10 秒的默认值会让"其实连得上"的机器报超时。
PROBE_TIMEOUT = 30
OUTPUT_CLASSES = {"SaveImage", "PreviewImage"}
MIN_TIMEOUT = 10


class WorkflowUnavailable(ImageGenerationError):
    """连得上服务，但工作流推断不出来（缺历史、输出/提示词不唯一、依赖参考图）。

    这一类失败**不是连接问题**：`system_stats` 已经回了，密码也对。把它当成
    「连接失败」会让用户去查网络和防火墙，而真正要做的是导入一张工作流。
    """


class NoGenerationHistory(WorkflowUnavailable):
    """能连上，但服务的历史里没有可复用的出图记录。

    ComfyUI 的 `/history` 只活在进程内存里，重启即空，所以这是新装服务的常态，
    不能让用户以为自己地址填错了。
    """


class TransientComfyError(ImageGenerationError):
    """链路抖动（5xx、网关 502、连接被重置）：同一个任务还能继续等。

    与「任务失败」区分开，否则一次隧道抖动就会让一次已经跑起来的视频任务
    在本地被判死，用户只能再排一次队。
    """


def split_credentials(address):
    """把地址里写着的 `user:pass@` 拆出来。

    用户习惯直接把带账号密码的地址整条粘进来（`https://u:p@host/path`）。
    服务地址本身必须保持干净：`validate_address` 不允许凭据，凭据单独存进
    `auth_user` / `auth_password`，这样配置文件和摘要行里不会到处漏密码。

    无法解析或没有凭据时原样返回，永不抛错——地址校验另有专门的地方负责。
    """
    if not isinstance(address, str):
        return address, None
    try:
        url = urlsplit(address)
    except ValueError:
        return address, None
    if not url.username and not url.password:
        return address, None
    netloc = url.hostname or ""
    try:
        port = url.port
    except ValueError:
        return address, None
    if port is not None:
        netloc += f":{port}"
    clean = urlunsplit((url.scheme, netloc, url.path, "", ""))
    return clean, (unquote(url.username or ""), unquote(url.password or ""))


def auth_fields(auth):
    """凭据对 → 要写进配置的两个字段；没填就是空字典（不往 YAML 里塞空行）。"""
    if not auth:
        return {}
    user, password = auth
    user, password = (user or "").strip(), password or ""
    if not user and not password.strip():
        return {}
    return {"auth_user": user, "auth_password": password}


def _request_auth(auth):
    """凭据对 → httpx 的 auth 参数（密码支持 ${环境变量} 引用）。

    用户名和密码必须同时有值：只填一半时不发认证头，让服务端回 401，
    提示里再让用户把两处补全，而不是拿个空密码去撞服务。
    """
    if not auth:
        return None
    user, password = auth
    if (not isinstance(user, str) or not isinstance(password, str)
            or not user.strip() or not password):
        return None
    return (user.strip(), _expand_env_refs(password, "ComfyUI 访问认证密码"))


def connection_auth(settings):
    """一条 ComfyUI 配置的请求凭据；未配置认证时返回 None。"""
    return _request_auth((settings.get("auth_user", ""), settings.get("auth_password", "")))


def validate_auth(settings):
    user = settings.get("auth_user", "")
    password = settings.get("auth_password", "")
    if not isinstance(user, str) or not isinstance(password, str):
        raise ConfigError("ComfyUI 访问认证的用户名和密码需要为文本。")
    if bool(user.strip()) != bool(password.strip()):
        raise ConfigError("请同时填写 ComfyUI 访问认证的用户名和密码；服务没开认证时两处都留空。")
    if any(ord(char) < 32 for char in user + password):
        raise ConfigError("ComfyUI 访问认证不能包含换行或控制字符。")


def validate_address(address):
    # 空地址要说清"还没填"，不能报成"格式不对"——项目配置的地址被信任门剥掉时
    # 传进来的就是这个空串，旧提示会把人引去查 URL 写法（连路径前缀都怀疑上）。
    if not isinstance(address, str) or not address.strip():
        raise ConfigError("还没有可用的 ComfyUI 服务地址：请到「设置 → 模型」的图片生成 / 视频生成里"
                          "填写地址并保存；项目配置里的地址需要先确认信任才会生效。")
    try:
        url = urlsplit(address)
        valid = (url.scheme in {"http", "https"} and url.hostname and not url.username
                 and not url.password and not url.query and not url.fragment
                 and (url.port is None or 1 <= url.port <= 65535)
                 and not any(c.isspace() or ord(c) < 32 for c in address))
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise ConfigError("ComfyUI 服务地址需要为 http(s) 地址，例如 http://192.168.1.50:8188；"
                          "不能带查询参数，账号密码请填在下方「访问认证」里。")


def adopt_connection(settings, block):
    """用另一份配置块补 ComfyUI 地址与访问认证；settings 已有地址时不动。

    项目配置里的地址被信任门忽略时，宁可用用户自己配置里那条地址把连接补齐，
    也不要让一次生成直接失败——地址是用户自己写过的，不是仓库带进来的。
    返回是否补到了地址。
    """
    if not isinstance(block, dict):
        return False
    address = block.get("base_url")
    if not isinstance(address, str) or not address.strip():
        return False
    settings["base_url"] = address
    for key in ("auth_user", "auth_password"):
        if block.get(key) and not settings.get(key):
            settings[key] = block[key]
    return True


def missing_address_error(path, dropped, *, purpose, section):
    """地址缺失时把真正的原因说出来：信任门拦下的，和从来没填过的不是一回事。"""
    blocked = [field for field in (dropped or ()) if field.endswith("base_url")]
    if blocked:
        return ConfigError(
            f"{purpose}的 ComfyUI 地址被信任门拦下了：{Path(path)} 是项目配置，其中的 "
            f"{'、'.join(blocked)} 还没有记入信任，已按安全策略忽略，这次没有地址可用。"
            f"到「设置 → 模型」里把{purpose}的地址重新保存一次即可记录信任；"
            f"或者删掉该项目配置里的 {section}，改用你自己的用户配置。")
    return ConfigError(
        f"{purpose}还没有填写 ComfyUI 服务地址：请到「设置 → 模型」→ {purpose} 里填写地址并保存。")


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


def converge_timeout(value, maximum, default):
    """把存量配置里的等待时间收敛进 ``[MIN_TIMEOUT, maximum]``。

    上限跟着 `runtime_policy.TURN_HARD_DEADLINE` 走，而且收紧过一次：旧版本把
    视频默认超时写成 3600 存进了用户配置，上限收到 2700 之后这些存量配置会让每次
    生成都卡在校验阶段（工具直接报配置错误），设置界面又没有改这个数的入口，
    用户无路可走。所以加载时就地收敛、不报错；保存与显式校验仍然严格，
    越界值写不进来也传不出去。
    """
    if type(value) is not int:
        return default
    return min(max(value, MIN_TIMEOUT), maximum)


def validate_settings(settings, *, require_ready=False, output_classes=None, max_timeout=600):
    if not isinstance(settings, dict):
        raise ConfigError("ComfyUI 配置需要为键值映射。")
    timeout = settings.get("timeout", 600)
    if type(timeout) is not int or not MIN_TIMEOUT <= timeout <= max_timeout:
        raise ConfigError(f"ComfyUI 等待时间需在 {MIN_TIMEOUT}–{max_timeout} 秒之间。")
    validate_auth(settings)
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
            if response.status_code in {401, 403}:
                raise ImageGenerationError(
                    f"ComfyUI 要求身份验证（HTTP {response.status_code}），"
                    "请在「访问认证」里填写服务端设置的用户名和密码后重试。")
            if response.status_code >= 500 or response.status_code == 429:
                # 隧道/网关抖动，或服务端正在换批次。同一个任务还能继续等。
                raise TransientComfyError(
                    f"ComfyUI 暂时不可用（HTTP {response.status_code}），请求稍后重试。")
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


async def probe(address, auth=None):
    """Read-only connection check; never submits a generation."""
    validate_address(address)
    from .image_generation import ImageGenerationError
    credentials = _request_auth(auth)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            async with httpx.AsyncClient(base_url=address.rstrip("/") + "/", timeout=PROBE_TIMEOUT,
                                         auth=credentials,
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


def _media_classes(media):
    """媒体类型 → (输出节点类, 结果校验函数, 名字, 等待秒数)。"""
    if media == "video":
        from .comfyui_video import OUTPUT_CLASSES as video_classes
        from .comfyui_video import validate_settings as video_validate
        from .comfyui_presets import VIDEO_DEFAULT_TIMEOUT
        return video_classes, video_validate, "视频", VIDEO_DEFAULT_TIMEOUT
    return OUTPUT_CLASSES, validate_settings, "图片", 600


def _has_output(node, media):
    """这个输出节点的返回里是否真的产出了对应媒体的文件。"""
    video_suffixes = {".mp4", ".webm", ".mkv"}
    if media == "video":
        return any(isinstance(node.get(key), list) and any(
            isinstance(ref, dict) and Path(str(ref.get("filename", ""))).suffix.lower() in video_suffixes
            for ref in node[key]) for key in ("images", "gifs", "videos"))
    return isinstance(node.get("images"), list) and any(
        not isinstance(ref, dict) or Path(str(ref.get("filename", ""))).suffix.lower() not in video_suffixes
        for ref in node["images"])


def settings_from_workflow(address, workflow, *, media="image", auth=None,
                           history_outputs=None, verify_output=None):
    """把一张 API 工作流变成可提交的配置。

    手动导入工作流和"从历史里挑一张最近的图"最终要做的是同一件事：确定输出
    节点、正向提示词和参数绑定。以前这套推断只活在历史记录里，所以历史一空
    （ComfyUI 重启就清空）用户就彻底没有入口；现在两条路共用它。

    `history_outputs` 是历史记录里的 outputs，只用来排除"节点在图上但那次没出
    文件"的输出；手动导入时没有，按节点类型选。
    """
    classes, validate, label, timeout = _media_classes(media)
    validate_workflow(workflow)
    nodes = [node_id for node_id, node in workflow.items() if node["class_type"] in classes]
    if history_outputs is not None:
        nodes = [node_id for node_id in nodes
                 if isinstance(history_outputs.get(node_id), dict)
                 and _has_output(history_outputs[node_id], media)]
    if len(nodes) > 1:
        # A SaveImage + PreviewImage pair is unambiguous only when both read
        # exactly the same image socket.
        saved = [node_id for node_id in nodes if workflow[node_id]["class_type"] == "SaveImage"]
        sockets = [workflow[node_id]["inputs"].get("images") for node_id in nodes]
        if len(saved) == 1 and sockets[0] is not None and all(s == sockets[0] for s in sockets):
            nodes = saved
    if len(nodes) != 1:
        raise WorkflowUnavailable(
            f"这个工作流里有 {len(nodes)} 个{label}输出节点，需要恰好一个才能确定存哪张。"
            f"请在 ComfyUI 只保留一个{label}输出节点，重新导出 API 工作流。")
    output = nodes[0]
    if verify_output is not None:
        verify_output(output)
    included = _dependencies(workflow, [output])
    workflow = {key: deepcopy(node) for key, node in workflow.items() if key in included}
    if media == "image" and any(node["class_type"] in {"LoadImage", "LoadImageMask", "LoadImageOutput"}
                                for node in workflow.values()):
        raise WorkflowUnavailable(
            "这个工作流依赖参考图片（LoadImage），自动配置只能接文生图。"
            "请换一个纯文生图的 API 工作流，或先在 ComfyUI 文生图后连接。")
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
        raise WorkflowUnavailable(
            f"这个工作流的正向提示词找到 {len(choices)} 个候选（{', '.join(choices) or '无'}），"
            "无法唯一确定把提示词写进哪个节点。可以只改接一个 CLIPTextEncode 正向输入后重新导出。")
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
    settings.update(auth_fields(auth))
    validate(settings, require_ready=True)
    return settings


def settings_from_history(address, history, *, media="image", auth=None):
    """Reuse the latest successful image graph, without copying queue metadata.

    Refuse ambiguous graphs rather than changing the wrong conditioning input
    or silently falling back to an older, unrelated model/workflow.
    """
    reference = _image_reference
    if media == "video":
        from .comfyui_video import video_reference as reference
    label = "视频" if media == "video" else "图片"
    record = None
    for candidate in reversed(list(history.values())):
        if not isinstance(candidate, dict):
            continue
        status, outputs = candidate.get("status"), candidate.get("outputs")
        if (isinstance(status, dict) and status.get("completed") is True
                and status.get("status_str") == "success" and isinstance(outputs, dict)
                and any(isinstance(node, dict) and _has_output(node, media) for node in outputs.values())):
            record = candidate
            break
    if record is None:
        raise NoGenerationHistory(
            f"已连接，但这台服务最近没有成功出过{label}，读不到可用的工作流。")
    prompt = record.get("prompt")
    if not isinstance(prompt, list) or len(prompt) < 3:
        raise NoGenerationHistory(
            f"最近那条{label}任务的记录里没有保留完整工作流，没法照它反推。")
    return settings_from_workflow(
        address, prompt[2], media=media, auth=auth,
        history_outputs=record["outputs"],
        verify_output=lambda output: reference(record, output))


async def discover_settings(address, *, media="image", auth=None):
    """Read-only address-only setup; never enqueues or downloads an image."""
    validate_address(address)
    from .image_generation import ImageGenerationError
    credentials = _request_auth(auth)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            async with httpx.AsyncClient(base_url=address.rstrip("/") + "/", timeout=PROBE_TIMEOUT,
                                         auth=credentials,
                                         trust_env=False, follow_redirects=False) as client:
                stats = await _json(client, "GET", "system_stats")
                if not isinstance(stats.get("system"), dict) or not isinstance(stats.get("devices"), list):
                    raise ImageGenerationError("该地址没有返回 ComfyUI 系统信息，请确认端口。")
                # 图片和视频一起用同一个窗口：视频任务会把图片记录挤出历史，
                # 只看 5 条时"刚生成过图"也会被判成没有记录。
                history = await _json(client, "GET", "history", params={"max_items": HISTORY_ITEMS})
                return settings_from_history(address, history, media=media, auth=auth)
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


async def _download_output(client, reference, maximum, media):
    """取回产物；链路被掐断时按有限次数重试——读文件是幂等的。"""
    from .image_generation import ImageGenerationError
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            async with client.stream("GET", "view", params=reference) as response:
                if not response.is_success:
                    raise ImageGenerationError(f"取回 ComfyUI {media}失败（HTTP {response.status_code}）。")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > maximum:
                        raise ImageGenerationError(f"生成的{media}超过 {maximum // (1024 * 1024)} MiB 下载上限。")
                    data.extend(chunk)
                return bytes(data), reference
        except (httpx.HTTPError, TransientComfyError) as exc:
            if attempt == DOWNLOAD_ATTEMPTS:
                raise ImageGenerationError(
                    f"下载 ComfyUI {media}时连接反复中断，任务已完成但文件没取全；"
                    "请检查网络后再生成一次（远端产物仍在）。") from exc
            await asyncio.sleep(float(attempt))
    raise AssertionError("unreachable")


async def submit_workflow(settings, workflow, output_reference, maximum, *, media="图片"):
    from .image_generation import ImageGenerationError
    prompt_id = ""
    try:
        timeout = settings.get("timeout", 600)
        # 隧道/跨公网链路实测 10–20 KB/s：1 MB 的图要一分半，视频更久。读超时按
        # 媒体给足（图 300s、视频 900s），否则"任务跑完了却下载超时"会被当成失败。
        read_timeout = min(900 if media == "视频" else 300, timeout)
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(base_url=settings["base_url"].rstrip("/") + "/",
                                         timeout=httpx.Timeout(PROBE_TIMEOUT, read=read_timeout),
                                         auth=connection_auth(settings),
                                         trust_env=False, follow_redirects=False) as client:
                from .comfyui_presets import prepare_memory
                await prepare_memory(client, settings, media=media)
                # Never retry submission: the remote GPU may already be working.
                submitted = await _json(client, "POST", "prompt", json={
                    "prompt": workflow, "client_id": str(uuid.uuid4())})
                prompt_id = submitted.get("prompt_id", "")
                if (not isinstance(prompt_id, str) or not prompt_id or len(prompt_id) > 128
                        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in prompt_id)):
                    raise ImageGenerationError("ComfyUI 未返回有效任务编号；请检查服务记录后再试。")
                # 拿到任务号之后就只能等：连接抖动不能当成任务失败，否则一段
                # 跑了五分钟的视频会在最后一跳被判死，用户只能再排一次队。
                failures, outage_start = 0, None
                while True:
                    try:
                        history = await _json(client, "GET", "history/" + quote(prompt_id, safe=""))
                    except (httpx.HTTPError, TransientComfyError) as exc:
                        failures += 1
                        outage_start = time.monotonic() if outage_start is None else outage_start
                        if time.monotonic() - outage_start > POLL_TRANSIENT_BUDGET:
                            raise ImageGenerationError(
                                f"等待 ComfyUI {media}时连接连续中断（任务 {prompt_id}，已重试 {failures} 次）；"
                                "任务可能仍在远端执行，请先检查服务记录，避免重复提交。") from exc
                        await asyncio.sleep(min(POLL_BACKOFF_MAX, float(2 ** min(failures - 1, 20))))
                        continue
                    failures, outage_start = 0, None
                    record = history.get(prompt_id)
                    if record is not None:
                        if not isinstance(record, dict) or not isinstance(record.get("status"), dict):
                            raise ImageGenerationError("ComfyUI 任务记录格式不正确。")
                        status = record["status"]
                        if status.get("status_str") == "error":
                            raise ImageGenerationError(f"ComfyUI {media}任务执行失败，请检查远程电脑的节点、模型和显存。")
                        if status.get("completed") is True:
                            reference = output_reference(record, settings["output_node"])
                            return await _download_output(client, reference, maximum, media)
                    await asyncio.sleep(POLL_INTERVAL)
    except (TimeoutError, httpx.TimeoutException) as exc:
        task = f"（任务 {prompt_id}）" if prompt_id else ""
        raise ImageGenerationError(f"等待 ComfyUI 超时{task}；远程电脑可能仍在执行，请先检查服务记录，避免重复提交。") from exc
    except httpx.HTTPError as exc:
        task = f"（任务 {prompt_id}）" if prompt_id else ""
        raise ImageGenerationError(f"ComfyUI 连接中断{task}，请检查远程电脑；任务可能已提交，请先检查记录再试。") from exc
    # Cancellation propagates immediately. Do not call the shared /interrupt
    # endpoint: it could stop somebody else's job on the same server.
