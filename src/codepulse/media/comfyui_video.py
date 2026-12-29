"""Video jobs on the same user-owned ComfyUI connection as image generation."""
from __future__ import annotations

import ast
from copy import deepcopy
import math
import operator
from pathlib import Path
import re
import struct

import yaml

from . import comfyui_image as comfy
from codepulse import config_trust
from codepulse.config import (ConfigChangedError, ConfigError, _atomic_write_text, _config_project_root,
                     _guard_secret_write, apply_config_trust)
from .image_generation import ImageGenerationError, borrow_connection, read_mapping
from codepulse.runtime_policy import TURN_HARD_DEADLINE

OUTPUT_CLASSES = {"SaveVideo", "SaveWEBM", "VHS_VideoCombine"}
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv"}
MAX_VIDEO_BYTES = 256 * 1024 * 1024
MAX_TIMEOUT = TURN_HARD_DEADLINE


def requested_duration(prompt, seconds=None):
    """Accept an explicit duration, with a fallback for durations in tool prompts."""
    if seconds is None:
        values = re.findall(r"(?<![\d.\-])([0-9]+)\s*(?:秒(?:钟)?|seconds?\b|secs?\b|s\b)", prompt, re.I)
        if len(set(values)) == 1:
            seconds = int(values[0])
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 60):
        raise ConfigError("视频时长需要为 1–60 秒的整数。")
    return seconds


