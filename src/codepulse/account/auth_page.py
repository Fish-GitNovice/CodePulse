"""Clean, self-contained HTML authorization page for the local SSO server.

Uses system fonts (zero bundled font bloat) and follows system light/dark mode.
"""

from __future__ import annotations

import json

AUTHORIZE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>CodePulse · 账号授权</title>
<style>
  :root {
    --bg: #f4f5f7;
    --card: #ffffff;
    --border: rgba(15, 23, 42, 0.1);
    --ink: #0f172a;
    --muted: #64748b;
    --input-bg: #f8fafc;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --accent-ink: #ffffff;
    --danger: #dc2626;
    --ok: #16a34a;
    --shadow: 0 20px 50px rgba(15, 23, 42, 0.08);
    --subtle: rgba(15, 23, 42, 0.05);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0c0d11;
      --card: #15171e;
      --border: rgba(255, 255, 255, 0.09);
      --ink: #f1f5f9;
      --muted: #94a3b8;
      --input-bg: #1c1f28;
      --accent: #3b82f6;
      --accent-hover: #2563eb;
      --accent-ink: #ffffff;
      --danger: #f87171;
      --ok: #4ade80;
      --shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
      --subtle: rgba(255, 255, 255, 0.06);
    }
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    min-height: 100%;
    font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei UI", system-ui, sans-serif;
    background: var(--bg);
    color: var(--ink);
  }
  body {
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }
  .card {
    width: 100%;
    max-width: 400px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 28px 26px 24px;
    box-shadow: var(--shadow);
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 18px;
  }
  .brand-mark {
    width: 30px;
    height: 30px;
    border-radius: 9px;
    background: linear-gradient(135deg, #2563eb, #6366f1);
    color: #fff;
    display: grid;
    place-items: center;
    font-weight: 700;
    font-size: 14px;
  }
  .brand-name { font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
  .brand-sub { font-size: 12px; color: var(--muted); }
  h1 { margin: 0 0 6px; font-size: 20px; font-weight: 650; letter-spacing: -0.02em; }
  .lead { margin: 0 0 18px; font-size: 13px; color: var(--muted); line-height: 1.5; }
  .tabs {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 4px;
    padding: 4px;
    background: var(--subtle);
    border-radius: 10px;
    margin-bottom: 16px;
  }
  .tab {
    border: 0;
    background: transparent;
    color: var(--muted);
    height: 32px;
    border-radius: 7px;
    font-size: 13px;
    font-weight: 550;
    cursor: pointer;
    transition: background .15s, color .15s;
  }
  .tab.active { background: var(--card); color: var(--ink); box-shadow: 0 1px 3px rgba(0,0,0,.08); }
  label { display: block; font-size: 12px; font-weight: 550; color: var(--muted); margin: 0 0 6px; }
  .field { margin-bottom: 12px; }
  input[type="text"], input[type="email"], input[type="password"] {
    width: 100%;
    height: 38px;
    padding: 0 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--input-bg);
    color: var(--ink);
    font-size: 13.5px;
    outline: none;
    transition: border-color .15s;
  }
  input:focus { border-color: var(--accent); }
  .btn {
    width: 100%;
    height: 40px;
    border: 0;
    border-radius: 10px;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    transition: background .15s, opacity .15s;
  }
  .btn-primary { background: var(--accent); color: var(--accent-ink); }
  .btn-primary:hover:not(:disabled) { background: var(--accent-hover); }
  .btn-ghost {
    background: var(--subtle);
    color: var(--ink);
    margin-top: 8px;
    font-weight: 550;
  }
  .btn-link {
    background: transparent;
    color: var(--muted);
    height: 34px;
    margin-top: 6px;
    font-size: 12.5px;
    font-weight: 500;
  }
  .btn:disabled { opacity: 0.6; cursor: wait; }
  .msg {
    min-height: 18px;
    margin: 10px 0 12px;
    font-size: 12.5px;
    color: var(--danger);
    line-height: 1.45;
  }
  .msg.ok { color: var(--ok); }
  .user-box {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 12px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--subtle);
    margin-bottom: 16px;
  }
  .avatar {
    width: 42px;
    height: 42px;
    border-radius: 50%;
    background: linear-gradient(135deg, #2563eb, #4f46e5);
    color: #fff;
    display: grid;
    place-items: center;
    font-weight: 650;
    font-size: 16px;
    flex-shrink: 0;
    overflow: hidden;
  }
  .avatar img { width: 100%; height: 100%; object-fit: cover; }
  .user-meta { min-width: 0; }
  .user-name { font-size: 14.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .user-sub { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .done-icon {
    width: 48px;
    height: 48px;
    border-radius: 50%;
    background: rgba(22, 163, 74, 0.14);
    color: var(--ok);
    display: grid;
    place-items: center;
    font-size: 22px;
    margin: 8px 0 14px;
  }
  .hidden { display: none !important; }
  .foot {
    margin-top: 16px;
    font-size: 11.5px;
    color: var(--muted);
    text-align: center;
  }
</style>
</head>
<body>
  <main class="card">
    <div class="brand">
      <div class="brand-mark">CP</div>
      <div>
        <div class="brand-name">CodePulse</div>
        <div class="brand-sub">本地账号授权</div>
      </div>
    </div>

    <section id="view-invalid" class="hidden">
      <h1>授权链接无效</h1>
      <p class="lead" id="invalid-text">登录票据不存在或已过期，请回到桌面客户端重新点击「登录」。</p>
    </section>

    <section id="view-consent" class="hidden">
      <h1>授权登录桌面端</h1>
      <p class="lead">确认后将把当前账号登录状态安全回传给 CodePulse 客户端。</p>
      <div class="user-box">
        <div class="avatar" id="consent-avatar">U</div>
        <div class="user-meta">
          <div class="user-name" id="consent-name">用户</div>
          <div class="user-sub" id="consent-sub">@user</div>
        </div>
      </div>
      <div class="msg" id="consent-msg"></div>
      <button class="btn btn-primary" id="btn-approve">允许并进入 CodePulse</button>
      <button class="btn btn-ghost" id="btn-switch-account">使用其他账号登录</button>
      <button class="btn btn-link" id="btn-deny">取消本次授权</button>
    </section>

    <section id="view-auth" class="hidden">
      <h1 id="auth-title">登录 CodePulse</h1>
      <p class="lead" id="auth-lead">登录后将自动回传至桌面端，密码不会离开浏览器。</p>
      <div class="tabs">
        <button class="tab active" type="button" data-mode="login">登录</button>
        <button class="tab" type="button" data-mode="register">注册新账号</button>
      </div>
      <form id="auth-form">
        <div class="field">
          <label for="f-user" id="l-user">用户名或邮箱</label>
          <input id="f-user" type="text" autocomplete="username" required />
        </div>
        <div class="field hidden" id="wrap-nick">
          <label for="f-nick">昵称（可选）</label>
          <input id="f-nick" type="text" maxlength="40" placeholder="在侧栏显示的名称" />
        </div>
        <div class="field hidden" id="wrap-email">
          <label for="f-email">邮箱（可选）</label>
          <input id="f-email" type="email" autocomplete="email" placeholder="name@example.com" />
        </div>
        <div class="field">
          <label for="f-pass">密码</label>
          <input id="f-pass" type="password" autocomplete="current-password" minlength="6" required />
        </div>
        <div class="msg" id="auth-msg"></div>
        <button class="btn btn-primary" type="submit" id="btn-submit">登录并授权</button>
        <button class="btn btn-link" type="button" id="btn-auth-cancel">取消</button>
      </form>
    </section>

    <section id="view-done" class="hidden">
      <div class="done-icon">✓</div>
      <h1 id="done-title">已完成授权</h1>
      <p class="lead" id="done-text">可以关闭此标签页，返回 CodePulse 桌面端继续使用。</p>
    </section>

    <div class="foot">仅监听本机回环地址 · 令牌经 PKCE 与加密存储保护</div>
  </main>

  <script>
    const CTX = __CONTEXT_JSON__;
    const views = {
      invalid: document.getElementById("view-invalid"),
      consent: document.getElementById("view-consent"),
      auth: document.getElementById("view-auth"),
      done: document.getElementById("view-done"),
    };
    let mode = "login";

    function show(name) {
      Object.entries(views).forEach(([k, el]) => el.classList.toggle("hidden", k !== name));
    }

    function setMsg(id, text, ok = false) {
      const el = document.getElementById(id);
      el.textContent = text || "";
      el.classList.toggle("ok", !!ok);
    }

    async function post(url, data) {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CTX.csrf || "",
        },
        body: JSON.stringify(Object.assign({ ticket: CTX.ticket }, data || {})),
      });
      const json = await resp.json().catch(() => ({}));
      if (json.csrf) CTX.csrf = json.csrf;
      if (!resp.ok) throw new Error(json.error || "请求失败");
      return json;
    }

    function renderAvatar(el, account) {
      el.textContent = "";
      if (account && account.avatar_url) {
        const img = document.createElement("img");
        img.src = account.avatar_url;
        img.alt = "";
        el.appendChild(img);
      } else {
        const name = (account && (account.nickname || account.username)) || "U";
        el.textContent = name.slice(0, 1).toUpperCase();
      }
    }

    function setMode(next) {
      mode = next;
      document.querySelectorAll(".tab").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.mode === mode);
      });
      const isReg = mode === "register";
      document.getElementById("auth-title").textContent = isReg ? "注册 CodePulse 账号" : "登录 CodePulse";
      document.getElementById("l-user").textContent = isReg ? "用户名（字母/数字/下划线）" : "用户名或邮箱";
      document.getElementById("wrap-nick").classList.toggle("hidden", !isReg);
      document.getElementById("wrap-email").classList.toggle("hidden", !isReg);
      document.getElementById("f-pass").autocomplete = isReg ? "new-password" : "current-password";
      document.getElementById("btn-submit").textContent = isReg ? "注册并授权" : "登录并授权";
      setMsg("auth-msg", "");
    }

    document.querySelectorAll(".tab").forEach(btn => {
      btn.addEventListener("click", () => setMode(btn.dataset.mode));
    });

    document.getElementById("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = document.getElementById("btn-submit");
      btn.disabled = true;
      setMsg("auth-msg", "");
      try {
        const endpoint = mode === "register" ? "/sso/api/register" : "/sso/api/login";
        const payload = {
          username: document.getElementById("f-user").value.trim(),
          password: document.getElementById("f-pass").value,
          nickname: document.getElementById("f-nick").value.trim(),
          email: document.getElementById("f-email").value.trim(),
        };
        const res = await post(endpoint, payload);
        if (res.approved) {
          document.getElementById("done-title").textContent = "登录成功";
          document.getElementById("done-text").textContent =
            "已授权账号 " + ((res.account && (res.account.nickname || res.account.username)) || "") + "，请返回 CodePulse。";
          show("done");
        }
      } catch (err) {
        setMsg("auth-msg", err.message || "操作失败");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btn-approve").addEventListener("click", async () => {
      const btn = document.getElementById("btn-approve");
      btn.disabled = true;
      setMsg("consent-msg", "");
      try {
        const res = await post("/sso/api/approve", {});
        document.getElementById("done-title").textContent = "已授权登录";
        document.getElementById("done-text").textContent =
          "已授权账号 " + ((res.account && (res.account.nickname || res.account.username)) || "") + "，请返回 CodePulse。";
        show("done");
      } catch (err) {
        setMsg("consent-msg", err.message || "授权失败");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btn-switch-account").addEventListener("click", async () => {
      try {
        await post("/sso/api/logout", {});
      } catch (_) {}
      setMode("login");
      show("auth");
    });

    async function deny() {
      try {
        await post("/sso/api/deny", {});
      } catch (_) {}
      document.getElementById("done-title").textContent = "已取消授权";
      document.getElementById("done-text").textContent = "本次登录请求已取消，可以关闭此页面。";
      show("done");
    }
    document.getElementById("btn-deny").addEventListener("click", deny);
    document.getElementById("btn-auth-cancel").addEventListener("click", deny);

    if (!CTX.valid) {
      if (CTX.error) document.getElementById("invalid-text").textContent = CTX.error;
      show("invalid");
    } else if (CTX.account && !CTX.force_switch) {
      document.getElementById("consent-name").textContent = CTX.account.nickname || CTX.account.username;
      document.getElementById("consent-sub").textContent = CTX.account.email || ("@" + CTX.account.username);
      renderAvatar(document.getElementById("consent-avatar"), CTX.account);
      show("consent");
    } else {
      setMode("login");
      show("auth");
    }
  </script>
</body>
</html>
"""


def render_authorize_page(context: dict) -> str:
    """Inject JSON context safely into the authorization HTML page."""
    safe_json = (
        json.dumps(context, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return AUTHORIZE_HTML.replace("__CONTEXT_JSON__", safe_json)
