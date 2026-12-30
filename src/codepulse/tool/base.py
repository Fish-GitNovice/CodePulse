"""工具协议、参数校验与结构化结果；与任何 LLM SDK 无关。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..mutations import atomic_write, win_long_path
from ..permission.sandbox import PathSandbox, SandboxViolation as SandboxViolation
from ..llm import ImageBlock, ToolResultBlock
import logging
import traceback

from ..secret_guard import redact, redact_json_value
from .ctx import resolve_path

DEFAULT_TIMEOUT = 30.0
# 命令类工具的长任务预算。构建 / 测试 / 安装这类命令经常超过 30 秒，被硬超时
# 打断后模型只能把同一条命令拆成多次重跑，每次重跑都多出一整轮模型往返——
# 这是"检查一个项目要跑好几分钟"的主要来源，所以给 bash 单独放宽预算。
DEFAULT_BASH_TIMEOUT = 300.0
MAX_BASH_TIMEOUT = 1800.0
MAX_CONTENT = 256 * 1024
MAX_EDIT_BYTES = 16 * 1024 * 1024
MAX_RESULTS = 100

# ``SandboxViolation`` 定义在 permission/sandbox.py：它是沙箱边界的哨兵异常，
# 由工具层、权限策略层与 Git 运行时共同抛出，放在工具层会让后两者反向依赖工具包。
# 这里保留同名导入，是因为历史调用点（verification / static_preview）从 tool.base 取它。


def truncate(text: str, limit: int = MAX_CONTENT) -> str:
    """Hard-cut text with a marker: only for short fields that are not a tool body.

    It archives nothing and leaves no way to read the rest, so a tool result
    body must go through ``limit_result`` instead: that path writes the full
    text to disk and returns a bounded preview carrying ``archive_path``. Use
    this only where re-reading the source is enough (grepping again, a UI note).
    """
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


@dataclass
class Result:
    content: str
    is_error: bool = False
    code: str = "ok"
    # Successful read snapshot captured atomically by ReadFile, never serialized.
    file_snapshot: tuple[str, str] | None = field(default=None, repr=False)
    image: ImageBlock | None = field(default=None, repr=False)
    verification: dict[str, Any] | None = field(default=None, repr=False)
    # L0 observability metadata (optional, never alters wire content).
    truncated: bool = field(default=False, repr=False)
    raw_size: int | None = field(default=None, repr=False)
    returned_size: int | None = field(default=None, repr=False)
    archive_path: str = field(default="", repr=False)
    raw_hash: str = field(default="", repr=False)
    data_version: str = field(default="", repr=False)
    ui_probe: tuple[bool, bool] | None = field(default=None, repr=False, compare=False)
    # Computed from the intended edit, independently of the Agent's disk read.
    expected_edit_sha256: str = field(default='', repr=False, compare=False)
    # Optional model-facing text when UI/journal diagnostics differ from what the model needs.
    model_content: str | None = field(default=None, repr=False)
    # Set only by a tool that can prove it never entered its write phase.
    failed_before_mutation: bool = field(default=False, repr=False)

    def to_block(self, tool_id: str, status: str, env_key: str) -> ToolResultBlock:
        """Project a live result or a durable receipt into the same history format."""
        return ToolResultBlock(
            tool_id, self.to_content(), self.is_error, self.image, status,
            raw_hash=self.raw_hash, data_version=self.data_version, env_key=env_key, archive_path=self.archive_path,
        )

    def to_content(self) -> str:
        """发给模型的统一结果；失败标记在三个协议下均不会丢失。

        成功结果直接给正文：JSON 包装会把换行、引号转义成 ``\\n``、``\\"`` 这类
        两字符序列，代码与多行文本既费 token 也更难读。失败结果保留 JSON 包装——
        chat-completions 没有 is_error 字段，code（如 unknown_tool、timeout）
        要靠它跨协议辨认。
        """
        body = self.model_content if self.model_content is not None else self.content
        if not self.is_error and self.code == "ok":
            return body
        return json.dumps(
            {"is_error": self.is_error, "code": self.code, "content": body},
            ensure_ascii=False,
        )


class Tool(Protocol):
    name: str
    @property
    def description(self) -> str: ...
    parameters: dict[str, Any]
    requires_permission: bool
    read_only: bool

    async def execute(self, args: str | dict[str, Any]) -> Result: ...


def _matches_schema_type(value: Any, kind: str) -> bool:
    if kind == "integer":
        return not isinstance(value, bool) and isinstance(value, int)
    if kind == "number":
        return not isinstance(value, bool) and isinstance(value, (int, float))
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    if kind == "string":
        return isinstance(value, str)
    return True


_TYPE_LABELS = {
    "integer": "整数",
    "number": "数字",
    "array": "数组",
    "object": "对象",
    "boolean": "布尔值",
    "null": "空值",
    "string": "字符串",
}


def _validate_value(name: str, value: Any, spec: dict[str, Any]) -> None:
    """Apply basic constraints even when a built-in is called without Registry."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} 必须是有限数字")
    raw_type = spec.get("type")
    if raw_type is not None:
        kinds = [str(k) for k in raw_type] if isinstance(raw_type, (list, tuple)) else [str(raw_type)]
        if not any(_matches_schema_type(value, k) for k in kinds):
            expected = " 或 ".join(_TYPE_LABELS.get(k, k) for k in kinds)
            raise ValueError(f"{name} 必须是{expected}")
    if "enum" in spec and not any(value == choice and isinstance(value, bool) == isinstance(choice, bool)
                                  for choice in spec["enum"]):
        raise ValueError(f"{name} 不在允许的选项中")
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        if value < spec.get("minimum", value) or value > spec.get("maximum", value):
            raise ValueError(f"{name} 超出允许范围")
    if isinstance(value, list):
        item = spec.get("items")
        for index, child in enumerate(value):
            _validate_value(f"{name}[{index}]", child, item if isinstance(item, dict) else {})
    if isinstance(value, dict):
        properties = spec.get("properties", {})
        for key, child in value.items():
            _validate_value(f"{name}.{key}", child, properties.get(key, {}))