def _ancestors(workflow, output):
    found, pending = set(), [output]
    while pending:
        node = pending.pop()
        if node in found or node not in workflow:
            continue
        found.add(node)
        for value in workflow[node]["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                pending.append(value[0])
    return found


def _scalar(workflow, node, key):
    """Resolve a numeric primitive without overwriting its connecting wire."""
    seen = set()
    while node not in seen:
        seen.add(node)
        inputs = workflow[node]["inputs"]
        value = inputs.get(key)
        if type(value) in (int, float) and math.isfinite(value):
            return inputs, key
        if (isinstance(value, list) and len(value) == 2 and value[1] == 0
                and value[0] in workflow
                and workflow[value[0]]["class_type"] in {"PrimitiveInt", "PrimitiveFloat"}):
            node, key = value[0], "value"
        else:
            break
    raise ConfigError("无法确定视频帧率，不能保证请求的时长。请使用直接数值或数值 Primitive 节点。")


FRAME_INPUTS = ("length", "num_frames", "frames_number")
PRIMITIVE_CLASSES = {"PrimitiveInt", "PrimitiveFloat"}
MAX_EXPRESSION = 512
_BIN_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
            ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCTIONS = {"min": min, "max": max, "round": round, "abs": abs,
              "floor": math.floor, "ceil": math.ceil, "int": int}


def _evaluate_expression(expression, variables):
    """算一个纯算术表达式：ComfyUI 的表达式节点就是这样推导帧数的。

    只认数字、四则取整和 min/max/round/abs/floor/ceil；属性、下标、函数调用一律
    拒绝。算不出来返回 None——调用方据此决定是提前拒绝还是留给成片时长校验。
    """
    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in variables and type(variables[node.id]) in (int, float):
                return variables[node.id]
            raise ValueError(node.id)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](walk(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            return _BIN_OPS[type(node.op)](walk(node.left), walk(node.right))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _FUNCTIONS and not node.keywords):
            return _FUNCTIONS[node.func.id](*(walk(argument) for argument in node.args))
        raise ValueError(ast.dump(node))

    try:
        value = walk(ast.parse(expression, mode="eval"))
    except (SyntaxError, ValueError, TypeError, ZeroDivisionError, RecursionError, MemoryError):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _seconds_operand(node):
    """表达式型帧数节点：唯一那个 values.* 数值输入就是"秒"。

    MiniMax 这类工作流用 `max(5, round(a * 24)) + (5 - … % 17) % 17` 把秒换成
    满足 17k+5 的帧数，秒数藏在 `values.a` 里。要求：表达式能算、当下算出来是
    正数、`values.*` 正好一个——三条都成立才敢把它当秒数改写。
    """
    expression = node["inputs"].get("expression")
    if not isinstance(expression, str) or not expression.strip() or len(expression) > MAX_EXPRESSION:
        return None
    operands = {key: value for key, value in node["inputs"].items()
                if key.startswith("values.") and type(value) in (int, float)}
    if len(operands) != 1:
        return None
    key, value = next(iter(operands.items()))
    current = _evaluate_expression(expression, {key.split(".", 1)[1]: value})
    return key if current is not None and current >= 1 else None


def _pin_frame_count(workflow, node_id, key, *, frame_count, seconds):
    """把"生成多少帧"写进工作流：直接数值、Primitive 节点、或表达式里的秒数。"""
    inputs = workflow[node_id]["inputs"]
    value = inputs[key]
    if type(value) in (int, float):
        if value != int(value):
            raise ConfigError("视频帧数需要为整数。")
        inputs[key] = frame_count
        return
    source = value[0] if (isinstance(value, list) and len(value) == 2
                          and isinstance(value[0], str)) else None
    node = workflow.get(source) if source else None
    if node is not None:
        if (value[1] == 0 and node["class_type"] in PRIMITIVE_CLASSES
                and type(node["inputs"].get("value")) in (int, float)):
            node["inputs"]["value"] = (frame_count if node["class_type"] == "PrimitiveInt"
                                       else float(frame_count))
            return
        operand = _seconds_operand(node)
        if operand is not None:
            name = operand.split(".", 1)[1]
            predicted = _evaluate_expression(node["inputs"]["expression"], {name: int(seconds)})
            if predicted is not None and predicted < frame_count:
                raise ConfigError(
                    f"视频帧数由节点 {source}（{node['class_type']}）的表达式决定：把 {operand} 改成 "
                    f"{int(seconds)} 秒后只得到 {int(predicted)} 帧，凑不满 {frame_count} 帧。"
                    "请修正该节点里的秒数换算，或改用直接数值 / PrimitiveInt 输入。")
            node["inputs"][operand] = int(seconds)
            return
    raise ConfigError("无法确定视频帧数，不能保证请求的时长。请使用直接数值、数值 Primitive 节点，"
                      "或一个按秒数推导帧数的表达式节点。")


def apply_duration(workflow, output, seconds):
    """Change generated frames, then trim model padding before the encoder.

    MiniMax H3 pads to 17k+5 frames internally; other models have similar
    temporal grids. Cropping decoded frames and audio preserves motion/fps
    while delivering the requested duration instead of stretching a short clip.
    """
    active = _ancestors(workflow, output)
    encoders = [key for key in active if workflow[key]["class_type"] in
                {"CreateVideo", "SaveWEBM", "VHS_VideoCombine"}]
    lengths = [(key, name) for key in active for name in FRAME_INPUTS
               if name in workflow[key]["inputs"] and workflow[key]["class_type"] != "ImageFromBatch"]
    if len(encoders) != 1 or len(lengths) != 1:
        raise ConfigError("这个视频工作流的帧数或合成节点不明确，无法应用指定时长；请使用单一帧数输入和 CreateVideo / SaveWEBM / VHS_VideoCombine 输出。")
    encoder = workflow[encoders[0]]
    inputs = encoder["inputs"]
    fps_key = "frame_rate" if encoder["class_type"] == "VHS_VideoCombine" else "fps"
    rate_inputs, rate_key = _scalar(workflow, encoders[0], fps_key)
    fps = rate_inputs[rate_key]
    if not 1 <= fps <= 120:
        raise ConfigError("视频工作流的帧率需要在 1–120 之间。")
    if encoder["class_type"] == "VHS_VideoCombine" and (inputs.get("pingpong") or inputs.get("loop_count", 0)):
        raise ConfigError("指定时长时请关闭 VHS 的往返和循环输出，以免改变实际时长。")
    frame_count = math.ceil(seconds * fps)
    if frame_count > 4096:
        raise ConfigError("请求时长与帧率的乘积超过 4096 帧，请降低时长或工作流帧率。")
    length_node, length_key = lengths[0]
    if rate_inputs is workflow[length_node]["inputs"] and length_key == rate_key:
        raise ConfigError("视频帧数与帧率不能使用同一个数值输入。")
    _pin_frame_count(workflow, length_node, length_key, frame_count=frame_count, seconds=seconds)
    image_key = "images"
    if image_key not in inputs:
        raise ConfigError("视频合成节点没有可裁剪的图像输入，不能应用指定时长。")

    def add_node(class_type, node_inputs):
        node_id = "codepulse_duration_" + class_type
        while node_id in workflow:
            node_id += "_"
        workflow[node_id] = {"class_type": class_type, "inputs": node_inputs}
        return [node_id, 0]

    inputs[image_key] = add_node("ImageFromBatch", {"image": deepcopy(inputs[image_key]),
                                                  "batch_index": 0, "length": frame_count})
    if "audio" in inputs:
        inputs["audio"] = add_node("TrimAudioDuration", {"audio": deepcopy(inputs["audio"]),
                                                         "start_index": 0.0, "duration": float(seconds)})
    return fps


def video_duration(data, suffix):
    """Read container timing without a decoder, GUI loop or external ffprobe."""
    if suffix == ".mp4":
        def boxes(start, end):
            while start + 8 <= end:
                size, kind = struct.unpack_from(">I4s", data, start)
                header = 8
                if size == 1:
                    if start + 16 > end:
                        return
                    size, header = int.from_bytes(data[start+8:start+16], "big"), 16
                if size == 0:
                    size = end-start
                if size < header or start + size > end:
                    return
                yield kind, start+header, start+size
                start += size
        def duration(start, end):
            if start >= end:
                return None
            version = data[start]
            offset = start + (20 if version == 1 else 12)
            width = 8 if version == 1 else 4
            if version in (0, 1) and offset+4+width <= end:
                scale = int.from_bytes(data[offset:offset+4], "big")
                ticks = int.from_bytes(data[offset+4:offset+4+width], "big")
                if scale and 0 < ticks < 2**(8*width)-1:
                    return ticks/scale
            return None

        for kind, start, end in boxes(0, len(data)):
            if kind != b"moov":
                continue
            movie, tracks = None, []
            for kind, a, b in boxes(start, end):
                if kind == b"mvhd":
                    movie = duration(a, b)
                elif kind == b"trak":
                    for field, t_a, t_b in boxes(a, b):
                        if field != b"mdia":
                            continue
                        video, length = False, None
                        for sub_field, m_a, m_b in boxes(t_a, t_b):
                            if sub_field == b"mdhd":
                                length = duration(m_a, m_b)
                            elif sub_field == b"hdlr" and m_b - m_a >= 12:
                                video = data[m_a + 8:m_a + 12] == b"vide"
                        if video and length is not None:
                            tracks.append(length)
            # A long audio track must not hide a prematurely truncated video.
            if tracks:
                return min(tracks)
            return movie
    else:
        def vint(offset, *, identifier=False):
            if offset >= len(data) or data[offset] == 0:
                raise ValueError
            width = 9-data[offset].bit_length()
            if width > 8 or offset+width > len(data):
                raise ValueError
            value = int.from_bytes(data[offset:offset+width], "big")
            if not identifier:
                value &= (1 << (7*width))-1
                if value == (1 << (7*width))-1:
                    value = len(data)
            return value, offset+width
        def elements(start, end):
            while start < end:
                kind, pos = vint(start, identifier=True)
                size, pos = vint(pos)
                limit = min(end, pos+size)
                yield kind, pos, limit
                start = limit
        try:
            for kind, seg_start, seg_end in elements(0, len(data)):
                if kind == 0x18538067:  # Segment
                    for sub_kind, info_start, info_end in elements(seg_start, seg_end):
                        if sub_kind == 0x1549A966:  # Info
                            scale, ticks = 1_000_000, None
                            for field, a, b in elements(info_start, info_end):
                                if field == 0x2AD7B1:
                                    scale = int.from_bytes(data[a:b], "big")
                                elif field == 0x4489 and b-a in (4, 8):
                                    ticks = struct.unpack(">f" if b-a == 4 else ">d", data[a:b])[0]
                            if ticks is not None and math.isfinite(ticks) and ticks > 0 and scale > 0:
                                return ticks*scale/1_000_000_000
        except (ValueError, struct.error):
            pass
    return None


def validate_settings(settings, *, require_ready=False):
    comfy.validate_settings(settings, require_ready=require_ready,
                            output_classes=OUTPUT_CLASSES, max_timeout=MAX_TIMEOUT)
    output = settings.get("output_node", "")
    node = (settings.get("workflow") or {}).get(output, {}) if isinstance(output, str) else {}
    if node.get("class_type") == "VHS_VideoCombine":
        value = node["inputs"].get("format", "")
        if isinstance(value, str) and not value.startswith("video/"):
            raise ConfigError("VHS_VideoCombine 的 format 请选择视频格式（如 video/h264-mp4），不能使用 GIF 或 WebP。")


def video_config_paths(root, *, user_config=None, fallback=None, scope=None):
    """视频配置的候选文件，与 ``video_config_path`` 同序：项目 → 用户 → 显式回退。

    工具用它给「主配置没有地址」的情况准备回落清单：项目配置里的地址可能被
    信任门忽略，用户自己配置里那条才是能用的。「所有工作区统一」档下候选里
    不含项目配置，与图片生成完全一致。
    """
    from .image_generation import image_config_paths
    return image_config_paths(root, user_config=user_config, fallback=fallback, scope=scope)


def video_config_path(root, *, user_config=None, fallback=None, read_config=None, scope=None):
    for path in video_config_paths(root, user_config=user_config, fallback=fallback, scope=scope):
        if path.exists() and "video_generation" in (read_config or read_mapping)(path):
            return path
    # Start beside the existing ComfyUI image connection when no video settings exist.
    from .image_generation import image_config_path
    return image_config_path(root, user_config=user_config, fallback=fallback, read_config=read_config,
                             scope=scope)


def load_video_config(path, *, project_root=None, trust_path=None, fallbacks=()):
    from .image_generation import _read_trusted_layer, _same_file

    dropped = []
    data = read_mapping(path)
    data = apply_config_trust(data, path=path, project_root=project_root,
                              trust_path=trust_path, dropped=dropped)
    raw = data.get("video_generation", {})
    if not isinstance(raw, dict):
        raise ConfigError("video_generation 需要为键值映射。")
    settings = deepcopy(raw)
    if not settings.get("workflow"):
        for other in fallbacks:
            if _same_file(other, path):
                continue
            try:
                other_data = _read_trusted_layer(other, trust_path=trust_path)
            except ConfigError:
                continue
            other_raw = other_data.get("video_generation")
            if isinstance(other_raw, dict):
                for key, value in other_raw.items():
                    if key not in settings or settings[key] in ("", None):
                        settings[key] = deepcopy(value)
                if settings.get("workflow"):
                    break
    if not settings.get("base_url"):
        # 同一份文件里的生图连接（视频默认复用它）。
        image = data.get("image_generation", {})
        comfy.adopt_connection(settings, image.get("comfyui") if isinstance(image, dict) else None)
    if not settings.get("base_url"):
        borrow_connection(settings, path, fallbacks, trust_path=trust_path)
    if settings.get("workflow") and not settings.get("base_url"):
        # 配了工作流却没有地址：多半是项目配置的地址被信任门忽略了。这句要
        # 说清是哪一道门，不能报成「地址格式不对」把人引去查 URL 写法。
        raise comfy.missing_address_error(path, dropped, purpose="视频生成",
                                          section="video_generation.base_url")
    # 形状保持不变：没有地址就是空串，不是缺键（设置页与工具都按这个读）。
    settings.setdefault("base_url", "")
    # 等待时间上限跟着整轮硬截止走，收紧后旧配置里的 3600 会一直卡在校验阶段：
    # 这里收敛成当前允许的最大值，别让一条过期默认值废掉整条视频链路。
    from .comfyui_presets import VIDEO_DEFAULT_TIMEOUT
    settings["timeout"] = comfy.converge_timeout(settings.get("timeout"), MAX_TIMEOUT,
                                                 VIDEO_DEFAULT_TIMEOUT)
    validate_settings(settings)
    return settings


def save_video_config(path, settings, *, expected=None, trust_path=None):
    validate_settings(settings, require_ready=True)
    data = read_mapping(path)
    if expected is not None and data.get("video_generation", {}) != expected:
        raise ConfigChangedError("视频配置已被其他窗口修改，请重新打开设置。")
    before = deepcopy(data)
    data["video_generation"] = deepcopy(settings)
    target = Path(path)
    _guard_secret_write(target, data)
    project_root = _config_project_root(target, None)
    if project_root is not None:
        try:
            config_trust.remember_sections(trust_path, project_root, before, data, {"video_generation"})
        except OSError as exc:
            raise ConfigError(f"无法记录项目配置信任：{exc}") from exc
    _atomic_write_text(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def video_reference(record, output):
    outputs = record.get("outputs", {})
    node = outputs.get(output, {}) if isinstance(outputs, dict) else {}
    if isinstance(node, dict):
        # Native ComfyUI uses images for SaveVideo/SaveWEBM; VHS uses gifs even for MP4.
        for key in ("videos", "gifs", "images"):
            refs = node.get(key, [])
            if not isinstance(refs, list):
                continue
            for ref in reversed(refs):
                if isinstance(ref, dict) and Path(str(ref.get("filename", ""))).suffix.lower() in VIDEO_SUFFIXES:
                    return comfy.file_reference(ref)
    raise ImageGenerationError("任务已完成，但所选节点没有返回 MP4/WebM/MKV 视频。请选择 SaveVideo、SaveWEBM 或 VHS_VideoCombine 视频输出。")


def verify_video(data, suffix):
    """Reject error pages, PNG previews and truncated containers without transcoding."""
    if suffix == ".mp4":
        # Walk ISO BMFF top-level boxes, accepting extended/terminal sizes.
        offset, boxes = 0, set()
        while offset + 8 <= len(data):
            size, kind = int.from_bytes(data[offset:offset + 4], "big"), data[offset + 4:offset + 8]
            header = 8
            if size == 1:
                if offset + 16 > len(data):
                    break
                size, header = int.from_bytes(data[offset + 8:offset + 16], "big"), 16
            elif size == 0:
                size = len(data) - offset
            if size < header or offset + size > len(data):
                break
            boxes.add(kind)
            offset += size
        valid = offset == len(data) and {b"ftyp", b"moov", b"mdat"} <= boxes
    else:
        doctype = b"webm" if suffix == ".webm" else b"matroska"
        valid = (len(data) > 64 and data.startswith(b"\x1a\x45\xdf\xa3")
                 and doctype in data[:4096] and b"\x18\x53\x80\x67" in data[:8192])
    if not valid:
        raise ImageGenerationError("服务返回的视频容器无效或下载不完整，未保存文件。请检查远程输出是否可播放。")


async def generate_video(settings, prompt, *, size=None, duration_seconds=None, preset=None, audio=None, steps=None):
    from .comfyui_presets import PROFILE, VIDEO_PRESETS, apply_preset, generation_parameters
    settings = apply_preset(settings, "video", preset=preset, audio=audio, steps=steps)
    validate_settings(settings, require_ready=True)
    duration_seconds = requested_duration(prompt, duration_seconds)
    bundled = settings.get("profile") == PROFILE
    if bundled:
        parameters = generation_parameters(settings, "video", size=size, duration_seconds=duration_seconds)
        size = parameters.get("size", "auto")
        duration_seconds = parameters.get("duration_seconds", VIDEO_PRESETS[settings["preset"]][1])
    if bundled and size and size != "auto":
        # ResolutionSelector sockets are connected inputs; replace only on this
        # explicitly selected profile, never guess at custom workflow wiring.
        from .image_generation import validate_size
        validate_size(size)
        width, height = map(int, size.split("x"))
        if width % 32 or height % 32:
            raise ConfigError("MiniMax 视频宽高需要为 32 的倍数。")
        settings = deepcopy(settings)
        settings["workflow"]["104"]["inputs"].update(width=width, height=height)
        size = "auto"
    workflow = comfy.prepare_workflow(settings, prompt, size or "auto",
                                      output_classes=OUTPUT_CLASSES, max_timeout=MAX_TIMEOUT)
    fps = apply_duration(workflow, settings["output_node"], duration_seconds) if duration_seconds is not None else None
    data, reference = await comfy.submit_workflow(settings, workflow, video_reference,
                                                 MAX_VIDEO_BYTES, media="视频")
    suffix = Path(reference["filename"]).suffix.lower()
    # Container checking may inspect a large local buffer; keep it off the event loop.
    import asyncio
    await asyncio.to_thread(verify_video, data, suffix)
    if duration_seconds is not None:
        actual = await asyncio.to_thread(video_duration, data, suffix)
        if actual is None:
            raise ImageGenerationError("无法读取生成视频的实际时长，未保存文件；请检查远程视频容器。")
        if abs(actual-duration_seconds) > max(.05, 1/fps):
            raise ImageGenerationError(f"生成视频实际为 {actual:.3f} 秒，与请求的 {duration_seconds} 秒不符，未保存文件；请检查工作流是否截断了帧数。")
    return data, suffix
