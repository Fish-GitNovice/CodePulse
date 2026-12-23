"""Restrict model-driven file evaluations to their temporary workspace."""

from pathlib import Path

from codepulse.permission import PermissionDecision, PermissionEngine
from codepulse.tool.ctx import resolve_path


class EvaluationPermissions(PermissionEngine):
    """Never turn a permission prompt into a grant for an external path."""

    def _local(self, value):
        if not isinstance(value, str) or value.startswith(("~", "\\\\", "//")):
            return False
        try:
            path = Path(resolve_path(value))
            if path.anchor and not path.is_relative_to(self.cwd):
                return False
            return (self.cwd / path).resolve().is_relative_to(self.cwd)
        except (ValueError, RuntimeError, OSError):
            return False

    def check(self, tool_name, args):
        checks = args.get("checks", []) if tool_name == "verify_task" else []
        if (
            not self._local(args.get("path", "."))
            or not isinstance(checks, list)
            or any(not isinstance(item, dict) or not self._local(item.get("path", ".")) for item in checks)
        ):
            return PermissionDecision("deny", "评测仅允许访问临时工程内的文件。", "path_outside_project")
        return super().check(tool_name, args)


async def approve_local(request):
    if request.tool_name in {"edit", "write", "verify_task", "validate_file", "lookup_batch"}:
        return "allow_once"
    return "deny"
