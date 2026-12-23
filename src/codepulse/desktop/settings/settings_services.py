"""Non-Qt commands used by the settings bridge."""
from concurrent.futures import ThreadPoolExecutor
import time


_QUOTA_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="settings-provider-quota")


def submit_quota_query(group_id, deliver, **params):
    """Bind a worker to a connection revision, independent of the visible page."""
    from codepulse.provider_quota import begin_quota_query, is_current_quota_query, query_provider_quota

    ticket = begin_quota_query(group_id)

    def worker():
        if not is_current_quota_query(group_id, ticket):
            return
        try:
            result = query_provider_quota(group_id, ticket=ticket, **params)
        except Exception as exc:
            message = str(exc)
            key = params.get("api_key")
            if key and key != "local":
                message = message.replace(key, "••••")
            result = {
                "providerId": group_id, "status": "error", "source": "none", "headline": "查询失败",
                "detail": message[:180], "error": message[:180], "checkedAt": time.time(), "cached": False,
            }
        if is_current_quota_query(group_id, ticket):
            deliver(result)

    _QUOTA_POOL.submit(worker)


def account_command(controller, action, **params):
    if controller is None:
        return {"ok": False, "error": "当前窗口未启用账号系统"}
    try:
        ok = True
        if action == "login":
            ok = controller.start_login(switch=bool(params.get("switch")))
        elif action == "cancel":
            controller.cancel_login()
        elif action == "logout":
            controller.sign_out()
        elif action == "profile":
            controller.update_profile(**params)
        elif action == "server":
            controller.set_server_url(params["url"])
        else:
            raise ValueError("未知账号操作")
        return {"ok": ok, "account": controller.snapshot()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
