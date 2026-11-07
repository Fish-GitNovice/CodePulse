"""跨 worker/UI 边界的类型化事件底座（与桌面、Qt、Agent 均无关）。

这些是「生产者—消费者」边界上最底层的消息类型：核心工具（如 ``open_preview``）
需要投递 ``PreviewRequested``，界面负责消费。把它放进不带 ``desktop_`` 前缀的叶子
模块，tool 层就不必反向依赖桌面层，分层方向重新变成 tool → events ← desktop。
桌面层特有的装配（事件队列、旧协议兼容）仍留在 ``desktop_events``，从这里再导出，
历史 ``from codepulse.desktop.desktop_events import EventScope, UiEvent, PreviewRequested`` 不受影响。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EventScope:
    project: Path
    session_id: str = ""
    generation: str = ""
    turn_id: str = ""

    @classmethod
    def session(cls, identity):
        return cls(identity.project, identity.session_id, identity.generation, identity.turn_id)

    def accepts(self, identity):
        return (self.project == identity.project
                and (not self.session_id or self.session_id == identity.session_id)
                and (not self.generation or self.generation == identity.generation)
                and (not self.turn_id or self.turn_id == identity.turn_id))


@dataclass(frozen=True, kw_only=True)
class UiEvent:
    scope: EventScope | None = None


@dataclass(frozen=True)
class PreviewRequested(UiEvent):
    url: str
    future: object
    loop: object

    def respond(self, payload):
        def complete():
            if not self.future.done():
                self.future.set_result(payload)
        try:
            self.loop.call_soon_threadsafe(complete)
        except RuntimeError:
            pass  # The owning turn/worker has already closed.

    def reject(self, code='preview_unavailable', message='右侧预览当前不可用，请回到发起操作的会话后重试。'):
        self.respond({'status': 'error', 'target': 'panel', 'requested_url': self.url,
                      'code': code, 'message': message})


__all__ = ["EventScope", "UiEvent", "PreviewRequested"]