TOOL_RESULTS_MAX_AGE_SECONDS = 14 * 86400
TOOL_RESULTS_MAX_BYTES = 128 * 1024 * 1024


def _prune_tool_results(directory: Path) -> None:
    """Keep archived tool-results bounded by age (14d) and total bytes (50 MiB)."""
    import time

    try:
        entries: list[tuple[float, int, Path]] = []
        now = time.time()
        for item in directory.glob("raw-*"):
            try:
                st = item.stat()
            except OSError:
                continue
            if not item.is_file():
                continue
            if now - st.st_mtime > TOOL_RESULTS_MAX_AGE_SECONDS:
                item.unlink(missing_ok=True)
                continue
            entries.append((st.st_mtime, st.st_size, item))
        total = sum(size for _, size, _ in entries)
        if total > TOOL_RESULTS_MAX_BYTES:
            entries.sort(key=lambda row: row[0])
            for _, size, item in entries:
                if total <= TOOL_RESULTS_MAX_BYTES:
                    break
                item.unlink(missing_ok=True)
                total -= size
    except OSError:
        pass


def _archive_redacted_text_with_hash(text: str) -> tuple[str, str]:
    """Persist a masked result in the active session, returning (archive_path, full_sha256)."""
    from ..runtime_context import current_archive_runtime
    from ..safe_paths import plain_child

    runtime = current_archive_runtime()
    if runtime is None:
        return "", ""
    try:
        encoded = text.encode("utf-8")
        full_hash = hashlib.sha256(encoded).hexdigest()
        digest = full_hash[:24]
        root = Path(runtime.root)
        relative = Path(runtime.session_dir).relative_to(root) / "tool-results" / f"raw-{digest}"
        # Check ancestors before creating the archive directory. Never traverse
        # a project-supplied junction just to determine whether a copy exists.
        path = plain_child(root, relative)
        target = win_long_path(path)
        if not target.exists():
            atomic_write(path, text, mode=0o600)
            _prune_tool_results(path.parent)
        if target.is_file() and target.stat().st_size == len(encoded) and target.read_bytes() == encoded:
            return str(path), full_hash
    except (OSError, ValueError, RuntimeError, AttributeError, TypeError):
        pass
    return "", ""


def archive_redacted_text(text: str) -> str:
    """Persist a masked result in the active session only, verifying its bytes before advertising it."""
    path, _ = _archive_redacted_text_with_hash(text)
    return path


def _limit_large_result(result: Result) -> None:
    """Mask before archiving, then make a bounded preview with a valid JSON envelope."""

    result.truncated = True
    text = result.content
    structured = False
    if text.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(text)
            text = json.dumps(redact_json_value(value), ensure_ascii=False, allow_nan=False)
            structured = True
        except (ValueError, RecursionError):
            pass
    if not structured:
        text = redact(text)[0]
    if not result.archive_path:
        archive_path, raw_hash = _archive_redacted_text_with_hash(text)
        result.archive_path = archive_path
        if raw_hash and not result.raw_hash:
            result.raw_hash = raw_hash
    if structured:
        # A clipped fragment is a string, never a partially valid tool response.
        preview_chars = min(len(text), 32768)
        preview = {
            "truncated": True,
            "original_size": result.raw_size,
            "preview_chars": preview_chars,
            "preview": text[:preview_chars],
        }
        if result.archive_path:
            preview["archive_path"] = result.archive_path
            preview["how_to_read"] = "完整内容已归档。用 read(path=archive_path, byte_offset=0) 逐段读取，按返回的 byte_offset 继续。"
        result.content = json.dumps(preview, ensure_ascii=False)
    else:
        suffix = "\n[truncated]"
        if result.archive_path:
            suffix += f"\n[完整原文已保存至：{result.archive_path}]"
        result.content = text[:max(0, MAX_CONTENT - len(suffix))] + suffix
    result.model_content = None


