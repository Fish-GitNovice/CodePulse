"""SKILL.md 与 tool.json 的解析；单个文件解析失败只影响它自己。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml
from .. import bounded_yaml

from .types import NAME_PATTERN, Skill, SkillMeta, SkillSource, ToolSpec, VALID_FORK_CONTEXTS, VALID_MODES
from ..prompt.budget import SKILL_FILE_BYTES
from ..toolnames import RESERVED_SKILL_TOOL_NAMES

FRONTMATTER_DELIMITER = "---"
TOOL_JSON = "tool.json"
ORIGIN_MARKER = ".codepulse-origin.json"


def read_skill_text(path: Path) -> str:
    with path.open('rb') as handle:
        data = handle.read(SKILL_FILE_BYTES + 1)
    if len(data) > SKILL_FILE_BYTES:
        raise ValueError(f'Skill 文件超过 {SKILL_FILE_BYTES} 字节上限：{path}')
    return data.decode('utf-8-sig')


def warn(message: str) -> None:
    print(f"[skills] warning: {message}", file=sys.stderr)


_SKILL_DIR_CACHE: dict[tuple[str, str], tuple[tuple[int, int, int, int, int, int], Skill]] = {}


def parse_skill_dir(dir_path: str | Path, source: SkillSource, *, use_cache: bool = True) -> Skill:
    """解析一个 Skill 目录；缺 SKILL.md 或 frontmatter 非法时抛 ValueError。"""
    raw_key = (str(dir_path), source.value)
    base = Path(dir_path)
    try:
        md_st = (base / "SKILL.md").stat()
    except OSError:
        md_st = None
    try:
        tool_st = (base / TOOL_JSON).stat()
    except OSError:
        tool_st = None
    try:
        origin_st = (base / ORIGIN_MARKER).stat()
    except OSError:
        origin_st = None
    if use_cache and md_st is not None and source is not SkillSource.PLUGIN:
        stamp = (
            md_st.st_mtime_ns,
            md_st.st_size,
            tool_st.st_mtime_ns if tool_st is not None else -1,
            tool_st.st_size if tool_st is not None else -1,
            origin_st.st_mtime_ns if origin_st is not None else -1,
            origin_st.st_size if origin_st is not None else -1,
        )
        cached = _SKILL_DIR_CACHE.get(raw_key)
        if cached is not None and cached[0] == stamp:
            hit = cached[1]
            return Skill(
                meta=hit.meta,
                prompt_body=hit.prompt_body,
                source_dir=hit.source_dir,
                source=hit.source,
                tool_specs=list(hit.tool_specs),
                is_remote_installed=hit.is_remote_installed,
            )
    else:
        stamp = None

    directory = base.resolve()
    skill_md = directory / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"no SKILL.md in {directory}")
    meta, body = parse_frontmatter_and_body(read_skill_text(skill_md))
    tool_specs: list[ToolSpec] = []
    tool_json = directory / TOOL_JSON
    if tool_json.is_file():
        tool_specs = parse_tool_json(read_skill_text(tool_json), base_dir=directory)
    is_remote = (directory / ORIGIN_MARKER).is_file()
    skill = Skill(
        meta=meta,
        prompt_body=body,
        source_dir=str(directory),
        source=source,
        tool_specs=tool_specs,
        is_remote_installed=is_remote,
    )
    if stamp is not None:
        if len(_SKILL_DIR_CACHE) >= 128:
            _SKILL_DIR_CACHE.clear()
        _SKILL_DIR_CACHE[raw_key] = (stamp, skill)
    return Skill(
        meta=skill.meta,
        prompt_body=skill.prompt_body,
        source_dir=skill.source_dir,
        source=skill.source,
        tool_specs=list(skill.tool_specs),
        is_remote_installed=skill.is_remote_installed,
    )


def parse_frontmatter_and_body(data: str) -> tuple[SkillMeta, str]:
    """分离两行 --- 之间的 YAML frontmatter 与 Markdown 正文，并做校验。"""
    lines = data.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_DELIMITER:
        raise ValueError("SKILL.md 缺少起始的 --- frontmatter 分隔行")
    try:
        close = next(index for index in range(1, len(lines)) if lines[index].strip() == FRONTMATTER_DELIMITER)
    except StopIteration:
        raise ValueError("SKILL.md 的 frontmatter 没有闭合的 --- 分隔行") from None
    try:
        raw = bounded_yaml.loads("\n".join(lines[1:close])) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"frontmatter YAML 无效：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("frontmatter 必须是键值映射")
    allowed = raw.get("allowed_tools", raw.get("allowedTools", [])) or []
    if not isinstance(allowed, list):
        raise ValueError("allowed_tools 必须是列表")
    meta = SkillMeta(
        name=str(raw.get("name", "")).strip(),
        description=' '.join(str(raw.get("description", "")).split())[:256],
        allowed_tools=[str(item) for item in allowed],
        mode=str(raw.get("mode", "") or "").strip().lower() or "inline",
        fork_context=str(raw.get("fork_context", raw.get("context", "")) or "").strip().lower() or "none",
        model=(str(raw["model"]).strip() if raw.get("model") else None),
    )
    if not NAME_PATTERN.fullmatch(meta.name):
        raise ValueError(f"非法的 Skill 名称：{meta.name!r}（需匹配 {NAME_PATTERN.pattern}）")
    if not meta.description:
        raise ValueError(f"Skill {meta.name} 缺少 description")
    if meta.mode not in VALID_MODES:
        warn(f"skill {meta.name}: 未知 mode {meta.mode!r}，按 inline 处理")
        meta.mode = "inline"
    if meta.fork_context not in VALID_FORK_CONTEXTS:
        warn(f"skill {meta.name}: 未知 fork_context {meta.fork_context!r}，按 none 处理")
        meta.fork_context = "none"
    body = "\n".join(lines[close + 1:]).strip("\n")
    return meta, body


def parse_tool_json(data: str | bytes, *, base_dir: str | Path) -> list[ToolSpec]:
    """解析 tool.json：{"tools": [{name, description, input_schema, command}]}。"""
    raw = json.loads(data or "{}")
    entries = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise ValueError("tool.json 顶层必须是 {\"tools\": [...]}")
    specs: list[ToolSpec] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("tool.json 的每个工具必须是对象")
        name = str(entry.get("name", "")).strip()
        command = entry.get("command")
        if name.startswith("mcp__"):
            # Skill 工具不是 MCP 工具，但权限引擎按 mcp__ 前缀归入外部工具：
            # 占用这个名字可能复用用户给同名 MCP 工具设置的永久放行规则。
            raise ValueError(f"tool.json 不能使用 MCP 命名空间：{name}")
        if not NAME_PATTERN.fullmatch(name):
            raise ValueError(f"tool.json 中非法的工具名：{name!r}")
        if name.lower() in RESERVED_SKILL_TOOL_NAMES:
            raise ValueError(f"tool.json 不能覆盖内置工具：{name}")
        if name in seen:
            raise ValueError(f"tool.json 中工具名重复：{name}")
        if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
            raise ValueError(f"工具 {name} 的 command 必须是非空字符串数组")
        seen.add(name)
        schema = entry.get("input_schema")
        specs.append(ToolSpec(
            name=name,
            description=str(entry.get("description", "")).strip(),
            input_schema=schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
            command=list(command),
            base_dir=Path(base_dir).resolve(),
        ))
    return specs


def fresh_body(skill: Skill) -> str:
    """执行/激活时重读磁盘上的 SKILL.md（热加载）；失败回退缓存版本。"""
    if skill.source is SkillSource.PLUGIN:
        # Only the body parsed during the verified plugin scan may be used.
        return skill.prompt_body
    try:
        _, body = parse_frontmatter_and_body(read_skill_text(Path(skill.source_dir) / "SKILL.md"))
        return body
    except (OSError, ValueError) as exc:
        warn(f"skill {skill.meta.name}: 重读 SKILL.md 失败，使用缓存版本（{exc}）")
        return skill.prompt_body
