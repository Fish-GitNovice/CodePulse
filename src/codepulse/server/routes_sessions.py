"""Session CRUD, SSE agent turn streaming, steering, cancellation, and permission reply routes."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import logging
import threading
from typing import Any, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .. import sessions
from ..agent.headless_runtime import CoreSessionService, event_to_dict
from ..agent.types import CANCELLED_NOTICE, PlanMode
from ..secret_guard import redact, redact_json_value
from ..session.lease import SessionLease, SessionLeaseBusy, inspect_session_lease
from ..turn_presentation import WebTurn, verification_hint
from .helpers import (
    VALID_PERMISSION_MODES,
    AuthRouteFn,
    GuardFn,
    _is_hidden_transcript_message,
    _parse_image_attachments,
    _read_json_dict,
    _safe_error_message,
    _safe_error_text,
    _valid_session_id,
    serialize_message,
)
from .state import ServerState
from .turn_hub import make_turn_key

_LOG = logging.getLogger(__name__)


def _session_info(meta: Any) -> dict[str, Any]:
    return {
        "session_id": meta.session_id,
        "title": redact(meta.title or meta.preview or "未命名会话")[0],
        "updated_at": meta.updated_at,
        "model": meta.model,
        "provider": meta.provider,
        "message_count": meta.message_count,
    }


def build_session_routes(state: ServerState, guard: GuardFn, auth_route: AuthRouteFn) -> list[Route]:
    """Return REST and SSE routes governing sessions, active turns, and permission replies."""

    async def list_sessions_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        metas = await asyncio.to_thread(sessions.list_sessions, str(project))
        items = [
            {
                **_session_info(m),
                "size_bytes": m.size_bytes,
                "preview": redact(m.preview or "")[0],
            }
            for m in metas
        ]
        return JSONResponse({"project": str(project), "sessions": items})

    async def get_session_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn_key = make_turn_key(project, session_id)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        active = state.hub.get(turn_key)
        # Read prefix, projection and cursor together. Disk commits can trail live
        # output by many frames, especially during model streaming or parallel tools.
        if active is not None and active.display is not None:
            prefix = list(active.display.prefix)
            live_msgs = [
                redact_json_value(serialize_message(m))
                for m in prefix
                if not _is_hidden_transcript_message(m)
            ]
            response: dict[str, Any] = {
                "project": str(project),
                "messages": live_msgs,
                "display": redact_json_value(active.display.snapshot()),
                "running": not active.terminal_status,
                "active_run_id": active.run_id if not active.terminal_status else "",
                "terminal_status": active.terminal_status,
                "last_seq": active.last_seq,
                "pending_permissions": redact_json_value(active.pending_permission_payloads()),
                "locked_by": lease_holder.public_dict() if lease_holder is not None else None,
            }
            # Capture the projection and cursor before yielding. Merge only
            # metadata afterwards, leaving the live message sequence intact.
            meta = await asyncio.to_thread(sessions.live_session_meta, str(project), session_id, prefix)
            response["session"] = {**_session_info(meta), "message_count": len(live_msgs)}
            return JSONResponse(response)
        try:
            meta, conv = await asyncio.to_thread(sessions.load_session, str(project), session_id)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("加载会话失败", exc)}, status_code=404)
        return JSONResponse({
            "project": str(project),
            "session": _session_info(meta),
            "messages": [
                redact_json_value(serialize_message(m))
                for m in conv.messages()
                if not _is_hidden_transcript_message(m)
            ],
            "running": active is not None,
            "active_run_id": active.run_id if active is not None else None,
            "last_seq": active.last_seq if active is not None else 0,
            "pending_permissions": redact_json_value(active.pending_permission_payloads()) if active is not None else [],
            "locked_by": lease_holder.public_dict() if lease_holder is not None else None,
        })

    async def create_session_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            project = state.resolve_project(body.get("project") if isinstance(body, dict) else None)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        new_id = sessions.new_session_id()
        return JSONResponse({"project": str(project), "session_id": new_id})

    async def rename_session_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        title = str(body.get("title") or "").strip()
        if not title:
            return JSONResponse({"error": "标题不能为空"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        if lease_holder is not None:
            return JSONResponse(
                {"error": "该会话正在其他进程中运行，暂不可重命名", "locked_by": lease_holder.public_dict()},
                status_code=409,
            )
        try:
            saved = await asyncio.to_thread(sessions.rename_session, str(project), session_id, title)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("重命名失败", exc)}, status_code=400)
        return JSONResponse({"ok": True, "session_id": session_id, "title": saved})

    async def delete_session_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if state.hub.get(make_turn_key(project, session_id)) is not None:
            return JSONResponse({"error": "请先停止正在生成的会话再删除"}, status_code=409)
        lease_holder = await asyncio.to_thread(inspect_session_lease, project, session_id)
        if lease_holder is not None:
            return JSONResponse(
                {"error": "该会话正在其他进程中运行，请先停止后再删除", "locked_by": lease_holder.public_dict()},
                status_code=409,
            )
        try:
            ok = await asyncio.to_thread(sessions.delete_session, str(project), session_id)
        except sessions.SessionInUseError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("删除会话失败", exc)}, status_code=500)
        return JSONResponse({"ok": bool(ok), "session_id": session_id})

    # ---------- Agent Turn SSE ----------
    async def post_message_sse(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        prompt = str(body.get("prompt") or "").strip()
        try:
            images = _parse_image_attachments(body.get("images"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_attachment"}, status_code=400)
        if not prompt and not images:
            return JSONResponse({"error": "prompt 或附件不能为空"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        model = str(body.get("model") or "").strip()
        perm_mode = str(body.get("permission_mode") or "default").strip()
        if perm_mode not in VALID_PERMISSION_MODES:
            perm_mode = "default"
        if perm_mode == "bypassPermissions" and not state.can_bypass_permissions():
            return JSONResponse({"error": "服务端未允许 bypassPermissions 模式"}, status_code=403)
        mode_raw = str(body.get("mode") or "normal").strip().lower()
        plan_mode = PlanMode.PLAN if mode_raw == "plan" else PlanMode.NORMAL

        turn_key = make_turn_key(project, session_id)
        if (
            turn_key not in state._active_turns
            and state.max_active_turns > 0
            and len(state._active_turns) >= state.max_active_turns
        ):
            state.rejected_turns_total += 1
            return JSONResponse(
                {
                    "error": "当前并发任务已达上限，请稍后再试",
                    "max_active_turns": state.max_active_turns,
                },
                status_code=429,
                headers={"Retry-After": "5"},
            )
        turn = state.hub.reserve(turn_key)
        if turn is None:
            return JSONResponse({"error": "该会话正在生成中，请先停止或使用插话"}, status_code=409)

        loop = asyncio.get_running_loop()
        state._loop = loop
        cleanup_lock = threading.Lock()
        cleanup_claimed = False

        def _claim_cleanup() -> bool:
            nonlocal cleanup_claimed
            with cleanup_lock:
                if cleanup_claimed:
                    return False
                cleanup_claimed = True
                return True

        async def _run_cleanup_async(cleanup_fn: Callable[[], Any]) -> None:
            try:
                res = cleanup_fn()
                if asyncio.iscoroutine(res):
                    await asyncio.shield(res)
            except Exception:
                _LOG.debug("清理 Agent 服务失败", exc_info=True)

        def _schedule_orphan_cleanup(cleanup_fn: Callable[[], Any]) -> None:
            if not _claim_cleanup():
                return
            try:
                loop.call_soon_threadsafe(
                    lambda: state.hub.track_orphan_cleanup(
                        asyncio.create_task(_run_cleanup_async(cleanup_fn))
                    )
                )
            except RuntimeError:
                try:
                    res = cleanup_fn()
                    if asyncio.iscoroutine(res):
                        res.close()
                except Exception:
                    pass

        async def _permission_prompt(req: Any) -> str:
            perm_id, fut = state.register_turn_permission(turn, req)
            try:
                return await fut
            except asyncio.CancelledError:
                reason = "cancelled" if turn.cancelled else "expired"
                state.expire_turn_permission(turn, perm_id, reason=reason)
                raise

        existing_conv = None
        synced = False
        lease_lock = threading.Lock()
        lease_aborted = False

        def _acquire_in_thread() -> None:
            nonlocal lease_aborted
            acquired = SessionLease.acquire(
                project,
                session_id,
                client="desktop-web",
                run_id=turn.run_id,
            )
            with lease_lock:
                if lease_aborted or turn.cancelled:
                    should_release = True
                else:
                    turn.lease = acquired
                    should_release = False
            if should_release:
                acquired.release()

        def _release_lease() -> None:
            with lease_lock:
                lease = turn.lease
                turn.lease = None
            if lease is not None:
                lease.release()

        try:
            await asyncio.to_thread(_acquire_in_thread)
        except SessionLeaseBusy as exc:
            state.hub.release_placeholder(turn_key, turn)
            return JSONResponse(
                {"error": str(exc), "locked_by": exc.holder.public_dict()},
                status_code=409,
            )
        except BaseException as exc:
            with lease_lock:
                lease_aborted = True
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("获取会话租约失败", exc)}, status_code=500)
            raise

        try:
            _meta, existing_conv = await asyncio.to_thread(sessions.load_session, str(project), session_id)
            synced = True
        except FileNotFoundError:
            pass
        except BaseException as exc:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("加载会话失败", exc)}, status_code=500)
            raise

        build_lock = threading.Lock()
        build_aborted = False
        built_holder: list[tuple[CoreSessionService, Callable[[], Any]]] = []

        def _build_in_thread() -> tuple[CoreSessionService, Callable[[], Any]] | None:
            extra_kwargs: dict[str, Any] = {} if state._custom_service_builder else {"runtime_pool": state.runtime_pool}
            result = state.service_builder(
                project,
                model=model,
                permission_mode=perm_mode,
                permission_prompt=_permission_prompt,
                session_id=session_id,
                conversation=existing_conv,
                synced=synced,
                **extra_kwargs,
            )
            with build_lock:
                if build_aborted or turn.cancelled:
                    orphan_cleanup: Callable[[], Any] | None = result[1]
                else:
                    built_holder.append(result)
                    orphan_cleanup = None
            if orphan_cleanup is not None:
                _schedule_orphan_cleanup(orphan_cleanup)
                return None
            return result

        try:
            from ..agent.headless_runtime import _DEFAULT_BUILD_DAEMON_SERVICE

            if not state._custom_service_builder and state.service_builder is _DEFAULT_BUILD_DAEMON_SERVICE:
                from ..session.runtime_pool import SessionBuildSpec, abuild_session_service

                async_built = await abuild_session_service(
                    SessionBuildSpec(
                        cwd=project,
                        model=model,
                        permission_mode=perm_mode,
                        permission_prompt=_permission_prompt,
                        session_id=session_id,
                        conversation=existing_conv,
                        synced=synced,
                        runtime_pool=state.runtime_pool,
                    )
                )
                with build_lock:
                    if build_aborted or turn.cancelled:
                        orphan_async: Callable[[], Any] | None = async_built[1]
                        built = None
                    else:
                        built_holder.append(async_built)
                        orphan_async = None
                        built = async_built
                if orphan_async is not None:
                    _schedule_orphan_cleanup(orphan_async)
            else:
                built = await asyncio.to_thread(_build_in_thread)
        except BaseException as exc:
            with build_lock:
                build_aborted = True
                leaked_build = built_holder.pop() if built_holder else None
            if leaked_build is not None:
                _schedule_orphan_cleanup(leaked_build[1])
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("初始化 Agent 失败", exc)}, status_code=500)
            raise

        if built is None or turn.cancelled:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if built is not None and _claim_cleanup():
                await _run_cleanup_async(built[1])
            return JSONResponse({"error": "回合已取消"}, status_code=409)
        service, cleanup = built

        controller = getattr(service, "controller", None)

        def _append_user_msg() -> None:
            text = (prompt or "请查看附件图片") if images else prompt
            if controller is not None:
                controller.submit_user(text, images=images)
            elif images:
                service.conversation.add_user(text, images=images)
            else:
                service.conversation.add_user(prompt)

        try:
            await asyncio.to_thread(_append_user_msg)
            display = turn.display = WebTurn(prompt, tuple(service.conversation.messages()))
        except BaseException as exc:
            await asyncio.to_thread(_release_lease)
            state.hub.release_placeholder(turn_key, turn)
            if _claim_cleanup():
                await _run_cleanup_async(cleanup)
            if isinstance(exc, Exception):
                return JSONResponse({"error": _safe_error_message("写入用户消息失败", exc)}, status_code=500)
            raise

        turn.service = service
        sub = state.hub.subscribe_new_turn(turn)

        def _seal_operations(cancelled: bool) -> None:
            if display.progress.pending:
                for update in display.close_pending(service.conversation.messages(), cancelled=cancelled):
                    state.hub.publish(turn, "agent", redact_json_value(update))

        async def _run_turn() -> None:
            try:
                if turn.cancelled:
                    state.hub.publish(turn, "done", {"cancelled": True})
                    return
                state.hub.publish(turn, "ready", {"project": str(project), "stage": display.progress.stage})
                turn_stream = (
                    controller.run(service.agent, mode=plan_mode, service=service)
                    if controller is not None
                    else service.run_turn(plan_mode)
                )
                async with aclosing(turn_stream) as stream:
                    async for event in stream:
                        raw = event_to_dict(event)
                        if raw.get("stop_reason") == "cancelled" and raw.get("text") == CANCELLED_NOTICE:
                            raw.pop("text")
                        data = display.project(raw)
                        if data:
                            state.hub.publish(turn, "agent", redact_json_value(data))
                persist_error = ""
                if controller is None and not turn.cancelled and service.conversation.on_append is None:
                    msgs = service.conversation.messages()

                    def _persist_fallback() -> None:
                        w = sessions.Writer(project, session_id, model=model)
                        try:
                            w.replace_all(msgs)
                        finally:
                            w.close()

                    try:
                        await asyncio.to_thread(_persist_fallback)
                    except Exception:
                        _LOG.warning("保存会话历史失败", exc_info=True)
                        persist_error = "保存会话历史失败"
                _seal_operations(turn.cancelled)
                done_frame: dict[str, Any] = {"cancelled": turn.cancelled}
                if "partial" in (display.meta.get("task_status"), display.meta.get("outcome")):
                    done_frame["verification_hint"] = verification_hint(getattr(service.agent, "completion_report", None))
                if display.meta.get("error") or display.meta.get("outcome") == "failed":
                    done_frame["failed"] = True
                if persist_error:
                    # The reply is already on screen: say plainly that it may
                    # not survive a reload instead of only logging it.
                    done_frame["persist_error"] = persist_error
                state.hub.publish(turn, "done", done_frame)
            except asyncio.CancelledError:
                _seal_operations(True)
                state.hub.publish(turn, "done", {"cancelled": True})
            except Exception as exc:
                _seal_operations(False)
                state.hub.publish(turn, "error", {"type": type(exc).__name__, "message": _safe_error_text(str(exc))})
            finally:
                turn.cleaning_up = True
                state.cancel_permissions_for(turn, reason="cancelled")
                try:
                    if _claim_cleanup():
                        await _run_cleanup_async(cleanup)
                finally:
                    try:
                        await asyncio.to_thread(_release_lease)
                    except Exception:
                        _LOG.debug("释放会话租约失败", exc_info=True)
                    turn.service = None
                    turn.task = None
                    state.hub.close_turn(turn)

        turn.task = asyncio.create_task(_run_turn())

        return StreamingResponse(
            state.hub.stream_events(turn, sub),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def get_session_events_sse(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_after = request.query_params.get("after")
        if raw_after is None or raw_after == "":
            raw_after = request.headers.get("last-event-id")
        after = 0
        if raw_after is not None and raw_after != "":
            try:
                after = int(str(raw_after).strip())
            except ValueError:
                return JSONResponse({"error": "无效的 after / Last-Event-ID 游标"}, status_code=400)
            if after < 0:
                return JSONResponse({"error": "after 游标不能为负数"}, status_code=400)
        run_id = (request.query_params.get("run_id") or "").strip() or None
        turn_key = make_turn_key(project, session_id)
        record, sub, replay, single_control = state.hub.resolve_attach(
            turn_key,
            run_id=run_id,
            after=after,
        )
        return StreamingResponse(
            state.hub.stream_events(record, sub, replay, single_control),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def cancel_turn(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        raw_project = request.query_params.get("project")
        if not raw_project:
            try:
                maybe_body = await request.json()
                if isinstance(maybe_body, dict) and maybe_body.get("project"):
                    raw_project = str(maybe_body["project"])
            except Exception:
                pass
        if not raw_project:
            return JSONResponse({"error": "必须指定 project"}, status_code=400)
        try:
            project = state.resolve_project(raw_project)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn, _ambiguous = state.hub.find_by_session(session_id, project=project)
        if turn is None:
            return JSONResponse({"ok": True, "cancelled": False})
        turn.cancelled = True
        state.cancel_permissions_for(turn, reason="cancelled")
        if turn.service is None:
            return JSONResponse({"ok": True, "cancelled": True})
        did = turn.service.cancel()
        if not did and not turn.cleaning_up and turn.task is not None and not turn.task.done():
            turn.task.cancel()
            did = True
        return JSONResponse({"ok": True, "cancelled": bool(did)})

    async def steer_turn(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        session_id = request.path_params["session_id"]
        if not _valid_session_id(session_id):
            return JSONResponse({"error": "无效的 session_id"}, status_code=400)
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        raw_project = body.get("project") or request.query_params.get("project")
        if not raw_project:
            return JSONResponse({"error": "必须指定 project"}, status_code=400)
        try:
            project = state.resolve_project(str(raw_project))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        turn, _ambiguous = state.hub.find_by_session(session_id, project=project)
        if turn is None:
            return JSONResponse({"error": "当前没有运行中的任务"}, status_code=409)
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"error": "text 不能为空"}, status_code=400)
        if turn.service is None:
            return JSONResponse({"error": "会话正在初始化，请稍后重试"}, status_code=409)
        result = turn.service.steer(text)
        return JSONResponse({"ok": True, "result": str(result)})

    async def reply_permission(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        perm_id = request.path_params["permission_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        decision = str(body.get("decision") or "deny").strip()
        session_id = str(body.get("session_id") or "").strip()
        run_id = str(body.get("run_id") or "").strip()
        raw_project = str(body.get("project") or "").strip()
        if not raw_project or not session_id or not run_id or not _valid_session_id(session_id):
            return JSONResponse({"error": "必须指定有效的 project、session_id 和 run_id"}, status_code=400)
        try:
            project = state.resolve_project(raw_project)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            matched = state.resolve_permission(
                perm_id,
                decision,
                session_id=session_id,
                project=project,
                run_id=run_id,
                require_scope=True,
            )
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        if not matched:
            return JSONResponse({
                "ok": False,
                "permission_id": perm_id,
                "decision": decision,
                "reason": "not_found_or_expired",
            })
        return JSONResponse({"ok": True, "permission_id": perm_id, "decision": decision})

    return [
        Route("/api/sessions", auth_route(list_sessions_endpoint), methods=["GET"]),
        Route("/api/sessions", auth_route(create_session_endpoint), methods=["POST"]),
        Route("/api/sessions/{session_id}", auth_route(get_session_endpoint), methods=["GET"]),
        Route("/api/sessions/{session_id}", auth_route(rename_session_endpoint), methods=["PATCH"]),
        Route("/api/sessions/{session_id}", auth_route(delete_session_endpoint), methods=["DELETE"]),
        Route("/api/sessions/{session_id}/messages", auth_route(post_message_sse), methods=["POST"]),
        Route("/api/sessions/{session_id}/events", auth_route(get_session_events_sse), methods=["GET"]),
        Route("/api/sessions/{session_id}/cancel", auth_route(cancel_turn), methods=["POST"]),
        Route("/api/sessions/{session_id}/steer", auth_route(steer_turn), methods=["POST"]),
        Route("/api/permissions/{permission_id}", auth_route(reply_permission), methods=["POST"]),
    ]