async def limit_result(result: Result) -> Result:
    if result.raw_size is None:
        result.raw_size = len(result.content)
    if len(result.content) > MAX_CONTENT:
        await asyncio.to_thread(_limit_large_result, result)
    result.returned_size = len(result.content)
    return result


class BaseTool:
    name = ""
    description = ""
    parameters: dict[str, Any] = {}
    requires_permission = False  # Interactive approval is enforced by Agent.
    # 只读工具可以在同一轮并发执行；写入和命令工具必须保持串行。
    read_only = False
    # Provenance marker: "" (infer from module), "builtin", "mcp", "skill", "agent", or "external".
    origin: str = ""

    def __init__(self, cwd: Path | str, sandbox: PathSandbox | None = None) -> None:
        if sandbox is not None and (cwd == sandbox.root or str(cwd) == str(sandbox.root)):
            self.cwd = sandbox.root
        else:
            self.cwd = Path(cwd).resolve()
        # 与 PermissionEngine 共享实例时，additionalDirectories 在工具层同样生效。
        self._sandbox = sandbox if sandbox is not None else PathSandbox(self.cwd)

    @property
    def sandbox(self) -> PathSandbox:
        from ..permission.sandbox import resolve_scoped_sandbox

        return resolve_scoped_sandbox(self._sandbox)

    @sandbox.setter
    def sandbox(self, value: PathSandbox) -> None:
        self._sandbox = value

    def path(self, value: str) -> Path:
        # ctx cwd（Worktree 隔离副本）优先；没有时原样交给沙箱按项目根解析。
        target = resolve_path(value)
        # Return exactly the resolved path that passed the policy check.
        # A custom sandbox may add checks in contains(), so keep its protocol.
        if type(self.sandbox) is PathSandbox and 'contains' not in vars(self.sandbox):
            try:
                resolved = self.sandbox.resolve(target)
            except (OSError, ValueError, RuntimeError):
                resolved = None
            if resolved is not None and self.sandbox.contains_resolved(resolved):
                return resolved
        elif self.sandbox.contains(target):
            return self.sandbox.resolve(target)
        raise SandboxViolation(f"{self.sandbox.check(target)}（也可在确认弹窗中允许）")

    async def _execute_checked(self, args: str | dict[str, Any], *, skip_schema_validation: bool = False) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("工具参数必须是 JSON 对象")
            if not skip_schema_validation:
                properties = self.parameters.get("properties", {})
                for name in self.parameters.get("required", []):
                    if name not in args:
                        raise ValueError(f"缺少必填参数：{name}")
                for name, value in args.items():
                    if name not in properties:
                        raise ValueError(f"未知参数：{name}")
                    _validate_value(name, value, properties[name])
            for name in ("path", "command"):
                if name in args and isinstance(args[name], str) and not args[name].strip():
                    raise ValueError(f"{name} 不能为空")
            if "pattern" in args and isinstance(args["pattern"], str) and args["pattern"] == "":
                raise ValueError("pattern 不能为空")
            return await limit_result(await self._execute(args))
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        except SandboxViolation as exc:
            return Result(str(exc), True, "path_outside_project")
        except PermissionError as exc:
            # 其余 PermissionError 是真实 IO/占用错误（Windows 文件锁、AV 扫描），
            # 不是沙箱越界：不该进 execution.py 的"执行前可安全重试"白名单。
            return Result(f"{type(exc).__name__}: {exc}", True, "execution_error")
        except Exception as exc:
            safe_tb = redact(traceback.format_exc())[0]
            logging.getLogger(__name__).warning("工具 %s 执行异常（%s）\n%s", self.name, type(exc).__name__, safe_tb)
            return Result(f"{type(exc).__name__}: {exc}", True, "execution_error")

    async def execute(self, args: str | dict[str, Any]) -> Result:
        return await self._execute_checked(args, skip_schema_validation=False)

    async def _execute(self, args: dict[str, Any]) -> Result:
        raise NotImplementedError


def schema(required: list[str], **properties: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "string", "description": text} for name, text in properties.items()},
        "required": required,
        "additionalProperties": False,
    }
