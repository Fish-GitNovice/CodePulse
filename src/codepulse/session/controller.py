"""UI-independent ownership of one project's conversation and turn lifecycle."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import threading
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from ..checkpoint_snapshot import is_user_prompt
from ..compact import SessionRuntime
from ..conversation import Conversation
from ..filehistory import FileHistory
from ..mutations import win_long_path
from .. import sessions

if TYPE_CHECKING:
    from ..agent import AgentOptions, AgentRuntime
    from ..execution import ExecutionJournal
    from ..llm import ImageBlock, Message


@dataclass(frozen=True)
class SessionIdentity:
    project: Path
    session_id: str
    generation: str
    turn_id: str = ""


class SessionController:
    """Owns identity, persistence and cancellation; knows nothing about widgets.

    Each binding has a generation even when the same session is reopened. This
    lets adapters reject delayed events from an earlier binding or turn.
    """
    def __init__(self, project: str | Path) -> None:
        self.project = Path(project).resolve()
        self.writer: sessions.Writer | None = None
        self.running = False
        self.turn_id = ""
        self._turn_prepared = False
        self._synced_with_archive = False
        self.persistence_error: Exception | None = None
        self._file_history_lock = threading.Lock()
        self._writer_lock = threading.RLock()
        self._discarded = False
        self._journals: OrderedDict[str, ExecutionJournal] = OrderedDict()
        self._max_open_journals = 4
        self._file_history: FileHistory | None = None
        self.auto_checkpoints_enabled: bool = True
        self.checkpoint_error: str | None = None
        self.permission_grants: set[tuple[str, str]] = set()
        self.mcp_session_grants: set[Any] = set()
        self._pending_checkpoints: list[tuple[list[Message], str, int]] = []
        self._conversation = Conversation()
        self.bind(self.project, self._conversation)

    @property
    def conversation(self) -> Conversation:
        return self._conversation

    @conversation.setter
    def conversation(self, conversation: Conversation) -> None:
        if self.running:
            raise RuntimeError("不能在回复生成期间替换会话")
        old = getattr(self, "_conversation", None)
        if old is not None:
            old.on_append = old.on_replace = old.on_patch = None
        self._conversation = conversation
        conversation.on_append = self.append
        conversation.on_replace = self.replace
        conversation.on_patch = self.patch

    @property
    def discarded(self) -> bool:
        return self._discarded

    @property
    def identity(self) -> SessionIdentity:
        return SessionIdentity(self.project, self.runtime.session_id, self.generation, self.turn_id)

    @property
    def file_history(self) -> FileHistory:
        # Checkpoints contain a copy of the conversation at every turn. Opening
        # a chat should not parse that potentially large file until a turn or
        # rewind actually needs it.
        with self._file_history_lock:
            if self._file_history is None:
                self._file_history = FileHistory(self.project, self.runtime.session_id)
            return self._file_history

    @file_history.setter
    def file_history(self, value: FileHistory | None) -> None:
        with self._file_history_lock:
            self._file_history = value

    def bind(
        self,
        project: str | Path,
        conversation: Conversation | None = None,
        session_id: str | None = None,
        *,
        active_skills: Any = None,
        hook_engine: Any = None,
        synced: bool = False,
    ) -> None:
        if self.running:
            raise RuntimeError("不能在回复生成期间切换项目或会话")
        self.close()
        with self._writer_lock:
            self._discarded = False
        with self._file_history_lock:
            self.project = Path(project).resolve()
            self.session_id = session_id
            self.generation = uuid.uuid4().hex
            # Never serialize approvals or carry them into a reopened chat.
            self.permission_grants = set()
            self.mcp_session_grants = set()
            self.turn_id = ""
            self._turn_prepared = False
            self._synced_with_archive = bool(synced)
            self._pending_checkpoints = []
            self.checkpoint_error = None
            self.runtime = SessionRuntime(self.project, session_id or sessions.new_session_id())
            self.runtime.active_skills = active_skills
            self.runtime.hook_engine = hook_engine
            self._file_history = None
        self.conversation = conversation if conversation is not None else Conversation()
        self.persistence_error = None
        self.conversation.persistence_error = None

    def restore_runtime(self, runtime: SessionRuntime) -> None:
        """Resume session context without reviving a previous event generation."""
        if self.running:
            raise RuntimeError("不能在回复生成期间恢复会话状态")
        if Path(runtime.root).resolve() != self.project or runtime.session_id != self.session_id:
            raise ValueError("运行状态不属于当前项目和会话")
        self.runtime = runtime

    def ensure_writer(self, *, model: str = "", provider: str = "") -> sessions.Writer:
        with self._writer_lock:
            if self.writer is None:
                self.session_id = self.session_id or self.runtime.session_id
                self.writer = sessions.Writer(self.project, self.session_id, model=model, provider=provider)
                # A replaced/forked in-memory conversation may have no archive yet.
                # Seed its existing prefix before the first appended message, skipping
                # expensive full-archive reloads when empty or freshly synced from disk.
                if not self.writer.had_records:
                    if self.conversation.history:
                        self.writer.replace_all(self.conversation.messages())
                elif not self._synced_with_archive:
                    _, stored = sessions.load_session(str(self.project), self.session_id)
                    if stored.messages() != self.conversation.messages():
                        self.writer.replace_all(self.conversation.messages())
                self._synced_with_archive = True
            if model:
                self.writer.model = model
            if provider:
                self.writer.provider = provider
            if ((self.writer.model and self.writer.model != self.writer._recorded_model)
                    or (self.writer.provider and self.writer.provider != self.writer._recorded_provider)):
                self.writer.save_metadata()
            return self.writer

    def append(self, message: Message) -> None:
        if self._discarded:
            return
        try:
            with self._writer_lock:
                if self._discarded:
                    return
                writer = self.ensure_writer()
                writer.append(message)
            if (
                not writer.had_records
                and self.session_id
                and sessions._get_remembered_meta(str(self.project), self.session_id) is None
            ):
                # Conversation._append fires on_append before pushing into history,
                # so include the just-persisted message when seeding live metadata.
                preview_history = self.conversation.messages()
                if not preview_history or preview_history[-1] is not message:
                    preview_history.append(message)
                sessions.seed_live_meta(
                    str(self.project),
                    self.session_id,
                    preview_history,
                    model=writer.model,
                    provider=writer.provider,
                    explicitly_created=True,
                )
        except Exception as exc:
            self.persistence_error = exc
            raise

    def create_empty(self) -> str:
        """Materialize an explicit new chat using this binding's unique identity."""
        if self._discarded:
            raise RuntimeError("会话已删除")
        if self.running or self.conversation.history:
            raise RuntimeError("只能为未开始的新任务创建空会话")
        if self.session_id is None:
            identity = self.runtime.session_id
            while (win_long_path(sessions.get_session_file_path(self.project, identity)).exists()
                   or win_long_path(sessions.sessions_dir(str(self.project)) / (identity + ".json")).exists()):
                identity = sessions.new_session_id()
            if identity != self.runtime.session_id:
                self.bind(self.project, self.conversation, identity,
                          active_skills=self.runtime.active_skills, hook_engine=self.runtime.hook_engine)
        writer = self.ensure_writer()
        writer.mark_created()
        assert self.session_id is not None
        return self.session_id

    def patch(self, update: tuple[int, int, str, dict[str, Any]]) -> None:
        if self._discarded:
            return
        try:
            with self._writer_lock:
                if self._discarded:
                    return
                self.ensure_writer().patch(update)
        except Exception as exc:
            self.persistence_error = exc
            raise

    def replace(self, messages: list[Message]) -> None:
        if self._discarded:
            return
        try:
            with self._writer_lock:
                if self._discarded:
                    return
                self.ensure_writer().replace_all(messages)
        except Exception as exc:
            self.persistence_error = exc
            raise

    def commit_rewind(self, messages: list[Message]) -> None:
        """Publish one complete archive record before changing the visible conversation."""
        with self._writer_lock:
            if self._discarded:
                raise ValueError("会话已删除")
            self.ensure_writer().snapshot(messages, sessions.title_from_messages(messages), rollback_on_failure=True)
            self.persistence_error = None
            self.conversation.persistence_error = None

    def save(self, *, model: str = "", provider: str = "", title: str | None = None) -> None:
        if self._discarded or (not self.conversation.history and self.session_id is None):
            return
        with self._writer_lock:
            if self._discarded:
                return
            writer = self.ensure_writer(model=model, provider=provider)
            if self.persistence_error is not None or title is not None:
                writer.snapshot(self.conversation.messages(), title or sessions.title_from_messages(self.conversation.messages()))
                self.persistence_error = None
                self.conversation.persistence_error = None
            writer.flush()
        if not self._discarded and self.conversation._anchor_input_tokens is not None:
            self.save_stats()

    def save_usage(self, usage: Any) -> None:
        """记下本会话累计用量；失败不升级为持久化错误。

        只在档案已经在写的时候顺手记一笔：绝不为了统计去 `ensure_writer`
        （那会在建档/重载档案上白花一次 IO）。写失败也只是少一行读数，不该让
        一次对话在「无法保存会话」的报错里结束。
        """
        if self._discarded:
            return
        writer = self.writer
        if writer is None or self.session_id is None:
            return
        try:
            writer.save_usage(usage)
        except Exception:
            logging.getLogger(__name__).debug("累计用量写入失败", exc_info=True)

    def save_compactions(self, count: int) -> None:
        """记下本会话的压缩次数；口径与 `save_usage` 完全一致（失败不升级）。

        压缩发生在轮次中间，那时 writer 通常已经存在。真没有 writer 时，
        桌面端的 `_persist_usage` 会先把会话存一次再调回来。
        """
        if self._discarded:
            return
        writer = self.writer
        if writer is None or self.session_id is None:
            return
        try:
            writer.save_compactions(count)
        except Exception:
            logging.getLogger(__name__).debug("压缩次数写入失败", exc_info=True)

    def save_stats(
        self,
        *,
        usage: Any = None,
        compactions: int | None = None,
        last_input: int | None = None,
    ) -> None:
        """合并落盘用量、单步非缓存输入与压缩次数，避免同一时刻写两次 usage.json。"""
        if self._discarded:
            return
        writer = self.writer
        if writer is None or self.session_id is None:
            return
        try:
            writer.save_stats(usage=usage, compactions=compactions, last_input=last_input,
                              conversation=self.conversation)
        except Exception:
            logging.getLogger(__name__).debug("会话统计写入失败", exc_info=True)

    def submit_user(
        self,
        text: str,
        *,
        images: list[ImageBlock] | None = None,
        attachment_context: str = "",
        checkpoint_text: str | None = None,
        defer_checkpoint: bool = False,
    ) -> None:
        if self.running:
            raise RuntimeError("当前回复尚未结束")
        messages, label = self.conversation.messages(), checkpoint_text or text
        if defer_checkpoint:
            self._pending_checkpoints.append((messages, label, len(messages)))
        else:
            self._make_checkpoint(messages, label, len(messages))
        self.conversation.add_user(text, images=images, attachment_context=attachment_context)

    def _make_checkpoint(self, messages: list[Message], label: str, anchor_index: int) -> None:
        if self._discarded or not getattr(self, "auto_checkpoints_enabled", True):
            return
        try:
            self.file_history.make_snapshot(messages, label, anchor_index)
        except (OSError, ValueError):
            self.checkpoint_error = "本轮检查点保存失败，无法保证回滚。请检查磁盘空间及目录写入权限。"
            logging.getLogger(__name__).warning("无法保存检查点", exc_info=True)

    async def flush_checkpoints(self) -> None:
        pending, self._pending_checkpoints = self._pending_checkpoints, []
        if not pending:
            return
        def save() -> None:
            for messages, label, anchor_index in pending:
                self._make_checkpoint(messages, label, anchor_index)
        work = asyncio.create_task(asyncio.to_thread(save))
        cancelled = False
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                cancelled = True
        work.result()
        if cancelled:
            raise asyncio.CancelledError()

    async def checkpoint(self, label: str) -> str | None:
        """Capture command-driven work before a Skill can change project files."""
        messages = self.conversation.messages()
        anchor_index = len(messages) - 1 if messages and is_user_prompt(messages[-1]) else len(messages)
        self._pending_checkpoints.append((messages, label, anchor_index))
        await self.flush_checkpoints()
        warning, self.checkpoint_error = self.checkpoint_error, None
        return warning

    async def run(self, agent: Any, *, mode: Any = None, service: Any = None) -> AsyncIterator[Any]:
        """Both clients consume this stream; persistence is always finalized."""
        if self.running:
            raise RuntimeError("当前回复尚未结束")
        if not self._turn_prepared:
            self.prepare_turn()
        self._turn_prepared = False
        self.running = True
        events = None
        warning = None
        previous_reply = None
        try:
            await self.flush_checkpoints()
            if self.checkpoint_error:
                from ..agent import Event
                warning, self.checkpoint_error = self.checkpoint_error, None
                previous_reply = next((m for m in reversed(self.conversation.history) if m.role == "assistant"), None)
                yield Event(notice=warning, notice_kind="checkpoint")
            provider = getattr(agent, "provider", None)
            if not self._discarded:
                existing_model = str(getattr(self.writer, "model", "") or "")
                await asyncio.to_thread(
                    self.ensure_writer,
                    model="" if existing_model else getattr(provider, "model", ""),
                    provider="" if existing_model else getattr(provider, "name", ""),
                )
            if service is None:
                from ..agent.headless_runtime import CoreSessionService

                service = CoreSessionService(agent, self.conversation)
            events = service.run_turn(mode=mode)
            async for event in events:
                yield event
        finally:
            try:
                close = getattr(events, "aclose", None)
                if close is not None:
                    await close()
            finally:
                provider = getattr(agent, "provider", None)
                model_name = getattr(provider, "model", "")
                provider_name = getattr(provider, "name", "")
                def finalize_save() -> None:
                    # Use the existing shielded save so cancellation cannot
                    # interrupt the history update or leave the session busy.
                    if self._discarded:
                        return
                    try:
                        if warning:
                            self._record_checkpoint_warning(previous_reply, warning)
                    finally:
                        # 运行中用户可能已经为下一轮切换了模型并写入 writer；
                        # 回合收尾只在 writer 尚未记录模型时才用本轮实际模型补齐，
                        # 绝不把用户的新选择覆盖回旧模型。
                        existing_model = str(getattr(self.writer, "model", "") or "")
                        if existing_model:
                            self.save()
                        else:
                            self.save(model=model_name, provider=provider_name)

                save_work = asyncio.create_task(asyncio.to_thread(finalize_save))
                cancelled = False
                try:
                    while not save_work.done():
                        try:
                            await asyncio.shield(save_work)
                        except asyncio.CancelledError:
                            cancelled = True
                    save_work.result()
                finally:
                    self.running = False
                if cancelled:
                    raise asyncio.CancelledError()

    def _record_checkpoint_warning(self, previous_reply: Message | None, warning: str) -> None:
        # Compaction can shorten the history while this turn is running.
        for index in range(len(self.conversation.history) - 1, -1, -1):
            message = self.conversation.history[index]
            if message is previous_reply or (message.role == "user" and not message.tool_results):
                break
            if message.role == "assistant":
                report = {**message.completion_report, "checkpoint_error": warning}
                self.conversation.patch_message(index, completion_report=report)
                break

    def prepare_turn(self) -> None:
        if self.running:
            raise RuntimeError("当前回复尚未结束")
        self.turn_id = uuid.uuid4().hex
        self._turn_prepared = True

    def create_agent(
        self,
        provider: Any,
        registry: Any,
        system: Any,
        *,
        agent_factory: Any = None,
        options: AgentOptions | None = None,
        runtime: AgentRuntime | None = None,
        **legacy_options: Any,
    ) -> Any:
        from ..agent import Agent
        if runtime is not None:
            runtime = replace(
                runtime,
                context_runtime=runtime.context_runtime or self.runtime,
                file_history=runtime.file_history or self.file_history,
            )
            permission = runtime.permission_engine
        else:
            permission = legacy_options.get('permission_engine')
        if permission is not None:
            permission.bind_session_grants(self.permission_grants)
        if options is not None or runtime is not None:
            agent = (agent_factory or Agent)(
                provider, registry, system, options=options, runtime=runtime, **legacy_options
            )
        else:
            agent = (agent_factory or Agent)(
                provider, registry, system,
                context_runtime=self.runtime, file_history=self.file_history, **legacy_options
            )
        agent.turn_id = self.turn_id
        from ..execution import ExecutionJournal
        journal_root = str(Path(getattr(agent, 'cwd', registry.cwd)).resolve())
        journal = self._journals.get(journal_root)
        if journal is None:
            journal = ExecutionJournal(journal_root)
            self._journals[journal_root] = journal
        self._journals.move_to_end(journal_root)
        while len(self._journals) > self._max_open_journals:
            old_root, old_journal = self._journals.popitem(last=False)
            if old_root == journal_root:
                self._journals[old_root] = old_journal
                break
            try:
                old_journal.close()
            except Exception:
                logging.getLogger(__name__).debug("淘汰旧项目执行账本失败", exc_info=True)
        agent.execution_journal = journal
        return agent

    def release_finished(self) -> None:
        """Keep the inbox identity without owning a finished session's working set."""
        if self.running:
            raise RuntimeError("不能在回复生成期间释放会话")
        self.close()
        # A child may still own a journal. Its finalizer closes the connections
        # when the last borrower releases it, including active transactions.
        self._journals.clear()
        self.file_history = None
        self._pending_checkpoints.clear()
        self.conversation = Conversation()
        self.runtime = SessionRuntime(self.project, self.runtime.session_id)

    def discard(self) -> None:
        """Permanently stop persistence for a deleted session and release file handles."""
        with self._writer_lock:
            self._discarded = True
            if self.writer is not None:
                self.writer.close()
                self.writer = None
        with self._file_history_lock:
            self._pending_checkpoints.clear()
            self._file_history = None

    def detach_conversation(self) -> None:
        """Clear callbacks pointing back to this controller without discarding history."""
        conv = getattr(self, "_conversation", None)
        if conv is None:
            return
        if conv.on_append == self.append:
            conv.on_append = None
        if conv.on_replace == self.replace:
            conv.on_replace = None
        if conv.on_patch == self.patch:
            conv.on_patch = None

    def close(self, *, close_journals: bool = False) -> None:
        with self._writer_lock:
            if self.writer is not None:
                self.writer.close()
                self.writer = None
        if close_journals:
            self.detach_conversation()
        if close_journals and self._journals:
            for journal in list(self._journals.values()):
                try:
                    journal.close()
                except Exception:
                    logging.getLogger(__name__).debug("关闭执行账本失败", exc_info=True)
            self._journals.clear()


class SessionHost:
    """Compatibility surface for UI adapters; all session state has one owner."""
    session_controller: SessionController

    @property
    def conversation(self) -> Conversation:
        return self.session_controller.conversation

    @conversation.setter
    def conversation(self, value: Conversation) -> None:
        self.session_controller.conversation = value

    @property
    def session_id(self) -> str | None:
        return self.session_controller.session_id

    @session_id.setter
    def session_id(self, value: str | None) -> None:
        self.session_controller.session_id = value

    @property
    def context_runtime(self) -> SessionRuntime:
        return self.session_controller.runtime

    @context_runtime.setter
    def context_runtime(self, value: SessionRuntime) -> None:
        self.session_controller.runtime = value

    @property
    def file_history(self) -> FileHistory:
        return self.session_controller.file_history

    @file_history.setter
    def file_history(self, value: FileHistory | None) -> None:
        self.session_controller.file_history = value

    @property
    def writer(self) -> sessions.Writer | None:
        return self.session_controller.writer

    @writer.setter
    def writer(self, value: sessions.Writer | None) -> None:
        self.session_controller.writer = value
