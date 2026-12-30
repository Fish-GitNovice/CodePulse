"""Optional in-process acceptance contract. Never constructed from model or tool output."""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from .safe_paths import open_verified_read
from .tool.base import MAX_EDIT_BYTES


@dataclass(frozen=True)
class ArtifactContract:
    scope: str
    paths: tuple[str, ...]
    # A trusted, bounded host callback returns True on success or a public failure reason.
    check: Callable[[Mapping[str, bytes]], str | bool]
    # Explicit host policy only. Never infer substitutes from untrusted file text.
    read_alternatives: tuple[tuple[str, str], ...] = ()

    def recovered_reads(self, agent, receipt, reads, operations):
        """Resolve only missing sources followed by an accepted full alternative."""
        if not self.read_alternatives or receipt.get("status") != "passed":
            return {}
        from .safe_paths import assert_no_reparse_chain

        sandbox = agent.registry.sandbox
        recovered = {}
        for primary, alternate in self.read_alternatives:
            if Path(primary).is_absolute() or alternate not in self.paths:
                continue
            try:
                path = sandbox.resolve(primary)
                source = str(sandbox.resolve(alternate))
                op = operations.get(("read", str(path)))
                if (not op or not op["failed"] or not op["read_only"] or op["code"] != "file_not_found"
                        or not sandbox.contains_resolved(path) or not agent._tool_allowed("read")
                        or (agent.tool_filter and not agent.tool_filter("read"))
                        or agent.permission_engine.check("read", {"path": str(path)}).effect != "allow"):
                    continue
                position, digest = reads.get(source, (0, ""))
                if position <= op["position"] or not digest or receipt["sha256"].get(source) != digest:
                    continue
                assert_no_reparse_chain(path, sandbox)
                try:
                    path.lstat()
                except FileNotFoundError:
                    recovered[str(path)] = {"source": source, "sha256": digest, "position": position,
                                            "tool_id": op["tool_id"], "failure_position": op["position"]}
            except (ValueError, OSError, RuntimeError):
                continue
        return recovered


    def evaluate(self, agent, previous: dict | None) -> dict:
        from .verification import postimage_matches

        result = {"scope": self.scope, "status": "unverified", "sha256": {}}
        sandbox = agent.registry.sandbox
        try:
            if not self.scope.strip() or not self.paths or not agent._tool_allowed("read"):
                raise ValueError
            if not agent.registry.get("read") or (agent.tool_filter and not agent.tool_filter("read")):
                raise PermissionError
            snapshot = {}
            remaining = MAX_EDIT_BYTES
            hashes = result["sha256"]
            for name in self.paths:
                path = sandbox.resolve(name)
                if Path(name).is_absolute() or not sandbox.contains_resolved(path):
                    raise PermissionError
                if agent.permission_engine.check("read", {"path": str(path)}).effect != "allow":
                    raise PermissionError
                with open_verified_read(path, sandbox, tool="read", check_secret=True) as handle:
                    data = handle.read(remaining + 1)
                remaining -= len(data)
                if remaining < 0 or str(path) in hashes:
                    raise ValueError
                snapshot[name] = data
                hashes[str(path)] = hashlib.sha256(data).hexdigest()
            if previous is not None:
                if previous["sha256"] == hashes and previous["scope"] == self.scope:
                    return previous
                return {**result, "status": "stale"}
            error = self.check(MappingProxyType(snapshot))
            if not postimage_matches(hashes, sandbox):
                return {**result, "status": "stale"}
            if error is True:
                return {**result, "status": "passed"}
            if isinstance(error, str) and error.strip():
                return {**result, "status": "failed", "reason": error[:500]}
            raise TypeError
        except Exception as exc:
            return {**result, "reason": type(exc).__name__}
