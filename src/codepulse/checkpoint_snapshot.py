"""Checkpoint contents and their optional binding to a user turn."""
from __future__ import annotations

from .llm import Message
from .sessions import _message_from_dict

# A missing field is an unknown state. Only an explicit JSON null records that
# the session had no plan when this checkpoint was created.
PLAN_NOT_RECORDED = object()


def is_user_prompt(message: Message) -> bool:
    return (message.role == "user" and not message.tool_results
            and message.turn_status not in ("steering_pending", "team_notification"))


class Snapshot:
    def __init__(self, label, messages=None, backups=None, *, message_ref=None,
                 message_count=None, store=None, compacted=False, skipped=(), plan=PLAN_NOT_RECORDED):
        self.label = label
        self.backups = dict(backups or {})
        self.skipped = set(skipped)
        self._messages = messages
        self.message_ref = message_ref
        # Physical chain length, including the prompt in a post-insert checkpoint.
        # Old indexes may need FileHistory._message_count to fill this in lazily.
        self.message_count = len(messages) if messages is not None else message_count
        self.store = store
        self.compacted = bool(compacted)
        self.plan = plan
        self.detached = False
        self.anchor_index: int | None = None

    @property
    def messages(self):
        return self._messages if self._messages is not None else self.store.load(self.message_ref)

    def bind_anchor(self, index: int | None) -> None:
        if index is not None and (type(index) is not int or index < 0
                                  or self.message_count not in (index, index + 1)):
            raise ValueError("检查点消息位置无效")
        self.anchor_index = index

    def rewind_messages(self, index: int | None, target: Message | None) -> list[Message]:
        messages = [_message_from_dict(d) for d in self.messages]
        if self.message_count is not None and len(messages) != self.message_count:
            raise ValueError("检查点消息数量不一致，未恢复任何文件")
        # Manual rewind restores the complete snapshot. Only a message action
        # can exclude the final prompt, and only from this fresh list.
        if index is None:
            return messages
        if index < 0 or self.anchor_index not in (None, index) or len(messages) not in (index, index + 1):
            raise ValueError("检查点与撤回位置不一致，未恢复任何文件")
        if len(messages) == index + 1:
            if not is_user_prompt(messages[-1]) or (target is not None and messages[-1] != target):
                raise ValueError("检查点与待撤回消息不一致，未恢复任何文件")
            messages.pop()
        return messages


def load_anchors(data, snapshots: list[Snapshot]) -> None:
    # Keep these fields outside individual records. Older clients unpack
    # records directly into Snapshot and reject unknown keyword arguments.
    if "message_anchors" in data:
        anchors = data["message_anchors"]
        if not isinstance(anchors, list) or len(anchors) != len(snapshots):
            raise ValueError("检查点消息位置列表无效")
        for snapshot, index in zip(snapshots, anchors):
            snapshot.bind_anchor(index)
    detached = data.get("detached_anchors", [])
    if not isinstance(detached, list):
        raise ValueError("检查点锚点列表无效")
    for idx in detached:
        if type(idx) is not int or not 0 <= idx < len(snapshots):
            raise ValueError("检查点锚点无效")
        snapshots[idx].detached = True
